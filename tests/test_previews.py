"""Run with tests/run_tests.ps1. Offline tests for queue previews (2.4.1): the bridge sends a file's plate_1.png and
top_1.png, queue items get both (also items added later for a file sent before), files previewed before 2.4.1 are
asked for again, an older bridge is not asked on every poll. Throwaway MariaDB on 127.0.0.1:3399 (root/testroot);
never the live app or its data."""
import asyncio
import base64
import json
import pathlib
import sys
import zlib
import struct
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "printer_share" / "app"
SCRATCH = Path(__file__).resolve().parent / ".scratch"
SCRATCH.mkdir(exist_ok=True)
sys.path.insert(0, str(APP))

import pymysql  # noqa: E402

root = pymysql.connect(host="127.0.0.1", port=3399, user="root", password="testroot", autocommit=True)
with root.cursor() as c:
    c.execute("DROP DATABASE IF EXISTS printer_share")
    c.execute("DROP USER IF EXISTS 'printer_share'@'%'")
root.close()

import db as dbmod  # noqa: E402
dbmod.CREDS_FILE = SCRATCH / "db.json"
if dbmod.CREDS_FILE.exists():
    dbmod.CREDS_FILE.unlink()
DB = dbmod._setup({"host": "127.0.0.1", "port": 3399, "username": "root", "password": "testroot"})

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


def png(shade: int) -> bytes:
    """A real 1x1 grey PNG (History._save_thumb checks the format)."""
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, shade]))) + chunk(b"IEND", b""))


import stores  # noqa: E402
stores.use(DB)
from pcfiles import PcFiles  # noqa: E402

print("== store + pcfiles")
q = stores.Queue()
A, B = r"E:\Bambu\print_jobs\a.3mf", r"E:\Bambu\print_jobs\b.3mf"
q.op({"op": "add", "title": "a", "file": A}, "claude")
q.op({"op": "add", "title": "b", "file": B}, "claude")
check(q.set_thumb(A, "p.png", "t.png") == 1 and q.items()[0].get("thumb_top") == "t.png", "set_thumb gives picture + top view")
check(q.set_thumb(A, "p.png", "t.png") == 0, "nothing new: no write")
q.write(lambda d: d["items"][1].update(thumb="old.png"))
check(q.set_thumb(B, "p2.png", "t2.png") == 1 and q.items()[1]["thumb"] == "old.png" and q.items()[1]["thumb_top"] == "t2.png",
      "an item that has a picture keeps it and gets the top view")
check(q.set_thumb(B, "p2.png", None) == 0, "no top view, picture already there: no write")

pc = PcFiles(DB)
pc.thumbs = {A: {"mtime": 1, "thumb": "p.png"}, B: {"mtime": 1, "thumb": "p2.png", "top": ""}}
check(pc.wanted([A, B]) == [A], "a file previewed before 2.4.1 is asked again; one without a top view is not")
check(pc.top(B) is None and pc.thumb(B) == "p2.png", "'' = no top view")

# ---------------------------------------------------------------- HTTP
print("== bridge endpoints")
OPTS = json.dumps({"username": "alex", "password": "pw-123456789", "printer_ip": "1.1.1.1", "access_code": "x",
                   "entity_prefix": "p2s", "admin_name": "Alex"})
_orig = pathlib.Path.read_text
pathlib.Path.read_text = lambda self, *a, **k: OPTS if str(self).replace("\\", "/").endswith("/data/options.json") else _orig(self, *a, **k)
import server  # noqa: E402
pathlib.Path.read_text = _orig
import history as H  # noqa: E402
import auth as A_  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

H.THUMBS = SCRATCH / "thumbs"
H.THUMBS.mkdir(exist_ok=True)


class Hist:
    def __init__(self):
        self.queue = stores.Queue()
        self.events = stores.Events()
        self.projects = stores.Projects()

    _save_thumb = H.History._save_thumb

    def entries(self):
        return []

    def queue_view(self):
        return {**self.queue.view(), "total_s": 0, "unknown": 0}

    async def publish(self, force=False):
        return None


async def bridge_status_payload(app):
    return {}


async def print_blockers(app):
    return []

server.bridge_status_payload = bridge_status_payload
server.print_blockers = print_blockers


async def http_tests():
    for it in list(q.items()):
        q.op({"op": "remove", "id": it["id"]})
    C = r"E:\Bambu\print_jobs\c.3mf"
    q.op({"op": "add", "title": "c", "file": C}, "claude")
    app = web.Application(middlewares=[server.auth_middleware])
    app["auth"] = A_.Auth(DB, "alex", "pw-123456789", "Alex")
    app["bridge_token"] = "T" * 64
    app["history"] = hist = Hist()
    app["pcfiles"] = pcf = PcFiles(DB)
    app.router.add_get("/api/bridge/next", server.bridge_next)
    app.router.add_post("/api/bridge/thumb", server.bridge_thumb)
    TOK = {"X-Bridge-Token": "T" * 64}
    c = TestClient(TestServer(app))
    await c.start_server()

    r = await c.get("/api/bridge/next", headers=TOK)
    check((await r.json())["want_thumbs"] == [C], "a new file is asked for")
    # A bridge before 1.3: no "top" key.
    r = await c.post("/api/bridge/thumb", json={"path": C, "png": base64.b64encode(png(10)).decode()}, headers=TOK)
    item = hist.queue.items()[0]
    check(r.status == 200 and item.get("thumb") and not item.get("thumb_top"), "old bridge: picture saved, no top view")
    r = await c.get("/api/bridge/next", headers=TOK)
    check((await r.json())["want_thumbs"] == [], "old bridge: not asked again on the next poll (30 min pause)")
    pcf.failed.clear()
    r = await c.get("/api/bridge/next", headers=TOK)
    check((await r.json())["want_thumbs"] == [C], "after the pause it is asked again (for the top view)")
    r = await c.post("/api/bridge/thumb", json={"path": C, "png": base64.b64encode(png(20)).decode(),
                                                "top": base64.b64encode(png(30)).decode()}, headers=TOK)
    item = hist.queue.items()[0]
    check(r.status == 200 and item.get("thumb_top") and item["thumb_top"] != item["thumb"], "bridge 1.3: top view saved on the item")
    r = await c.get("/api/bridge/next", headers=TOK)
    check((await r.json())["want_thumbs"] == [], "then nothing more is asked")

    hist.queue.op({"op": "add", "title": "c again", "file": C}, "claude")
    r = await c.get("/api/bridge/next", headers=TOK)
    again = next(i for i in hist.queue.items() if i["title"] == "c again")
    check((await r.json())["want_thumbs"] == [] and again.get("thumb") and again.get("thumb_top") == item["thumb_top"],
          "an item added later for the same file gets both pictures without asking the bridge")
    D = r"E:\Bambu\print_jobs\d.3mf"
    hist.queue.op({"op": "add", "title": "d", "file": D}, "claude")
    await c.post("/api/bridge/thumb", json={"path": D, "png": base64.b64encode(png(40)).decode(), "top": None}, headers=TOK)
    r = await c.get("/api/bridge/next", headers=TOK)
    check((await r.json())["want_thumbs"] == [], "a file without top_1.png is not asked again")
    await c.close()


asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
