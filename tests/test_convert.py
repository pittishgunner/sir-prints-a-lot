"""bridge/convert_3mf.py: a project made for another printer, for this one (bridge 1.6.6).
No Studio, no DB: a small fake of Studio's profiles folder. The real thing was
checked in Studio 02.09 with dry runs (sliced like the original, Send enabled).
Run: python tests/test_convert.py"""
import io
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "bridge"))
import convert_3mf  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


SCRATCH = HERE / ".scratch" / "convert"
shutil.rmtree(SCRATCH, ignore_errors=True)
ROOT = SCRATCH / "studio" / "resources" / "profiles" / "BBL"
P2S, P1S, H2D = "Bambu Lab P2S 0.4 nozzle", "Bambu Lab P1S 0.4 nozzle", "Bambu Lab H2D 0.4 nozzle"


def preset(kind, name, **kw):
    (ROOT / kind).mkdir(parents=True, exist_ok=True)
    (ROOT / kind / f"{name}.json").write_text(json.dumps({"name": name, **kw}), encoding="utf-8")


preset("machine", "fdm_machine_common", instantiation="false", default_print_profile="0.16mm Optimal @BBL X1C")
preset("machine", P2S, inherits="fdm_machine_common", instantiation="true", printer_model="Bambu Lab P2S",
       default_print_profile="0.20mm Standard @BBL P2S")
preset("machine", P1S, inherits="fdm_machine_common", instantiation="true", printer_model="Bambu Lab P1S",
       upward_compatible_machine=["Bambu Lab X1 0.4 nozzle", P2S])
preset("machine", H2D, instantiation="true", printer_model="Bambu Lab H2D", upward_compatible_machine=["Bambu Lab H2D Pro 0.4 nozzle"])
preset("process", "fdm_process_single_0.20", instantiation="false")
preset("process", "0.20mm Standard @BBL P2S", inherits="fdm_process_single_0.20", instantiation="true", compatible_printers=[P2S])
preset("process", "0.12mm High Quality @BBL P2S", instantiation="true", compatible_printers=[P2S])
preset("process", "0.12mm Fine @BBL X1C", instantiation="true", compatible_printers=[P1S])
preset("filament", "Bambu PLA Basic @base", instantiation="false")
preset("filament", "Bambu PLA Basic @BBL P2S", inherits="Bambu PLA Basic @base", instantiation="true", compatible_printers=[P2S])
preset("filament", "Bambu PLA Basic @BBL P2S 0.6 nozzle", instantiation="true", compatible_printers=["Bambu Lab P2S 0.6 nozzle"])
preset("filament", "Bambu PETG HF @BBL P2S 0.4 nozzle", instantiation="true", compatible_printers=[P2S])
preset("filament", "Bambu PETG HF @BBL P1S 0.4 nozzle", instantiation="true", compatible_printers=[P1S])
(ROOT / "process" / "broken.json").write_text("{not json", encoding="utf-8")


def project(printer=P1S, process="0.12mm Fine @BBL X1C", fils=("Bambu PLA Basic @BBL P1S 0.4 nozzle",), upward=(), sliced=True):
    settings = {"printer_settings_id": printer, "printer_model": printer.replace(" 0.4 nozzle", ""), "print_settings_id": process,
                "filament_settings_id": list(fils), "layer_height": "0.12", "enable_support": "1", "support_type": "normal(manual)",
                "machine_start_gcode": ";P1S start", "upward_compatible_machine": list(upward),
                "different_settings_to_system": ["enable_support;support_type", "", ""], "print_compatible_printers": [printer]}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("3D/3dmodel.model", "<model/>")
        z.writestr("Metadata/project_settings.config", json.dumps(settings))
        z.writestr("Metadata/model_settings.config", "<config/>")
        z.writestr("Metadata/plate_1.png", "png")
        if sliced:
            z.writestr("Metadata/plate_1.gcode", "G1")
            z.writestr("Metadata/plate_1.gcode.md5", "x")
            z.writestr("Metadata/slice_info.config", "<config/>")
    return out.getvalue()


def write(name, data):
    p = SCRATCH / name
    p.write_bytes(data)
    return str(p)


def settings_of(path):
    return json.loads(zipfile.ZipFile(path).read("Metadata/project_settings.config"))


