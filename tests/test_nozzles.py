"""Run with tests/run_tests.ps1. Offline tests for nozzles (2.2): the store's ops, which nozzle each print used,
wear per nozzle, the glitch-proof mismatch check, schema v4, the pshare API. Throwaway MariaDB on 127.0.0.1:3399
(root/testroot); never the live app or its data."""
import asyncio
import json
import pathlib
import sys
from datetime import datetime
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
    except exc:
        check(True, what)


cols_of = lambda t: DB.call(lambda cur: (cur.execute(f"SHOW COLUMNS FROM {t}"), [r[0] for r in cur.fetchall()])[1])  # noqa: E731

# ---------------------------------------------------------------- schema
print("== schema v4")
DB = dbmod._setup(SVC)
check(DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION, "fresh database is the current schema")
check("nozzle_id" in cols_of("prints") and "size" in cols_of("nozzles") and "from_at" in cols_of("nozzle_installs"),
      "fresh database has the nozzle tables and prints.nozzle_id")
DB.call(lambda cur: cur.execute("ALTER TABLE prints DROP COLUMN nozzle_id"))
DB.kv_set("schema_version", 3)
DB = dbmod._setup(SVC)
check("nozzle_id" in cols_of("prints") and DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION, "2.1 database (v3) gets prints.nozzle_id")
DB = dbmod._setup(SVC)
check(DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION, "setting up again changes nothing")

import stores  # noqa: E402
stores.use(DB)
import history as H  # noqa: E402

# ---------------------------------------------------------------- store ops
print("== add / install / undo / retire")
nz = stores.Nozzles()
out = nz.op({"op": "add", "size": "0.4", "type": "hardened_steel", "note": "came with the printer"})
check(out["nozzle"] == "N1", "first nozzle is N1")
out = nz.op({"op": "add", "size": "0.6 mm"})
n2 = nz.nozzles()[1]
check(out["nozzle"] == "N2" and n2["size"] == 0.6 and n2["type"] is None and n2["state"] == "ok", f"N2 0.6 mm, type unknown {n2}")
refused(lambda: nz.op({"op": "add", "size": "0.5"}), ValueError, "size outside 0.2/0.4/0.6/0.8 refused")
refused(lambda: nz.op({"op": "add", "size": "abc"}), ValueError, "non-number size refused")
refused(lambda: nz.op({"op": "add", "size": "0.4", "type": "brass"}), ValueError, "unknown type refused")
refused(lambda: nz.op({"op": "install", "nozzle": "N9"}), KeyError, "unknown nozzle refused")
refused(lambda: nz.op({"op": "install", "nozzle": "N1", "from": "2026-11-01T00:00:00"}), ValueError, "time without zone refused")
check(nz.installed() is None and nz.nozzle_at(None) is None, "nothing installed yet")

nz.op({"op": "install", "nozzle": "n1", "from": "2026-11-01T00:00:00Z"})
check(nz.installed()["id"] == "N1" and nz.installed()["since"] == "2026-11-01T00:00:00+00:00", "N1 on since 1 Nov")
refused(lambda: nz.op({"op": "install", "nozzle": "N1", "from": "2026-11-05T00:00:00Z"}), ValueError, "installing N1 again refused")
refused(lambda: nz.op({"op": "retire", "nozzle": "N1"}), ValueError, "the nozzle on the printer can't be retired")
refused(lambda: nz.op({"op": "set", "nozzle": "N1", "state": "retired"}), ValueError, "... not by set state=retired either")

nz.op({"op": "install", "nozzle": "N2", "from": "2026-11-20T10:00:00+02:00"})
check(nz.installed()["id"] == "N2", "N2 on after the swap")
check(nz.nozzle_at("2026-11-10T00:00:00Z") == "N1" and nz.nozzle_at("2026-11-20T08:00:00Z") == "N2"
      and nz.nozzle_at("2026-11-20T07:59:59Z") == "N1", "nozzle_at follows the swap time (08:00Z)")
check(nz.nozzle_at("2026-10-01T00:00:00Z") is None, "before the first install: no nozzle")

# A swap told late: N3 went on 15 Nov; N2's install recorded at 20 Nov still ends it.
nz.op({"op": "add", "size": "0.2"})                                          # N3
nz.op({"op": "install", "nozzle": "N3", "from": "2026-11-15T00:00:00Z"})
check(nz.nozzle_at("2026-11-16T00:00:00Z") == "N3" and nz.nozzle_at("2026-11-21T00:00:00Z") == "N2",
      "a back-dated install fits in between and ends at the next recorded one")
