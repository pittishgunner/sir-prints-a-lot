"""Run with tests/run_tests.ps1. Offline tests for plate washes (2.7, plate.py): schema v7, the washes store,
"since the last wash" counting, due rules, adhesion detection on real HMS / print_error attribute shapes, the
reminder rules (due at a print's end, "wash before resending" after an early failure / adhesion pause, each
once until the next wash), the Home Assistant button, sensor.printer_plate and the HTTP routes. HA calls and
phone pushes are faked; throwaway MariaDB on 127.0.0.1:3399 (root/testroot); never the live app or a real phone."""
import asyncio
import json
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "printer_share" / "app"
SCRATCH = Path(__file__).resolve().parent / ".scratch"
SCRATCH.mkdir(exist_ok=True)
sys.path.insert(0, str(APP))

import pymysql  # noqa: E402

SVC = {"host": "127.0.0.1", "port": 3399, "username": "root", "password": "testroot"}
root = pymysql.connect(host="127.0.0.1", port=3399, user="root", password="testroot", autocommit=True)
with root.cursor() as c:
    c.execute("DROP DATABASE IF EXISTS printer_share")
    c.execute("DROP USER IF EXISTS 'printer_share'@'%'")
root.close()

import db as dbmod  # noqa: E402
dbmod.CREDS_FILE = SCRATCH / "db.json"
if dbmod.CREDS_FILE.exists():
    dbmod.CREDS_FILE.unlink()

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


def refused(fn, exc, what):
    try:
        fn()
        check(False, what)
    except exc as err:
        check(True, f"{what} ({err})")


def ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")


print("== schema v7")
DB = dbmod._setup(SVC)
check(DB.kv_get("schema_version") == 7 == dbmod.SCHEMA_VERSION, "fresh database is v7")
tables = DB.call(lambda cur: (cur.execute("SHOW TABLES"), {r[0] for r in cur.fetchall()})[1])
check({"plate_washes", "plate_events"} <= tables, "plate_washes + plate_events exist")
DB.call(lambda cur: (cur.execute("DROP TABLE plate_washes"), cur.execute("DROP TABLE plate_events")))
DB.kv_set("schema_version", 6)
DB = dbmod._setup(SVC)
tables = DB.call(lambda cur: (cur.execute("SHOW TABLES"), {r[0] for r in cur.fetchall()})[1])
check(DB.kv_get("schema_version") == 7 and {"plate_washes", "plate_events"} <= tables, "2.6 database (v6) gets the plate tables")

import stores  # noqa: E402
stores.use(DB)
import plate as PL  # noqa: E402

