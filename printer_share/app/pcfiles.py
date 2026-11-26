"""The .3mf files on the PC that runs the print bridge.

Home Assistant can't see the PC's folders (the bridge's file_roots),
so the bridge sends a list of them (POST /api/bridge/files, every 10 min):
path, plate count and, for sliced files, time / grams / filaments of plate 1.
It is used to

- find the file for "Re-print" on a history entry (same name as the job title),
- show what a queued file is (plates, time, grams, colours) next to the item,
- refuse ▶ for a file with several plates (the bridge prints plate 1 only).

Previews: the app asks the bridge for a file's plate_1.png and top_1.png
(want_thumbs in /api/bridge/next) when a queue item has a file but no
picture yet; the bridge posts them to /api/bridge/thumb. top_1.png (2.4.1)
is Studio's straight-down view: turned 90° on the page it matches the
printer camera, which plate_1.png (drawn from another corner) can't. Kept in MariaDB kv ("pc_files", "pc_thumbs"),
so a restart doesn't forget them. Paths never reach viewers (only file names).
"""

import re
import time

MAX_FILES = 5000


def norm(name: str) -> str:
    """Same rule as files.py: case, spaces, dashes, underscores and dots ignored."""
    t = re.sub(r"\.(gcode\.)?3mf$", "", (name or "").strip().lower())
    return re.sub(r"[\s_\-.]+", "", t)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _clean_file(f) -> dict | None:
    if not isinstance(f, dict):
        return None
    path = str(f.get("path") or "").strip()[:500]
    if not path.lower().endswith(".3mf"):
        return None
    name = re.split(r"[\\/]", path)[-1]
    out = {"path": path, "name": name, "key": norm(name),
           "size": int(_num(f.get("size")) or 0), "mtime": int(_num(f.get("mtime")) or 0)}
    plates = int(_num(f.get("plates")) or 0)
    if plates > 0:
        out["plates"] = min(plates, 99)
    if _num(f.get("prediction")):
        out["prediction"] = int(_num(f.get("prediction")))
    if _num(f.get("weight")):
        out["weight"] = round(_num(f["weight"]), 2)
    fils = []
    for x in (f.get("filaments") or [])[:16]:
        if not isinstance(x, dict):
            continue
        color = str(x.get("color") or "")
        fils.append({"color": color[:7] if re.fullmatch(r"#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", color) else None,
                     "type": str(x.get("type") or "")[:20] or None,
                     "grams": round(_num(x.get("grams")), 2) if _num(x.get("grams")) else None})
    if fils:
        out["filaments"] = fils
    return out


class PcFiles:
    def __init__(self, db):
        self.db = db
        data = db.kv_get("pc_files") or {}
        self.files: list[dict] = data.get("files") or []
        self.at = data.get("at")
        self.thumbs: dict = db.kv_get("pc_thumbs") or {}   # path -> {"mtime", "thumb"}
        self.failed: dict[str, float] = {}                   # path -> when the bridge couldn't read it
        self._index()

    def _index(self):
        self.by_key: dict[str, dict] = {}
        self.by_path: dict[str, dict] = {}
        # The bridge lists print_jobs first: a ready single-plate job wins
        # over a project of the same name.
        for f in self.files:
            self.by_path[f["path"].lower()] = f
            if f["key"] and f["key"] not in self.by_key:
                self.by_key[f["key"]] = f

    def update(self, files: list) -> int:
        clean = [c for c in (_clean_file(f) for f in (files or [])[:MAX_FILES]) if c]
        self.files, self.at = clean, int(time.time())
        self._index()
        self.db.kv_set("pc_files", {"at": self.at, "files": clean})
        # A changed file gets a new preview next time it is asked for.
        stale = [p for p, t in self.thumbs.items() if p.lower() in self.by_path
                 and self.by_path[p.lower()].get("mtime") != t.get("mtime")]
        for p in stale:
            self.thumbs.pop(p, None)
        if stale:
            self.db.kv_set("pc_thumbs", self.thumbs)
        self.failed.clear()
        return len(clean)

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
        return self.by_path.get((path or "").lower()) if path else None

    def thumb(self, path: str | None) -> str | None:
        t = self.thumbs.get(path or "")
        return t.get("thumb") if t else None

    def top(self, path: str | None) -> str | None:
        """The file's top view (top_1.png), None when unknown or the file has none."""
        t = self.thumbs.get(path or "")
        return (t.get("top") or None) if t else None

    def set_thumb(self, path: str, name: str, top: str | None = None):
        """top: the top view's name; "" = the file has none (not asked again)."""
        f = self.info(path)
        rec = {"mtime": f.get("mtime") if f else None, "thumb": name}
        if top is not None:
            rec["top"] = top
        self.thumbs[path] = rec
        self.db.kv_set("pc_thumbs", self.thumbs)

    def mark_failed(self, path: str):
        self.failed[path] = time.time()

    def wanted(self, paths: list[str], limit: int = 3) -> list[str]:
        """Which of these files still need a preview from the bridge."""
        now, out = time.time(), []
        for p in paths:
            rec = self.thumbs.get(p or "")
            # Asked again for files previewed before 2.4.1 (no "top" key yet).
            if p and p not in out and (not rec or "top" not in rec) and now - self.failed.get(p, 0) > 30 * 60:
                out.append(p)
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def public(f: dict | None) -> dict | None:
        """What viewers may see of a file: no folder."""
        if not f:
            return None
        return {k: f[k] for k in ("name", "plates", "prediction", "weight", "filaments") if f.get(k) is not None}
