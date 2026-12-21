"""Bambu Studio project files the app writes itself (2.11): one plate of a
multi-plate project, and a copy with other filament colours.

Plates. A project keeps every plate's objects in one scene: plate n (0-based)
sits in a grid of `cols` columns (ceil-ish sqrt of the plate count, Studio's
compute_colum_count), one bed size plus a fifth apart (256 mm bed -> 307.2 mm),
columns to the right (+x), rows towards the front (-y). Checked on a MakerWorld
3-plate project (2026-12-04): plate 2 at x+307.2, plate 3 at y-307.2.
`split()` keeps one plate's objects, moves them onto plate 1 and keeps only
what belongs to them:
  - 3D/3dmodel.model: build items (moved), top-level objects, and the object
    files their components use (3D/Objects/*.model + their rels entries);
  - Metadata/model_settings.config: those objects, that plate as plate 1, the
    assemble items;
  - Metadata/plate_<n>*.png, top_/pick_<n>.png, plate_<n>.json -> _1;
  - custom_gcode_per_layer.xml (pauses, colour changes): that plate's block;
  - files that name objects by their position in the model (1-based, the
    order of the top-level objects): layer_heights_profile.txt,
    layer_config_ranges.xml, cut_information.xml and friends, renumbered.
Anything that doesn't add up (no such plate, an object outside its plate)
raises ValueError: better no file than a wrong one.

Colours. Studio's send dialog maps each project filament to an AMS tray by
type and colour, one tray per filament while free trays are left (checked
2026-12-04 on a P2S: two filaments recoloured to the colours of A1 and A2 went
to A1 and A2, swapped too; a third filament with A1's colour went to another
tray). `recolor()` sets filament_colour (and filament_multi_colour) so each
chosen tray is the exact match.

Pure functions on bytes / paths, no network: tests/test_mwfiles.py.
"""

import io
import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

MODEL = "3D/3dmodel.model"
MODEL_RELS = "3D/_rels/3dmodel.model.rels"
SETTINGS = "Metadata/model_settings.config"
PROJECT = "Metadata/project_settings.config"
GCODE_LAYERS = "Metadata/custom_gcode_per_layer.xml"
PLATE_GAP = 1 / 5                         # Studio's LOGICAL_PART_PLATE_GAP
PLATE_FILE = re.compile(r"^Metadata/(plate|plate_no_light|top|pick)_(\d+)((?:_small)?\.(?:png|json))$")
ORDINAL_TXT = ("Metadata/layer_heights_profile.txt", "Metadata/brim_ear_points.txt",
               "Metadata/sla_support_points.txt", "Metadata/sla_drain_holes.txt")
ORDINAL_XML = ("Metadata/layer_config_ranges.xml", "Metadata/cut_information.xml")
COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
MAX_MEMBER = 400_000_000


def columns(count: int) -> int:
    """Studio's PartPlateList::compute_colum_count."""
    value = math.sqrt(count)
    r = round(value)
    return r + 1 if value > r else max(1, r)


def bed_size(project: dict) -> tuple[float, float]:
    """Width and depth of the printable area ("0x0", "256x0", "256x256", "0x256")."""
    pts = []
    for p in project.get("printable_area") or []:
        try:
            x, y = (float(v) for v in str(p).split("x"))
        except ValueError:
            continue
        pts.append((x, y))
    if len(pts) < 3:
        raise ValueError("the project has no printable area")
    return max(x for x, _ in pts) - min(x for x, _ in pts), max(y for _, y in pts) - min(y for _, y in pts)


def _plates(settings: ET.Element) -> list[ET.Element]:
    return [p for p in settings.findall("plate")]


def _meta(el: ET.Element, key: str) -> str | None:
    m = next((m for m in el.findall("metadata") if m.get("key") == key), None)
    return m.get("value") if m is not None else None


def _set_meta(el: ET.Element, key: str, value: str):
    m = next((m for m in el.findall("metadata") if m.get("key") == key), None)
    if m is not None:
        m.set("value", value)