print("== profiles folder")
check(convert_3mf.profiles_dir(r"C:\Program Files\Bambu Studio\bambu-studio.exe").replace("\\", "/").endswith(
    "Bambu Studio/resources/profiles/BBL") if sys.platform != "darwin" else True, "Windows: resources\\profiles\\BBL next to Studio")
real_platform = sys.platform
sys.platform = "darwin"
try:
    check(convert_3mf.profiles_dir("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio").replace("\\", "/")
          == "/Applications/BambuStudio.app/Contents/Resources/profiles/BBL", "Mac: Contents/Resources/profiles/BBL")
finally:
    sys.platform = real_platform

print("== P1S -> P2S")
# Saved by a Studio that knew no P2S yet (its list lacks it): this Studio's P1S preset allows it.
path = write("towel.3mf", project())
made_for = convert_3mf.convert(path, P2S, str(ROOT))
s = settings_of(path)
check(made_for == "Bambu Lab P1S", f"says what it was made for -> {made_for}")
check(s["printer_settings_id"] == P2S and s["printer_model"] == "Bambu Lab P2S", "the printer is the P2S system preset")
check(s["filament_settings_id"] == ["Bambu PLA Basic @BBL P2S"], f"the filament is the P2S preset of it -> {s['filament_settings_id']}")
check(s["print_settings_id"] == "0.20mm Standard @BBL P2S" and s["print_compatible_printers"] == [P2S],
      "no '0.12mm Fine @BBL P2S': the P2S default process")
diff = s["different_settings_to_system"]
check(len(diff) == 3 and diff[1:] == ["", ""] and {"layer_height", "enable_support", "support_type"} <= set(diff[0].split(";")),
      "every setting counts as changed, so Studio keeps the designer's values")
check(s["layer_height"] == "0.12" and s["support_type"] == "normal(manual)", "the designer's values stay")
names = zipfile.ZipFile(path).namelist()
check("Metadata/plate_1.gcode" not in names and "Metadata/plate_1.gcode.md5" not in names and "Metadata/slice_info.config" not in names
      and {"3D/3dmodel.model", "Metadata/model_settings.config", "Metadata/plate_1.png"} <= set(names),
      "slice results dropped, the rest kept")
check(not [f for f in os.listdir(SCRATCH) if f.endswith(".3mf") and f != "towel.3mf"], "no temp file left")

path = write("multi.3mf", project(process="0.20mm Standard @BBL X1C",
                                  fils=("Bambu PETG HF @BBL X1C", "Bambu PLA Basic @BBL P1S 0.4 nozzle"), upward=(P2S,)))
convert_3mf.convert(path, P2S, str(ROOT))
s = settings_of(path)
check(s["filament_settings_id"] == ["Bambu PETG HF @BBL P2S 0.4 nozzle", "Bambu PLA Basic @BBL P2S"],
      f"names aren't regular: looked up among the presets for the P2S 0.4 -> {s['filament_settings_id']}")
check(s["print_settings_id"] == "0.20mm Standard @BBL P2S", "the same process name for the P2S when there is one")

print("== refused, nothing written")
for what, data, msg in [
        ("a filament with no P2S preset", project(fils=("Overture PLA",)), "Overture PLA"),
        ("a printer Studio doesn't convert from", project(printer=H2D, process="0.20mm Standard @BBL H2D"), "doesn't convert"),
        ("already for the P2S", project(printer=P2S), "already"),
        ("not a project", b"PK\x05\x06" + b"\0" * 18, "project settings")]:
    path = write("bad.3mf", data)
    try:
        convert_3mf.convert(path, P2S, str(ROOT))
        check(False, f"refused: {what}")
    except ValueError as err:
        check(msg in str(err) and Path(path).read_bytes() == data, f"refused: {what} -> {err}")
try:
    convert_3mf.convert(write("bad.3mf", project()), "Bambu Lab P9X 0.4 nozzle", str(ROOT))
    check(False, "refused: a printer this Studio doesn't know")
except ValueError as err:
    check("doesn't convert" in str(err) or "no 'Bambu Lab P9X" in str(err), f"refused: a printer this Studio doesn't know -> {err}")

print()
print("all passed" if not FAILS else f"{len(FAILS)} FAILED")
sys.exit(1 if FAILS else 0)
