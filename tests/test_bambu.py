"""Run with tests/run_tests.ps1. Offline tests for 2.12.1: what to set on a tray in Bambu for a spool
without RFID (the preset, the colour as hex and R, G, B), the phone push with those settings (HA faked),
the AMS card's slot menu (GET/POST /api/spool load/unload) and pshare's load answer. Throwaway MariaDB on
127.0.0.1:3399 (root/testroot); never the live app, its data or a real phone."""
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


DB = dbmod._setup(SVC)
import stores  # noqa: E402
stores.use(DB)
import history as H  # noqa: E402
import swaps as SW  # noqa: E402
from prices import PriceTable  # noqa: E402

print("== presets from Bambu Studio's profiles")
check(H.PRESETS.get("GFL99") == "Generic PLA" and H.PRESETS.get("GFA00") == "Bambu PLA Basic"
      and H.PRESETS.get("GFG99") == "Generic PETG", f"GFL99 / GFA00 / GFG99 named ({len(H.PRESETS)} presets)")

print("== price table: a product's tray settings")
PT = SCRATCH / "prices_bambu.json"
PT.write_text(json.dumps({"products": [
    {"brand": "Professional Lab", "name": "PLA Pastel Green", "material": "PLA", "filament_id": None, "color": None,
     "match": [{"filament_id": "GFL99", "color": "8CC43F"}], "purchases": [{"kg": 1, "price": 80}]},
    {"brand": "Smart Print", "name": "PLA White", "material": "PLA",
     "match": [{"filament_id": "GFL99", "color": "FFFFFF", "to": "2026-11-30"},
               {"filament_id": "GFL98", "color": "fafafa", "from": "2026-12-01"}], "purchases": [{"kg": 1, "price": 70}]},
    {"brand": "Bambu Lab", "name": "PLA Basic Black", "material": "PLA", "filament_id": "GFA00", "color": "000000",
     "purchases": [{"kg": 1, "price": 98}]},
    {"brand": "Nobody", "name": "PLA Mystery", "material": "PLA", "purchases": [{"kg": 1, "price": 50}]},
]}), encoding="utf-8")
prices = PriceTable(25, "lei", PT)
prices.refresh()


def product_of(t):
    p = prices.price(t.get("filament_id"), t.get("type"), t.get("color"), None)
    return p["product"] if p["match"] == "exact" else None


GREEN, WHITE, BLACK = "Professional Lab PLA Pastel Green", "Smart Print PLA White", "Bambu Lab PLA Basic Black"
check(prices.tray_settings(GREEN) == {"filament_id": "GFL99", "color": "8CC43F"}, "Pastel Green: its match rule")
check(prices.tray_settings(WHITE) == {"filament_id": "GFL98", "color": "FAFAFA"}, "ended rule skipped, colour upper-cased")
check(prices.tray_settings(BLACK) == {"filament_id": "GFA00", "color": "000000"}, "no rule: the product's own id + colour")
check(prices.tray_settings("Nobody PLA Mystery") is None and prices.tray_settings("unknown") is None,
      "nothing known: None")

print("== tray_hint")
want = prices.tray_settings(GREEN)
h = H.tray_hint(want, {"slot": "A4", "filament_id": "", "color": "000000", "type": "?"})
check(h == {"filament_id": "GFL99", "preset": "Generic PLA", "hex": "8CC43F", "rgb": [140, 196, 63], "ok": False},
      f"unset tray: Generic PLA, R 140 G 196 B 63, not ok {h}")
check(H.tray_hint(want, {"slot": "A4", "filament_id": "gfl99", "color": "8CC43F"})["ok"] is True, "set tray: ok")
check(H.tray_hint(want, {"slot": "A4", "filament_id": "GFL99", "color": "8CC440"})["ok"] is False, "near colour: not ok")
check(H.tray_hint(want, None)["ok"] is None, "tray not readable: ok unknown")
check(H.tray_hint(None, {"slot": "A4"}) is None, "product unknown: no hint")
old = {"slot": "A4", "filament_id": "GFL99", "color": "FFFFFF"}          # Smart Print White's ended rule
check(H.tray_hint(prices.tray_settings(WHITE), old, lambda t: product_of(t) == WHITE)["ok"] is True,
      "recognised by an older rule of the product: ok (as the app's matching says)")
check(H.tray_hint({"filament_id": "GFZZZ", "color": None}, {"filament_id": "GFZZZ"})["preset"] == "GFZZZ"
      and H.tray_hint({"filament_id": "GFZZZ", "color": None}, {})["rgb"] is None, "unknown id: the id itself, no colour")
