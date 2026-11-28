"""Run with tests/run_tests.ps1 (or alone: python tests/test_bridge_mac.py). Offline tests for the print
bridge on macOS (bridge 1.5): the parts that can run on any OS. The Mac Studio driver's send-dialog parsing,
main-window titles and backup folders; the bridge's share/token paths, the Mac driver command line, boot time;
pshare's and import_app's token / share paths. The Accessibility calls themselves need a Mac (studio_mac.py
probe). No network, no Home Assistant, no Bambu Studio."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for sub in ("bridge", "tools/pshare", "tools/import_app"):
    sys.path.insert(0, str(ROOT / sub))

import bridge  # noqa: E402
import import_app  # noqa: E402
import pshare  # noqa: E402
import studio_mac  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


# ---------------------------------------------------------------- send dialog
print("== studio_mac: the send dialog")
names = ["cube_plate", "Printer", "My P2S", "1h23m", "12.5 g", "Filament", "Timelapse", "Auto Bed Leveling", "Send"]
d = studio_mac.parse_send_dialog(names, True)
check(d == {"project": "cube_plate", "time": "1h23m", "grams": "12.5 g", "printer": "My P2S", "warnings": [],
            "send_enabled": True}, f"plain dialog -> {d}")
d = studio_mac.parse_send_dialog(["x", "Printer", "My P2S", "2d 3h 4m", "Filament type mismatch: PLA vs PETG"], False)
check(d["time"] == "2d 3h 4m" and d["warnings"] == ["Filament type mismatch: PLA vs PETG"] and d["send_enabled"] is False,
      f"warning and disabled Send -> {d['warnings']}, {d['send_enabled']}")
d = studio_mac.parse_send_dialog(["x", "Please insert the SD card", "Printer"], True)
check(d["printer"] is None and d["warnings"] == ["Please insert the SD card"],
      "case-insensitive warning words; 'Printer' as the last text has no printer after it")
d = studio_mac.parse_send_dialog(["  x  ", "", "panel", "45m", "0,8 g"], True)
check(d["project"] == "x" and d["time"] == "45m" and d["grams"] == "0,8 g", "blanks and wx 'panel' names are dropped")
check(studio_mac.parse_send_dialog([], False)["project"] is None, "empty dialog")

# ---------------------------------------------------------------- titles, backups
print("== studio_mac: main window, backups")
T = studio_mac.is_main_title
check(T("cube - BambuStudio", "other"), "'<project> - BambuStudio' like on Windows")
check(T("cube_plate.3mf", "cube_plate") and T("Cube_Plate", "cube_plate"), "a title naming the file (any case)")
check(not T("Untitled - BambuStudio", "cube") and not T("", "cube") and not T("Send print job", None),
      "never Untitled, empty or the send dialog")
check(not T("Preferences", "cube"), "another window of a new Studio is not the project")
check(T("Preferences", None), "without a stem (our own process) any titled window")
with tempfile.TemporaryDirectory() as tmp:
    for rel in ("bamboo_model/Fri_Nov_28/10_00_00#4242#1", "bamboo_model/Fri_Nov_28/10_05_00#424#1",
                "bamboo_model/Sat_Nov_29/09_00_00#4242#7"):
        os.makedirs(os.path.join(tmp, rel))
    found = sorted(os.path.basename(p) for p in studio_mac.backup_dirs(tmp, 4242))
    check(found == ["09_00_00#4242#7", "10_00_00#4242#1"], f"backup folders of pid 4242 only -> {found}")

# ---------------------------------------------------------------- bridge paths
print("== bridge: shares, token, driver command line, boot time")
saved = (bridge.IS_WIN, bridge.IS_MAC, bridge.HA_HOST, dict(bridge.LOCAL), bridge.NO_WINDOW)
try:
    bridge.NO_WINDOW = 0        # what the import computes on a Mac
    bridge.LOCAL.clear()
    bridge.IS_WIN, bridge.IS_MAC, bridge.HA_HOST = False, True, "10.0.0.5"
    check(bridge.share_path("config", "printer_share", "bridge_token.txt") ==
          os.path.join("/Volumes/config", "printer_share", "bridge_token.txt"), "Mac: the token on /Volumes/config")
    bridge.LOCAL["shares"] = {"config": "/Volumes/config-1"}
    check(bridge.share_path("config", "x").startswith("/Volumes/config-1"), "Mac: local.json shares wins")
    bridge.LOCAL.clear()
    bridge.IS_WIN, bridge.IS_MAC = True, False
    check(bridge.share_path("config", "printer_share", "bridge_token.txt") ==
          os.path.join("\\\\10.0.0.5\\config", "printer_share", "bridge_token.txt"), "Windows: the UNC path as before")
    bridge.HA_HOST = ""
    check(bridge.share_path("config", "x") == "", "Windows without ha_host: no path (the bridge says so)")

    # The Mac driver is run with the bridge's own python and the same arguments as the .ps1.
    bridge.IS_WIN, bridge.IS_MAC = False, True
    seen = {}

    class FakeProc:
        def __init__(self, args, **kw):
            seen["args"], seen["kw"] = args, kw
            self.stdout = iter(['{"step": "slicing"}\n', 'noise\n', '{"ok": true, "pid": 77}\n'])
            self.stderr = None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    real_popen = bridge.subprocess.Popen
    bridge.subprocess.Popen = FakeProc
    try:
        b = bridge.Bridge.__new__(bridge.Bridge)
        b.cfg = {**bridge.DEFAULTS, "studio_exe": "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"}
        steps = []
        res = b.studio("prepare", 30, file="/Users/me/3D/cube.3mf", on_step=steps.append)
    finally:
        bridge.subprocess.Popen = real_popen
    a = seen["args"]
    check(a[0] == sys.executable and a[1].endswith("studio_mac.py") and a[2] == "prepare", f"runs studio_mac.py -> {a[:3]}")
    check(a[a.index("--file") + 1] == "/Users/me/3D/cube.3mf" and "--studio-exe" in a and "--timeout-slice" in a,
          "passes the file, Studio and the slice timeout")
    check(seen["kw"]["creationflags"] == 0, "no Windows-only process flags on a Mac")
    check(res == {"ok": True, "pid": 77} and steps == ["slicing"], f"reads the same JSON lines -> {res}, {steps}")
finally:
    bridge.IS_WIN, bridge.IS_MAC, bridge.HA_HOST = saved[:3]
    bridge.NO_WINDOW = saved[4]
    bridge.LOCAL.clear()
    bridge.LOCAL.update(saved[3])

check(bridge.parse_boottime("{ sec = 1764320000, usec = 123456 } Fri Nov 28 10:00:00 2026") == 1764320000.0,
      "kern.boottime parsed")
check(bridge.parse_boottime("") is None and bridge.parse_boottime("garbage") is None, "unparseable boot time -> None")

# ---------------------------------------------------------------- pshare, import_app
print("== pshare / import_app paths")
real_name = os.name
try:
    os.name = "posix"
    check(pshare.token_file("10.0.0.5", {}) == os.path.join("/Volumes/config", "printer_share", "bridge_token.txt"),
          "pshare on a Mac: /Volumes/config")
    os.name = "nt"
    check(pshare.token_file("10.0.0.5", {}) == os.path.join("\\\\10.0.0.5\\config", "printer_share", "bridge_token.txt"),
          "pshare on Windows: UNC as before")
finally:
    os.name = real_name
check(pshare.token_file("h", {"token_file": "/tmp/t.txt", "shares": {"config": "/x"}}) == "/tmp/t.txt",
      "pshare: local.json token_file wins")
check(pshare.token_file("h", {"shares": {"config": "/Volumes/config-1"}}).startswith("/Volumes/config-1"),
      "pshare: local.json shares")
check(import_app.share_root("h", "config", "/mnt/ha") == Path("/mnt/ha") / "config", "import_app --mounts")
if os.name == "nt":
    check(str(import_app.share_root("10.0.0.5", "config")) == "\\\\10.0.0.5\\config\\", "import_app on Windows: UNC as before")
else:
    check(import_app.share_root("10.0.0.5", "share") == Path("/Volumes/share"), "import_app on a Mac: /Volumes/share")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
