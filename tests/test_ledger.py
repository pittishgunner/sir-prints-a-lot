"""Run with tests/run_tests.ps1. Offline tests for the spool ledger (2.1): grams left = start weight - prints +
corrections, the AMS % only a hint, per-print gram overrides, schema v3 migration. Throwaway MariaDB on
127.0.0.1:3399 (root/testroot); never the live app or its data."""
import asyncio
import json
import pathlib
import sys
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


# ---------------------------------------------------------------- schema
print("== schema v3 (spool ledger)")
DB = dbmod._setup(SVC)
check(DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION, "fresh database is the current schema")
cols = DB.call(lambda cur: (cur.execute("SHOW COLUMNS FROM spools"), [r[0] for r in cur.fetchall()])[1])
check("adjust_g" not in cols, "fresh spools table has no adjust_g")

# A 2.0 database: adjust_g present with a value -> becomes a correction, column dropped.
DB.call(lambda cur: cur.execute("ALTER TABLE spools ADD COLUMN adjust_g DOUBLE NULL"))
DB.call(lambda cur: cur.execute("INSERT INTO spools (id, pos, product, kg, state, adjust_g) VALUES ('S9', 9, 'X', 1, 'open', 40)"))
DB.kv_set("schema_version", 2)
DB = dbmod._setup(SVC)
cols = DB.call(lambda cur: (cur.execute("SHOW COLUMNS FROM spools"), [r[0] for r in cur.fetchall()])[1])
corr = DB.call(lambda cur: (cur.execute("SELECT spool_id, delta_g, by_who FROM spool_corrections"), cur.fetchall())[1])
check("adjust_g" not in cols and DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION, "2.0 database migrated: adjust_g dropped")
check(corr == (("S9", -40.0, "migration"),), f"adjust_g 40 became a -40 g correction {corr}")
DB.call(lambda cur: (cur.execute("DELETE FROM spools"), cur.execute("DELETE FROM spool_corrections")))

import stores  # noqa: E402
stores.use(DB)
import history as H  # noqa: E402

RED = "Bambu Lab PLA Matte Scarlet Red"
NAVY = "Bambu Lab PLA Matte Dark Blue"
TPU = "Bambu Lab TPU 90A Black"


class Prices:
    """Stand-in for prices.PriceTable: every filament is RED at 100/kg, GFA01 navy colour -> NAVY."""
    products = [{"name": RED, "short": "Matte Red", "material": "PLA", "color": "DE4343", "price": 100.0},
                {"name": NAVY, "short": "Matte Navy", "material": "PLA", "color": "042F56", "price": 100.0},
                {"name": TPU, "short": "TPU 90A Black", "material": "TPU", "color": "161616", "price": 140.0}]

    def refresh(self):
        pass

    def tray_settings(self, product):
        return None

    def price(self, fid, typ, color, day):
        if (typ or "").upper().startswith("TPU"):
            # The printer's own setting for the external spool: #161616, not the table's colour (live data, 13.12).
            if (color or "").upper().startswith("161616"):
                return {"product": None, "color": "161616", "price": 140.0, "match": "similar"}
            return {"product": TPU, "color": color, "price": 140.0, "match": "exact"}
        name = NAVY if (color or "").upper().startswith("042F56") else RED
        return {"product": name, "color": color, "price": 100.0, "match": "exact"}


class Hist(H.History):
    """History with only what the ledger needs (no HA, no cloud, no files)."""

    def __init__(self):
        self.prices = Prices()
        self.spools = stores.Spools()
        self.ledger = stores.Ledger()
        self.notes = self.deleted = self.favs = None
        self.raw: list[dict] = []

    def entries(self):
        out = []
        for e in self.raw:
            e = json.loads(json.dumps(e))
            self._price_entry(e)
            out.append(e)
        return out


h = Hist()
by_id = lambda sid, t=None: next(r for r in h.spool_rows(h.entries(), t) if r["id"] == sid)  # noqa: E731