txt = SW.bambu_text("A4", {"id": "S6", "product": GREEN, "bambu": h})
check(txt == "A4 · S6 (Professional Lab PLA Pastel Green): pick Generic PLA, colour R 140 G 196 B 63 (#8CC43F) on that tray.",
      f"push text {txt}")
check("external spool" in SW.bambu_text("Ext", {"id": "S6", "bambu": h}), "Ext: 'external spool'")

# ---------------------------------------------------------------- the real flow, Spools + a small History stand-in
sp = stores.Spools()
for prod, state in ((GREEN, "open"), (BLACK, "sealed"), (WHITE, "open")):
    sp.op({"op": "add", "product": prod, "state": state})                  # S1 green, S2 black, S3 white


UNSET = {"slot": "A4", "filament_id": None, "color": "000000", "type": "?", "uuid": None, "remain": None, "tray_weight": None}
SET = {**UNSET, "filament_id": "GFL99", "color": "8CC43F", "type": "PLA"}
EMPTY = [{"slot": s, "empty": True} for s in ("A1", "A2", "A3")]


class FakeHist:
    """The part of history.History the routes and pushes use; slot_info built like refresh_spools."""
    def __init__(self):
        self.spools, self.prices, self.db = sp, prices, DB
        self.last_rows, self.slot_info, self.trays = [], {"slots": {}, "pending": {}}, []

    async def refresh_spools(self, trays=None):
        rfid = {s["id"]: bool(s.get("rfid")) for s in sp.spools()}
        prod = {s["id"]: s.get("product") for s in sp.spools()}
        by_slot = {t["slot"]: t for t in self.trays if not t.get("empty")}
        slots = {}
        for slot, ld in sp.loaded().items():
            slots[slot] = {"id": ld["spool"], "product": prod[ld["spool"]], "guessed": ld.get("by") == "guess"}
            if not rfid[ld["spool"]]:
                slots[slot]["bambu"] = H.tray_hint(prices.tray_settings(prod[ld["spool"]]), by_slot.get(slot),
                                                   lambda t, p=prod[ld["spool"]]: product_of(t) == p)
        self.slot_info = {"slots": slots, "pending": sp.pending()}
        return []

    async def refresh_nozzles(self):
        return {}

    def set_spool_left(self, sid, left, by, note):
        return {"ok": True, "spool": sid, "was_g": 1000.0, "left_g": float(left), "correction": None}

    async def publish(self, force=False):
        return None


hist = FakeHist()
hist.nozzles = stores.Nozzles()
hist.nozzle_info = {}
sw = SW.Swaps(hist, None, "http://supervisor/core/api", "tok", "mobile_app_test", "https://p.example", 7200)
sent = []


async def fake_notify(payload):
    sent.append(payload)
    return True

sw._notify = fake_notify


def observe(*trays):
    hist.trays = [*EMPTY, *trays]
    sp.observe(hist.trays, product_of)


