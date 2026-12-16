"""Print files on Home Assistant's share (2.10): the app reads them itself.

Every .3mf that can be printed from the page lives under /share: first the
print folder (option `print_folder`, default "print_jobs"; Claude sessions
publish queued files there with pshare), then the downloads folder files.py
offers ("printer_files", mirrored from a PC). The app writes only three folders
of the print folder itself: makerworld/<profile> (2.11: downloaded MakerWorld
profiles, one file per plate), .colors (an item's copy with the colours picked
on the page, made when a bridge takes the print) and uploads/<id> (2.13: files
sent from the page, uploads.py; never matched by name).
A file is named by its path relative to /share with forward slashes
("print_jobs/cube.3mf"): the same name for every print bridge, which maps it to
its own mount of the share (\\\\<ha>\\share on Windows, /Volumes/share on a Mac),
and later for the app itself when it prints in LAN mode.

Used for
- "Re-print" on a history entry (a .3mf with the job's name),
- what a queued file is (plates, time, grams, colours of plate 1),
- refusing ▶ for a file with several plates (the bridge prints plate 1 only),
- the queue's previews (plate_1.png, and top_1.png: Studio's straight-down
  view, turned 90° on the page it matches the printer camera).

Previews are kept in MariaDB kv "print_thumbs" (path -> mtime, picture, top view),
so a restart doesn't read them again. Paths never reach viewers (only file names).
"""

import os
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PurePosixPath

from mwfiles import project_filaments

MAX_FILES = 5000
SKIP_DIRS = {"__pycache__", ".git", "node_modules"}
PLATE_PNG = re.compile(r"^Metadata/plate_(\d+)\.png$")
MAX_PNG = 3_000_000


def norm(name: str) -> str:
    """Same rule as files.py: case, spaces, dashes, underscores and dots ignored."""
    t = re.sub(r"\.(gcode\.)?3mf$", "", (name or "").strip().lower())
    return re.sub(r"[\s_\-.]+", "", t)


def is_share_path(path: str | None) -> bool:
    """A path relative to the share ("print_jobs/a.3mf"), not a computer's own
    ("E:\\...", "/Users/..."), without "..": what queue items may name."""
    p = (path or "").strip()
    if not p or p.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", p) or "\\" in p:
        return False
    return ".." not in PurePosixPath(p).parts and p.lower().endswith(".3mf")


def read_3mf(path) -> dict:
    """Plate count and, when the file is sliced, plate 1's time, grams and filaments."""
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
                fils = []
                for f in plate.iter("filament"):
                    color = str(f.get("color") or "")
                    try:
                        grams = round(float(f.get("used_g") or 0), 2) or None
                    except ValueError:
                        grams = None
                    try:
                        fid = int(f.get("id"))
                    except (TypeError, ValueError):
                        fid = None
                    fils.append({"id": fid, "color": color[:9] if re.fullmatch(r"#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", color) else None,
                                 "type": str(f.get("type") or "")[:20] or None, "grams": grams})
                if fils:
                    info["filaments"] = fils[:16]
        if not info.get("filaments") and len(plates) <= 1 and "Metadata/project_settings.config" in names:
            # Not sliced (a MakerWorld project, 2.11): the filaments its objects use, from the
            # objects' extruders; painted objects can use any of them, so then all.
            fils = project_filaments(z)
            used = None
            if "Metadata/model_settings.config" in names and not _painted(z, names):
                root = ET.fromstring(z.read("Metadata/model_settings.config"))
                used = {int(m.get("value")) for m in root.iter("metadata")
                        if m.get("key") == "extruder" and str(m.get("value") or "").isdigit()}
            fils = [f for f in fils if not used or f["id"] in used]
            if fils:
                info["filaments"] = fils[:16]
    return {k: v for k, v in info.items() if v}


def _painted(z: zipfile.ZipFile, names: list[str]) -> bool:
    """Whether any object carries colour painting (then any filament may be used)."""
    for n in names:
        if n.startswith("3D/") and n.endswith(".model"):
            with z.open(n) as f:
                tail = b""
                while chunk := f.read(1 << 20):
                    if b"paint_color" in tail + chunk or b"mmu_segmentation" in tail + chunk:
                        return True
                    tail = chunk[-20:]
    return False


def read_previews(path) -> tuple[bytes | None, bytes | None]:
    """(plate_1.png or another plate 1 picture, top_1.png) of a .3mf; None when missing or too large."""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())

        def get(name):
            if name not in names:
                return None
            data = z.read(name)
            return data if len(data) <= MAX_PNG else None
        pic = next((d for d in map(get, ("Metadata/plate_1.png", "Metadata/top_1.png", "Metadata/plate_1_small.png")) if d), None)
        return pic, get("Metadata/top_1.png")