print("== ledger")
h.spools.op({"op": "add", "product": RED, "state": "open"})              # S1
h.spools.op({"op": "load", "spool": "S1", "slot": "A2", "from": "2026-11-01T00:00:00Z"})
h.raw = [
    {"id": "c1", "start": "2026-11-02T10:00:00+00:00", "result": "finish",
     "slots": [{"tray": 1, "filament_id": "GFA01", "type": "PLA", "color": "DE4343", "grams": 200.0}]},
    {"id": "c2", "local_id": "l2", "start": "2026-11-03T10:00:00+00:00", "result": "failed", "progress": 10.0,
     "slots": [{"tray": 1, "filament_id": "GFA01", "type": "PLA", "color": "DE4343", "grams": 50.0}]},
    {"id": "c3", "start": "2026-11-04T10:00:00+00:00", "result": "failed",          # cloud only: no progress
     "slots": [{"tray": 1, "filament_id": "GFA01", "type": "PLA", "color": "DE4343", "grams": 80.0}]},
]
r = by_id("S1")
check(r["used_g"] == 205.0, f"finished counts in full, failed by progress, unknown progress not at all ({r['used_g']} g)")
check(r["left_g"] == 795 and r["pct"] == 80 and r["ledger_g"] == 795.0, f"left = 1000 - 205 = {r['left_g']} g ({r['pct']}%)")

print("== AMS is only a hint")
tray = {"slot": "A2", "uuid": "TAGRED", "filament_id": "GFA01", "color": "DE4343", "type": "PLA", "remain": 84, "tray_weight": 1000}
others = [{"slot": s, "empty": True} for s in ("A1", "A3", "A4")]
h.spools.observe([tray, *others], lambda t: RED)
r = by_id("S1", [tray])
check(h.spools.spools()[0]["rfid"] == "TAGRED", "the loaded spool learned its RFID tag")
check(r["left_g"] == 795 and r["ams_pct"] == 84 and not r["ams_gap"], f"AMS 84% close to ledger 80%: no gap ({r['ams_pct']})")
jump = {**tray, "remain": 100}
lines = h.spools.observe([jump, *others], lambda t: RED)
r = by_id("S1", [jump])
check(any("ignored" in x and "84% -> 100%" in x for x in lines), f"AMS jump 84 -> 100 logged as ignored {lines}")
check(r["left_g"] == 795 and r["pct"] == 80, f"AMS jump to 100% does not change the ledger ({r['left_g']} g)")
check(r["ams_pct"] == 100 and r["ams_gap"], "the jump shows as a gap (AMS says 100%)")
small = {**tray, "remain": 95}
lines = h.spools.observe([small, *others], lambda t: RED)
check(not any("ignored" in x for x in lines), "a drop / small change is not called a jump")
check(by_id("S1", [small])["left_g"] == 795, "any AMS reading leaves the ledger alone")

print("== spool set --left")
out = h.set_spool_left("s1", 510, "claude", "weighed")
r = by_id("S1")
check(out["was_g"] == 795.0 and r["left_g"] == 510 and r["pct"] == 51, f"set left 510 g ({r['left_g']} g, {r['pct']}%)")
c = h.ledger.corrections("S1")
check(len(c) == 1 and c[0]["delta_g"] == -285.0 and c[0]["set_to_g"] == 510.0 and c[0]["note"] == "weighed",
      f"stored as a correction entry {c}")
h.raw.append({"id": "c4", "start": "2026-11-05T10:00:00+00:00", "result": "finish",
              "slots": [{"tray": 1, "filament_id": "GFA01", "type": "PLA", "color": "DE4343", "grams": 10.0}]})
