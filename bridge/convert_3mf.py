"""A Studio project made for another Bambu printer, made printable on this one
(print bridge 1.6.6, app 2.11.2).

Bambu Studio refuses to send a project made for, say, a P1S to a P2S. Studio's
preset of each printer lists the printers its projects may move to
(`upward_compatible_machine`, also saved in the project as its Studio knew it);
for one of those, this does what switching the printer in Studio does:

- the printer becomes the target's system preset (Studio fills in its own
  values: start/end G-code, limits, clearances);
- each filament becomes the target's system preset of the same filament
  ("Bambu PETG HF @BBL X1C" -> "Bambu PETG HF @BBL P2S 0.4 nozzle"), looked up
  in this computer's Studio profiles (the names aren't regular, and a name
  Studio doesn't know stops it with a "customized preset" question);
- the process becomes the target's preset of the same name, else its default,
  with every setting of the project marked as changed, so Studio keeps the
  designer's values (layer height, supports, infill...) instead of the preset's;
- slice results are dropped (the bridge slices again).

Tested in Studio 02.09 (dry runs, P1S -> P2S): sliced like the original
(supports, time, grams) and Studio enabled Send. Pure file work: no Studio
process, so it runs the same on a Mac.
"""
import json
import os
import re
import sys
import tempfile
import zipfile

SETTINGS = "Metadata/project_settings.config"


def profiles_dir(studio_exe: str) -> str:
    """Studio's Bambu Lab system presets next to its program."""
    if sys.platform == "darwin":     # .../BambuStudio.app/Contents/MacOS/BambuStudio
        return os.path.join(os.path.dirname(os.path.dirname(studio_exe)), "Resources", "profiles", "BBL")
    return os.path.join(os.path.dirname(studio_exe), "resources", "profiles", "BBL")


class Presets:
    """Studio's system presets of one kind (machine / process / filament), by name."""

    def __init__(self, root: str, kind: str):
        self.by_name: dict[str, dict] = {}
        folder = os.path.join(root, kind)
        for f in os.listdir(folder):
            if not f.endswith(".json"):
                continue
            try:
                with open(os.path.join(folder, f), encoding="utf-8") as fh:
                    d = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(d, dict) and d.get("name"):
                self.by_name[d["name"]] = d

    def value(self, name: str, key: str):
        """A setting of a preset, following `inherits`."""
        seen = set()
        while name and name not in seen:
            seen.add(name)
            d = self.by_name.get(name) or {}
            if key in d:
                return d[key]
            name = d.get("inherits")
        return None

    def usable(self, name: str, printer: str) -> bool:
        d = self.by_name.get(name) or {}
        return d.get("instantiation") == "true" and printer in (self.value(name, "compatible_printers") or [])


def _base(name: str) -> str:
    return re.sub(r"\s*@BBL\b.*$", "", str(name or "")).strip()


def plan(settings: dict, target: str, root: str) -> dict:
    """The new preset names for `settings` (a project's project_settings) on
    the printer preset `target` ("Bambu Lab P2S 0.4 nozzle"). ValueError when
    the project can't move there or Studio has no matching preset."""
    if target == settings.get("printer_settings_id"):
        raise ValueError(f"it is already made for the {target}")
    machines, processes, filaments = (Presets(root, k) for k in ("machine", "process", "filament"))
    # The project's list is what its Studio knew when it was saved (Studio 02.00 knew no P2S);
    # this Studio's preset of the project's printer has the current one.
    allowed = set(settings.get("upward_compatible_machine") or []) \
        | set(machines.value(settings.get("printer_settings_id") or "", "upward_compatible_machine") or [])
    if target not in allowed:
        raise ValueError(f"Bambu Studio doesn't convert a {settings.get('printer_model') or 'project'} project "
                         f"for the {target}")
    if (machines.by_name.get(target) or {}).get("instantiation") != "true":
        raise ValueError(f"this Bambu Studio has no '{target}' printer preset (update Studio)")
    model = machines.value(target, "printer_model") or ""
    default = machines.value(target, "default_print_profile") or ""
    suffix = default[len(_base(default)):].strip()        # "@BBL P2S"
    process = f"{_base(settings.get('print_settings_id'))} {suffix}".strip()
    if not processes.usable(process, target):
        process = default
    if not processes.usable(process, target):
        raise ValueError(f"this Bambu Studio has no process preset for the {target}")
    fils = []
    for name in settings.get("filament_settings_id") or []:
        base = _base(name)
        cands = sorted((n for n in filaments.by_name if _base(n) == base and filaments.usable(n, target)),
                       key=lambda n: (n != f"{base} {suffix}", len(n)))
        if not cands:
            raise ValueError(f"Bambu Studio has no {model.replace('Bambu Lab ', '') or target} preset "
                             f"of the filament '{name}'")
        fils.append(cands[0])
    return {"printer_settings_id": target, "printer_model": model, "print_settings_id": process,
            "filament_settings_id": fils, "from": settings.get("printer_model") or "?"}


def convert(path: str, target: str, root: str) -> str:
    """Rewrites the project at `path` in place for `target`; returns the printer
    it was made for. ValueError (nothing written) when it can't."""
    with zipfile.ZipFile(path) as z:
        try:
            settings = json.loads(z.read(SETTINGS))
        except KeyError:
            raise ValueError("not a Bambu Studio project (no project settings)") from None
        p = plan(settings, target, root)
        settings.update({k: p[k] for k in ("printer_settings_id", "printer_model", "print_settings_id",
                                            "filament_settings_id")})
        settings["print_compatible_printers"] = [target]
        diff = settings.get("different_settings_to_system")
        rest = len(diff) - 1 if isinstance(diff, list) and len(diff) > 1 else 2
        settings["different_settings_to_system"] = [";".join(sorted(settings))] + [""] * rest
        fd, tmp = tempfile.mkstemp(suffix=".3mf", dir=os.path.dirname(os.path.abspath(path)))
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as out:
                for info in z.infolist():
                    if re.fullmatch(r"Metadata/plate_\d+\.gcode(\.md5)?", info.filename) \
                            or info.filename == "Metadata/slice_info.config":
                        continue
                    data = z.read(info.filename)
                    if info.filename == SETTINGS:
                        data = json.dumps(settings, indent=4, ensure_ascii=False).encode("utf-8")
                    out.writestr(info, data)
        except BaseException:
            os.remove(tmp)
            raise
    os.replace(tmp, path)
    return p["from"]
