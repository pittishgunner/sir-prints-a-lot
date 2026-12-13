"""Run with tests/run_tests.ps1. Offline tests for swap questions (2.3): the checks the AMS observer leaves
(RFID tag bound, guess, which spool?, taken out), answering / correcting them, answers by themselves, the phone
push + answer buttons (HA calls faked), the nozzle question, schema v5, the HTTP routes. Throwaway MariaDB on
127.0.0.1:3399 (root/testroot); never the live app, its data or a real phone."""
import asyncio
import json
import pathlib
import sys
import time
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


print("== schema v5")
DB = dbmod._setup(SVC)
cols = DB.call(lambda cur: (cur.execute("SHOW COLUMNS FROM spool_checks"), [r[0] for r in cur.fetchall()])[1])
check(DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION and {"id", "kind", "slot", "spool_id", "at", "done", "data"} <= set(cols),
      f"fresh database is the current schema with spool_checks {cols}")
DB.call(lambda cur: cur.execute("DROP TABLE spool_checks"))
DB.kv_set("schema_version", 4)
DB = dbmod._setup(SVC)
check(DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION and DB.call(lambda cur: cur.execute("SHOW TABLES LIKE 'spool_checks'")) == 1,
      "2.2 database (v4) gets spool_checks")

import stores  # noqa: E402
stores.use(DB)
import swaps as SW  # noqa: E402

PETG = "Bambu PETG Matte White"
PLA = "Smart Print PLA White"
GREY = "Bambu PLA Basic Grey"


def product_of(t):
    return {"PETGW": PETG, "PLAW": PLA, "GREY": GREY}.get(t.get("filament_id"))


def tray(slot, fid, uuid=None, weight=None, typ=None):
    return {"slot": slot, "filament_id": fid, "color": "FFFFFF", "type": typ or ("PETG" if "PETG" in fid else "PLA"),
            "uuid": uuid, "remain": 90 if uuid else None, "tray_weight": weight}


EMPTY = lambda *slots: [{"slot": s, "empty": True} for s in slots]  # noqa: E731

sp = stores.Spools()
for prod, state in ((PETG, "sealed"), (PETG, "sealed"), (PLA, "open"), (PLA, "open"), (GREY, "open")):
    sp.op({"op": "add", "product": prod, "state": state})                  # S1..S5
sid = lambda i: next(s for s in sp.spools() if s["id"] == i)  # noqa: E731
open_checks = lambda: sp.checks(open_only=True)  # noqa: E731

print("== RFID tag bound by the app -> load check, corrected to the label")
sp.observe([tray("A4", "PETGW", "TAG1", 980), *EMPTY("A1", "A2", "A3")], product_of)
oc = open_checks()
check(sp.loaded()["A4"]["spool"] == "S1" and sid("S1")["rfid"] == "TAG1", "two identical sealed PETG: the app takes S1")
check(len(oc) == 1 and oc[0]["kind"] == "load" and oc[0]["spool"] == "S1" and oc[0]["by"] == "rfid"
      and oc[0]["tag"] == "TAG1" and oc[0]["prev"]["state"] == "sealed", f"a load check asks about it {oc}")
c1 = oc[0]
check(sid("S1")["state"] == "open" and sid("S1")["kg"] == 0.98, "S1 opened, kg from the tag")
refused(lambda: sp.op({"op": "answer", "check": "c99", "answer": "ok"}), KeyError, "unknown check refused")
refused(lambda: sp.op({"op": "answer", "check": f"c{c1['id']}", "answer": "S9"}), KeyError, "unknown spool refused")
out = sp.op({"op": "answer", "check": f"c{c1['id']}", "answer": "s2"}, by="Alex")
s1, s2 = sid("S1"), sid("S2")
check(s1["state"] == "sealed" and s1.get("rfid") is None and s1["kg"] == 1.0 and "opened" not in s1,
      f"S1 back as it was (sealed, no tag, 1 kg) {s1}")
check(s2["rfid"] == "TAG1" and s2["state"] == "open" and s2["kg"] == 0.98, f"S2 has the tag, opened, kg from the tag {s2}")
loads = [x for x in sp.loads() if x["slot"] == "A4"]
check(len(loads) == 1 and loads[0]["spool"] == "S2" and loads[0]["from"] == c1["at"] and loads[0]["to"] is None,
      f"A4 holds S2 from the moment the app saw it, S1 never was there {loads}")
