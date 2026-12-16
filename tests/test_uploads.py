"""Run with tests/run_tests.ps1. Offline tests for .3mf files sent from the page (2.13, uploads.py): what is refused
(not a project, scripts, odd names, too large), what is stored (no G-code, one file per plate, server-made names), who
may send and approve, and that a held item can't print by ▶, auto-start, a Claude session or a re-print by name.
Throwaway MariaDB on 127.0.0.1:3399 (root/testroot) and a fake share in tests/.scratch; never the live app or share."""
import ast
import asyncio
import io
import json
import os
import pathlib
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE.parent / "printer_share" / "app"
SCRATCH = HERE / ".scratch"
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
import stores  # noqa: E402
stores.use(DB)
import mwfiles  # noqa: E402
import printfiles as PF  # noqa: E402
import uploads  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


# The multi-plate project test_mwfiles.py builds (importing that file would run its tests).
STRIDE = 256 * 1.2
_tree = ast.parse((HERE / "test_mwfiles.py").read_text(encoding="utf-8"))
exec(compile(ast.Module([n for n in _tree.body if isinstance(n, ast.FunctionDef) and n.name == "project"], []), "project", "exec"))

SLICE = """<?xml version="1.0"?><config><plate><metadata key="index" value="1"/><metadata key="prediction" value="5400"/>
<metadata key="weight" value="42.5"/><filament id="1" type="PLA" color="#5B6579" used_g="42.5"/></plate></config>"""