def plate_info(data: bytes) -> list[dict]:
    """The plates of a project: [{index, name, objects}] in plate order."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        settings = ET.fromstring(z.read(SETTINGS))
    out = []
    for p in _plates(settings):
        objs = [_meta(mi, "object_id") for mi in p.findall("model_instance")]
        out.append({"index": int(_meta(p, "plater_id") or 0), "name": (_meta(p, "plater_name") or "").strip(),
                    "objects": [o for o in objs if o]})
    return sorted(out, key=lambda p: p["index"])


# Top-level objects of 3dmodel.model: <object id="N" ...> ... </object> (they hold
# <components> or a <mesh>; never another <object>).
OBJ_RE = re.compile(r'<object\b[^>]*\bid="(\d+)"[^>]*?(?:/>|>.*?</object>)', re.S)
ITEM_RE = re.compile(r'<item\b[^>]*?/>', re.S)
ATTR_RE = r'\b{}="([^"]*)"'


def _attr(tag: str, name: str) -> str | None:
    m = re.search(ATTR_RE.format(name), tag)
    return m.group(1) if m else None


def split(data: bytes, plate: int) -> bytes:
    """A copy of the project with only plate `plate` (1-based), as plate 1."""
    zin = zipfile.ZipFile(io.BytesIO(data))
    names = zin.namelist()
    for need in (MODEL, SETTINGS, PROJECT):
        if need not in names:
            raise ValueError(f"not a Bambu Studio project ({need} missing)")
    settings = ET.fromstring(zin.read(SETTINGS))
    plates = sorted(_plates(settings), key=lambda p: int(_meta(p, "plater_id") or 0))
    count = len(plates)
    target = next((p for p in plates if _meta(p, "plater_id") == str(plate)), None)
    if target is None:
        raise ValueError(f"the project has no plate {plate}")
    keep = {_meta(mi, "object_id") for mi in target.findall("model_instance")} - {None}
    if not keep:
        raise ValueError(f"plate {plate} is empty")

    project = json.loads(zin.read(PROJECT))
    width, depth = bed_size(project)
    pos = plates.index(target)
    cols = columns(count)
    dx, dy = (pos % cols) * width * (1 + PLATE_GAP), -(pos // cols) * depth * (1 + PLATE_GAP)

    model = zin.read(MODEL).decode("utf-8")
    top_ids = [m.group(1) for m in OBJ_RE.finditer(model[model.find("<resources"):model.find("</resources>")])]
    if not keep <= set(top_ids):
        raise ValueError("plate objects missing from the model")

    # Build items: only this plate's, moved onto plate 1 (checked to land on the bed).
    def item(m: re.Match) -> str:
        tag = m.group(0)
        if _attr(tag, "objectid") not in keep:
            return ""
        t = (_attr(tag, "transform") or "").split()
        if len(t) != 12:
            raise ValueError("a build item without a transform")
        x, y = float(t[9]) - dx, float(t[10]) - dy
        if not (-0.25 * width <= x <= 1.25 * width and -0.25 * depth <= y <= 1.25 * depth):
            raise ValueError(f"an object of plate {plate} isn't where plate {plate} should be")
        t[9], t[10] = f"{x:.6g}", f"{y:.6g}"
        return re.sub(ATTR_RE.format("transform"), f'transform="{" ".join(t)}"', tag, count=1)
    b0, b1 = model.find("<build"), model.find("</build>")
    if b0 < 0 or b1 < 0:
        raise ValueError("the model has no build section")
    build = ITEM_RE.sub(item, model[b0:b1])
    if not ITEM_RE.search(build):
        raise ValueError(f"plate {plate} has no build items")
    # Resources: drop the other plates' top-level objects.
    r0, r1 = model.find("<resources"), model.find("</resources>")
    resources = OBJ_RE.sub(lambda m: m.group(0) if m.group(1) in keep else "", model[r0:r1])
    model = model[:r0] + resources + model[r1:b0] + build + model[b1:]
    used_files = {p.lstrip("/") for p in re.findall(r'p:path="([^"]+)"', resources)}

    # model_settings: these objects, this plate as plate 1.
    for obj in settings.findall("object"):
        if obj.get("id") not in keep:
            settings.remove(obj)
    for p in plates:
        if p is not target:
            settings.remove(p)
    _set_meta(target, "plater_id", "1")
    for key in ("thumbnail_file", "thumbnail_no_light_file", "top_file", "pick_file"):
        v = _meta(target, key)
        if v:
            _set_meta(target, key, re.sub(rf"_{plate}(\D*)$", r"_1\1", v))
    asm = settings.find("assemble")
    if asm is not None:
        for a in list(asm):
            if a.get("object_id") not in keep:
                asm.remove(a)

    # Files that count objects 1.. in model order.
    kept_order = [i for i in top_ids if i in keep]
    renum = {str(n + 1): str(kept_order.index(i) + 1) for n, i in enumerate(top_ids) if i in keep}

    def ordinal_txt(text: str) -> str:
        out = []
        for line in text.splitlines():
            m = re.match(r"^object_id=(\d+)(.*)$", line)
            if m:
                if m.group(1) in renum:
                    out.append(f"object_id={renum[m.group(1)]}{m.group(2)}")
            elif line.strip():
                out.append(line)
        return "\n".join(out) + ("\n" if out else "")

    def ordinal_xml(text: str) -> str:
        root = ET.fromstring(text)
        for parent in list(root.iter()):
            for obj in list(parent):
                if obj.tag == "object" and obj.get("id") is not None:
                    if obj.get("id") in renum:
                        obj.set("id", renum[obj.get("id")])
                    else:
                        parent.remove(obj)
        return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode")

    def gcode_layers(text: str) -> str:
        root = ET.fromstring(text)
        for p in list(root.findall("plate")):
            info = p.find("plate_info")
            if info is not None and info.get("id") == str(plate):
                info.set("id", "1")
            else:
                root.remove(p)
        return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode")

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            name = info.filename
            if info.file_size > MAX_MEMBER:
                raise ValueError("a file inside the project is too large")
            if name.startswith("3D/Objects/") and name.endswith(".model") and name not in used_files:
                continue
            m = PLATE_FILE.match(name)
            if m:
                if m.group(2) != str(plate):
                    continue
                name = f"Metadata/{m.group(1)}_1{m.group(3)}"
            data_ = zin.read(info.filename)
            if info.filename == MODEL:
                data_ = model.encode("utf-8")
            elif info.filename == SETTINGS:
                data_ = ('<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(settings, encoding="unicode")).encode("utf-8")
            elif info.filename == MODEL_RELS:
                text = data_.decode("utf-8")
                data_ = re.sub(r'\s*<Relationship\b[^>]*Target="/?(3D/Objects/[^"]+)"[^>]*/>',
                               lambda r: r.group(0) if r.group(1) in used_files else "", text).encode("utf-8")
            elif info.filename == GCODE_LAYERS:
                data_ = gcode_layers(data_.decode("utf-8")).encode("utf-8")
            elif info.filename in ORDINAL_TXT:
                data_ = ordinal_txt(data_.decode("utf-8")).encode("utf-8")
            elif info.filename in ORDINAL_XML:
                data_ = ordinal_xml(data_.decode("utf-8")).encode("utf-8")
            elif info.filename == "Metadata/filament_sequence.json":
                data_ = _plate_keys(data_, plate)
            zi = zipfile.ZipInfo(name, date_time=info.date_time)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(zi, data_)
    return out.getvalue()


def _plate_keys(raw: bytes, plate: int) -> bytes:
    """A JSON object keyed "plate_<n>": keep that plate's entry as plate_1."""
    try:
        d = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(d, dict) or not any(re.fullmatch(r"plate_\d+", str(k)) for k in d):
        return raw
    out = {k: v for k, v in d.items() if not re.fullmatch(r"plate_\d+", str(k))}
    if f"plate_{plate}" in d:
        out["plate_1"] = d[f"plate_{plate}"]
    return json.dumps(out).encode("utf-8")


