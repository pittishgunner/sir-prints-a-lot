"""Run with tests/run_tests.ps1. Offline tests for 2.6: importing another printer app (tools/import_app: the
mapping of its history and spools, History.import_local, the token-only route), the site_name option, colour-only
price rules limited to their material, thumbnails out of /data. Throwaway MariaDB on 127.0.0.1:3399
(root/testroot); never the live app or its data."""
import asyncio
import base64
import json
import pathlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "printer_share" / "app"
SCRATCH = Path(__file__).resolve().parent / ".scratch"
SCRATCH.mkdir(exist_ok=True)
sys.path.insert(0, str(APP))
sys.path.insert(0, str(ROOT / "tools" / "import_app"))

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
DB = dbmod._setup(SVC)
import stores  # noqa: E402
stores.use(DB)
import history as H  # noqa: E402
import import_app as IA  # noqa: E402
from prices import PriceTable  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


# The old app's shapes (fields as its /api/history and /api/filament serve them).
HISTORY = {"items": [
    {"id": "1486744522", "name": "Tray_D_PETG_04HF", "startedAt": 1795637875000, "endedAt": 1795641285000,
     "result": "FINISH", "photo": "/finish/1486744522.jpg", "weightG": 34.24,
     "used": {"g": 34, "planned": 34.24, "spools": ["Unmatched colour"]}},
    {"id": "1485111920", "name": "Floor_tray_plate_1", "startedAt": 1795610964000, "endedAt": 1795612320436,
     "result": "FAILED", "photo": None, "weightG": 50.4, "used": {"g": 16, "planned": 50.4}, "note": " warped ", "fav": True},
]}
FILAMENT = {"currency": "€", "groups": [
    {"material": "PLA", "spools": [
        {"name": "PLA Basic Black", "color": "#000000", "here": True, "count": 1, "perKg": 15, "used": 453, "left": 540, "ams": "A2"},
        {"name": "PLA Basic Black", "color": "#000000", "here": False, "count": 2, "perKg": 8.66, "used": 0, "left": 1000, "ams": None},
        {"name": "PLA Matte Ash Gray", "color": "#9B9EA0", "here": True, "count": 1, "perKg": 16, "used": 840, "left": 160, "ams": None},
        {"name": "PLA Jade White", "color": "#FFFFFF", "here": True, "count": 1, "perKg": 8.66, "used": 0, "left": 1000, "ams": None}]},
    {"material": "PETG", "spools": [
        {"name": "PETG Matte White", "color": "#FFFFFF", "here": True, "count": 1, "perKg": 6.94, "used": 100, "left": 490, "ams": "A1"}]},
]}

print("== tools/import_app mapping")
recs = IA.print_records(HISTORY)
check(recs[0]["cloud_id"] == "c1486744522" and recs[0]["print"]["result"] == "finish"
      and recs[0]["print"]["progress"] is None and recs[0]["photo_id"] == "1486744522",
      "finished print: cloud id c<task id>, photo, no progress")
check(recs[0]["print"]["start"] == "2026-11-25T20:17:55+00:00" and recs[0]["print"]["title"] == "Tray D PETG 04HF",
      f"times in UTC ISO, underscores to spaces ({recs[0]['print']['start']})")
check(recs[1]["print"]["result"] == "failed" and recs[1]["print"]["progress"] == 31.7 and recs[1]["photo_id"] is None,
      f"failed print: progress from used / planned grams ({recs[1]['print']['progress']})")
check(recs[1]["note"] == "warped" and recs[1]["fav"] and recs[0]["note"] is None, "comments and stars carried over")

table = IA.price_table(FILAMENT)
names = [(p["name"], p["color"]) for p in table["products"]]
check(names.count(("PLA Basic Black", "000000")) == 1, "one product per name + colour")
black = next(p for p in table["products"] if p["name"] == "PLA Basic Black")
check(black["purchases"] == [{"kg": 1, "price": 15}, {"kg": 2, "price": 17.32, "arrived": False}],
      f"a purchase per spool line, not-here ones on the way ({black['purchases']})")
check(table["currency"] == "€", "currency kept")

plan = IA.spool_plan(FILAMENT)
check(len(plan) == 6, f"one spool per count ({len(plan)})")
check(plan[0] == {"product": "PLA Basic Black", "state": "open", "slot": "A2", "left": 540}, f"loaded spool {plan[0]}")
check(plan[1]["state"] == plan[2]["state"] == "on_order" and plan[1]["left"] is None, "not-here spools are on order")
check(plan[3] == {"product": "PLA Matte Ash Gray", "state": "open", "slot": None, "left": 160}, "used spool in storage")
check(plan[4]["state"] == "sealed" and plan[4]["left"] is None, "unused spool is sealed")

print("== prices: colour-only rules keep to their material")
pf = SCRATCH / "prices_import.json"
pf.write_text(json.dumps(table), encoding="utf-8")
pt = PriceTable(20, "€", pf)
pt.refresh()
check(pt.price(None, "PETG", "FFFFFF")["product"] == "PETG Matte White", "white PETG -> the PETG product only")
check(pt.price(None, "PLA", "FFFFFF")["product"] == "PLA Jade White", "white PLA -> the PLA product only")
check(pt.price("GFA00", "PLA", "000000")["match"] == "exact", "a slot with a filament id still fits a colour rule")

