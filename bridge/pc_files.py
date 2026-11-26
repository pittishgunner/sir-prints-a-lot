"""The .3mf files on this PC, for Printer Share (bridge 1.2).

The app in Home Assistant can't see this PC's folders, so the bridge sends it
the list (POST /api/bridge/files, every 10 min): path, plate count and, when
the file is sliced, plate 1's time, grams and filaments. The app uses it for
"Re-print" on a history entry (a .3mf with the job's name) and for the queue's
details. Previews (plate_1.png inside the .3mf) are sent only when the app asks
for one (want_thumbs in /api/bridge/next).

Run it alone to see what would be sent:  python pc_files.py
"""

import base64
import os
import re
import xml.etree.ElementTree as ET
import zipfile

SKIP_DIRS = {"__pycache__", ".git", "node_modules"}
MAX_FILES = 3000
PLATE_PNG = re.compile(r"^Metadata/plate_(\d+)\.png$")

_cache: dict[str, tuple] = {}    # path -> ((mtime, size), info)


def _read(path: str) -> dict:
    info: dict = {}
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        plates = sorted({int(m.group(1)) for m in map(PLATE_PNG.match, names) if m})
        info["plates"] = len(plates) or None
        if "Metadata/slice_info.config" in names:
            root = ET.fromstring(z.read("Metadata/slice_info.config"))
            plate = next(iter(root.iter("plate")), None)
            if plate is not None:
                meta = {m.get("key"): m.get("value") for m in plate.iter("metadata")}
                try:
                    info["prediction"] = int(float(meta.get("prediction") or 0)) or None
                    info["weight"] = round(float(meta.get("weight") or 0), 2) or None
                except ValueError:
                    pass
                info["filaments"] = [{"color": f.get("color"), "type": f.get("type"),
                                      "grams": float(f.get("used_g") or 0) or None}
                                     for f in plate.iter("filament")][:16]
    return {k: v for k, v in info.items() if v}


def scan(roots: list[str]) -> list[dict]:
    """Every .3mf under the roots, roots in order and shallow files first, so a
    ready job in print_jobs wins over a project or original of the same name."""
    found = []
    for n, root in enumerate(roots):
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            depth = os.path.relpath(dirpath, root).count(os.sep) + (dirpath != root)
            for f in filenames:
                if f.lower().endswith(".3mf"):
                    found.append((n, depth, os.path.join(dirpath, f)))
    found.sort()
    out = []
    for _, _, path in found[:MAX_FILES]:
        try:
            st = os.stat(path)
        except OSError:
            continue
        key = (int(st.st_mtime), st.st_size)
        hit = _cache.get(path)
        if hit and hit[0] == key:
            info = hit[1]
        else:
            try:
                info = _read(path)
            except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError, ValueError):
                info = {}
            _cache[path] = (key, info)
        out.append({"path": path, "size": st.st_size, "mtime": int(st.st_mtime), **info})
    return out


def preview(path: str) -> str:
    """plate_1.png of a .3mf, base64. Raises when there is none."""
    if not path.lower().endswith(".3mf") or not os.path.isfile(path):
        raise FileNotFoundError("file not found on the PC")
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        for name in ("Metadata/plate_1.png", "Metadata/top_1.png", "Metadata/plate_1_small.png"):
            if name in names:
                data = z.read(name)
                if len(data) > 3_000_000:
                    raise ValueError("preview too large")
                return base64.b64encode(data).decode()
    raise FileNotFoundError("no preview inside the file")


def top_view(path: str) -> str | None:
    """top_1.png of a .3mf (Studio's straight-down view of plate 1), base64; None when there is none.
    The page turns it 90° to match the printer camera; plate_1.png is drawn from another corner."""
    if not path.lower().endswith(".3mf") or not os.path.isfile(path):
        return None
    with zipfile.ZipFile(path) as z:
        if "Metadata/top_1.png" not in z.namelist():
            return None
        data = z.read("Metadata/top_1.png")
    return base64.b64encode(data).decode() if len(data) <= 3_000_000 else None


if __name__ == "__main__":
    import json
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    files = scan(sys.argv[1:] or ["."])      # python pc_files.py FOLDER...
    print(json.dumps(files[:5], indent=1, ensure_ascii=False))
    print(len(files), "files,", len(json.dumps({"files": files})), "bytes")