check(by_id("S1")["left_g"] == 500, "a later print keeps counting down from the correction (500 g)")
h.set_spool_left("S1", 600, "page")
check(by_id("S1")["left_g"] == 600 and len(h.ledger.corrections("S1")) == 2, "a second correction is added, not replaced")
for bad, what in (("abc", "non-number"), (-5, "negative"), (5000, "more than the spool holds")):
    try:
        h.set_spool_left("S1", bad, "x")
        check(False, f"set left refuses {what}")
    except ValueError:
        check(True, f"set left refuses {what}")
try:
    h.set_spool_left("S99", 1, "x")
    check(False, "unknown spool refused")
except KeyError:
    check(True, "unknown spool refused")

print("== print grams override")
before = by_id("S1")["left_g"]
out = h.set_print_grams("l2", 2, "claude", "printed air")
e = next(x for x in h.entries() if x["id"] == "c2")
check(out["id"] == "c2" and e["used"] == 2.0 and e["grams_set"]["grams"] == 2.0, f"local id resolves to the print; used = {e['used']} g")
check(by_id("S1")["left_g"] == before + 3, f"spool gets back the 3 g not used ({by_id('S1')['left_g']} g)")
h.set_print_grams("c3", 20, "claude")
check(next(x for x in h.entries() if x["id"] == "c3")["used"] == 20.0, "cloud-only failed print can be given grams")
h.set_print_grams("c2", "", "claude")
e = next(x for x in h.entries() if x["id"] == "c2")
check(e["used"] == 5.0 and "grams_set" not in e, "empty grams removes the override (back to planned x progress)")
try:
    h.set_print_grams("c1", -1, "x")
    check(False, "negative grams refused")
except ValueError:
    check(True, "negative grams refused")

print("== new spools / moving a known tag")
h.spools.op({"op": "add", "product": NAVY, "state": "sealed"})            # S2, 1 kg by default
navy = {"slot": "A1", "uuid": "TAGNAVY", "filament_id": "GFA01", "color": "042F56", "type": "PLA", "remain": 100, "tray_weight": 750}
h.spools.observe([navy, jump, {"slot": "A3", "empty": True}, {"slot": "A4", "empty": True}], lambda t: NAVY if t["color"] == "042F56" else RED)
s2 = next(s for s in h.spools.spools() if s["id"] == "S2")
check(s2["rfid"] == "TAGNAVY" and s2["kg"] == 0.75 and s2["state"] == "open", f"sealed RFID spool starts from its tag's net weight ({s2['kg']} kg)")
check(by_id("S2")["left_g"] == 750, "new spool: full net weight left")
left1 = by_id("S1")["left_g"]
moved = {**jump, "slot": "A3"}
h.spools.observe([navy, {"slot": "A2", "empty": True}, moved, {"slot": "A4", "empty": True}], lambda t: NAVY if t["color"] == "042F56" else RED)
r = by_id("S1", [moved])
check(r["slot"] == "A3" and r["left_g"] == left1, f"a known tag moved to A3 keeps its own ledger ({r['left_g']} g)")

print("== external spool (2.11.3)")
check(H.slot_of(255) == "Ext" and H.slot_of(254) == "Ext" and H.slot_of(0) == "A1" and H.slot_of(None) is None,
      "tray 255/254 = Ext, 0 = A1, none = no slot")
# Today's case: a sealed TPU spool on the external spool, its prints corrected by hand before the app knew Ext.
sid = h.spools.op({"op": "add", "product": TPU, "state": "sealed"})["spool"]
tpu = lambda g, day, typ="TPU": {"id": f"c{day}{g}", "start": f"2026-12-{day}T12:00:00+00:00", "result": "finish",  # noqa: E731
                                 "slots": [{"tray": 255, "filament_id": "GFU03", "type": typ, "color": "161616", "grams": g}]}