check(sp.spool_at("A4", None) == "S2", "prints from A4 count to S2")
c1 = next(c for c in sp.checks() if c["id"] == c1["id"])
check(c1["done"] and c1["answer"] == "S2" and c1["who"] == "Alex" and not open_checks(), "check answered by Alex")
refused(lambda: sp.op({"op": "answer", "check": f"c{c1['id']}", "answer": "ok"}), ValueError, "answering twice refused")
check(sp.observe([tray("A4", "PETGW", "TAG1", 980), *EMPTY("A1", "A2", "A3")], product_of) == [] and not open_checks(),
      "next AMS look: S2 followed by its tag, nothing new to ask")

print("== taken out -> removed check; back in -> answers itself")
sp.observe(EMPTY("A1", "A2", "A3", "A4"), product_of)
oc = open_checks()
check(len(oc) == 1 and oc[0]["kind"] == "removed" and oc[0]["spool"] == "S2", f"S2 out: storage or used up? {oc}")
sp.observe([tray("A4", "PETGW", "TAG1", 980), *EMPTY("A1", "A2", "A3")], product_of)
done = next(c for c in sp.checks() if c["id"] == oc[0]["id"])
check(not open_checks() and done["answer"] == "auto" and "back" in done["who"], f"re-seated: answered by itself {done}")
sp.observe(EMPTY("A1", "A2", "A3", "A4"), product_of)
rid = open_checks()[0]["id"]
refused(lambda: sp.op({"op": "answer", "check": rid, "answer": "maybe"}), ValueError, "removed: unknown answer refused")
sp.op({"op": "answer", "check": rid, "answer": "empty"})
check(sid("S2")["state"] == "empty" and not open_checks(), "removed -> used up: S2 empty")

print("== guess from tray settings -> load check, confirmed")
sp.observe([tray("A1", "GREY"), *EMPTY("A2", "A3", "A4")], product_of)
oc = open_checks()
check(sp.loaded()["A1"]["spool"] == "S5" and len(oc) == 1 and oc[0]["by"] == "guess" and oc[0]["spool"] == "S5",
      f"only S5 is grey: guessed, asked {oc}")
sp.op({"op": "answer", "check": oc[0]["id"], "answer": "ok"})
check(not open_checks() and sp.loaded()["A1"]["spool"] == "S5", "confirmed: S5 stays")

print("== which spool? -> pending check, answered")
sp.observe([tray("A1", "GREY"), tray("A2", "PLAW"), *EMPTY("A3", "A4")], product_of)
oc = open_checks()
check(len(oc) == 1 and oc[0]["kind"] == "pending" and oc[0]["guesses"] == ["S3", "S4"] and "A2" in sp.pending(),
      f"two open white PLA: pending with guesses {oc}")
sp.op({"op": "answer", "check": oc[0]["id"], "answer": "S4"}, by="phone")
check(sp.loaded()["A2"]["spool"] == "S4" and "A2" not in sp.pending() and not open_checks(), "S4 in A2, pending gone")
check(sp.loaded()["A2"]["from"] == oc[0]["at"], "counted from when the app saw it")

print("== a guess answered through pshare spool load -> check answers itself")
sp.observe([tray("A1", "GREY"), tray("A2", "PLAW"), tray("A3", "PLAW", typ="PLA "), *EMPTY("A4")], product_of)
oc = [c for c in open_checks() if c["slot"] == "A3"]
check(len(oc) == 1 and oc[0]["kind"] == "load" and oc[0]["spool"] == "S3", f"A3: S3 is the only free white PLA, guessed {oc}")
sp.op({"op": "load", "spool": "S3", "slot": "A3"})
check(not [c for c in open_checks() if c["slot"] == "A3"], "pshare load answered it")

print("== RFID pending: the tag goes to the answer")
sp.op({"op": "add", "product": PETG, "state": "open"})                     # S6 open
sp.op({"op": "add", "product": PETG, "state": "open"})                     # S7 open
sp.observe([tray("A1", "GREY"), tray("A2", "PLAW"), tray("A3", "PLAW", typ="PLA "), tray("A4", "PETGW", "TAG2", 1000)],
           product_of)
