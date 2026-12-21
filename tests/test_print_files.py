"""Run with tests/run_tests.ps1. Offline tests for print files on HA's share and several print bridges (2.10,
bridge 1.6): the app reads the share itself (details, previews, re-print matches), queue items name share paths,
pshare/bridges copy a computer's own file there (share_files.py), any usable bridge claims a print (old bridges
and bridges without the share get none), a bridge's report on another's print is refused, a silent bridge's print
fails, notifications go to one bridge, older items' files are listed for copying. Throwaway MariaDB on
127.0.0.1:3399 (root/testroot) and a fake share in tests/.scratch; never the live app, its data or the real share."""
import asyncio
import json
import os
import pathlib
import shutil
import struct
import sys
import time
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "printer_share" / "app"
SCRATCH = Path(__file__).resolve().parent / ".scratch"
SCRATCH.mkdir(exist_ok=True)
sys.path.insert(0, str(APP))
sys.path.insert(0, str(ROOT / "bridge"))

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


SLICE = """<?xml version="1.0"?><config><plate><metadata key="index" value="1"/>
<metadata key="prediction" value="5400"/><metadata key="weight" value="42.5"/>
<filament id="1" type="PETG" color="#FFFFFF" used_m="10" used_g="42.5"/></plate></config>"""


def make_3mf(path: Path, plates=1, sliced=True, top=True, shade=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for n in range(1, plates + 1):
            z.writestr(f"Metadata/plate_{n}.png", png(shade + n))
        if top:
            z.writestr("Metadata/top_1.png", png(shade + 50))
        if sliced:
            z.writestr("Metadata/slice_info.config", SLICE)


import stores  # noqa: E402
stores.use(DB)
import printfiles as PF  # noqa: E402
import share_files as SF  # noqa: E402

SHARE = SCRATCH / "share"
shutil.rmtree(SHARE, ignore_errors=True)
make_3mf(SHARE / "print_jobs" / "cube.3mf")
make_3mf(SHARE / "print_jobs" / "raft" / "plate_a.3mf", sliced=False, top=False)
make_3mf(SHARE / "print_jobs" / "two_plates.3mf", plates=2)
make_3mf(SHARE / "printer_files" / "models" / "cube.3mf", shade=90)      # same name, the download: print_jobs wins
make_3mf(SHARE / "printer_files" / "models" / "vase.3mf")
make_3mf(SHARE / "printer_files" / ".hidden" / "x.3mf")
(SHARE / "print_jobs" / "half.3mf.part").write_bytes(b"partial")

# ---------------------------------------------------------------- printfiles
print("== printfiles: share paths, scan, match")
S = PF.is_share_path
check(S("print_jobs/a.3mf") and S("printer_files/x/y.3MF"), "share paths")
check(not any(S(p) for p in (r"E:\Bambu\a.3mf", "/Users/me/a.3mf", "print_jobs\\a.3mf", "../a.3mf", "print_jobs/../../a.3mf",
                               "print_jobs/a.stl", "", None, "\\\\ha\\share\\a.3mf")),
      "never a computer's path, backslashes, '..', other files")
pf = PF.PrintFiles(DB, SHARE, ("print_jobs", "printer_files"))
n = pf.scan()
paths = [f["path"] for f in pf.files]
check(n == 5 and paths[0].startswith("print_jobs/") and "printer_files/.hidden/x.3mf" not in paths
      and not any(p.endswith(".part") for p in paths), f"5 files, print folder first, no hidden or .part -> {paths}")
f = pf.info("print_jobs/cube.3mf")
check(f and f["plates"] == 1 and f["prediction"] == 5400 and f["weight"] == 42.5
      and f["filaments"] == [{"id": 1, "color": "#FFFFFF", "type": "PETG", "grams": 42.5}], f"read from the 3mf -> {f}")
check(pf.match("Cube")["path"] == "print_jobs/cube.3mf", "match: the print folder wins over a download of the same name")
check(pf.match("vase")["path"] == "printer_files/models/vase.3mf", "match finds downloads too")
check(pf.info("print_jobs/two_plates.3mf")["plates"] == 2, "plate count")
check(pf.local("../x.3mf") is None and pf.exists("print_jobs/raft/plate_a.3mf") and not pf.exists("print_jobs/nope.3mf"),
      "local(): share paths only")
pic, top = pf.previews("print_jobs/cube.3mf")
check(pic and top and pic != top, "previews: plate_1.png and top_1.png")
pf.set_thumb("print_jobs/cube.3mf", "p.png", "t.png")
check(pf.wanted(["print_jobs/cube.3mf", "print_jobs/raft/plate_a.3mf", r"E:\x.3mf"]) == ["print_jobs/raft/plate_a.3mf"],
      "wanted: not the ones read, never a computer's path")
os.utime(SHARE / "print_jobs" / "cube.3mf", (time.time() + 100, time.time() + 100))
pf.scan()
check(pf.thumb("print_jobs/cube.3mf") is None and "print_jobs/cube.3mf" not in DB.kv_get("print_thumbs"),
      "a changed file's previews are read again")
check(PF.PrintFiles.public(f) == {"name": "cube.3mf", "plates": 1, "prediction": 5400, "weight": 42.5,
                                  "filaments": f["filaments"]}, "public(): no folder")

# ---------------------------------------------------------------- share_files (bridge + pshare side)
print("== share_files: roots, paths, publish, fetch")
check(SF.share_root("10.0.0.5", {}, True) == "\\\\10.0.0.5\\share" and SF.share_root("h", {}, False) == "/Volumes/share"
      and SF.share_root("h", {"shares": {"share": "/mnt/s"}}, True) == "/mnt/s" and SF.share_root("", {}, True) == "",
      "this computer's mount of the share")
check(SF.to_share(str(SHARE / "print_jobs" / "cube.3mf"), str(SHARE)) == "print_jobs/cube.3mf"
      and SF.to_share(str(SCRATCH / "elsewhere.3mf"), str(SHARE)) is None, "to_share")
check(SF.from_share("print_jobs/raft/plate_a.3mf", str(SHARE)) == str(SHARE / "print_jobs" / "raft" / "plate_a.3mf"), "from_share")
local = SCRATCH / "pc" / "job.3mf"
make_3mf(local, shade=33)
rel = SF.publish(str(local), str(SHARE), "print_jobs")
check(rel == "print_jobs/job.3mf" and (SHARE / rel).read_bytes() == local.read_bytes()
      and not (SHARE / "print_jobs" / "job.3mf.part").exists(), "publish copies it, no .part left")
check(SF.publish(str(local), str(SHARE), "print_jobs", lambda r: True) == rel, "the same file is reused")
make_3mf(local, shade=44)                                     # re-sliced
check(SF.publish(str(local), str(SHARE), "print_jobs", lambda r: r == rel) == "print_jobs/job_2.3mf",
      "a different file while a queued item uses that name: _2")
make_3mf(local, shade=55)
check(SF.publish(str(local), str(SHARE), "print_jobs") == rel and (SHARE / rel).read_bytes() == local.read_bytes(),
      "nothing uses the name: replaced (a re-sliced job)")
for bad, what in ((str(SCRATCH / "pc" / "nope.3mf"), "missing file"), (str(SCRATCH / "pc"), "not a .3mf")):
    try:
        SF.publish(bad, str(SHARE), "print_jobs")
        check(False, f"publish refuses a {what}")
    except (OSError, ValueError):
        check(True, f"publish refuses a {what}")
try:
    SF.publish(str(local), str(SCRATCH / "no_share"), "print_jobs")
    check(False, "publish refuses when the share isn't mounted")
except FileNotFoundError as err:
    check("not reachable" in str(err), "publish refuses when the share isn't mounted")
got = SF.fetch("print_jobs/cube.3mf", str(SHARE), str(SCRATCH / "jobs" / "q1"))
check(Path(got).read_bytes() == (SHARE / "print_jobs" / "cube.3mf").read_bytes() and Path(got).name == "cube.3mf",
      "fetch: a local copy for Studio, same name")

# ---------------------------------------------------------------- the queue store
print("== store: claim by host, reports, stale prints, session host")
q = stores.Queue()
for it in list(q.items()):
    q.op({"op": "remove", "id": it["id"]})
q.op({"op": "add", "title": "cube", "file": "print_jobs/cube.3mf", "session": "s1", "session_host": "PC-1"}, "claude")
iid = q.items()[0]["id"]
check(q.items()[0].get("session_host") == "PC-1", "an item keeps the session's computer")
q.op({"op": "edit", "id": iid, "session": ""})
check("session_host" not in q.items()[0] and "session" not in q.items()[0], "no session: no computer either")
q.request_print(iid, "test")
job = q.claim("MAC-1")
check(job and job["print"]["state"] == "claimed" and job["print"]["host"] == "MAC-1" and q.claim("PC-1") is None,
      "claimed by one host; nothing left for the other")
try:
    q.report(iid, "opening", "x", None, "PC-1")
    check(False, "another bridge's report is refused")
except ValueError as err:
    check("MAC-1" in str(err), "another bridge's report is refused")
check(q.report(iid, "opening", "x", None, "MAC-1")["print"]["state"] == "opening", "its own bridge reports")
check(q.expire_stale(lambda h: True) == [] and q.items()[0]["print"]["state"] == "opening", "alive: nothing expires")
gone = q.expire_stale(lambda h: h != "MAC-1")
check(len(gone) == 1 and q.items()[0]["print"]["state"] == "failed" and "MAC-1" in q.items()[0]["print"]["message"],
      "its bridge went silent: failed, with the computer's name")

print("== store: one printer, one job (the real start time comes a minute later)")
for it in list(q.items()):
    q.op({"op": "remove", "id": it["id"]})
for n in (1, 2):
    q.op({"op": "add", "title": f"comb {n}", "file": "print_jobs/comb.3mf"}, "claude", {"design_id": 2734165})
c1, c2 = [i["id"] for i in q.items()]
q.request_print(c1, "test")
q.claim("PC-1")
q.report(c1, "sent", "", None, "PC-1")
got = q.job_active("comb", "2026-12-20T17:15:00+00:00", 2734165)
check(got and got["id"] == c1 and got["status"] == "printing", "the sent item starts printing")
check(q.job_active("comb", "2026-12-20T17:15:55+00:00", 2734165) is None, "the printer's own start: no second item")
by = {i["id"]: i for i in q.items()}
check(by[c1]["started"] == "2026-12-20T17:15:55+00:00" and by[c1]["status"] == "printing"
      and by[c2]["status"] == "queued", "the printing item takes the real start; the next one stays queued")
check(q.job_matched("2026-12-20T17:15:55+00:00"), "the real start matches the printing item")
check(len(q.job_ended("finish")) == 1, "the job ends one item")
got = q.job_active("comb", "2026-12-20T19:00:00+00:00", 2734165)
check(got and got["id"] == c2, "the next job claims the next item")
q.job_ended("finish")
for it in list(q.items()):
    q.op({"op": "remove", "id": it["id"]})

# ---------------------------------------------------------------- HTTP: several bridges
print("== bridges: who gets the print, events, older files")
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


async def current_status(app):
    return {"online": "on", "print_status": "idle", "plate_clear": "on"}

server.current_status = current_status

print("== ▶ and TPU (2.11.3): the external spool")
_tpu = SHARE / "print_jobs" / "tpu_pad.3mf"
with zipfile.ZipFile(_tpu, "w") as z:
    z.writestr("Metadata/plate_1.png", png(77))
    z.writestr("Metadata/slice_info.config", SLICE.replace('type="PETG"', 'type="TPU"'))
pft = PF.PrintFiles(DB, SHARE, ("print_jobs", "printer_files"))
pft.scan()
why = server.file_problem(pft, "print_jobs/tpu_pad.3mf")
check(bool(why) and "TPU" in why and "external spool" in why, f"a TPU file is refused with the reason: {why}")
check(server.file_problem(pft, "print_jobs/cube.3mf") is None, "a PETG file still prints")
_tpu.unlink()


async def http_tests():
    for it in list(q.items()):
        q.op({"op": "remove", "id": it["id"]})
    server.BRIDGES.clear()
    server.BRIDGE.update(watcher=None)
    app = web.Application(middlewares=[server.auth_middleware])
    app["auth"] = A_.Auth(DB, "alex", "pw-123456789", "Alex")
    app["bridge_token"] = "T" * 64
    app["history"] = hist = Hist()
    app["printfiles"] = pfa = PF.PrintFiles(DB, SHARE, ("print_jobs", "printer_files"))
    for p, h in (("/api/bridge/next", server.bridge_next), ("/api/bridge/status", server.bridge_status),
                 ("/api/bridge/events", server.bridge_events), ("/api/queue", server.queue_get),
                 ("/api/admin/queue", server.admin_queue)):
        app.router.add_get(p, h)
    app.router.add_post("/api/bridge/report", server.bridge_report)
    app.router.add_post("/api/queue", server.queue_op)
    TOK = {"X-Bridge-Token": "T" * 64}

    def B(host, version="1.6", share="ok"):
        h = {**TOK, "X-Bridge-Host": host, "X-Bridge-Version": version, "X-Bridge-Studio": "2.9"}
        if share:
            h["X-Bridge-Share"] = share
        return h

    c = TestClient(TestServer(app))
    await c.start_server()
    await server.refresh_print_files(app)

    r = await c.post("/api/queue", json={"op": "add", "title": "cube", "file": "print_jobs/cube.3mf", "session": "s1"},
                     headers={**TOK, "X-Bridge-Host": "PC-1"})
    check(r.status == 200, "pshare adds a share file")
    cube = next(i for i in hist.queue.items() if i["title"] == "cube")
    check(cube.get("thumb") and cube.get("thumb_top") and cube["thumb"] != cube["thumb_top"],
          "its previews come from the share at once (no bridge needed)")
    # Another file for the item (re-exported in another colour, new name): its previews, not the old ones.
    make_3mf(SHARE / "print_jobs" / "cube_grey.3mf", shade=120)
    old = (cube["thumb"], cube["thumb_top"])
    r = await c.post("/api/queue", json={"op": "edit", "id": cube["id"], "file": "print_jobs/cube_grey.3mf"}, headers=TOK)
    grey = next(i for i in hist.queue.items() if i["id"] == cube["id"])
    check(r.status == 200 and grey.get("thumb") and grey.get("thumb_top") and grey["thumb"] not in old
          and grey["thumb_top"] not in old, "edit --file: the new file's previews replace the old ones")
    # The same name re-sliced (the file changed on the share): new previews too.
    make_3mf(SHARE / "print_jobs" / "cube_grey.3mf", shade=180)
    os.utime(SHARE / "print_jobs" / "cube_grey.3mf", (time.time() + 5, time.time() + 5))
    old = (grey["thumb"], grey["thumb_top"])
    r = await c.post("/api/queue", json={"op": "edit", "id": cube["id"], "file": "print_jobs/cube_grey.3mf"}, headers=TOK)
    again = next(i for i in hist.queue.items() if i["id"] == cube["id"])
    check(r.status == 200 and again.get("thumb") and again["thumb"] not in old, "edit --file, same name re-sliced: new previews")
    r = await c.post("/api/queue", json={"op": "edit", "id": cube["id"], "file": "print_jobs/cube.3mf"}, headers=TOK)
    cube = next(i for i in hist.queue.items() if i["id"] == cube["id"])
    check(r.status == 200 and cube.get("thumb"), "back to the first file, with its previews")
    view = await (await c.get("/api/queue", headers=TOK)).json()
    row = view["queued"][0]
    check(row["file_state"] == "share" and row["fileinfo"]["prediction"] == 5400 and "file" not in row
          and "session_host" not in row, "viewers: file state and details, no path or computer")
    check(view["bridge"]["online"] is False and view["bridge"]["problem"] == "no print bridge is online", "no bridge yet")

    await c.get("/api/bridge/status", headers=TOK)          # no host name (an old bridge's camera frame, a script)
    check("?" not in server.BRIDGES and "" not in server.BRIDGES, "a request without a host name lists no bridge")
    hist.queue.request_print(cube["id"], "test")
    r = await (await c.get("/api/bridge/next", headers=B("OLD-PC", "1.5", None))).json()
    check(r["job"] is None and r["usable"] is False and r["legacy_files"] == [], "a 1.5 bridge gets no print")
    view = await (await c.get("/api/queue", headers=TOK)).json()
    check(view["bridge"]["online"] is False and "OLD-PC needs print bridge 1.6" in view["bridge"]["problem"],
          f"the page says why -> {view['bridge']['problem']}")
    r = await (await c.get("/api/bridge/next", headers=B("MAC-1", share="missing"))).json()
    check(r["job"] is None and r["usable"] is False, "a bridge that can't reach the share gets no print")
    r = await (await c.get("/api/bridge/next", headers={**B("MAC-1"), "X-Bridge-Unable": "the Mac's screen is locked"})).json()
    view = await (await c.get("/api/queue", headers=TOK)).json()
    mac = next(x for x in view["bridge"]["bridges"] if x["host"] == "MAC-1")
    check(r["job"] is None and r["usable"] is False and "screen is locked" in (mac["why"] or ""),
          "a locked Mac claims nothing, and the page says why")
    r = await (await c.get("/api/bridge/next", headers=B("MAC-1"))).json()
    check(r["job"] and r["job"]["file"] == "print_jobs/cube.3mf" and r["job"]["print"]["host"] == "MAC-1",
          "a usable bridge claims it, with the share path")
    r2 = await (await c.get("/api/bridge/next", headers=B("PC-1"))).json()
    check(r2["job"] is None and r2["usable"] is True, "the other bridge gets nothing")
    view = await (await c.get("/api/queue", headers=TOK)).json()
    check(view["bridge"]["online"] and view["bridge"]["host"] == "MAC-1, PC-1" and len(view["bridge"]["bridges"]) == 3,
          f"page: both listed as ready, the old one too -> {view['bridge']['host']}")
    rr = await c.post("/api/bridge/report", json={"id": cube["id"], "state": "slicing"}, headers=B("PC-1"))
    check(rr.status == 409, "PC-1 can't report on MAC-1's print")
    rr = await c.post("/api/bridge/report", json={"id": cube["id"], "state": "slicing"}, headers=B("MAC-1"))
    check(rr.status == 200, "MAC-1 reports its own")

    # The app restarted while MAC-1 worked (it forgot every bridge): not failed while MAC-1 may still answer.
    saved = server.BRIDGES.pop("MAC-1")
    await c.get("/api/bridge/next", headers=B("PC-1"))
    check(next(i for i in hist.queue.items() if i["id"] == cube["id"])["print"]["state"] == "slicing",
          "right after an app restart a working bridge isn't written off")
    server.BRIDGES["MAC-1"] = saved
    # Silent while working: the print fails after STALE_S, PC-1's poll notices.
    server.BRIDGES["MAC-1"]["seen"] = time.time() - server.STALE_S - 5
    await c.get("/api/bridge/next", headers=B("PC-1"))
    cube = next(i for i in hist.queue.items() if i["id"] == cube["id"])
    ev = hist.events.load()["events"][-1]
    check(cube["print"]["state"] == "failed" and ev["type"] == "failed" and ev["item"] == cube["id"],
          "MAC-1 went silent: failed + an event")

    # Events: the item's session runs on PC-1 -> only PC-1 relays; an item without -> the plate watcher.
    after = hist.events.load()["seq"] - 1
    pc = await (await c.get(f"/api/bridge/events?after={after}", headers=B("PC-1"))).json()
    mac = await (await c.get(f"/api/bridge/events?after={after}", headers=B("MAC-1"))).json()
    check(len(pc["events"]) == 1 and mac["events"] == [], "the session's computer relays it, the other doesn't")
    hist.queue.op({"op": "add", "title": "vase", "file": "printer_files/models/vase.3mf"}, "claude")
    vase = next(i for i in hist.queue.items() if i["title"] == "vase")
    hist.events.add("finished", vase, "done")
    watcher = (await (await c.get("/api/bridge/status", headers=B("MAC-1"))).json())["plate_watcher"]
    other = "PC-1" if watcher == "MAC-1" else "MAC-1"
    seq = hist.events.load()["seq"] - 1
    w = await (await c.get(f"/api/bridge/events?after={seq}", headers=B(watcher))).json()
    o = await (await c.get(f"/api/bridge/events?after={seq}", headers=B(other))).json()
    check(len(w["events"]) == 1 and o["events"] == [], f"no session computer: only the plate watcher ({watcher}) relays")
    check(watcher in ("MAC-1", "PC-1"), "a usable bridge watches the plate, not the outdated one")
    check((await (await c.get("/api/bridge/status", headers=B(other))).json())["plate_watcher"] == watcher,
          "the plate watcher stays while it is online")

    # An item from before 2.10 (a computer's own path): listed for the bridges, then pointed at the share.
    def legacy(d):
        d["items"].append({"id": "q_old", "title": "old", "status": "queued", "file": r"E:\Bambu\print_jobs\old.3mf"})
    hist.queue.write(legacy)
    r = await (await c.get("/api/bridge/next", headers=B("PC-1"))).json()
    check(r["legacy_files"] == [{"id": "q_old", "file": r"E:\Bambu\print_jobs\old.3mf"}] and r["print_folder"] == "print_jobs",
          "older items' files are listed for the bridge that has them")
    view = await (await c.get("/api/queue", headers=TOK)).json()
    check(next(i for i in view["queued"] if i["id"] == "q_old")["file_state"] == "legacy", "page: still on one computer")
    hist.queue.request_print("q_old", "test")
    r = await (await c.get("/api/bridge/next", headers=B("PC-1"))).json()
    old = next(i for i in hist.queue.items() if i["id"] == "q_old")
    check(r["job"] is None and old["print"]["state"] == "refused" and "one computer" in old["print"]["message"],
          "▶ on it: refused with why, not handed to a bridge that may not have it")
    make_3mf(SHARE / "print_jobs" / "old.3mf")
    rr = await c.post("/api/queue", json={"op": "edit", "id": "q_old", "file": "print_jobs/old.3mf"}, headers=TOK)
    view = await (await c.get("/api/queue", headers=TOK)).json()
    check(rr.status == 200 and next(i for i in view["queued"] if i["id"] == "q_old")["file_state"] == "share",
          "after the bridge copied it: a share file")
    aq = await (await c.get("/api/admin/queue", headers=TOK)).json()
    check(aq["print_folder"] == "print_jobs" and any(i.get("file") == "print_jobs/old.3mf" for i in aq["items"]),
          "pshare sees the print folder and full items")
    # No claude CLI (1.6.4): never the plate watcher while a bridge with it is online; its session's events go to the watcher.
    server.BRIDGE["watcher"] = None
    await c.get("/api/bridge/status", headers={**B("MAC-1"), "X-Bridge-Claude": "0"})
    await c.get("/api/bridge/status", headers={**B("PC-1"), "X-Bridge-Claude": "1"})
    check(server.plate_watcher() == "PC-1", "a bridge without the claude CLI doesn't watch the plate")
    hist.queue.op({"op": "add", "title": "mac job", "file": "print_jobs/cube.3mf", "session": "s2", "session_host": "MAC-1"}, "claude")
    macjob = next(i for i in hist.queue.items() if i["title"] == "mac job")
    hist.events.add("finished", macjob, "done")
    seq = hist.events.load()["seq"] - 1
    m = await (await c.get(f"/api/bridge/events?after={seq}", headers={**B("MAC-1"), "X-Bridge-Claude": "0"})).json()
    p = await (await c.get(f"/api/bridge/events?after={seq}", headers={**B("PC-1"), "X-Bridge-Claude": "1"})).json()
    check(m["events"] == [] and len(p["events"]) == 1, "its session's events go to a bridge that can tell Claude")
    view = await (await c.get("/api/queue", headers=TOK)).json()
    check(next(x for x in view["bridge"]["bridges"] if x["host"] == "MAC-1")["claude"] is False, "the page knows")
    # Dry run (1.6.3): a bridge that would only check leaves the print to a live one, unless it is the only one.
    for it in hist.queue.items():
        if (it.get("print") or {}).get("state") in stores.IN_FLIGHT:
            hist.queue.report(it["id"], "failed", "test")
    hist.queue.request_print(vase["id"], "test")
    dry = {**B("MAC-1"), "X-Bridge-Dry": "1"}
    r = await (await c.get("/api/bridge/next", headers=dry)).json()
    view = await (await c.get("/api/queue", headers=TOK)).json()
    mac = next(x for x in view["bridge"]["bridges"] if x["host"] == "MAC-1")
    check(r["job"] is None and r["usable"] is True and mac["dry"] is True, "Dry run with a live bridge online: leaves it")
    r = await (await c.get("/api/bridge/next", headers={**B("PC-1"), "X-Bridge-Dry": "0"})).json()
    check(r["job"] and r["job"]["id"] == vase["id"], "the live bridge takes it")
    hist.queue.report(vase["id"], "refused", "test")
    hist.queue.write(lambda d: [i.pop("print", None) for i in d["items"] if i["id"] == vase["id"]])
    hist.queue.request_print(vase["id"], "test")
    server.BRIDGES["PC-1"]["seen"] = time.time() - 1000
    server.BRIDGES["OLD-PC"]["seen"] = time.time() - 1000
    r = await (await c.get("/api/bridge/next", headers=dry)).json()
    check(r["job"] and r["job"]["id"] == vase["id"], "the only bridge online takes it even in Dry run")
    # 2.11.1 / bridge 1.6.5: a bridge whose Studio doesn't show the printer (a Mac) leaves prints to one that does.
    def again():
        hist.queue.report(vase["id"], "refused", "test")
        hist.queue.write(lambda d: [i.pop("print", None) for i in d["items"] if i["id"] == vase["id"]])
        hist.queue.request_print(vase["id"], "test")
    again()
    blind = {**B("MAC-1"), "X-Bridge-Dry": "0", "X-Bridge-Confirm": "0"}
    await c.get("/api/bridge/status", headers=B("PC-1"))          # a bridge before 1.6.5 doesn't say: taken as yes
    r = await (await c.get("/api/bridge/next", headers=blind)).json()
    view = await (await c.get("/api/queue", headers=TOK)).json()
    mac = next(x for x in view["bridge"]["bridges"] if x["host"] == "MAC-1")
    pc = next(x for x in view["bridge"]["bridges"] if x["host"] == "PC-1")
    check(r["job"] is None and r["usable"] is True and mac["confirm"] is False and pc["confirm"] is True,
          "can't read the printer, a bridge that can is online: leaves it")
    r = await (await c.get("/api/bridge/next", headers={**B("PC-1"), "X-Bridge-Confirm": "1"})).json()
    check(r["job"] and r["job"]["id"] == vase["id"], "the bridge that can read it takes it")
    again()
    await c.get("/api/bridge/status", headers={**B("PC-1"), "X-Bridge-Dry": "1"})
    r = await (await c.get("/api/bridge/next", headers=blind)).json()
    check(r["job"] and r["job"]["id"] == vase["id"], "the other one is in Dry run: no bridge would send, the first takes it")
    again()
    server.BRIDGES["PC-1"]["seen"] = time.time() - 1000
    r = await (await c.get("/api/bridge/next", headers=blind)).json()
    check(r["job"] and r["job"]["id"] == vase["id"], "the only bridge online takes it even when it can't read the printer")
    (SHARE / "print_jobs" / "old.3mf").unlink()
    await server.refresh_print_files(app)
    view = await (await c.get("/api/queue", headers=TOK)).json()
    check(next(i for i in view["queued"] if i["id"] == "q_old")["file_state"] == "missing", "a file removed from the share: missing")
    await c.close()


asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