h.raw += [tpu(2.98, "02"), tpu(16.64, "02"), tpu(11.06, "13")]
h.ledger.correct(sid, -31.0, 969.0, "claude", "hand count of the 3 external prints")   # what 2.11.2 allowed
check(by_id(sid)["used_g"] == 0 and by_id(sid)["left_g"] == 969, "before the load: Ext prints counted nowhere, only the hand correction")
check(next(x for x in h.entries() if x["id"] == "c1311.06")["filaments"][0]["name"] == "TPU #161616", "unlinked: named by type + colour")
out = h.spools.op({"op": "load", "spool": sid, "slot": "ext", "from": "2026-12-02T08:00:00Z"})
sp = next(x for x in h.spools.spools() if x["id"] == sid)
check(sp["state"] == "open" and sp["opened"] == "2026-12-02", f"loading EXT opens the sealed spool on the load's day ({sp['state']}, {sp['opened']})")
r = by_id(sid)
check(r["slot"] == "Ext" and r["prints"] == 3 and abs(r["used_g"] - 30.68) < 0.05, f"the 3 external prints count to it ({r['used_g']} g)")
e = next(x for x in h.entries() if x["id"] == "c1311.06")
check(e["filaments"][0]["spool"] == sid and e["filaments"][0]["name"] == TPU, "an Ext print's filament names the spool and its product")
h.set_spool_left(sid, 969.32, "claude", "undo the hand count")
r = by_id(sid)
check(r["left_g"] == 969 and abs(r["corrected_g"]) < 0.01, f"one counter-correction: counted once ({r['left_g']} g, corrections {r['corrected_g']} g)")
h.raw.append(tpu(40.0, "14", typ="PLA"))
check(next(x for x in h.entries() if x["id"] == "c1440.0")["filaments"][0].get("spool") is None,
      "a PLA print on the external spool is not charged to the TPU spool loaded there")
h.raw.append({**tpu(5.0, "15"), "slots": [{"tray": 255, "filament_id": None, "type": None, "color": None, "grams": 5.0}]})
check(next(x for x in h.entries() if x["id"] == "c155.0")["filaments"][0].get("spool") == sid, "unknown material: counted to the Ext spool")
h.raw = [x for x in h.raw if not x["id"].startswith(("c02", "c13", "c14", "c15"))]
h.spools.op({"op": "unload", "slot": "EXT", "at": "2026-12-16T00:00:00Z"})
check(by_id(sid)["slot"] is None and by_id(sid)["state"] == "open", "unload EXT: in storage, still open")

print("== sealed -> open")
s2 = h.spools.op({"op": "add", "product": TPU, "state": "sealed"})["spool"]
out = h.spools.op({"op": "open", "spool": s2, "at": "2026-12-10T09:00:00+01:00"})
sp = next(x for x in h.spools.spools() if x["id"] == s2)
check(sp["state"] == "open" and sp["opened"] == "2026-12-10" and out["lines"], f"spool open: state open, opened that day ({sp})")
out = h.spools.op({"op": "open", "spool": s2})
check(not out["lines"] and next(x for x in h.spools.spools() if x["id"] == s2)["opened"] == "2026-12-10", "opening twice changes nothing")
s3 = h.spools.op({"op": "add", "product": TPU, "state": "sealed"})["spool"]
h.set_spool_left(s3, 1000, "claude")
check(next(x for x in h.spools.spools() if x["id"] == s3)["state"] == "sealed", "--left at full weight keeps it sealed")
h.set_spool_left(s3, 900, "claude")
check(next(x for x in h.spools.spools() if x["id"] == s3)["state"] == "open", "--left below full weight opens it")
s4 = h.spools.op({"op": "add", "product": TPU, "state": "sealed"})["spool"]
h.spools.op({"op": "load", "spool": s4, "slot": "Ext", "from": "2026-12-20T08:00:00Z"})
h.spools.op({"op": "set", "spool": s4, "state": "sealed", "opened": ""})          # e.g. set back by mistake
h.raw.append(tpu(8.0, "21"))
h.last_rows = None
h.slot_info = {}
h._log_readings = lambda trays: None
asyncio.run(h.refresh_spools([]))
sp = next(x for x in h.spools.spools() if x["id"] == s4)
check(sp["state"] == "open" and sp["opened"] == "2026-12-21", f"a sealed spool with a print is opened by its first print ({sp['state']}, {sp['opened']})")
h.raw = [x for x in h.raw if not x["id"].startswith("c21")]
h.spools.op({"op": "unload", "slot": "Ext", "at": "2026-12-22T00:00:00Z"})
try:
    h.spools.op({"op": "open", "spool": "S99"})
    check(False, "open: unknown spool refused")