oc = [c for c in open_checks() if c["kind"] == "pending"]
check(len(oc) == 1 and oc[0]["tag"] == "TAG2", f"two open PETG: which one? {oc}")
sp.op({"op": "set", "spool": "S6", "rfid": "OTHER"})
refused(lambda: sp.op({"op": "answer", "check": oc[0]["id"], "answer": "S6"}), ValueError, "a spool with another tag refused")
sp.op({"op": "set", "spool": "S6", "rfid": ""})
sp.op({"op": "answer", "check": oc[0]["id"], "answer": "S7"})
check(sid("S7")["rfid"] == "TAG2" and sp.loaded()["A4"]["spool"] == "S7", "S7 got TAG2 and is in A4")
sp.observe([tray("A1", "GREY"), tray("A2", "PLAW"), tray("A3", "PLAW", typ="PLA "), tray("A4", "PETGW", "TAG2", 1000)],
           product_of)
check(not [c for c in open_checks() if c["kind"] in ("pending", "load")], "next look: followed by tag, nothing asked")
dis = open_checks()
for c in dis:
    sp.op({"op": "answer", "check": c["id"], "answer": "dismiss"})
check(not open_checks(), f"dismiss closes the rest ({len(dis)})")

print("== stored and read back")
sp2 = stores.Spools()
check([c["id"] for c in sp2.checks()] == [c["id"] for c in sp.checks()] and sp2.checks()[0].get("prev"),
      "checks survive a re-read (extra fields in data)")
sp.mark_push([sp.checks()[0]["id"]], "sent")
check(stores.Spools().checks()[0]["push"] == "sent", "push state saved")

print("== keeps the last answered ones")
d = sp.load()
old = stores.Spools.CHECK_KEEP
stores.Spools.CHECK_KEEP = 3
sp.op({"op": "set", "spool": "S5", "note": "x"})
check(len(sp.checks()) == 3 and sp.checks()[-1]["id"] == max(c["id"] for c in d["checks"]), "pruned to the newest 3")
stores.Spools.CHECK_KEEP = old


# ---------------------------------------------------------------- swaps.py (phone faked)
class FakeHist:
    def __init__(self):
        self.spools = sp
        self.nozzles = stores.Nozzles()
        self.db = DB
        self.last_rows = [{"id": "S3", "left_g": 412.4}]
        self.nozzle_info = {}
        self.slot_info = {"slots": {}, "pending": {}}

    async def refresh_spools(self, trays=None):
        return []

    async def refresh_nozzles(self):
        return self.nozzle_info

    async def publish(self, force=False):
        return None


hist = FakeHist()
audits = []
sw = SW.Swaps(hist, None, "http://supervisor/core/api", "tok", "notify.mobile_app_test", "https://p.example", 7200)
sw.audit = lambda who, detail: audits.append((who, detail))
sent = []


async def fake_notify(payload):
    sent.append(payload)
    return True

sw._notify = fake_notify


def back(seconds):
    """Make the open checks look `seconds` old."""
    t = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")
    sp.write(lambda d: [c.update(at=t) for c in d["checks"] if not c.get("done")])