def project_filaments(data_or_zip) -> list[dict]:
    """[{id, color, type}] of the project's filaments (1-based ids)."""
    z = data_or_zip if isinstance(data_or_zip, zipfile.ZipFile) else zipfile.ZipFile(io.BytesIO(data_or_zip))
    ps = json.loads(z.read(PROJECT))
    colors, types = ps.get("filament_colour") or [], ps.get("filament_type") or []
    return [{"id": n + 1, "color": (str(c)[:7] if re.match(r"^#[0-9A-Fa-f]{6}", str(c)) else None),
             "type": str(types[n]) if n < len(types) else None} for n, c in enumerate(colors)]


_SYSTEM: dict | None = None


def system_preset(printer: str | None, filament_id: str | None) -> str | None:
    """The system filament preset Studio has for `filament_id` (an AMS tray's,
    e.g. GFL99) on the printer preset `printer` ("Bambu Lab P2S 0.4 nozzle"):
    "Generic PLA @BBL P2S". From filament_presets.json ("system",
    tools/filament_presets.py); None when unknown."""
    global _SYSTEM
    if _SYSTEM is None:
        try:
            with open(Path(__file__).with_name("filament_presets.json"), encoding="utf-8") as fh:
                _SYSTEM = json.load(fh).get("system") or {}
        except (OSError, ValueError):
            _SYSTEM = {}
    return ((_SYSTEM.get(str(printer or "")) or {}).get(str(filament_id or "").strip().upper())) or None