except KeyError:
    check(True, "open: unknown spool refused")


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


async def _refresh(trays=None):
    return h.spool_rows(h.entries(), trays)


async def _publish(force=False):
    return None

h.refresh_spools = _refresh
h.publish = _publish


async def http_tests():
    app = web.Application(middlewares=[server.auth_middleware])
    app["auth"] = au = A.Auth(DB, "alex", "pw-123456789", "Alex")
    app["bridge_token"] = "T" * 64
    app["history"] = h
    app.router.add_post("/login", server.login_submit)
    app.router.add_post("/api/spool", server.spool_left)
    app.router.add_post("/api/grams", server.print_grams)
    app.router.add_post("/api/admin/spools", server.admin_spools_post)
    au.create_user("viewer1", "Viewer", "viewer", "abcd-efgh-jkmn")
    au.create_user("oper1", "Oper", "operator", "abcd-efgh-jkmn")       # operator: history.manage, no spools.manage

    async def client(user=None):
        c = TestClient(TestServer(app))
        await c.start_server()
        if user:
            await c.post("/login", data={"username": user[0], "password": user[1]}, allow_redirects=False)
        return c

    v = await client(("viewer1", "abcd-efgh-jkmn"))
    r = await v.post("/api/spool", json={"spool": "S1", "left": 1})
    check(r.status == 403, "viewer can't set grams left")
    r = await v.post("/api/grams", json={"id": "c1", "grams": 1})
    check(r.status == 403, "viewer can't set print grams")
    o = await client(("oper1", "abcd-efgh-jkmn"))
    r = await o.post("/api/grams", json={"id": "c1", "grams": 90})
    check(r.status == 200 and next(x for x in h.entries() if x["id"] == "c1")["used"] == 90.0, "operator (history.manage) sets print grams")
    r = await o.post("/api/spool", json={"spool": "S1", "left": 1})
    check(r.status == 403, "operator without spools.manage can't set grams left")
    adm = await client(("alex", "pw-123456789"))
    r = await adm.post("/api/spool", json={"spool": "S1", "left": 432})
    check(r.status == 200 and by_id("S1")["left_g"] == 432, "admin sets grams left on the page")
    check(h.ledger.corrections("S1")[-1]["by"] == "Alex", "correction remembers who (display name)")
    r = await adm.post("/api/spool", json={"spool": "S1", "left": "x"})
    check(r.status == 400, "bad grams -> 400")
    tok = await client()
    r = await tok.post("/api/admin/spools", json={"op": "left", "spool": "S1", "left": 510, "note": "weighed"},
                       headers={"X-Bridge-Token": "T" * 64})
    check(r.status == 200 and by_id("S1")["left_g"] == 510, "pshare (token): spool set --left 510")
    r = await tok.post("/api/grams", json={"id": "c1", "grams": None}, headers={"X-Bridge-Token": "T" * 64})
    check(r.status == 200 and "grams_set" not in next(x for x in h.entries() if x["id"] == "c1"), "pshare (token): grams '' removes")
    acts = [a["action"] for a in au.recent_audit()]
    check("spool left" in acts and "print grams" in acts, "activity log has spool left + print grams")
    for c in (v, o, adm, tok):
        await c.close()


check(server.external_only("TPU") and server.external_only("TPU 90A") and server.external_only("tpe")
      and not server.external_only("TPU-AMS") and not server.external_only("PLA") and not server.external_only(None),
      "▶ refuses TPU / TPE, not TPU for AMS or PLA")
asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