check(nz.nozzle_at("2026-11-14T00:00:00Z") == "N1", "the one before it ends at the back-dated time")
nz.op({"op": "undo"})          # drops the LATEST install (N2 at 20 Nov), N3 on again
check(nz.installed()["id"] == "N3", f"undo drops the latest install; N3 is on again ({nz.installed()['id']})")
nz.op({"op": "install", "nozzle": "N2", "from": "2026-11-20T08:00:00Z"})
check(nz.installed()["id"] == "N2", "re-installed N2")
refused(lambda: nz.op({"op": "install", "nozzle": "N1", "from": "2026-11-15T00:00:00Z"}), ValueError,
        "install at the same moment as another refused")

out = nz.op({"op": "retire", "nozzle": "N3", "at": "2026-11-22T12:00:00Z"})
n3 = next(n for n in nz.nozzles() if n["id"] == "N3")
check(n3["state"] == "retired" and n3["retired"] == "2026-11-22", f"N3 retired {n3}")
refused(lambda: nz.op({"op": "install", "nozzle": "N3"}), ValueError, "a retired nozzle can't go on")
nz.op({"op": "set", "nozzle": "N2", "type": "Hardened Steel", "flow": "standard", "bought": "2026-11-24", "note": "spare"})
n2 = next(n for n in nz.nozzles() if n["id"] == "N2")
check(n2["type"] == "hardened_steel" and n2["flow"] == "standard" and n2["bought"] == "2026-11-24", f"set fields {n2}")
nz.op({"op": "set", "nozzle": "N2", "note": ""})
check("note" not in next(n for n in nz.nozzles() if n["id"] == "N2"), "empty note clears it")
refused(lambda: nz.op({"op": "fly"}), ValueError, "unknown op refused")

# Survives a fresh read from MariaDB (nothing only in memory).
fresh = stores.Nozzles()
check([x["nozzle"] for x in fresh.installs()] == ["N1", "N3", "N2"] and fresh.installed()["id"] == "N2",
      f"stored in MariaDB, installs in time order {[x['nozzle'] for x in fresh.installs()]}")


# ---------------------------------------------------------------- prints per nozzle
class Prices:
    products = []

    def refresh(self):
        pass

    def price(self, fid, typ, color, day):
        return {"product": "PLA", "color": color, "price": 100.0, "match": "exact"}


class Hist(H.History):
    """History with only what nozzles need (no HA, no cloud, no files)."""

    def __init__(self):
        self.prices = Prices()
        self.spools = stores.Spools()
        self.ledger = stores.Ledger()
        self.nozzles = stores.Nozzles()
        self.nozzle_info = {}
        self.db = DB
        self._derived_hash = None
        self.raw: list[dict] = []

    def entries(self):
        out = []
        for e in self.raw:
            e = json.loads(json.dumps(e))
            self._price_entry(e)
            self._nozzle_entry(e)
            out.append(e)
        return out


print("== prints per nozzle")
h = Hist()
slot = lambda g: [{"tray": 0, "filament_id": "GFA00", "type": "PLA", "color": "000000", "grams": g}]  # noqa: E731
h.raw = [
    {"id": "c1", "start": "2026-11-02T10:00:00+00:00", "duration": 3600, "result": "finish", "slots": slot(100.0)},
    {"id": "c2", "start": "2026-11-16T10:00:00+00:00", "duration": 1800, "result": "finish", "slots": slot(10.0)},
    {"id": "c3", "start": "2026-11-21T10:00:00+00:00", "duration": 7200, "result": "failed", "progress": 50.0, "slots": slot(40.0)},
    {"id": "c4", "start": "2026-10-01T10:00:00+00:00", "duration": 600, "result": "finish", "slots": slot(5.0)},
]
es = {e["id"]: e for e in h.entries()}
check(es["c1"]["nozzle"] == {"id": "N1", "size": 0.4, "type": "hardened_steel"}, f"c1 on N1 {es['c1'].get('nozzle')}")
check(es["c2"]["nozzle"]["id"] == "N3" and es["c3"]["nozzle"]["id"] == "N2", "c2 on N3 (0.2), c3 on N2 (0.6)")
check("nozzle" not in es["c4"], "a print before any install has no nozzle")
rows = {r["id"]: r for r in h.nozzle_rows(list(es.values()))}
check(rows["N1"]["prints"] == 1 and rows["N1"]["print_s"] == 3600 and rows["N1"]["used_g"] == 100.0, f"N1 wear {rows['N1']}")
check(rows["N2"]["prints"] == 1 and rows["N2"]["used_g"] == 20.0 and rows["N2"]["installed"], "N2: failed print counts by progress; on now")
check(rows["N3"]["state"] == "retired" and not rows["N3"]["installed"] and len(rows["N1"]["installs"]) == 1, "N3 retired, N1 one install")
h._write_derived(list(es.values()))
got = dict(DB.call(lambda cur: (cur.execute("SELECT id, nozzle_id FROM prints"), cur.fetchall())[1]))
check(got == {"c1": "N1", "c2": "N3", "c3": "N2", "c4": None}, f"derived prints table has nozzle_id {got}")

