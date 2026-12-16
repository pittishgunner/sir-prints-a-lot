"""Print files sent to the queue from the page (2.13): a Bambu Studio project
(.3mf) someone with the permission `queue.upload` picks in Up next.

A file from outside is not trusted like one a Claude session publishes over the
LAN: a print bridge opens it in Bambu Studio on somebody's computer and the
printer runs what it slices. So:
  - inspect() takes only a Studio project of a sane size, without odd member
    names, and refuses post-processing scripts (Studio would run them as
    programs on the bridge's computer);
  - store() writes the project again, without any G-code that came inside (the
    bridge slices it itself), one file per plate (mwfiles.split);
  - the queue items are `held` (stores.Queue) until someone who may print says
    OK on the page: no ▶, no auto-start, no re-print by name (printfiles.py).

Files: <print_folder>/uploads/<upload id>/<name>.3mf, named by the server.
Pure file work, no network: tests/test_uploads.py.
"""

import json
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import mwfiles

MAX_BYTES = 95_000_000            # Cloudflare passes at most 100 MB per request
MAX_UNPACKED = 700_000_000
MAX_CONFIG = 20_000_000           # settings files are some KB
MAX_MEMBERS = 3000
MAX_PLATES = 24
MAX_WAITING = 10                  # uploads of one person waiting for an OK
MIN_FREE = 2_000_000_000          # keep this much free on Home Assistant's disk
# Slice results: never taken from outside (what bridge/convert_3mf.py drops too).
SLICED = re.compile(r"^Metadata/(?:plate_\d+\.gcode(?:\.md5)?|slice_info\.config|_rels/model_settings\.config\.rels)$", re.I)
WINDOWS_NAMES = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.I)


class Refused(ValueError):
    """The file can't be taken; the text is for the person who sent it."""


def safe_stem(name: str | None) -> str:
    """A file name every computer and the printer can live with ("Reducție 1/2.3mf" -> "Reductie_1_2")."""
    stem = re.sub(r"(\.gcode)?\.3mf$", "", str(name or "").strip(), flags=re.I)
    stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^A-Za-z0-9 ()+-]+", "_", stem)
    stem = re.sub(r"_{2,}", "_", stem).strip(" _-")[:80].strip(" _-")
    return "upload" if not stem or WINDOWS_NAMES.match(stem) else stem


def _says_post_process(raw: bytes) -> bool:
    """Whether a settings file (JSON, XML or old "key = value") names a post-processing script."""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict):
        def full(v) -> bool:
            return any(full(x) for x in v) if isinstance(v, list) else bool(str(v if v is not None else "").strip())

        def walk(v) -> bool:
            if isinstance(v, dict):
                return any((str(k).lower() == "post_process" and full(x)) or walk(x) for k, x in v.items())
            return isinstance(v, list) and any(walk(x) for x in v)
        return walk(data)
    if b"post_process" in raw.lower():
        return True
    try:
        return any("post_process" in str(v).lower() for e in ET.fromstring(raw).iter() for v in e.attrib.values())
    except ET.ParseError:
        return False


def _first(v):
    return v[0] if isinstance(v, list) and v else v if not isinstance(v, list) else None


def inspect(path) -> dict:
    """Checks the file (Refused with the reason) and says what it was made for:
    {plates: [{index, name}], printer, nozzle, flow, bed, gcode: [changed G-code settings]}."""
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError):
        raise Refused("this isn't a .3mf file (or it arrived damaged)") from None
    with z:
        infos = z.infolist()
        names = [i.filename for i in infos]
        if len(infos) > MAX_MEMBERS or sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise Refused("the project is too large")
        if any(i.flag_bits & 1 for i in infos):
            raise Refused("the file is encrypted")
        # ZipFile turns "\" into "/" on Windows only; Studio looks names up without regard to case.
        if len({n.lower() for n in names}) != len(names) or any(
                n.startswith("/") or "\\" in n or ":" in n or ".." in n.split("/") or any(ord(c) < 32 for c in n) for n in names):
            raise Refused("the file has unusual contents; save it again from Bambu Studio")
        missing = [n for n in (mwfiles.MODEL, mwfiles.SETTINGS, mwfiles.PROJECT) if n not in names]
        if missing:
            if any(n.lower().endswith(".gcode") for n in names) or mwfiles.PROJECT not in names:
                raise Refused("it isn't a Bambu Studio project: use File > Save Project as, not the exported sliced file or a plain 3MF")
            raise Refused("the project is incomplete; save it again from Bambu Studio")
        try:
            for i in infos:
                low = i.filename.lower()
                if low.startswith("3d/") or low.endswith((".png", ".jpg", ".jpeg", ".webp", ".gcode", ".md5", ".model")):
                    continue
                if i.file_size > MAX_CONFIG:
                    raise Refused("the file has unusual contents; save it again from Bambu Studio")
                raw = z.read(i)
                if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
                    raise Refused("the file has unusual contents; save it again from Bambu Studio")
                if _says_post_process(raw):
                    raise Refused("it runs a post-processing script (Bambu Studio: Others > Post-processing scripts); remove it and save again")
            settings = ET.fromstring(z.read(mwfiles.SETTINGS))
            ps = json.loads(z.read(mwfiles.PROJECT))
            if not isinstance(ps, dict):
                raise ValueError("settings")
        except Refused:
            raise
        except (ValueError, KeyError, ET.ParseError, zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError):
            raise Refused("the project can't be read; save it again from Bambu Studio") from None
        except Exception as err:  # noqa: BLE001 (zlib.error and friends: a damaged file)
            raise Refused(f"the project can't be read ({type(err).__name__})") from None
    plates = []
    for p in settings.findall("plate"):
        objs = [mwfiles._meta(mi, "object_id") for mi in p.findall("model_instance")]
        num = mwfiles._meta(p, "plater_id") or ""
        if num.isdigit() and any(objs):
            plates.append({"index": int(num), "name": (mwfiles._meta(p, "plater_name") or "").strip()})
    plates.sort(key=lambda p: p["index"])
    if not plates:
        raise Refused("the project has no plate with something on it")
    if len(plates) > MAX_PLATES:
        raise Refused(f"the project has {len(plates)} plates; at most {MAX_PLATES}")
    try:
        nozzle = float(_first(ps.get("nozzle_diameter")))
        nozzle = nozzle if 0.1 <= nozzle <= 2 else None          # (also drops NaN)
    except (TypeError, ValueError):
        nozzle = None
    changed = {k.strip() for part in ps.get("different_settings_to_system") or [] for k in str(part).split(";")}
    flow = str(_first(ps.get("nozzle_volume_type")) or "").strip().lower().replace(" ", "_")
    return {"plates": plates, "all_plates": len(settings.findall("plate")),
            "printer": str(ps.get("printer_model") or "").strip()[:60] or None, "nozzle": nozzle,
            "flow": flow if flow in ("standard", "high_flow") else None,
            "bed": str(ps.get("curr_bed_type") or "").strip()[:40] or None,
            "gcode": sorted(k for k in changed if re.fullmatch(r"[a-z_]*gcode", k))[:8]}