print("== washes store")
W = stores.Washes()
check(W.last() is None, "no wash yet")
w1 = W.add("2026-12-01T02:05+02:00", "claude", "seed", None)
check(w1["at"] == "2026-12-01T00:05:00+00:00" and w1["id"].startswith("W"), f"wash at 02:05 Bucharest stored as UTC {w1}")
refused(lambda: W.add("2026-12-01T02:05", "x"), ValueError, "a time without a zone is refused")
refused(lambda: W.add((datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(), "x"), ValueError, "a future time is refused")
refused(lambda: W.add("yesterday", "x"), ValueError, "not an ISO time")
w2 = W.add(None, "page", "x" * 400)
check(W.last()["id"] == w2["id"] and len(w2["note"]) == 255, "newest is last(); note cut to 255")
check(W.last(plate="second") is None, "a named plate has its own washes")
W.delete(w2["id"].lower())
check(W.last()["id"] == w1["id"], "delete (w3 / W3 both work): the one before is last again")
refused(lambda: W.delete(w2["id"]), KeyError, "deleting it twice: no such wash")
refused(lambda: W.delete("junk"), KeyError, "bad id")
DB.call(lambda cur: cur.execute("DELETE FROM plate_washes"))

print("== since the last wash")
WASH = ago(hours=30)
entries = [
    {"start": ago(hours=40), "duration": 3600, "result": "finish"},                 # before the wash
    {"start": ago(hours=29), "duration": 5 * 3600, "result": "finish"},
    {"start": ago(hours=20), "duration": 1800, "result": "failed", "progress": 3},
    {"start": ago(hours=19), "duration": 30, "result": "failed", "progress": 0},     # never printed
    {"start": ago(hours=18), "end": ago(hours=16), "result": "cancelled"},           # no duration: end - start
    {"start": ago(hours=10), "duration": 3600, "result": "finish", "deleted": True},  # deleted runs still printed
]
st = PL.since(entries, WASH, None, [], datetime.now(timezone.utc).timestamp())
check(st["plates"] == 4 and abs(st["hours"] - 8.5) < 0.05 and st["failed"] == 2 and not st["printing"],
      f"4 plates, 8.5 h, 2 failed/cancelled {st}")
st = PL.since(entries, WASH, {"start": ago(hours=2)}, [], datetime.now(timezone.utc).timestamp())
check(st["plates"] == 5 and abs(st["hours"] - 10.5) < 0.05 and st["printing"], f"the print running now counts {st}")
check(PL.since(entries, None, None, [], 0)["plates"] == 0, "no wash recorded: nothing counted")
evs = [{"at": ago(hours=5), "kind": "pause", "adhesion": True, "early": False, "job_start": "a"},
       {"at": ago(hours=5), "kind": "pause", "adhesion": True, "early": False, "job_start": "a"},
       {"at": ago(hours=4), "kind": "failed", "adhesion": False, "early": True, "job_start": "b"},
       {"at": ago(hours=3), "kind": "failed", "adhesion": False, "early": False, "job_start": "c"}]
st = PL.since([], WASH, None, evs, 0)
check(st["paused"] == 1 and st["early"] == 1, f"one print paused (twice) with adhesion errors, one early failure {st}")

print("== due rules")
base = {"plates": 3, "hours": 5.0, "early": 0}
check(PL.due_reasons(base, True, 20, 10) == [], "5 h / 3 plates: not due")
check(PL.due_reasons({**base, "hours": 20.0}, True, 20, 10) == ["20 print hours"], ">= 20 h: due")
check(PL.due_reasons({**base, "plates": 10}, True, 20, 10) == ["10 plates"], ">= 10 plates: due")
check(len(PL.due_reasons({**base, "early": 1}, True, 20, 10)) == 1, "an early failure / adhesion pause: due")
check(PL.due_reasons({**base, "hours": 99.0, "plates": 99}, False, 20, 10) == [], "no wash recorded: never due")

print("== errors and adhesion (attribute shapes from this printer)")
HMS_SPAG = {"state": "on", "attributes": {"1-Code": "HMS_0C00_0300_0003_0008", "1-Error": "A possible spaghetti failure has been detected.",
                                          "1-Severity": "common", "Count": 1}}
HMS_AMS = {"state": "on", "attributes": {"1-Code": "HMS_0700_6100_0002_0001", "1-Error": "The AMS A Slot 2 is overloaded.", "Count": 1}}
HMS_DOOR = {"state": "on", "attributes": {"1-Code": "HMS_0300_9600_0003_0001", "1-Error": "The front door is open.", "Count": 1}}
HMS_OFF = {"state": "off", "attributes": {"Count": 0}}
PE_SPAG = {"state": "on", "attributes": {"code": "0300_8003", "error": "Spaghetti defects were detected by the AI Print Monitoring."}}
PE_CANCEL = {"state": "on", "attributes": {"code": "0300_400C", "error": "The task was canceled."}}
PE_NET = {"state": "on", "attributes": {"code": "0500_403F", "error": "Failed to download print job."}}
PE_OFF = {"state": "off", "attributes": {}}
check(PL.errors_of(HMS_SPAG, PE_OFF) == [("HMS_0C00_0300_0003_0008", "A possible spaghetti failure has been detected.")], "HMS codes read")
check(PL.errors_of(HMS_OFF, PE_OFF) == [] and PL.errors_of(None, None) == [], "off / missing: no errors")
check(PL.is_adhesion(PL.errors_of(HMS_SPAG, None)) and PL.is_adhesion(PL.errors_of(None, PE_SPAG)), "spaghetti (HMS and AI) is adhesion")
check(not PL.is_adhesion(PL.errors_of(HMS_DOOR, PE_CANCEL)) and not PL.is_adhesion(PL.errors_of(HMS_AMS, None)),
      "door open / cancel / AMS overload are not")
check(PL.unrelated(PL.errors_of(HMS_AMS, PE_NET)) and not PL.unrelated(PL.errors_of(HMS_AMS, PE_CANCEL)) and not PL.unrelated([]),
      "only network/AMS errors: unrelated; a cancel or no error: not")
check(PL.early(1) and PL.early(5) and not PL.early(0) and not PL.early(6) and not PL.early(None), "early = layers 1..5")


# ---------------------------------------------------------------- the watcher (HA faked)

class FakeHist:
    def __init__(self):
        self.db = DB
        self.items = []
        self.recorder = {"job": None}

    def entries(self):
        return list(self.items)


hist = FakeHist()
STATE: dict = {}
sent: list = []
audits: list = []


def make(notify="mobile_app_test", **opts):
    p = PL.Plate(hist, None, "http://supervisor/core/api", "tok",
                 {"notify_service": notify, "public_url": "https://p.example", **opts}, "p2s")

    async def fake_state(entity_id):
        v = STATE.get(entity_id.split(".", 1)[1].removeprefix("p2s_"))
        return v if isinstance(v, dict) or v is None else {"state": str(v)}

    async def fake_notify(payload):
        if not p.notify:
            return False
        sent.append(payload)
        return True

    async def fake_publish(force=False):
        p.last_body = p.sensor_body()
    p._state, p._notify, p.publish = fake_state, fake_notify, fake_publish
    p.audit = lambda who, action, detail: audits.append((who, action, detail))
    return p


def printer(status, layer=0, start="2026-12-01T10:00:00+00:00", hms=None, err=None):
    STATE.update(print_status=status, current_layer=layer, start_time=start, hms_errors=hms or HMS_OFF,
                 print_error=err or PE_OFF)


def pushes(kind):
    return [x for x in sent if (x.get("data") or {}).get("tag") == f"pshare_plate_{kind}" and x.get("message") != "clear_notification"]


async def T(pl):
    """One loop step as _loop runs it: under the plate lock (a button press inside must not deadlock)."""
    async def step():
        async with pl.lock:
            await pl.tick()
    try:
        await asyncio.wait_for(step(), 5)
    except asyncio.TimeoutError:
        check(False, "tick under the lock hangs (deadlock)")


async def wash_now(pl):
    """A wash now. The test runs within seconds: earlier events move an hour back so they
    are clearly before it, and the wash is a second ago so later events are after it."""
    DB.call(lambda cur: cur.execute("UPDATE plate_events SET at = at - INTERVAL 1 HOUR"))
    return await pl.wash(ago(seconds=1), "Sam")


async def watcher_tests():
    print("== no wash recorded")
    p = make()
    await p.refresh()
    check(p.view()["last"] is None and not p.view()["due"], "page: no wash, not due")
    hist.items = [{"start": ago(hours=h), "duration": 3 * 3600, "result": "finish"} for h in range(10, 60, 4)]
    for layer in (0, 1, 2, 40):
        printer("running", layer)
        await T(p)
    printer("finish", 40)
    await T(p)
    check(not pushes("due"), "a print ends with lots of hours but no baseline: no due push")

    print("== HA button")
    STATE["printer_plate_washed"] = None              # helper never pressed ("unknown")
    printer("idle")
    await T(p)
    check(DB.kv_get(PL.SEEN_KEY) == "" and p.store.last() is None, "first run: button remembered, nothing recorded")
    t_press = ago(minutes=3)
    STATE["printer_plate_washed"] = t_press
    await T(p)
    w = p.store.last()
    check(w and w["by"] == "HA button" and abs(stores._ts(w["at"]) - stores._ts(t_press)) < 1, f"a press is a wash at the press time {w}")
    check(audits[-1][1] == "plate washed", "activity log line")
    await T(p)
    check(len(p.store.washes()) == 1, "the same press isn't counted twice")
    t2 = ago(minutes=1)
    STATE["printer_plate_washed"] = t2
    p2 = make()                                         # pressed while the app restarted
    await p2.refresh()
    await T(p2)
    check(len(p2.store.washes()) == 2, "a press during an app restart is still recorded once")
    p2.store.delete(p2.store.last()["id"])
    p = make()
    await p.refresh()
    check(p.view()["plates"] == 0 and p.view()["last"] == w["at"], f"after the wash: 0 plates {p.view()}")

    print("== early adhesion pause: wash before resending, once")
    hist.items = []
    J = ago(minutes=2)
    printer("prepare", 0, start=J)
    await T(p)
    for layer in (1, 2, 3):
        printer("running", layer, start=J)
        await T(p)
    printer("pause", 3, start=J, hms=HMS_SPAG)
    await T(p)
    await T(p)
    a = pushes("adhesion")
    check(len(a) == 1 and "layer 3" in a[0]["message"] and "resend" in a[0]["message"].lower(), f"pushed once {a and a[0]['message']}")
    check(a and a[0]["data"]["url"] == "https://p.example", "push opens the page")
    check(p.view()["due"] and p.view()["paused"] == 1, f"page: due, 1 adhesion pause {p.view()}")
    printer("running", 4, start=J)
    await T(p)
    printer("failed", 4, start=J, err=PE_CANCEL)
    await T(p)
    check(len(pushes("adhesion")) == 1, "cancelled at layer 4 right after: no second push until the next wash")
    hist.items = [{"start": J, "duration": 100, "result": "failed", "progress": 1}]
    await p.refresh()
    check(p.view()["failed"] == 1 and p.view()["plates"] == 1, "the failed print counts as a plate and a failure")

    print("== a new wash starts afresh")
    n = len(sent)
    await wash_now(p)
    check(any(x.get("message") == "clear_notification" and x["data"]["tag"] == "pshare_plate_adhesion" for x in sent[n:]),
          "the sent reminder is cleared from the phone")
    check(not p.view()["due"] and p.view()["plates"] == 0 and p.view()["paused"] == 0, f"not due any more {p.view()}")
    check(DB.kv_get(PL.REMIND_KEY)["adhesion"] is None, "reminders reset for the new wash")

    print("== failures: which ones ask for a wash")
    hist.items = []
    J5, J4, J3 = "2026-12-01T09:00:00+00:00", "2026-12-01T09:10:00+00:00", "2026-12-01T09:20:00+00:00"
    for layer in (1, 2):
        printer("running", layer, start=J5)
        await T(p)
    printer("pause", 2, start=J5, hms=HMS_AMS)
    await T(p)
    printer("failed", 2, start=J5, err=PE_NET)
    await T(p)
    check(not pushes("adhesion")[1:], "failed at layer 2 with only AMS / network errors: no push")
    printer("idle")
    await T(p)
    for layer in (1, 30):
        printer("running", layer, start=J4)
        await T(p)
    printer("failed", 30, start=J4, err=PE_CANCEL)
    await T(p)
    check(len(pushes("adhesion")) == 1, "failed at layer 30: no push")
    printer("idle")
    await T(p)
    printer("running", 1, start=J3)
    await T(p)
    printer("offline")                                  # the printer drops off for seconds mid-print
    await T(p)
    printer("running", 2, start=J3)
    await T(p)
    printer("failed", 2, start=J3, err=PE_CANCEL)
    await T(p)
    a = pushes("adhesion")
    check(len(a) == 2 and "layer 2" in a[-1]["message"], "cancelled at layer 2 (after an offline blip): pushed")
    evs = p.store.events(p.store.last()["at"])
    check([e["early"] for e in evs if e["kind"] == "failed"] == [False, False, True], f"failures recorded with their layer {[(e['layer'], e['early']) for e in evs]}")

    print("== due at a print's end, once")
    for w in p.store.washes(limit=None):
        p.store.delete(w["id"])
    DB.call(lambda cur: cur.execute("DELETE FROM plate_events"))
    await p.wash(ago(hours=26), "Sam")
    n_due = len(pushes("due"))
    hist.items = [{"start": ago(hours=h), "duration": 4 * 3600, "result": "finish"} for h in (25, 20, 15, 10, 5)]
    start = ago(minutes=50)
    for layer in (1, 100):
        printer("running", layer, start=start)
        await T(p)
    hist.recorder = {"job": {"start": start}}           # the history recorder hasn't stored it yet
    printer("finish", 100, start=start)
    await T(p)
    d = pushes("due")
    check(len(d) == n_due + 1 and "print hours" in d[-1]["message"], f"20 h + this one: due pushed {d[-1:]}")
    hist.recorder = {"job": None}
    hist.items.insert(0, {"start": start, "duration": 3000, "result": "finish"})
    J20 = ago(minutes=20)
    for layer in (1, 50):
        printer("running", layer, start=J20)
        await T(p)
    printer("finish", 50, start=J20)
    await T(p)
    check(len(pushes("due")) == n_due + 1, "the next print's end: no second due push")
    check(p.view()["due"], "still due on the page")

    print("== limits are options")
    q = make(plate_wash_hours="100", plate_wash_plates=3)
    await q.refresh()
    check(q.view()["limits"] == {"hours": 100.0, "plates": 3} and q.view()["reasons"] == [f"{q.view()['plates']} plates"], f"options used {q.view()}")

    print("== sensor.printer_plate")
    await p.refresh()
    b = p.sensor_body()
    at = b["attributes"]
    check(b["state"] == str(p.view()["hours"]) and at["due"] is True and at["plates"] == p.view()["plates"]
          and at["last_wash"] == p.store.last()["at"] and at["unit_of_measurement"] == "h" and at["button"] == PL.DEFAULT_BUTTON,
          f"state = hours since, attributes {at}")
    check(not ({"by", "note"} & set(at)) and "Sam" not in json.dumps(b), "no names / notes in the sensor")

    print("== no notify service: nothing pushed, page still warns")
    quiet = make(notify="")
    await wash_now(quiet)
    n = len(sent)
    J2 = ago(minutes=2)
    for layer in (1, 2):
        printer("running", layer, start=J2)
        await T(quiet)
    printer("failed", 2, start=J2, err=PE_CANCEL)
    await T(quiet)
    check(len(sent) == n and quiet.view()["due"], "no push, but due")

asyncio.run(watcher_tests())

# ---------------------------------------------------------------- HTTP
print("== server.py routes")
OPTS = json.dumps({"username": "alex", "password": "pw-123456789", "printer_ip": "1.1.1.1", "access_code": "x",
                   "entity_prefix": "p2s", "admin_name": "Alex"})
_orig = pathlib.Path.read_text
pathlib.Path.read_text = lambda self, *a, **k: OPTS if str(self).replace("\\", "/").endswith("/data/options.json") else _orig(self, *a, **k)
import server  # noqa: E402
pathlib.Path.read_text = _orig
import auth as A  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402


async def http_tests():
    app = web.Application(middlewares=[server.auth_middleware])
    app["auth"] = au = A.Auth(DB, "alex", "pw-123456789", "Alex")
    app["bridge_token"] = "T" * 64
    app["plate"] = pl = make()
    await pl.refresh()
    app.router.add_post("/login", server.login_submit)
    app.router.add_post("/api/plate/wash", server.plate_wash)
    app.router.add_get("/api/admin/plate", server.admin_plate_get)
    app.router.add_post("/api/admin/plate", server.admin_plate_post)
    TOK = {"X-Bridge-Token": "T" * 64}
    au.create_user("sam", "Sam", "viewer", "pw-sam-123456")
    c = TestClient(TestServer(app))
    await c.start_server()
    r = await c.get("/api/admin/plate", headers={**TOK, "CF-Connecting-IP": "1.2.3.4"})
    check(r.status == 403, "token through Cloudflare refused")
    r = await c.get("/api/admin/plate", headers=TOK)
    body = await r.json()
    check(r.status == 200 and body["wash"] and body["washes"] and body["notify"] == "mobile_app_test", "pshare plate: status + washes")
    r = await c.post("/api/admin/plate", headers=TOK, json={"op": "wash", "at": "2026-12-01T02:05+02:00", "note": "seed"})
    body = await r.json()
    seed = body["changed"]["id"]
    check(r.status == 200 and body["changed"]["at"] == "2026-12-01T00:05:00+00:00", "a wash at a given time (pshare --at)")
    check(body["wash"]["id"] != seed, "an older wash doesn't replace the newest as the baseline")
    check(any(w["note"] == "seed" and w["by"] == "claude" for w in body["washes"]), "stored with note, by claude")
    r = await c.post("/api/admin/plate", headers=TOK, json={"op": "wash", "at": "2026-12-01T02:05"})
    check(r.status == 400, "no zone: 400")
    r = await c.post("/api/admin/plate", headers=TOK, json={"op": "delete", "id": seed})
    check(r.status == 200, f"delete {seed}")
    r = await c.post("/api/admin/plate", headers=TOK, json={"op": "delete", "id": seed})
    check(r.status == 404, "deleted twice: 404")
    r = await c.post("/api/plate/wash", json={})
    check(r.status in (401, 403), f"not logged in: refused ({r.status})")
    await c.post("/login", data={"username": "sam", "password": "pw-sam-123456"}, allow_redirects=False)
    r = await c.post("/api/plate/wash", json={})
    check(r.status == 403, f"viewer (Sam) can't record a wash ({r.status})")
    c.session.cookie_jar.clear()
    await c.post("/login", data={"username": "alex", "password": "pw-123456789"}, allow_redirects=False)
    n = len(pl.store.washes(limit=None))
    r = await c.post("/api/plate/wash", json={"at": "2020-01-01T00:00Z"})
    body = await r.json()
    w = pl.store.last()
    check(r.status == 200 and len(pl.store.washes(limit=None)) == n + 1 and w["by"] == "Alex"
          and stores._ts(w["at"]) > stores._ts(ago(minutes=1)), "admin records a wash: always now (the page can't set a time)")
    check(body["plate_wash"]["plates"] == 0 and "by" not in json.dumps(body["plate_wash"]) and "note" not in body["plate_wash"],
          f"the page view has no names or notes {body['plate_wash']}")
    await c.close()


asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