def make(plates=1, add=None, drop=(), settings=None) -> bytes:
    """project() with members added / dropped and project settings changed."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(project(plates))) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:  # noqa: F821
        for i in src.infolist():
            if i.filename in drop or i.filename in (add or {}):
                continue
            data = src.read(i)
            if i.filename == mwfiles.PROJECT and settings:
                data = json.dumps({**json.loads(data), **settings})
            z.writestr(i.filename, data)
        for n, d in (add or {}).items():
            z.writestr(n, d)
    return out.getvalue()


TMP = SCRATCH / "up"
shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir()


def refused(data: bytes) -> str | None:
    f = TMP / "x.3mf"
    f.write_bytes(data)
    try:
        uploads.inspect(f)
        return None
    except uploads.Refused as err:
        return str(err)


print("== names")
S = uploads.safe_stem
check(S("Reducție apă 1/2.3mf") == "Reductie apa 1_2" and S("..\\..\\evil.3mf") == "evil" and S(".hidden.3mf") == "hidden"
      and S("CON.3mf") == "upload" and S("") == "upload" and S("日本.3mf") == "upload" and S("part.gcode.3mf") == "part"
      and len(S("a" * 300)) == 80, "safe file names on every computer")

print("== inspect")
REAL = {"nozzle_diameter": ["0.4"], "nozzle_volume_type": ["High Flow"], "curr_bed_type": "Textured PEI Plate", "post_process": [],
        "different_settings_to_system": ["wall_loops;machine_start_gcode", "", ""]}
(TMP / "ok.3mf").write_bytes(make(3, settings=REAL))
i = uploads.inspect(TMP / "ok.3mf")
check([p["index"] for p in i["plates"]] == [1, 2, 3] and i["printer"] == "Bambu Lab P2S" and i["nozzle"] == 0.4 and i["flow"] == "high_flow"
      and i["bed"] == "Textured PEI Plate" and i["gcode"] == ["machine_start_gcode"], f"what it was made for -> {i}")
check("isn't a .3mf" in (refused(b"hello") or ""), "not a zip")
check("File > Save Project" in (refused(make(drop=(mwfiles.PROJECT, mwfiles.SETTINGS), add={"Metadata/plate_1.gcode": "G1"})) or ""),
      "an exported sliced file")
check("damaged" in (refused(make()[:-200]) or ""), "half a file")
script = {"post_process": ["C:\\evil.bat"]}
check("script" in (refused(make(settings=script)) or ""), "a post-processing script in the project settings")
check("script" in (refused(make(add={"Metadata/process_settings_1.config": json.dumps(script)})) or ""), "... in an embedded preset")
check("script" in (refused(make(add={"Metadata/process_settings_1.config": '{"post\\u005fprocess": "x"}'})) or ""), "... with an escaped name")
check("script" in (refused(make(add={"Metadata/print_profile.config": "; post_process = evil.bat"})) or ""), "... in an old-style file")
check("script" in (refused(make(add={"Metadata/cut_information.xml": '<a><m key="post&#95;process" value="x"/></a>'})) or ""), "... in XML")
check(refused(make(settings={"post_process": [""]})) is None, "an empty script list is fine")
check("unusual" in (refused(make(add={"../x.txt": "x"})) or "") and "unusual" in (refused(make(add={"C:/x.txt": "x"})) or "")
      and "unusual" in (refused(make(add={"metadata/PROJECT_settings.config": "{}"})) or ""), "paths outside, names that differ only in case")
check("unusual" in (refused(make(add={"Metadata/a.xml": '<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'})) or ""), "XML entities")
_max, uploads.MAX_UNPACKED = uploads.MAX_UNPACKED, 1000
check("too large" in (refused(make()) or ""), "a project that unpacks too large")
uploads.MAX_UNPACKED = _max
check(refused(make(settings={"nozzle_diameter": [float("nan")]})) is None and uploads.inspect(TMP / "x.3mf")["nozzle"] is None, "NaN never reaches the page")

print("== store")
GCODE = {"Metadata/plate_1.gcode": "G1 X1", "Metadata/plate_1.gcode.md5": "0", "Metadata/slice_info.config": SLICE,
         "Metadata/_rels/model_settings.config.rels": "<Relationships/>"}
SHARE = SCRATCH / "share_up"
shutil.rmtree(SHARE, ignore_errors=True)
d = SHARE / "print_jobs" / "uploads" / "one"
d.mkdir(parents=True)
(d / ".upload.part").write_bytes(make(add=GCODE))
check(uploads.slice_results(d / ".upload.part") == {1: {"prediction": 5400, "weight": 42.5, "filaments": [
    {"id": 1, "color": "#5B6579", "type": "PLA", "grams": 42.5}]}}, "time, grams and filaments of a sliced project")
out = uploads.store(d / ".upload.part", SHARE, "print_jobs/uploads/one", "Cutie.3mf", uploads.inspect(d / ".upload.part"))
z = zipfile.ZipFile(d / "Cutie.3mf")
check(out == {1: "print_jobs/uploads/one/Cutie.3mf"} and sorted(p.name for p in d.iterdir()) == ["Cutie.3mf"], "one plate: one file, no leftovers")
check(not [n for n in z.namelist() if "gcode" in n and n.startswith("Metadata/plate")] and "Metadata/slice_info.config" not in z.namelist()
      and z.read(mwfiles.MODEL) == zipfile.ZipFile(io.BytesIO(make())).read(mwfiles.MODEL), "the G-code inside is dropped, the model kept")
z.close()

# ---------------------------------------------------------------- HTTP
OPTS = json.dumps({"username": "alex", "password": "pw-123456789", "printer_ip": "1.1.1.1", "access_code": "x",
                   "entity_prefix": "p2s", "admin_name": "Alex"})
_orig = pathlib.Path.read_text
pathlib.Path.read_text = lambda self, *a, **k: OPTS if str(self).replace("\\", "/").endswith("/data/options.json") else _orig(self, *a, **k)
import server  # noqa: E402
pathlib.Path.read_text = _orig
import history as H  # noqa: E402
import auth as A  # noqa: E402
from aiohttp import FormData, web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

server.SHARE = SHARE
H.THUMBS = SCRATCH / "thumbs"
H.THUMBS.mkdir(exist_ok=True)
PUSHED, STATES = [], {}


class Hist:
    def __init__(self):
        self.db, self.queue, self.events, self.projects = DB, stores.Queue(), stores.Events(), stores.Projects()

    _save_thumb = H.History._save_thumb

    def entries(self):
        return [{"id": "c1", "title": "Cutie", "result": "finish"}]

    def queue_view(self):
        return {**self.queue.view(), "total_s": 0, "unknown": 0}

    async def publish(self, force=False):
        return None


async def current_status(app):
    return {"online": "on", "print_status": "idle", "plate_clear": "on"}


async def ha_post(app, path, payload):
    PUSHED.append((path, payload))
    return True


async def fetch_state(http, entity, attrs):
    return STATES.get(entity)

server.current_status, server._ha_post, server.fetch_state = current_status, ha_post, fetch_state
TOK = {"X-Bridge-Token": "T" * 64}
BRIDGE = {**TOK, "X-Bridge-Host": "PC-1", "X-Bridge-Version": "1.6.7", "X-Bridge-Share": "ok", "X-Bridge-Convert": "1"}


def form(data: bytes, name="Cutie.3mf", **meta):
    f = FormData()
    f.add_field("meta", json.dumps({"name": name, **meta}))
    f.add_field("file", data, filename=name, content_type="application/octet-stream")
    return f


async def http_tests():
    print("== who may send")
    au = A.Auth(DB, "alex", "pw-123456789", "Alex")
    au.create_user("friend", "Friend", "queue", "friend-pass-1")
    sender = au.create_user("sender", "Sender", "queue", "sender-pass-1", add=["queue.upload"])
    au.create_user("helper", "Helper", "operator", "helper-pass-1")
    app = web.Application(middlewares=[server.auth_middleware], client_max_size=8 * 1024 * 1024)
    app["auth"], app["bridge_token"], app["http"] = au, "T" * 64, None
    app["history"] = hist = Hist()
    app["printfiles"] = pf = PF.PrintFiles(DB, SHARE, ("print_jobs", "printer_files"), (server.UPLOAD_DIR,))
    app.router.add_get("/api/queue", server.queue_get)
    app.router.add_post("/api/queue", server.queue_op)
    app.router.add_post("/api/queue/upload", server.queue_upload)
    app.router.add_get("/api/bridge/next", server.bridge_next)
    app.router.add_post("/login", server.login_submit)
    srv = TestServer(app)
    await srv.start_server()

    async def login(user, pw):
        c = TestClient(srv)
        await c.post("/login", data={"username": user, "password": pw}, allow_redirects=False)
        return c
    anon, friend, snd, helper = TestClient(srv), await login("friend", "friend-pass-1"), await login("sender", "sender-pass-1"), \
        await login("helper", "helper-pass-1")
    base = SHARE / "print_jobs" / "uploads"
    shutil.rmtree(base)
    up = "/api/queue/upload"
    check((await anon.post(up, data=form(make()))).status == 401, "not logged in: no")
    check((await friend.post(up, data=form(make()))).status == 403 and (await helper.post(up, data=form(make()))).status == 403,
          "without the permission: no, operators too")
    check((await anon.post(up, data=form(make()), headers=TOK)).status == 403, "the token: no (pshare publishes over the share)")
    check(not base.exists() and not hist.queue.items(), "nothing was written")

    print("== sending")
    r = await snd.post(up, data=form(b"not a zip"))
    check(r.status == 422 and "isn't a .3mf" in await r.text() and not list(base.iterdir()), "a bad file is refused with the reason, nothing kept")
    r = await snd.post(up, data=form(make(settings=script)))
    check(r.status == 422 and "script" in await r.text() and not list(base.iterdir()), "a script is refused")
    r = await snd.post(up, data=form(make(), minutes="abc"))
    check(r.status == 400 and not list(base.iterdir()) and not hist.queue.items(), "a bad estimate: nothing kept")
    r = await snd.post(up, json={"op": "add"})
    check(r.status == 400, "not a form")
    _m, uploads.MAX_BYTES = uploads.MAX_BYTES, 5000
    r = await snd.post(up, data=form(os.urandom(300_000)))
    check(r.status == 413 and not list(base.iterdir()), "too large: refused before it is read")
    uploads.MAX_BYTES = _m
    big = make(settings=REAL, add={**GCODE, "Metadata/plate_1.gcode": os.urandom(12_000_000)})
    r = await snd.post(up, data=form(big, title="Cutie", note="for the tap"))
    view = await r.json() if r.status == 200 else await r.text()
    check(r.status == 200, f"a 12 MB project arrives (over the 8 MB limit of other requests) {'' if r.status == 200 else view}")
    it, row = hist.queue.items()[0], view["queued"][0]
    check(it["held"] is True and it["by"] == "Sender" and it["minutes"] == 90 and it["note"] == "for the tap"
          and re.fullmatch(r"print_jobs/uploads/[0-9a-f]{12}/Cutie\.3mf", it["file"]), f"queued, held, with its estimate -> {it['file']}")
    check(row["held"] and row["file_name"] == "Cutie.3mf" and row["file_state"] == "share" and "file" not in row
          and "id" not in row["upload"] and "user" not in row["upload"] and row["upload"]["flow"] == "high_flow" and "mw" in row
          and "convert_to" not in row["mw"], f"the page knows what it was made for -> {row['upload']}")
    await asyncio.sleep(0.05)
    check(not PUSHED, "no notify_service: no push")

    print("== held: nothing prints it")
    iid = it["id"]
    await anon.get("/api/bridge/next", headers=BRIDGE)
    r = await helper.post("/api/queue", json={"op": "print", "id": iid})
    check(r.status == 409 and "waits for an OK" in await r.text(), "▶ is refused")
    try:
        hist.queue.request_print(iid, "x")
        check(False, "the store refuses too")
    except ValueError:
        check(True, "the store refuses too")
    r = await anon.post("/api/queue", json={"op": "add", "title": "sneak", "file": it["file"]}, headers=TOK)
    check(r.status == 400, "a Claude session can't queue the sent file")
    r = await snd.post("/api/queue", json={"op": "edit", "id": iid, "held": False, "upload": {}, "title": "Cutie 2"})
    check(r.status == 200 and hist.queue.items()[0]["held"] is True, "editing doesn't release it")
    for op in ("done", "requeue"):
        await snd.post("/api/queue", json={"op": op, "id": iid})
    check(hist.queue.items()[0]["status"] == "queued" and hist.queue.items()[0]["held"] is True, "done and back: still held")
    r = await snd.post("/api/queue", json={"op": "reprint", "run": "c1"})
    added_id = (await r.json())["added"]
    added = next(i for i in hist.queue.items() if i["id"] == added_id)
    check("file" not in added and pf.match("Cutie") is None, "a re-print with the same name doesn't find the sent file")
    await snd.post("/api/queue", json={"op": "remove", "id": added["id"]})

    STATES.update({server.AUTOSTART_ENTITY: "on", server.AUTOSTART_CANCEL_ENTITY: "x", server.PLATE_ENTITY: "on",
                   "binary_sensor.p2s_online": "on", "sensor.p2s_print_status": "idle"})
    await server.autostart_tick(app)
    check(server.AUTO["countdown"] is None and "wait for an OK" in server.AUTO["waiting"], f"auto-start waits -> {server.AUTO['waiting']}")
    with zipfile.ZipFile(SHARE / "print_jobs" / "own.3mf", "w") as zz:
        zz.writestr("Metadata/plate_1.png", b"x")
    pf.scan()
    hist.queue.op({"op": "add", "title": "own", "file": "print_jobs/own.3mf"}, "claude")
    await server.autostart_tick(app)
    check((server.AUTO["countdown"] or {}).get("title") == "own", "the owner's next print isn't blocked by it")
    hist.queue.op({"op": "remove", "id": next(i["id"] for i in hist.queue.items() if i["title"] == "own")})
    await server.autostart_tick(app)
    check(server.AUTO["countdown"] is None, "only the held file left: the countdown stops")

    print("== approving")
    check((await snd.post("/api/queue", json={"op": "approve", "id": iid})).status == 403, "the sender can't approve")
    check((await anon.post("/api/queue", json={"op": "approve", "id": iid}, headers=TOK)).status == 403, "a Claude session can't")
    r = await helper.post("/api/queue", json={"op": "approve", "id": iid})
    it = hist.queue.items()[0]
    check(r.status == 200 and "held" not in it and it["upload"]["ok_by"] == "Helper", "someone who may start prints can")
    check((await helper.post("/api/queue", json={"op": "approve", "id": iid})).status == 409, "only once")
    STATES[server.AUTOSTART_ENTITY] = "off"
    await server.autostart_tick(app)
    r = await helper.post("/api/queue", json={"op": "print", "id": iid})
    job = (await (await anon.get("/api/bridge/next", headers=BRIDGE)).json())["job"]
    check(r.status == 200 and job and job["file"] == it["file"] and "convert_to" not in job, "then ▶ hands it to a bridge")
    acts = [(a["who"], a["action"]) for a in au.recent_audit()]
    check(("Sender", "queue upload") in acts and ("Helper", "queue approve") in acts, "both are in the activity log")

    print("== several plates, another printer, limits")
    server.OPTIONS["notify_service"] = "notify.my_phone"
    r = await snd.post(up, data=form(make(3, settings={"printer_model": "Bambu Lab P1S", "nozzle_diameter": ["0.4"]}), "Set mare.3mf"))
    new = [i for i in hist.queue.items() if i.get("held")]
    check(r.status == 200 and len(new) == 3 and len({i["project"] for i in new}) == 1 and all(i["title"].startswith("Set mare · ") for i in new),
          f"one held row per plate, in one project -> {[i['title'] for i in new]}")
    check(all(i["mw"]["convert_to"] == "Bambu Lab P2S 0.4 nozzle" and i["mw"]["converted_from"] == "P1S" for i in new),
          "made for a P1S: the bridge converts it")
    check(all(pf.info(i["file"])["plates"] == 1 for i in new), "single-plate files")
    await asyncio.sleep(0.05)
    push = [p for path, p in PUSHED if path == "services/notify/my_phone"]
    check(len(push) == 1 and "Sender" in push[0]["message"], "one push for the upload")
    for _ in range(uploads.MAX_WAITING - 1):
        await snd.post(up, data=form(make()))
    r = await snd.post(up, data=form(make()))
    check(r.status == 409 and "already wait" in await r.text(), "at most 10 files of one person wait")

    print("== cleaning up")
    n = len(list(base.iterdir()))
    for i in hist.queue.items():
        if i.get("held"):
            hist.queue.op({"op": "remove", "id": i["id"]})
    server._cleanup_files(hist.queue.items())
    check(len(list(base.iterdir())) == n, "removed items' files stay a day")
    for x in base.iterdir():
        os.utime(x, (time.time() - 90000,) * 2)
    server._cleanup_files(hist.queue.items())
    check([x.name for x in base.iterdir()] == [it["file"].split("/")[2]], "then they go; the queued one stays")
    for cl in (anon, friend, snd, helper):
        await cl.close()


asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