async def flow():
    print("== a spool without RFID goes in: which spool? -> answered -> what to set")
    observe(UNSET)
    await hist.refresh_spools()
    await sw._refresh()
    q = next(x for x in sw.cached if x["kind"] == "pending" and x["slot"] == "A4")
    await sw.answer(q["id"], "S1", "phone")
    await hist.refresh_spools()
    b = hist.slot_info["slots"]["A4"]["bambu"]
    check(sp.loaded()["A4"]["spool"] == "S1" and b["preset"] == "Generic PLA" and b["rgb"] == [140, 196, 63] and b["ok"] is False,
          f"S1 in A4, card says Generic PLA R 140 G 196 B 63 {b}")
    n = len(sent)
    await sw._refresh()
    check(len(sent) == n, "not pushed before it settled")
    for k in sw.bambu_bad:
        sw.bambu_bad[k] -= SW.SETTLE + 5
    await sw._refresh()
    push = sent[-1] if len(sent) > n else {}
    check(push.get("data", {}).get("tag") == "pshare_bambu_A4" and "R 140 G 196 B 63" in push.get("message", "")
          and "Generic PLA" in push["message"] and push["data"].get("url") == "https://p.example",
          f"pushed once with the settings {push}")
    await sw._refresh()
    check(len(sent) == n + 1, "only once")

    print("== the tray is set: same spool kept, push cleared")
    observe(SET)
    await hist.refresh_spools()
    check(sp.loaded()["A4"]["spool"] == "S1" and hist.slot_info["slots"]["A4"]["bambu"]["ok"] is True,
          "tray shows S1's settings: kept, ok")
    await sw._refresh()
    check(sent[-1] == {"message": "clear_notification", "data": {"tag": "pshare_bambu_A4"}}, f"cleared on the phone {sent[-1]}")
    await sw._refresh()
    check(sent[-1]["message"] == "clear_notification" and len(sent) == n + 2, "cleared once")

    print("== guesses, RFID spools and old loads get no push")
    sp.op({"op": "load", "spool": "S3", "slot": "A4"}, "Alex")              # S3 white, the tray still shows green

    def current(**kw):
        sp.write(lambda d: [x.update(**kw) for x in d["loads"] if x["slot"] == "A4" and not x.get("to")])

    async def settled():
        await hist.refresh_spools()
        await sw._refresh()
        for k in sw.bambu_bad:
            sw.bambu_bad[k] -= SW.SETTLE + 5
        m = len(sent)
        await sw._refresh()
        return hist.slot_info["slots"]["A4"]["bambu"]["ok"] is False and len(sent) == m

    current(by="guess")
    check(await settled(), "a guess (made from the tray settings): no push")
    current(by="Alex", **{"from": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds")})
    check(await settled(), "a load from 3 h ago (e.g. right after an update): no push")

asyncio.run(flow())

# ---------------------------------------------------------------- HTTP: slot menu + pshare load
print("== server.py: /api/spool load / unload, choices, pshare answer")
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
    app.router.add_get("/api/spool", server.spool_choices)
    app.router.add_post("/api/spool", server.spool_left)
    app.router.add_post("/api/admin/spools", server.admin_spools_post)
    au.create_user("sam", "Sam", "viewer", "pw-sam-123456")
    c = TestClient(TestServer(app))
    await c.start_server()
    await c.post("/login", data={"username": "sam", "password": "pw-sam-123456"}, allow_redirects=False)
    r = await c.get("/api/spool")
    check(r.status == 403, f"viewer can't list spools for a slot ({r.status})")
    r = await c.post("/api/spool", json={"op": "load", "spool": "S2", "slot": "A3"})
    check(r.status == 403, f"viewer can't load ({r.status})")
    c.session.cookie_jar.clear()
    await c.post("/login", data={"username": "alex", "password": "pw-123456789"}, allow_redirects=False)
    r = await c.get("/api/spool")
    lst = (await r.json())["spools"]
    check(r.status == 200 and lst[0]["id"] == "S3" and lst[0]["slot"] == "A4" and {"S1", "S2"} <= {x["id"] for x in lst},
          f"choices: loaded first, then open, then sealed {[(x['id'], x['slot'], x['state']) for x in lst]}")
    hist.trays = [{"slot": "A1", "empty": True}, {"slot": "A2", "empty": True},
                  {"slot": "A3", "filament_id": None, "color": "000000", "type": "?"}, SET]
    r = await c.post("/api/spool", json={"op": "load", "spool": "S2", "slot": "A3"})
    body = await r.json()
    check(r.status == 200 and sp.loaded()["A3"]["spool"] == "S2" and sp.loaded()["A3"]["by"] == "Alex"
          and body["bambu"]["preset"] == "Bambu PLA Basic" and body["bambu"]["rgb"] == [0, 0, 0] and body["bambu"]["ok"] is False,
          f"page loads S2 in A3 and gets its Bambu settings {body.get('bambu')}")
    r = await c.post("/api/spool", json={"op": "load", "spool": "S9", "slot": "A3"})
    check(r.status == 404, "unknown spool -> 404")
    r = await c.post("/api/spool", json={"op": "load", "spool": "S1", "slot": "A9"})
    check(r.status == 400, "unknown slot -> 400")
    r = await c.post("/api/spool", json={"op": "unload", "slot": "A3"})
    check(r.status == 200 and "A3" not in sp.loaded() and next(s for s in sp.spools() if s["id"] == "S2")["state"] == "open",
          "unload: S2 out of A3, in storage")
    r = await c.post("/api/spool", json={"spool": "S1", "left": 400})
    check(r.status == 200 and (await r.json())["left_g"] == 400, f"no op: still grams left ({r.status})")
    r = await c.post("/api/admin/spools", json={"op": "load", "spool": "S1", "slot": "EXT"}, headers={"X-Bridge-Token": "T" * 64})
    body = await r.json()
    check(r.status == 200 and sp.loaded()["Ext"]["spool"] == "S1" and body["bambu"]["preset"] == "Generic PLA"
          and body["bambu"]["ok"] is None, f"pshare load to Ext answers with the settings (Ext not read: ok unknown) {body.get('bambu')}")
    await c.close()


asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
