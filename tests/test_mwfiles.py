"""Run with tests/run_tests.ps1. Offline tests for MakerWorld downloads and picked colours (2.11): splitting a
multi-plate Studio project into single-plate files (mwfiles.split), recolouring a copy (mwfiles.recolor), the
filaments of unsliced files (printfiles), which MakerWorld profile is taken (makerworld.pick), and over HTTP: a
MakerWorld link becomes one queue item per plate with its file on the share (MakerWorld and the download are
faked, nothing goes out), colour picks are checked, and the bridge gets the recoloured copy, or a refusal when
the AMS changed. Throwaway MariaDB on 127.0.0.1:3399 (root/testroot) and a fake share in tests/.scratch."""
import asyncio
import io
import json
import pathlib
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "printer_share" / "app"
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
import stores  # noqa: E402
stores.use(DB)
import mwfiles  # noqa: E402
import makerworld  # noqa: E402
import printfiles as PF  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


STRIDE = 256 * 1.2


def project(plates=3, misplace=False) -> bytes:
    """A Studio project like MakerWorld's: object k (resource id 2k) on plate k, its mesh in
    3D/Objects/object_k.model, plate k laid out in Studio's grid; a pause on plate 2,
    layer heights for objects 2 and 3 (counted 1.. in model order), two filaments."""
    cols = mwfiles.columns(plates)
    res, items, objs, plts, rels, files = [], [], [], [], [], {}
    for k in range(1, plates + 1):
        oid = 2 * k
        pos = k - 1
        x, y = 100 + (pos % cols) * STRIDE, 120 - (pos // cols) * STRIDE
        if misplace and k == 2:
            x += 1000
        res.append(f'  <object id="{oid}" p:UUID="u{k}" type="model">\n   <components>\n'
                   f'    <component p:path="/3D/Objects/object_{k}.model" objectid="{oid - 1}" transform="1 0 0 0 1 0 0 0 1 0 0 0" />\n'
                   f'   </components>\n  </object>')
        items.append(f'  <item objectid="{oid}" p:UUID="i{k}" transform="1 0 0 0 1 0 0 0 1 {x} {y} 5" printable="1" />')
        objs.append(f'<object id="{oid}"><metadata key="name" value="Part{k}"/><metadata key="extruder" value="{1 if k != 3 else 2}"/>'
                    f'<part id="{oid - 1}" subtype="normal_part"><metadata key="name" value="Part{k}"/></part></object>')
        plts.append(f'<plate><metadata key="plater_id" value="{k}"/><metadata key="plater_name" value="Plate {k} name"/>'
                    f'<metadata key="thumbnail_file" value="Metadata/plate_{k}.png"/><metadata key="top_file" value="Metadata/top_{k}.png"/>'
                    f'<model_instance><metadata key="object_id" value="{oid}"/><metadata key="instance_id" value="0"/></model_instance></plate>')
        rels.append(f' <Relationship Target="/3D/Objects/object_{k}.model" Id="rel-{k}" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>')
        files[f"3D/Objects/object_{k}.model"] = f'<model><resources><object id="{oid - 1}" type="model"><mesh>mesh{k}</mesh></object></resources><build/></model>'
        files[f"Metadata/plate_{k}.png"] = f"png{k}"
        files[f"Metadata/top_{k}.png"] = f"top{k}"
        files[f"Metadata/plate_no_light_{k}.png"] = f"nl{k}"
    model = ('<?xml version="1.0" encoding="UTF-8"?>\n<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
             'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" unit="millimeter">\n'
             ' <metadata name="Title">x</metadata>\n <resources>\n' + "\n".join(res) + '\n </resources>\n <build p:UUID="b">\n'
             + "\n".join(items) + '\n </build>\n</model>')
    files["3D/3dmodel.model"] = model
    files["3D/_rels/3dmodel.model.rels"] = '<?xml version="1.0"?>\n<Relationships>\n' + "\n".join(rels) + '\n</Relationships>'
    files["Metadata/model_settings.config"] = ('<?xml version="1.0" encoding="UTF-8"?>\n<config>' + "".join(objs) + "".join(plts)
                                               + '<assemble>' + "".join(f'<assemble_item object_id="{2 * k}" instance_id="0" />'
                                                                        for k in range(1, plates + 1)) + '</assemble></config>')
    files["Metadata/project_settings.config"] = json.dumps({
        "printer_model": "Bambu Lab P2S", "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "filament_colour": ["#5B6579", "#FF6A13"], "filament_multi_colour": ["#5B6579", "#FF6A13"],
        "filament_type": ["PLA", "PETG"]})
    files["Metadata/custom_gcode_per_layer.xml"] = ('<?xml version="1.0" encoding="utf-8"?>\n<custom_gcodes_per_layer>'
                                                    '<plate><plate_info id="1"/><mode value="MultiAsSingle"/></plate>'
                                                    '<plate><plate_info id="2"/><layer top_z="5" type="1" extruder="1" gcode="M400 U1"/>'
                                                    '<mode value="MultiAsSingle"/></plate></custom_gcodes_per_layer>')
    files["Metadata/layer_heights_profile.txt"] = "object_id=2|0;0.2;1;0.1\nobject_id=3|0;0.2;2;0.3\n"
    files["Metadata/slice_info.config"] = '<?xml version="1.0"?><config><header/></config>'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    return out.getvalue()


# ---------------------------------------------------------------- split
print("== split: one plate of a project")
check([mwfiles.columns(n) for n in (1, 2, 3, 4, 5, 9, 10)] == [1, 2, 2, 2, 3, 3, 4], "Studio's plate grid columns")
src = project(3)
check([(p["index"], p["name"], p["objects"]) for p in mwfiles.plate_info(src)]
      == [(1, "Plate 1 name", ["2"]), (2, "Plate 2 name", ["4"]), (3, "Plate 3 name", ["6"])], "plate_info lists the plates")


def parts(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    return z, z.read("3D/3dmodel.model").decode()


for n in (1, 2, 3):
    out = mwfiles.split(src, n)
    z, model = parts(out)
    items = re.findall(r'<item [^>]*objectid="(\d+)"[^>]*transform="([^"]*)"', model)
    t = items[0][1].split() if items else []
    check(len(items) == 1 and items[0][0] == str(2 * n) and abs(float(t[9]) - 100) < 1e-6 and abs(float(t[10]) - 120) < 1e-6,
          f"plate {n}: only its object, moved onto plate 1 -> {items}")
    check(re.findall(r'<object id="(\d+)"', model) == [str(2 * n)], f"plate {n}: only its top-level object stays")
    names = z.namelist()
    check([x for x in names if x.startswith("3D/Objects/")] == [f"3D/Objects/object_{n}.model"]
          and f"object_{n}.model" in z.read("3D/_rels/3dmodel.model.rels").decode()
          and z.read("3D/_rels/3dmodel.model.rels").decode().count("<Relationship ") == 1, f"plate {n}: its mesh file and rels entry only")
    check(z.read("Metadata/plate_1.png") == f"png{n}".encode() and z.read("Metadata/top_1.png") == f"top{n}".encode()
          and not any(re.search(r"_[23]\.png$", x) for x in names), f"plate {n}: its pictures as plate 1")
    ms = z.read("Metadata/model_settings.config").decode()
    check(ms.count("<plate>") == 1 and 'value="1"' in ms and f"Plate {n} name" in ms and "Metadata/plate_1.png" in ms
          and ms.count("<object ") == 1 and ms.count("<assemble_item") == 1, f"plate {n}: model_settings has it as plate 1")
    cg = z.read("Metadata/custom_gcode_per_layer.xml").decode()
    check(("M400" in cg) == (n == 2) and cg.count("<plate>") == (1 if n in (1, 2) else 0)
          and ('id="1"' in cg or n == 3), f"plate {n}: its pauses only, as plate 1")
    lh = z.read("Metadata/layer_heights_profile.txt").decode()
    want = {1: "", 2: "object_id=1|0;0.2;1;0.1\n", 3: "object_id=1|0;0.2;2;0.3\n"}[n]
    check(lh == want, f"plate {n}: layer heights renumbered -> {lh!r}")
    check(mwfiles.plate_info(out)[0]["objects"] == [str(2 * n)] and len(mwfiles.plate_info(out)) == 1, f"plate {n}: one plate left")
    check(PF.read_3mf(io.BytesIO(out)).get("plates") == 1, f"plate {n}: the app sees a single-plate file")
for bad, what in ((lambda: mwfiles.split(src, 4), "no plate 4"), (lambda: mwfiles.split(project(3, misplace=True), 2), "object outside its plate"),
                  (lambda: mwfiles.split(b"PK\x05\x06" + b"\0" * 18, 1), "not a project")):
    try:
        bad()
        check(False, f"refused: {what}")
    except (ValueError, KeyError, zipfile.BadZipFile) as err:
        check(True, f"refused: {what} ({str(err)[:60]})")

# ---------------------------------------------------------------- recolour
print("== recolor and filaments")
one = SCRATCH / "one.3mf"
one.write_bytes(mwfiles.split(src, 3))
info = PF.read_3mf(one)
check(info.get("filaments") == [{"id": 2, "color": "#FF6A13", "type": "PETG"}],
      f"unsliced single plate: the filament its object uses -> {info.get('filaments')}")
dst = SCRATCH / "one_c.3mf"
mwfiles.recolor(one, dst, {1: "#fff144", 2: "#000000"})
ps = json.loads(zipfile.ZipFile(dst).read("Metadata/project_settings.config"))
check(ps["filament_colour"] == ["#FFF144", "#000000"] and ps["filament_multi_colour"] == ["#FFF144", "#000000"]
      and ps["filament_type"] == ["PLA", "PETG"], "recolor sets filament_colour and filament_multi_colour")
check(zipfile.ZipFile(dst).read("3D/3dmodel.model") == zipfile.ZipFile(one).read("3D/3dmodel.model"), "recolor keeps the rest")
for bad, what in (({3: "#000000"}, "unknown filament"), ({1: "red"}, "bad colour")):
    try:
        mwfiles.recolor(one, SCRATCH / "x.3mf", bad)
        check(False, f"recolor refuses: {what}")
    except ValueError:
        check(True, f"recolor refuses: {what}")

# The picked tray's preset (2.13.3): Studio's send dialog matches the filament id before the colour.
check(mwfiles.system_preset("Bambu Lab P2S 0.4 nozzle", "gfl99") == "Generic PLA @BBL P2S"
      and mwfiles.system_preset("Bambu Lab P2S 0.4 nozzle", "GFG02") == "Bambu PETG HF @BBL P2S 0.4 nozzle"
      and mwfiles.system_preset("Bambu Lab P2S 0.4 nozzle", "GFZZZ") is None and mwfiles.system_preset(None, "GFL99") is None,
      "system presets by printer and filament id (names aren't regular)")
pre = SCRATCH / "pre.3mf"
with zipfile.ZipFile(one) as zin, zipfile.ZipFile(pre, "w") as zout:
    for i in zin.infolist():
        d = zin.read(i.filename)
        if i.filename == "Metadata/project_settings.config":
            d = json.dumps({**json.loads(d), "printer_settings_id": "Bambu Lab P2S 0.4 nozzle",
                            "filament_settings_id": ["Bambu PLA Basic @BBL P2S", "Bambu PETG HF @BBL P2S 0.4 nozzle"],
                            "filament_ids": ["GFA00", "GFG02"]})
        zout.writestr(i, d)
changed = mwfiles.recolor(pre, dst, {1: "#8CC43F", 2: "#000000"},
                          {1: {"filament_id": "GFL99", "type": "PLA"}, 2: {"filament_id": "GFG02", "type": "PETG"}})
ps = json.loads(zipfile.ZipFile(dst).read("Metadata/project_settings.config"))
check(changed == {1: "Generic PLA @BBL P2S"}
      and ps["filament_settings_id"] == ["Generic PLA @BBL P2S", "Bambu PETG HF @BBL P2S 0.4 nozzle"]
      and ps["filament_ids"] == ["GFL99", "GFG02"] and ps["filament_type"] == ["PLA", "PETG"]
      and ps["filament_colour"] == ["#8CC43F", "#000000"], f"a picked tray's preset goes into the copy -> {changed}")
mwfiles.recolor(pre, dst, {1: "#8CC43F"}, {1: {"filament_id": "", "type": "PLA"}})
ps = json.loads(zipfile.ZipFile(dst).read("Metadata/project_settings.config"))
check(ps["filament_settings_id"][0] == "Bambu PLA Basic @BBL P2S" and ps["filament_ids"][0] == "GFA00"
      and ps["filament_colour"][0] == "#8CC43F", "a tray without a filament id: only the colour changes")

# ---------------------------------------------------------------- which profile
print("== makerworld.pick: the profile for this printer")


def inst(iid, printer, prints, plates=1, default=False):
    return {"id": iid, "profileId": iid * 10, "title": f"profile {iid}", "printCount": prints, "prediction": 600, "weight": 10,
            "instanceFilaments": [{"type": "PLA", "color": "#FF0000", "usedG": 10}],
            "extention": {"modelInfo": {"compatibility": {"devProductName": printer},
                                        "plates": [{"index": k, "name": f"P{k}", "prediction": 100 * k, "weight": k,
                                                    "filaments": [{"id": str(k), "type": "PLA", "color": "#00FF00", "usedG": k}]}
                                                   for k in range(1, plates + 1)]}}}


design = {"id": 77, "title": "Thing", "defaultInstanceId": 1,
          "instances": [inst(1, "P1S", 900), inst(2, "P2S", 5, plates=2), inst(3, "P2S", 50, plates=3)]}
p = makerworld.pick(design, None, "P2S")
check(p["instance_id"] == 3 and p["printer"] == "P2S" and p["default_printer"] == "P1S",
      "default for another printer: the most printed P2S profile")
check([(x["index"], x["filaments"][0]["id"]) for x in p["plates"]] == [(1, 1), (2, 2), (3, 3)], "plates with the project filament ids")
p = makerworld.pick(design, 10, "P2S")
check(p["instance_id"] == 1 and p["printer"] == "P1S" and "default_printer" not in p and p["for_printer"] == ["P1S", "P2S"],
      "a profile named in the link is kept (and says what it's for)")
p = makerworld.pick({**design, "instances": [inst(1, "P1S", 9)]}, None, "P2S")
check(p["instance_id"] == 1 and "default_printer" not in p, "no profile for this printer: the default, not downloadable")

# ---------------------------------------------------------------- HTTP
print("== HTTP: link -> items per plate, colours, the bridge's copy")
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

SHARE = SCRATCH / "share_mw"
shutil.rmtree(SHARE, ignore_errors=True)
(SHARE / "print_jobs").mkdir(parents=True)
server.SHARE = SHARE
H.THUMBS = SCRATCH / "thumbs"
H.THUMBS.mkdir(exist_ok=True)
TRAYS = [{"slot": "A1", "name": "Generic PLA", "type": "PLA", "color": "FFF144"},
         {"slot": "A2", "name": "Bambu PLA Basic", "type": "PLA", "color": "000000"},
         {"slot": "A3", "name": "Bambu PETG HF", "type": "PETG", "color": "FFFFFF"},
         {"slot": "A4", "empty": True}]
CALLS = {"download": 0}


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

    async def trays(self, with_empty=False):
        return [dict(t) for t in TRAYS if with_empty or not t.get("empty")]

    def _cloud_credentials(self):
        return "TOKEN", "api.example"


async def current_status(app):
    return {"online": "on", "print_status": "idle", "plate_clear": "on"}


P1S_ONLY = {"id": 78, "title": "Towel hook", "defaultInstanceId": 1, "instances": [inst(1, "P1S", 30, plates=2)]}


def p1s_project() -> bytes:
    """project(2) as a P1S project (2.11.2: converted by the print bridge)."""
    out, zin = io.BytesIO(), zipfile.ZipFile(io.BytesIO(project(2)))
    with zipfile.ZipFile(out, "w") as z:
        for n in zin.namelist():
            d = zin.read(n)
            if n == "Metadata/project_settings.config":
                d = json.dumps({**json.loads(d), "printer_model": "Bambu Lab P1S", "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
                                "nozzle_diameter": ["0.4"]})
            z.writestr(n, d)
    return out.getvalue()


async def fake_fetch(http, design_id, profile, printer=None):
    return makerworld.pick(P1S_ONLY if design_id == 78 else design, profile, printer)


async def fake_download(http, token, host, iid):
    CALLS["download"] += 1
    assert token == "TOKEN" and iid in (1, 3)
    return ("Towel.3mf", p1s_project()) if iid == 1 else ("Thing.3mf", src)


server.current_status = current_status
makerworld.fetch = fake_fetch
makerworld.download = fake_download


async def http_tests():
    q = stores.Queue()
    for it in list(q.items()):
        q.op({"op": "remove", "id": it["id"]})
    server.BRIDGES.clear()
    app = web.Application(middlewares=[server.auth_middleware])
    app["auth"] = A_.Auth(DB, "alex", "pw-123456789", "Alex")
    app["bridge_token"] = "T" * 64
    app["history"] = hist = Hist()
    app["printfiles"] = PF.PrintFiles(DB, SHARE, ("print_jobs", "printer_files"))
    app["http"] = None
    app.router.add_get("/api/bridge/next", server.bridge_next)
    app.router.add_get("/api/queue", server.queue_get)
    app.router.add_post("/api/queue", server.queue_op)
    app.router.add_post("/login", server.login_submit)
    TOK = {"X-Bridge-Token": "T" * 64}
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        r = await c.post("/api/queue", json={"op": "add", "title": "", "link": "https://makerworld.com/en/models/77"}, headers=TOK)
        check(r.status == 200, f"add from a MakerWorld link -> {r.status} {'' if r.status == 200 else await r.text()}")
        items = hist.queue.items()
        files = [i.get("file") for i in items]
        check(len(items) == 3 and all(f and f.startswith("print_jobs/makerworld/3/") for f in files)
              and all((SHARE / f).is_file() for f in files), f"one item per plate, files on the share -> {files}")
        check([i["title"] for i in items] == ["Thing · P1", "Thing · P2", "Thing · P3"]
              and len({i.get("project") for i in items}) == 1 and items[0].get("project"), "titled by plate, in one project")
        check([i["mw"].get("prediction") for i in items] == [100, 200, 300] and items[1]["filaments"][0]["id"] == 2
              and items[0]["mw"].get("note") and not items[0].get("thumb"),
              "each plate's time and filaments; the profile switch is noted; pictures come from the file")
        check(json.loads((SHARE / "print_jobs/makerworld/3/index.json").read_text()) == {"1": files[0], "2": files[1], "3": files[2]},
              "index.json lists the plate files")
        r = await c.post("/api/queue", json={"op": "add", "title": "again", "link": "https://makerworld.com/en/models/77"}, headers=TOK)
        check(r.status == 200 and CALLS["download"] == 1 and len(hist.queue.items()) == 6, "the same profile again: no second download")
        r = await c.post("/api/queue", json={"op": "add", "title": "", "link": "https://makerworld.com/en/models/77#profileId-10"}, headers=TOK)
        p1s = hist.queue.items()[-1]
        check(r.status == 200 and not p1s.get("file") and "P1S" in p1s["mw"].get("no_file", "") and "P2S" in p1s["mw"]["no_file"],
              f"a P1S profile: no file, says why -> {p1s['mw'].get('no_file')}")
        for it in hist.queue.items()[3:]:
            hist.queue.op({"op": "remove", "id": it["id"]})

        await server.refresh_print_files(app)
        third = hist.queue.items()[2]               # plate 3: filament 2 (PETG) on the file, MakerWorld says filament 3
        tid = third["id"]
        r = await c.post("/api/queue", json={"op": "colors", "id": tid, "colors": {"3": "A3"}}, headers=TOK)
        check(r.status == 200 and hist.queue.items()[2]["colors"]["3"] == {"slot": "A3", "color": "FFFFFF", "type": "PETG",
                                                                                "name": "Bambu PETG HF"},
              f"colours saved with the tray's colour and type -> {r.status}")
        bad = [({"3": "A4"}, "an empty tray"), ({"3": "Ext"}, "the external spool"), ({"1": "A1"}, "another filament than the file's")]
        for picks, what in bad:
            r = await c.post("/api/queue", json={"op": "colors", "id": tid, "colors": picks}, headers=TOK)
            check(r.status == 400, f"refused: {what} -> {r.status} {await r.text()}")
        first = hist.queue.items()[0]
        r = await c.post("/api/queue", json={"op": "colors", "id": first["id"], "colors": {"1": "A2"}}, headers=TOK)
        check(r.status == 200, "plate 1: filament 1 -> A2")
        # Two filaments on one tray: a two-filament item
        two_f = [{"id": 1, "color": "#000000", "type": "PLA"}, {"id": 2, "color": "#FF0000", "type": "PLA"}]
        hist.queue.op({"op": "add", "title": "two", "file": first["file"]}, "claude", {"filaments": two_f})
        two = hist.queue.items()[-1]
        r = await c.post("/api/queue", json={"op": "colors", "id": two["id"], "colors": {"1": "A1", "2": "A1"}}, headers=TOK)
        check(r.status == 400 and "once" in await r.text(), "refused: one tray for two filaments")
        r = await c.post("/api/queue", json={"op": "colors", "id": two["id"], "colors": {"1": "A1"}}, headers=TOK)
        check(r.status == 400 and "every filament" in await r.text(), "refused: a filament without a tray")
        hist.queue.op({"op": "remove", "id": two["id"]})

        # The bridge takes plate 1: it gets the recoloured copy.
        hist.queue.request_print(first["id"], "test")
        H_ = {**TOK, "X-Bridge-Host": "PC-1", "X-Bridge-Version": "1.6.4", "X-Bridge-Share": "ok"}
        r = await (await c.get("/api/bridge/next", headers=H_)).json()
        job = r.get("job") or {}
        name = first["file"].split("/")[-1]
        check(job.get("file") == f"print_jobs/.colors/{first['id']}/{name}",
              f"the bridge gets the recoloured copy, same file name (Studio's job name) -> {job.get('file')}")
        copy_ = SHARE / "print_jobs" / ".colors" / first["id"] / name
        ps = json.loads(zipfile.ZipFile(copy_).read("Metadata/project_settings.config")) if copy_.is_file() else {}
        check(ps.get("filament_colour", [None])[0] == "#000000", "filament 1 is A2's black in the copy")
        check(hist.queue.items()[0].get("file") == first["file"], "the item keeps its own file")
        hist.queue.report(first["id"], "refused", "test", None, "PC-1")

        # The AMS changed since: refused, with the reason.
        TRAYS[1] = {"slot": "A2", "name": "Bambu PLA Basic", "type": "PLA", "color": "FF0000"}
        hist.queue.request_print(first["id"], "test")
        r = await (await c.get("/api/bridge/next", headers=H_)).json()
        it = hist.queue.items()[0]
        check(r.get("job") is None and it["print"]["state"] == "refused" and "A2 holds another filament" in it["print"]["message"],
              f"AMS changed: refused, pick again -> {it['print'].get('message')}")
        r = await c.post("/api/queue", json={"op": "colors", "id": first["id"], "colors": {}}, headers=TOK)
        check(r.status == 200 and "colors" not in hist.queue.items()[0], "{} forgets the picks")

        # 2.11.2: no P2S profile on MakerWorld: the P1S one, converted by a print bridge 1.6.6+.
        for it in list(hist.queue.items()):
            hist.queue.op({"op": "remove", "id": it["id"]})
        r = await c.post("/api/queue", json={"op": "add", "title": "", "link": "https://makerworld.com/en/models/78"}, headers=TOK)
        items = hist.queue.items()
        check(r.status == 200 and len(items) == 2 and all(i.get("file", "").startswith("print_jobs/makerworld/1/") for i in items),
              f"a P1S-only design: downloaded, one item per plate -> {[i.get('file') for i in items]}")
        mw = items[0]["mw"]
        check(mw.get("convert_to") == "Bambu Lab P2S 0.4 nozzle" and mw.get("converted_from") == "P1S" and "converts" in mw.get("note", "")
              and not mw.get("no_file"), f"marked for conversion, with a note -> {mw}")
        await server.refresh_print_files(app)
        server.BRIDGES.clear()
        H_old = {**TOK, "X-Bridge-Host": "PC-1", "X-Bridge-Version": "1.6.5", "X-Bridge-Share": "ok"}
        await c.get("/api/bridge/next", headers=H_old)
        await c.post("/login", data={"username": "alex", "password": "pw-123456789"}, allow_redirects=False)
        r = await c.post("/api/queue", json={"op": "print", "id": items[0]["id"]})
        txt = await r.text()
        check(r.status == 409 and "made for the P1S" in txt and "1.6.6" in txt, f"▶ with only an older bridge: says why -> {r.status} {txt}")
        hist.queue.request_print(items[0]["id"], "test")      # as if it had been pressed before
        r = await (await c.get("/api/bridge/next", headers=H_old)).json()
        check(r.get("job") is None and hist.queue.items()[0]["print"]["state"] == "requested",
              "a bridge that can't convert leaves it")
        view = await (await c.get("/api/queue", headers=TOK)).json()
        check(next(b for b in view["bridge"]["bridges"] if b["host"] == "PC-1")["convert"] is False, "the page knows it can't")
        H_new = {**TOK, "X-Bridge-Host": "PC-2", "X-Bridge-Version": "1.6.6", "X-Bridge-Share": "ok", "X-Bridge-Convert": "1",
                 "X-Bridge-Dry": "1"}
        r = await (await c.get("/api/bridge/next", headers=H_new)).json()
        job = r.get("job") or {}
        check(job.get("id") == items[0]["id"] and job.get("convert_to") == "Bambu Lab P2S 0.4 nozzle",
              "one that can takes it (even in Dry run: the other one can't) and is told what to convert it to")
        hist.queue.report(items[0]["id"], "refused", "test", None, "PC-2")
        r = await c.post("/api/queue", json={"op": "print", "id": items[1]["id"]})
        check(r.status == 200 and hist.queue.items()[1]["print"]["state"] == "requested", "▶ with a bridge that can convert online: requested")
        for it in list(hist.queue.items()):
            hist.queue.op({"op": "remove", "id": it["id"]})

        # Clean-up: profiles nobody uses, old copies.
        for it in list(hist.queue.items()):
            hist.queue.op({"op": "remove", "id": it["id"]})
        old = 3 * 24 * 3600
        import os, time as _t
        d = SHARE / "print_jobs/makerworld/3"
        os.utime(d, (_t.time() - old, _t.time() - old))
        os.utime(copy_, (_t.time() - old, _t.time() - old))
        server._cleanup_files(hist.queue.items())
        check(not d.exists() and not copy_.exists() and not copy_.parent.exists(), "unused downloads and old recoloured copies are removed")
    finally:
        await c.close()


asyncio.run(http_tests())
print()
print("all passed" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
