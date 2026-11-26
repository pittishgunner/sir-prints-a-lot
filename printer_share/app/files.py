"""Shared print files for Printer Share.

Serves the 3MF/STL files mirrored from the owner's PC (tools/mirror_print_files.ps1, by a
scheduled robocopy task) into Home Assistant's /share/printer_files. The app
only reads that folder (mapped read-only). What gets mirrored is decided on the
PC: downloaded MakerWorld originals and folders marked .noshare stay out.

A history entry gets a download when a shared file's name (without extension)
matches its job title, ignoring case, spaces, dashes and underscores.
"""

import re
import time
from pathlib import Path

ROOT = Path("/share/printer_files")
EXTENSIONS = {".3mf", ".stl"}
REFRESH = 60  # seconds


def norm(name: str) -> str:
    return re.sub(r"[\s_\-.]+", "", (name or "").lower())


class SharedFiles:
    def __init__(self, root: Path = ROOT):
        self.root = root
        self.at = 0.0
        self.items: list[dict] = []
        self.by_stem: dict[str, str] = {}

    def _scan(self):
        items, by_stem = [], {}
        if self.root.is_dir():
            for path in self.root.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in EXTENSIONS:
                    continue
                rel = path.relative_to(self.root).as_posix()
                stat = path.stat()
                parts = rel.split("/")
                items.append({
                    "path": rel,
                    "name": path.name,
                    "project": parts[0] if len(parts) > 1 else "",
                    "size": stat.st_size,
                    "modified": int(stat.st_mtime),
                })
                key = norm(path.stem)
                # Prefer a 3MF (a ready project) over an STL of the same name.
                if key not in by_stem or path.suffix.lower() == ".3mf":
                    by_stem[key] = rel
        items.sort(key=lambda i: (i["project"].lower(), -i["modified"]))
        self.items, self.by_stem, self.at = items, by_stem, time.time()

    def refresh(self):
        if time.time() - self.at > REFRESH:
            self._scan()

    def listing(self) -> list[dict]:
        self.refresh()
        return self.items

    def match(self, title: str) -> str | None:
        self.refresh()
        return self.by_stem.get(norm(title))

    def resolve(self, rel: str) -> Path | None:
        """The file for a download request, or None. Only files inside ROOT
        with an allowed extension; no symlink or '..' escapes."""
        try:
            path = (self.root / rel).resolve()
            root = self.root.resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if root not in path.parents or path.suffix.lower() not in EXTENSIONS or not path.is_file():
            return None
        return path
