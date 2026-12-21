"""Regenerates printer_share/app/filament_presets.json: Bambu filament ids (the
AMS tray's filament_id, e.g. GFL99) -> the preset name Bambu shows for it
("Generic PLA"), read from the "@base" filament profiles of an installed
Bambu Studio. The app uses it to say which filament to pick on a tray (2.12.1).
"system" = each printer preset's system filament preset per filament id
("Bambu Lab P2S 0.4 nozzle" -> GFL99 -> "Generic PLA @BBL P2S"; the names
aren't regular): a recoloured copy takes its tray's preset (2.13.3).

    python tools/filament_presets.py ["<Studio>/resources/profiles/BBL/filament"]

Default folder: Bambu Studio's on Windows, then on a Mac.
"""
import glob
import json
import os
import sys
from pathlib import Path

DEFAULTS = [r"C:\Program Files\Bambu Studio\resources\profiles\BBL\filament",
            "/Applications/BambuStudio.app/Contents/Resources/profiles/BBL/filament"]
OUT = Path(__file__).resolve().parents[1] / "printer_share" / "app" / "filament_presets.json"


def system_presets(folder: str) -> dict[str, dict[str, str]]:
    """{printer preset: {filament id: the system filament preset made for it}}."""
    by: dict[str, dict] = {}
    for f in glob.glob(os.path.join(folder, "*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("name"):
            by[d["name"]] = d

    def value(name, key):
        seen = set()
        while name and name not in seen:
            seen.add(name)
            d = by.get(name) or {}
            if key in d:
                return d[key]
            name = d.get("inherits")
        return None
    out: dict[str, dict[str, str]] = {}
    for name, d in sorted(by.items()):
        fid = str(value(name, "filament_id") or "").strip().upper()
        if d.get("instantiation") != "true" or not fid:
            continue
        for printer in value(name, "compatible_printers") or []:
            have = out.setdefault(printer, {})
            if fid in have and have[fid] != name:
                print(f"{printer} {fid}: {have[fid]!r} and {name!r}, keeping the first", file=sys.stderr)
                continue
            have[fid] = name
    return {p: dict(sorted(m.items())) for p, m in sorted(out.items())}


def main() -> int:
    folder = sys.argv[1] if len(sys.argv) > 1 else next((d for d in DEFAULTS if os.path.isdir(d)), None)
    if not folder or not os.path.isdir(folder):
        print("No Bambu Studio filament profiles found: give the folder", file=sys.stderr)
        return 1
    names: dict[str, str] = {}
    for f in sorted(glob.glob(os.path.join(folder, "*@base.json"))):
        with open(f, encoding="utf-8") as fh:
            d = json.load(fh)
        fid = str(d.get("filament_id") or "").strip().upper()
        name = str(d.get("name") or Path(f).stem).replace(" @base", "").strip()
        if fid and name:
            if fid in names and names[fid] != name:
                print(f"{fid}: {names[fid]!r} and {name!r}, keeping the first", file=sys.stderr)
                continue
            names[fid] = name
    system = system_presets(folder)
    version = None
    try:
        with open(os.path.join(folder, "..", "..", "BBL.json"), encoding="utf-8") as fh:
            version = json.load(fh).get("version")
    except (OSError, ValueError):
        pass
    OUT.write_text(json.dumps({"_from": f"Bambu Studio profiles {version or '?'}", "presets": dict(sorted(names.items())),
                               "system": system},
                              indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{len(names)} presets, {sum(map(len, system.values()))} system presets of {len(system)} printers -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