def slice_results(path) -> dict[int, dict]:
    """{plate: {prediction, weight, filaments}} of a project that was saved sliced: only an
    estimate for the row, as the bridge slices again."""
    out = {}
    try:
        with zipfile.ZipFile(path) as z:
            root = ET.fromstring(z.read("Metadata/slice_info.config"))
        for p in root.iter("plate"):
            meta = {m.get("key"): m.get("value") for m in p.iter("metadata")}
            fils = []
            for f in p.iter("filament"):
                color, used = str(f.get("color") or ""), float(f.get("used_g") or 0)
                fils.append({"id": int(f.get("id")), "color": color[:7] if re.match(r"^#[0-9A-Fa-f]{6}", color) else None,
                             "type": str(f.get("type") or "")[:20] or None, "grams": round(used, 2) if 0 < used < 20000 else None})
            sec, g = int(float(meta.get("prediction") or 0)), round(float(meta.get("weight") or 0), 2)
            if 0 < sec <= 14 * 86400 and 0 <= g < 20000:
                out[int(meta["index"])] = {"prediction": sec, "weight": g or None, "filaments": fils[:16]}
    except (KeyError, ValueError, TypeError, OverflowError, ET.ParseError, zipfile.BadZipFile, OSError):
        return {}
    return out


def without_gcode(src, dst):
    """The project without slice results; everything else as it is."""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            if SLICED.match(info.filename) or info.filename.lower().endswith(".gcode"):
                continue
            if info.filename == mwfiles.SETTINGS:
                root = ET.fromstring(zin.read(info))
                for p in root.findall("plate"):
                    mwfiles._set_meta(p, "gcode_file", "")
                zout.writestr(info.filename, '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode"))
                continue
            zi = zipfile.ZipInfo(info.filename, info.date_time)
            zi.compress_type = zipfile.ZIP_DEFLATED
            with zin.open(info) as f, zout.open(zi, "w") as o:
                while chunk := f.read(1 << 20):
                    o.write(chunk)


def store(tmp: Path, share: Path, rel_dir: str, name: str, info: dict) -> dict[int, str]:
    """{plate: share path}: the checked upload `tmp` as single-plate files in rel_dir.
    `tmp` is removed. Refused when a plate can't be taken out of the project."""
    base = share.joinpath(*rel_dir.split("/"))
    stem = safe_stem(name)
    clean = base / ".clean.part"
    out: dict[int, str] = {}
    try:
        without_gcode(tmp, clean)
        tmp.unlink(missing_ok=True)
        if info["all_plates"] == 1:
            os.replace(clean, base / f"{stem}.3mf")
            return {info["plates"][0]["index"]: f"{rel_dir}/{stem}.3mf"}
        data = clean.read_bytes()
        for p in info["plates"]:
            label = safe_stem(p["name"]) if p["name"] else ""
            fname = f"{stem}_{p['index']:02d}{'_' + label[:40] if label and label != 'upload' else ''}.3mf"
            part = base / f".{fname}.part"
            part.write_bytes(mwfiles.split(data, p["index"]))
            os.replace(part, base / fname)
            out[p["index"]] = f"{rel_dir}/{fname}"
        return out
    except (ValueError, KeyError, ET.ParseError, zipfile.BadZipFile) as err:
        raise Refused(f"its plates can't be taken apart ({str(err)[:100]}); send one plate per file") from None
    finally:
        tmp.unlink(missing_ok=True)
        clean.unlink(missing_ok=True)