# ---------------------------------------------------------------- mismatch check
print("== printer reading vs recorded")
NOW = datetime.fromisoformat("2026-11-24T12:00:00+00:00").timestamp()
st = lambda v, at: {"state": v, "last_changed": at}  # noqa: E731
HT = st("hardened_steel", "2026-11-01T00:00:00+00:00")
info = h._nozzle_check(st("0.6", "2026-11-20T08:00:00+00:00"), HT, NOW)
check(info["mismatch"] is None and info["installed"]["id"] == "N2" and info["printer"]["size"] == 0.6, "reading matches N2: no mismatch")
info = h._nozzle_check(st("0.8", "2026-11-24T11:17:00+00:00"), HT, NOW)
check(info["mismatch"] is None, "0.8 for 43 min (the Studio glitch) is not a mismatch")
info = h._nozzle_check(st("0.4", "2026-11-24T09:30:00+00:00"), HT, NOW)
check(info["mismatch"] and "0.4 mm" in info["mismatch"] and "N2" in info["mismatch"], f"0.4 for 2.5 h is pointed out: {info['mismatch']}")
info = h._nozzle_check(st("0.6", "2026-11-20T08:00:00+00:00"), st("stainless_steel", "2026-11-23T00:00:00+00:00"), NOW)
check(info["mismatch"] and "stainless steel" in info["mismatch"], "a lasting type difference is pointed out")
info = h._nozzle_check(st("unavailable", "2026-11-01T00:00:00+00:00"), None, NOW)
check(info["mismatch"] is None and info["printer"]["size"] is None, "no reading: nothing to compare")
info = h._nozzle_check(st("0.6", "bad"), HT, NOW)
check(info["mismatch"] is None, "unreadable last_changed: no mismatch")
saved = h.nozzles.load()
h.nozzles.data = {"nozzles": saved["nozzles"], "installs": [x for x in saved["installs"] if x.get("to")]}
h.nozzles.checked = 9e18
info = h._nozzle_check(st("0.4", "2026-11-01T00:00:00+00:00"), HT, NOW)
check(info["mismatch"] == "No nozzle is recorded as on the printer." and info["installed"] is None, "nozzles but none on: said so")
h.nozzles.data = {"nozzles": [], "installs": []}
check(h._nozzle_check(st("0.4", "2026-11-01T00:00:00+00:00"), HT, NOW)["mismatch"] is None, "no nozzles registered: no message")
h.nozzles.data, h.nozzles.checked = None, 0.0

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


async def _refresh_nozzles():
    h.nozzle_info = h._nozzle_check(None, None, NOW)
    return h.nozzle_info


async def _publish(force=False):
    return None

h.refresh_nozzles = _refresh_nozzles
h.publish = _publish


async def http_tests():
    app = web.Application(middlewares=[server.auth_middleware])
    app["auth"] = au = A.Auth(DB, "alex", "pw-123456789", "Alex")
    app["bridge_token"] = "T" * 64
    app["history"] = h
    app.router.add_post("/login", server.login_submit)
    app.router.add_get("/api/admin/nozzles", server.admin_nozzles_get)
    app.router.add_post("/api/admin/nozzles", server.admin_nozzles_post)
    TOK = {"X-Bridge-Token": "T" * 64}

    c = TestClient(TestServer(app))
    await c.start_server()
    r = await c.get("/api/admin/nozzles")
    check(r.status == 403, "no token: nozzles API refused")
    r = await c.get("/api/admin/nozzles", headers={**TOK, "CF-Connecting-IP": "1.2.3.4"})
    check(r.status == 403, "token through Cloudflare refused (LAN only)")
    await c.post("/login", data={"username": "alex", "password": "pw-123456789"}, allow_redirects=False)
    r = await c.post("/api/admin/nozzles", json={"op": "add", "size": 0.8})
    check(r.status == 403, "a logged-in admin's browser can't use the token API either")
    r = await c.get("/api/admin/nozzles", headers=TOK)
    body = await r.json()
    check(r.status == 200 and [n["id"] for n in body["nozzles"]] == ["N1", "N2", "N3"] and body["info"]["installed"]["id"] == "N2",
          "pshare: nozzles lists all + the one on")
    r = await c.post("/api/admin/nozzles", json={"op": "add", "size": 0.8, "flow": "high_flow"}, headers=TOK)
    check(r.status == 200 and (await r.json())["nozzle"] == "N4", "pshare: nozzle add 0.8 flow=high_flow -> N4")
    r = await c.post("/api/admin/nozzles", json={"op": "install", "nozzle": "N9"}, headers=TOK)
    check(r.status == 404, "pshare: unknown nozzle -> 404")
    r = await c.post("/api/admin/nozzles", json={"op": "add", "size": 1.0}, headers=TOK)
    check(r.status == 400, "pshare: bad size -> 400")
    acts = [a["action"] for a in au.recent_audit()]
    check("nozzle add" in acts, f"activity log has nozzle add {acts[:3]}")
    await c.close()


asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