class PrintFiles:
    def __init__(self, db, root: Path | str = "/share", folders=("print_jobs", "printer_files"), by_path_only=()):
        """by_path_only: folders whose files are only used by the queue item that names them,
        never found by a print's name (files sent from the page, 2.13, uploads.py)."""
        self.db = db
        self.by_path_only = tuple(f.strip("/") + "/" for f in by_path_only)
        self.root = Path(root)
        self.folders = [f.strip("/\\") for f in folders if f and f.strip("/\\")]
        self.files: list[dict] = []
        self.at: int | None = None
        self._cache: dict[str, tuple] = {}                     # path -> ((mtime, size), info)
        self.thumbs: dict = db.kv_get("print_thumbs") or {}    # path -> {"mtime", "thumb", "top"}
        self.failed: dict[str, float] = {}                     # path -> when its previews couldn't be read
        self._index()

    # ------------------------------------------------ the list
    def local(self, path: str | None) -> Path | None:
        """The file on the app's own /share, or None for anything that isn't a share path."""
        if not is_share_path(path):
            return None
        return self.root.joinpath(*PurePosixPath(path).parts)

    def scan(self) -> int:
        """Every .3mf under the folders, folders in order and shallow files first,
        so a ready job in the print folder wins over a download of the same name."""
        found = []
        for n, folder in enumerate(self.folders):
            base = self.root / folder
            if not base.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
                rel_dir = Path(dirpath).relative_to(self.root).as_posix()
                depth = rel_dir.count("/")
                for f in sorted(filenames):
                    if f.lower().endswith(".3mf") and not f.startswith("."):
                        found.append((n, depth, f"{rel_dir}/{f}"))
        found.sort()
        out, cache = [], {}
        for _, _, rel in found[:MAX_FILES]:
            try:
                st = (self.root / rel).stat()
            except OSError:
                continue
            key = (int(st.st_mtime), st.st_size)
            hit = self._cache.get(rel)
            if hit and hit[0] == key:
                info = hit[1]
            else:
                try:
                    info = read_3mf(self.root / rel)
                except (OSError, zipfile.BadZipFile, ET.ParseError, KeyError, ValueError):
                    info = {}
            cache[rel] = (key, info)
            name = rel.rsplit("/", 1)[-1]
            out.append({"path": rel, "name": name, "key": norm(name), "size": st.st_size, "mtime": int(st.st_mtime), **info})
        self._cache, self.files, self.at = cache, out, int(time.time())
        self._index()
        # A changed or removed file gets new previews when it is needed again.
        stale = [p for p, t in self.thumbs.items() if p not in self.by_path or self.by_path[p].get("mtime") != t.get("mtime")]
        for p in stale:
            self.thumbs.pop(p, None)
        if stale:
            self.db.kv_set("print_thumbs", self.thumbs)
        return len(out)

    def _index(self):
        self.by_key: dict[str, dict] = {}
        self.by_path: dict[str, dict] = {}
        for f in self.files:
            self.by_path[f["path"]] = f
            if f["key"] and f["key"] not in self.by_key and not f["path"].startswith(self.by_path_only):
                self.by_key[f["key"]] = f

    def match(self, title: str) -> dict | None:
        key = norm(title)
        if not key:
            return None
        if key in self.by_key:
            return self.by_key[key]
        # Studio names some jobs "<file>_<plate name>": "refill_spool_p1_refill_spool_p1",
        # "box_plate_2". Try the file part.
        half = len(key) // 2
        if len(key) % 2 == 0 and key[:half] == key[half:] and key[:half] in self.by_key:
            return self.by_key[key[:half]]
        stripped = re.sub(r"plate\d+$", "", key)
        return self.by_key.get(stripped) if stripped and stripped != key else None

    def info(self, path: str | None) -> dict | None:
        return self.by_path.get(path) if path else None

    def exists(self, path: str | None) -> bool:
        p = self.local(path)
        return bool(p and p.is_file())

    # ------------------------------------------------ previews
    def thumb(self, path: str | None) -> str | None:
        t = self.thumbs.get(path or "")
        return t.get("thumb") if t else None

    def top(self, path: str | None) -> str | None:
        """The file's top view (top_1.png), None when unknown or the file has none."""
        t = self.thumbs.get(path or "")
        return (t.get("top") or None) if t else None

    def set_thumb(self, path: str, name: str | None, top: str | None):
        """top: the top view's name; "" = the file has none."""
        f = self.info(path)
        self.thumbs[path] = {"mtime": f.get("mtime") if f else None, "thumb": name, "top": top or ""}
        self.db.kv_set("print_thumbs", self.thumbs)

    def wanted(self, paths: list[str]) -> list[str]:
        """Which of these share files still need their previews read."""
        now, out = time.time(), []
        for p in paths:
            if is_share_path(p) and p not in out and p not in self.thumbs and now - self.failed.get(p, 0) > 30 * 60:
                out.append(p)
        return out

    def previews(self, path: str) -> tuple[bytes | None, bytes | None]:
        p = self.local(path)
        if not p:
            raise FileNotFoundError("not a share path")
        return read_previews(p)

    @staticmethod
    def public(f: dict | None) -> dict | None:
        """What viewers may see of a file: no folder."""
        if not f:
            return None
        return {k: f[k] for k in ("name", "plates", "prediction", "weight", "filaments") if f.get(k) is not None}