def recolor(src, dst, colors: dict[int, str], trays: dict[int, dict] | None = None) -> dict[int, str]:
    """Copy the project `src` to `dst` (paths or file objects) with filament
    `id` (1-based) set to colour "#RRGGBB" for each entry of `colors`.
    trays = {id: {"filament_id", "type"}} of the AMS trays picked for them:
    those filaments also take the tray's system preset (filament_settings_id,
    filament_ids, filament_type), since Studio's send dialog matches a
    filament to the tray with the same filament id before the colour (2.13.3:
    a green Generic PLA pick went to the black Bambu PLA Basic tray). Returns
    {id: preset} of the filaments whose preset changed."""
    clean = {}
    for k, v in colors.items():
        if not COLOR.match(str(v)):
            raise ValueError(f"bad colour {v!r}")
        clean[int(k)] = str(v).upper()
    changed: dict[int, str] = {}
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        if PROJECT not in zin.namelist():
            raise ValueError("not a Bambu Studio project")
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == PROJECT:
                ps = json.loads(data)
                n = len(ps.get("filament_colour") or [])
                for fid in clean:
                    if not 1 <= fid <= n:
                        raise ValueError(f"the project has no filament {fid}")
                for key in ("filament_colour", "filament_multi_colour"):
                    vals = ps.get(key)
                    if isinstance(vals, list):
                        for fid, col in clean.items():
                            if fid <= len(vals):
                                vals[fid - 1] = col
                for fid, t in (trays or {}).items():
                    fid = int(fid)
                    name = system_preset(ps.get("printer_settings_id"), (t or {}).get("filament_id"))
                    names = ps.get("filament_settings_id")
                    if not name or fid not in clean or not isinstance(names, list) or fid > len(names):
                        continue
                    if names[fid - 1] != name:
                        changed[fid] = name
                    names[fid - 1] = name
                    for key, val in (("filament_ids", str(t["filament_id"]).strip().upper()),
                                     ("filament_type", t.get("type"))):
                        vals = ps.get(key)
                        if val and isinstance(vals, list) and fid <= len(vals):
                            vals[fid - 1] = val
                data = json.dumps(ps, indent=4).encode("utf-8")
            zout.writestr(info, data)
    return changed