async def swap_tests():
    print("== questions + phone push")
    check(sw.notify == "mobile_app_test", "notify. prefix dropped")
    sp.observe([tray("A1", "GREY"), tray("A2", "PLAW"), *EMPTY("A3"), tray("A4", "PETGW", "TAG2", 1000)], product_of)
    await sw._refresh()
    q = next(x for x in sw.cached if x["kind"] == "removed")
    check(q["spool"] == "S3" and "about 412 g left" in q["text"] and [o["value"] for o in q["options"]] == ["storage", "empty"],
          f"removed question {q['text']}")
    check(not sent, "not pushed before it settled (SETTLE)")
    back(SW.SETTLE + 5)
    await sw._refresh()
    check(len(sent) == 1 and sent[0]["data"]["tag"] == f"pshare_{q['id']}"
          and [a["action"] for a in sent[0]["data"]["actions"]] == [f"PSHARE_{q['id']}_storage", f"PSHARE_{q['id']}_empty", "URI"]
          and sent[0]["data"]["actions"][2]["uri"] == f"https://p.example/#swap-{q['id']}",
          f"pushed with Storage / Used up / Open {sent[-1:]}")
    await sw._refresh()
    check(len(sent) == 1, "pushed once")
    check("push" not in sw.view()[0], "page view has no push bookkeeping")
    out = await sw.answer(q["id"], "storage", "phone")
    check(not [x for x in sw.cached if x["id"] == q["id"]] and sent[-1]["message"] == "clear_notification"
          and sent[-1]["data"]["tag"] == f"pshare_{q['id']}", "answered: gone from the page, cleared on the phone")
    check(audits and audits[-1][0] == "phone" and "storage" in audits[-1][1], f"activity log {audits[-1:]}")
    check(next(c for c in sp.checks() if f"c{c['id']}" == q["id"])["push"] == "cleared", "push marked cleared")

    print("== which-spool question choices + phone buttons")
    sp.op({"op": "add", "product": PETG, "state": "sealed"})                  # S8
    sp.op({"op": "add", "product": PETG, "state": "sealed"})                  # S9
    sp.observe([tray("A1", "GREY"), tray("A2", "PLAW"), *EMPTY("A3"), tray("A4", "PETGW", "TAG3", 1000)], product_of)
    await sw._refresh()
    q = next(x for x in sw.cached if x["kind"] == "pending")
    vals = [c["value"] for c in q["choices"]]
    check(vals[:4] == ["S6", "S1", "S8", "S9"] and [o["value"] for o in q["options"]] == ["S6", "S1"],
          f"TAG3 (open S6 and sealed ones fit): PETG first, open first; top 2 guesses as buttons {vals}")
    check("S7" not in vals and "S2" not in vals and "S4" not in vals and "S3" in vals,
          "no spool with another tag, used up or loaded; other free spools after")
    removed = next(x for x in sw.cached if x["kind"] == "removed")
    await sw.answer(removed["id"], "storage", "Alex")
    back(SW.SETTLE + 5)
    await sw._refresh()
    acts = [a["action"] for a in sent[-1]["data"]["actions"]]
    check(acts == [f"PSHARE_{q['id']}_S6", f"PSHARE_{q['id']}_S1", "URI"] and sent[-1]["data"]["actions"][2]["title"] == "Other…",
          f"push: S6 / S1 / Other… {acts}")
    await sw.answer(q["id"], "S9", "phone")
    check(sid("S9")["rfid"] == "TAG3" and sid("S9")["kg"] == 1.0 and sp.loaded()["A4"]["spool"] == "S9", "S9 has TAG3, in A4")

    print("== load question (RFID bound by the app), corrected from the phone")
    sp.observe([tray("A1", "GREY"), tray("A2", "PLAW"), *EMPTY("A3", "A4")], product_of)
    sp.op({"op": "add", "product": GREY, "state": "sealed"})                  # S10
    sp.op({"op": "add", "product": GREY, "state": "sealed"})                  # S11
    sp.observe([tray("A1", "GREY"), tray("A2", "PLAW"), tray("A3", "GREY", "TAG4", 1000), *EMPTY("A4")], product_of)
    await sw._refresh()
    q = next(x for x in sw.cached if x["kind"] == "load")
    vals = [c["value"] for c in q["choices"]]
    check(q["spool"] == "S10" and q["options"][0]["value"] == "ok" and vals[0] == "S11" and "S10" not in vals,
          f"TAG4 taken as S10 (sealed twins), S11 offered first {vals}")
    await sw.answer(q["id"], "S11", "phone")
    check(sid("S11")["rfid"] == "TAG4" and sid("S10").get("rfid") is None and sid("S10")["state"] == "sealed"
          and sp.loaded()["A3"]["spool"] == "S11", "corrected: S11 has TAG4 and is in A3, S10 sealed again")
    try:
        await sw.answer("c999", "ok", "phone")
        check(False, "unknown question refused")
    except KeyError:
        check(True, "unknown question refused")

    print("== nozzle question")
    nz = hist.nozzles
    nz.op({"op": "add", "size": 0.4, "type": "hardened_steel"})
    nz.op({"op": "add", "size": 0.6, "type": "hardened_steel"})
    nz.op({"op": "install", "nozzle": "N1", "from": "2026-11-01T00:00:00Z"})
    since = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds")
    inst = {k: nz.installed()[k] for k in ("id", "size", "type")}
    hist.nozzle_info = {"installed": inst, "printer": {"size": 0.6, "type": "hardened_steel", "since": since}, "mismatch": "x"}
    await sw._refresh()
    q = next((x for x in sw.cached if x["kind"] == "nozzle"), None)
    check(q and "N2" in q["text"] and [o["value"] for o in q["options"]] == ["yes", "no"], f"asks about N2 {q and q['text']}")
    young = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="seconds")
    hist.nozzle_info["printer"]["since"] = young
    await sw._refresh()
    check(not any(x["kind"] == "nozzle" for x in sw.cached), "reading not steady (a glitch): question closed")
    since = (datetime.now(timezone.utc) - timedelta(hours=2, minutes=10)).isoformat(timespec="seconds")
    hist.nozzle_info["printer"]["since"] = since          # a new steady reading (HA's last_changed moved)
    await sw._refresh()
    check(any(x["kind"] == "nozzle" for x in sw.cached), "new steady reading: asked again")
    DB.kv_set("nozzle_ask", {**DB.kv_get("nozzle_ask"), "at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()})
    await sw._refresh()
    check(sent[-1]["data"]["tag"] == "pshare_nz" and [a["action"] for a in sent[-1]["data"]["actions"]] == ["PSHARE_nz_yes", "PSHARE_nz_no"],
          "nozzle push: Yes / No, no Open button")
    await sw.answer("nz", "yes", "phone")
    check(nz.installed()["id"] == "N2" and nz.installs()[-1]["from"] == since, "yes: N2 installed from when the reading changed")
    check(not any(x["kind"] == "nozzle" for x in sw.cached) and sent[-1]["message"] == "clear_notification", "closed and cleared")
    hist.nozzle_info = {"installed": {"id": "N2", "size": 0.6}, "printer": {"size": 0.8, "since": since}, "mismatch": "x"}
    await sw._refresh()
    check(not any(x["kind"] == "nozzle" for x in sw.cached), "no spare of that size: nothing to ask")

    print("== no notify service: page only")
    quiet = SW.Swaps(hist, None, "http://supervisor/core/api", "tok", "", "", 7200)
    quiet._notify = fake_notify
    n = len(sent)
    sp.observe([tray("A1", "GREY"), *EMPTY("A2", "A3"), tray("A4", "PETGW", "TAG3", 1000)], product_of)
    back(600)
    await quiet._refresh()
    check(quiet.cached and len(sent) == n, "questions built, nothing pushed")

asyncio.run(swap_tests())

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
    app["history"] = hist
    app["swaps"] = sw
    app.router.add_post("/login", server.login_submit)
    app.router.add_post("/api/swap", server.swap_answer)
    app.router.add_get("/api/admin/swaps", server.swaps_get)
    app.router.add_post("/api/admin/swaps", server.swap_answer)
    TOK = {"X-Bridge-Token": "T" * 64}
    au.create_user("sam", "Sam", "viewer", "pw-sam-123456")
    await sw._refresh()
    qid = sw.cached[0]["id"]

    c = TestClient(TestServer(app))
    await c.start_server()
    r = await c.get("/api/admin/swaps", headers={**TOK, "CF-Connecting-IP": "1.2.3.4"})
    check(r.status == 403, "token through Cloudflare refused")
    r = await c.get("/api/admin/swaps", headers=TOK)
    body = await r.json()
    check(r.status == 200 and body["notify"] == "mobile_app_test" and body["swaps"][0]["id"] == qid, "pshare swaps lists them")
    r = await c.post("/api/swap", json={"id": qid, "answer": "storage"})
    check(r.status in (401, 403) or r.status == 302, f"not logged in: refused ({r.status})")
    await c.post("/login", data={"username": "sam", "password": "pw-sam-123456"}, allow_redirects=False)
    r = await c.post("/api/swap", json={"id": qid, "answer": "storage"})
    check(r.status == 403, f"viewer (Sam) can't answer ({r.status})")
    c.session.cookie_jar.clear()
    await c.post("/login", data={"username": "alex", "password": "pw-123456789"}, allow_redirects=False)
    r = await c.post("/api/swap", json={"id": "c999", "answer": "ok"})
    check(r.status == 404, "unknown question -> 404")
    r = await c.post("/api/swap", json={"id": qid, "answer": "nonsense"})
    check(r.status in (400, 404), f"bad answer -> {r.status}")
    q = next(x for x in sw.cached if x["id"] == qid)
    ans = "storage" if q["kind"] == "removed" else ("ok" if q["kind"] == "load" else q["choices"][0]["value"])
    r = await c.post("/api/swap", json={"id": qid, "answer": ans})
    check(r.status == 200 and not any(x["id"] == qid for x in sw.cached), f"admin answers {qid} {ans}")
    check(audits[-1][0] == "Alex", f"logged as Alex {audits[-1]}")
    await c.close()


asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