print("== History.import_local + thumbnails")
H.THUMBS = SCRATCH / "thumbs_import"
shutil.rmtree(H.THUMBS, ignore_errors=True)
H.THUMBS.mkdir()
old = SCRATCH / "old_thumbs"
old.mkdir(exist_ok=True)
(old / "abc.png").write_bytes(b"x")
H.OLD_THUMBS = old
H.History._move_old_thumbs()
check((H.THUMBS / "abc.png").is_file() and not old.exists(), "old /data thumbnails move to the config folder")

h = H.History.__new__(H.History)
h.local, saved = {}, []
h.save = lambda: saved.append(1)
JPG = bytes([0xFF, 0xD8, 0xFF]) + b"photo"


async def local_tests():
    out = await h.import_local(recs[1]["print"], JPG, "https://old.example")
    e = h.local[out["id"]]
    check(out["photo"] and e["photo"] and (H.THUMBS / e["photo"]).read_bytes() == JPG, "photo saved as a thumbnail")
    check(e["result"] == "failed" and e["progress"] == 31.7 and e["imported"] == "https://old.example" and saved,
          "local record with result, progress, source")
    again = await h.import_local({**recs[1]["print"], "start": "2026-11-25T12:55:00+00:00"}, None, "x")
    check(again.get("skipped") and len(h.local) == 1, "a print already recorded (start within 10 min) is left alone")
    for bad in ({"result": "finish"}, {**recs[0]["print"], "result": "running"}):
        try:
            await h.import_local(bad, None, "x")
            check(False, f"refused {bad}")
        except ValueError:
            check(True, f"refused: {sorted(bad)}")

asyncio.run(local_tests())

print("== server.py: site_name, import route")
OPTS = json.dumps({"username": "alex", "password": "pw-123456789", "printer_ip": "1.1.1.1", "access_code": "x",
                   "entity_prefix": "p2s", "site_name": "Brâncuși <3"})
_orig = pathlib.Path.read_text
pathlib.Path.read_text = lambda self, *a, **k: OPTS if str(self).replace("\\", "/").endswith("/data/options.json") else _orig(self, *a, **k)
import server  # noqa: E402
pathlib.Path.read_text = _orig
import auth as A  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

check("<title>Brâncuși &lt;3</title>" in server.INDEX_HTML and "Sir prints-a-lot" not in server.INDEX_HTML,
      "site_name in the page title (escaped)")
check(server.MANIFEST["name"] == server.MANIFEST["short_name"] == "Brâncuși <3", "site_name in the manifest")


class Hist:
    def __init__(self):
        self.got = []

    async def import_local(self, rec, photo, source):
        self.got.append((rec, photo, source))
        return {"ok": True, "id": "l1", "photo": bool(photo)}


async def http_tests():
    app = web.Application(middlewares=[server.auth_middleware], client_max_size=8 * 1024 * 1024)
    app["auth"] = A.Auth(DB, "alex", "pw-123456789", "Alex")
    app["bridge_token"] = "T" * 64
    app["history"] = hist = Hist()
    app.router.add_post("/login", server.login_submit)
    app.router.add_get("/login", server.login_page)
    app.router.add_get("/manifest.webmanifest", server.manifest)
    app.router.add_post("/api/admin/import/print", server.admin_import_print)
    app.router.add_get(r"/{name:video-(?:rtc|stream)\.js}", server.player_js)
    TOK = {"X-Bridge-Token": "T" * 64}
    c = TestClient(TestServer(app))
    await c.start_server()
    r = await c.get("/login")
    check("Brâncuși &lt;3" in await r.text(), "login page shows site_name")
    r = await c.get("/manifest.webmanifest")
    check(r.status == 200 and (await r.json())["name"] == "Brâncuși <3", "manifest served with site_name")
    body = {"source": "https://old.example", "print": recs[0]["print"], "photo": base64.b64encode(b"\xff\xd8" + b"x" * 2_000_000).decode()}
    r = await c.post("/api/admin/import/print", json=body)
    check(r.status in (401, 403) and not hist.got, f"import without the token refused ({r.status})")
    r = await c.get("/video-stream.js", allow_redirects=False)
    check(r.status in (302, 401), f"camera player needs a login, as before ({r.status})")
    await c.post("/login", data={"username": "alex", "password": "pw-123456789"}, allow_redirects=False)
    # 2.6.1: served from www/ (no go2rtc running here); go2rtc 1.9.15 never served them with allow_paths set.
    r = await c.get("/video-stream.js")
    js = await r.text()
    check(r.status == 200 and r.content_type == "application/javascript" and "./video-rtc.js" in js,
          "video-stream.js served by the app itself")
    r = await c.get("/video-rtc.js")
    check(r.status == 200 and "class VideoRTC" in await r.text() and r.headers.get("Cache-Control") == "no-cache",
          "video-rtc.js served by the app, no-cache")
    r = await c.post("/api/admin/import/print", json=body)
    check(r.status in (401, 403) and not hist.got, f"a logged-in admin can't import either, token only ({r.status})")
    r = await c.post("/api/admin/import/print", json=body, headers=TOK)
    check(r.status == 200 and hist.got and len(hist.got[0][1]) == 2_000_002, "token: a 2 MB photo goes through")
    r = await c.post("/api/admin/import/print", json={**body, "photo": "not base64!"}, headers=TOK)
    check(r.status == 400, "bad base64 -> 400")
    await c.close()

asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
