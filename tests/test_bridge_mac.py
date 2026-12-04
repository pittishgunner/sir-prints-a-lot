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

# ---------------------------------------------------------------- the Mac's Studio (findings 2026-12-02)
print("== studio_mac: images, shortcuts, a dialog that fills in late")
img = "<NSImage 0x6000 Size={20, 20} RepProvider=<NSImageArrayRepProvider ...>>"
d = studio_mac.parse_send_dialog(["spool_tabs_test_1", img, "1h21m", "27.28 g", "Printer", img, "Textured PEI Plate",
                                  "The printer is busy with another print job.", "Filament", "Timelapse"], False)
check(d["time"] == "1h21m" and d["grams"] == "27.28 g" and not any("NSImage" in w for w in d["warnings"])
      and d["printer"] is None and d["warnings"] == ["The printer is busy with another print job."],
      f"<NSImage ...> texts dropped; the plate type after Printer is not taken for the printer -> {d}")
# The idle-printer probe (2026-12-02): the plate type's AXValue is cut off and has no "plate" in it.
d = studio_mac.parse_send_dialog(["spool_tabs_test_1", "38m51s", "5.71 g", "Printer", "Textured PEI ...", "Filament",
                                  "Multi-color with external", "Timelapse", "Auto Bed Leveling", "Flow Dynamics Calibra..."], False)
check(d["printer"] is None and d["time"] == "38m51s" and d["grams"] == "5.71 g" and d["warnings"] == [],
      f"a cut-off text after Printer is not the printer -> {d}")
real_attr = studio_mac.attr
studio_mac.attr = lambda el, n: {"AXRole": el[0], "AXDescription": el[1]}.get(n)
try:
    check(studio_mac.name_of(("AXImage", img)) == "" and studio_mac.name_of(("AXStaticText", "1h21m")) == "1h21m",
          "name_of: an image has no text")
finally:
    studio_mac.attr = real_attr

# do_prepare against a fake Studio whose toolbar Accessibility can't see.
fake_dlg = object()
state = {"asks": 0, "reads": 0}
keys = []
saved = {k: getattr(studio_mac, k) for k in ("need_trust", "launch", "main_window", "dialog_texts", "find_control",
                                            "send_dialog", "post_shortcut", "texts", "find", "out", "FIRST_ASK_S",
                                            "ASK_EVERY_S", "DIALOG_FILL_S", "wait_for")}
outs = []


def fake_post(pid, keycode, shift=False):
    keys.append((keycode, shift))
    if keycode == studio_mac.KEY_G:
        state["asks"] += 1


def fake_texts(el, depth=16):
    if el is fake_dlg:
        state["reads"] += 1
        return [] if state["reads"] < 2 else ["cube", img, "1h21m", "27.28 g", "Printer", "Filament"]
    return []


def fast_wait(probe, seconds, step_s=1.0):
    for _ in range(50):
        v = probe()
        if v:
            return v
    return None


studio_mac.need_trust = lambda: None
studio_mac.launch = lambda exe, path: 4242
studio_mac.main_window = lambda pid, stem=None: "MAIN"
studio_mac.dialog_texts = lambda pid, main: []
studio_mac.find_control = lambda pid, main, name: None
studio_mac.send_dialog = lambda pid, main: fake_dlg if state["asks"] >= 3 else None    # sliced after a while
studio_mac.post_shortcut = fake_post
studio_mac.texts = fake_texts
studio_mac.find = lambda root, name, depth=20: None
studio_mac.out = outs.append
studio_mac.FIRST_ASK_S = studio_mac.ASK_EVERY_S = 0
studio_mac.wait_for = fast_wait
real_sleep = studio_mac.time.sleep
studio_mac.time.sleep = lambda s: None
with tempfile.TemporaryDirectory() as tmp:
    f3 = os.path.join(tmp, "cube.3mf")
    open(f3, "wb").close()
    try:
        studio_mac.do_prepare(type("A", (), {"file": f3, "studio_exe": "x", "timeout_slice": 900})())
    finally:
        studio_mac.time.sleep = real_sleep
        for k, v in saved.items():
            setattr(studio_mac, k, v)
res = outs[-1] if outs else {}
check(keys[0] == (studio_mac.KEY_R, False) and keys.count((studio_mac.KEY_R, False)) == 1,
      "Cmd+R once to slice (no Accessibility button)")
check(state["asks"] == 3 and all(k == (studio_mac.KEY_G, True) for k in keys[1:]),
      f"Cmd+Shift+G asked until the dialog opened -> {state['asks']}")
check(res.get("ok") and res["details"]["time"] == "1h21m" and state["reads"] >= 2,
      f"waits for the dialog's texts (empty at first) -> {res.get('details')}")
check(res.get("details", {}).get("send_enabled") is False and not res["details"].get("printer"),
      "no readable Send / printer: the bridge will refuse (nothing sent)")

# ---------------------------------------------------------------- failure reports (1.5.1)
print("== studio_mac: what a failure reports")
S = studio_mac.summarize
# A stuck Studio on a Mac (2026-12-02): the menu bar came first and filled the message.
menus = [("AXMenuBar", ""), ("AXMenuBarItem", "Apple"), ("AXMenuBarItem", "Bambu Studio"), ("AXMenuBarItem", "File"),
         ("AXMenuBarItem", "Calibration"), ("AXMenu", ""), ("AXMenuItem", "Open Project")]
s = S(menus + [("AXStaticText", "Bambu Studio"), ("AXGroup", "panel"), ("AXStaticText", "Bambu Studio"),
               ("AXSheet", "Restore"), ("AXButton", "Open")])
check(s == "Bambu Studio | Open", f"no menus, no 'panel', no repeats, no sheet (it gets its own line) -> {s}")
check(S([("AXStaticText", f"t{i}") for i in range(40)]).count("|") == 24, "at most 25 texts")
long = S([("AXStaticText", "x" * 300), ("AXStaticText", "y" * 300)])
check(len(long) == 500 and long.endswith("…"), "cut at 500 characters")
check(S(menus) == "" and S([]) == "", "only menus / nothing -> empty")
ps = ("  101 /Applications/BambuStudio.app/Contents/MacOS/BambuStudio\n"
      "  202 /Applications/Bambu Studio.app/Contents/MacOS/Bambu Studio\n"
      "  303 /Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python\n"
      "  404 /Applications/BambuStudio.app/Contents/MacOS/bambu_source_helper\n"
      "  505 /Applications/BambuStudio.app/Contents/MacOS/BambuStudio\n"
      "garbage\n")
check(studio_mac.studio_pids(ps, {505}) == [101, 202], f"other Studio processes, not ours or helpers -> {studio_mac.studio_pids(ps, {505})}")
check(studio_mac.studio_pids("", set()) == [], "ps gave nothing")

# stuck() against a fake Studio (the Accessibility calls replaced): message order, length, dump file.
import contextlib  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402


class El:
    def __init__(self, role, name="", kids=(), sub=""):
        self.role, self.name, self.kids, self.sub = role, name, list(kids), sub


win = El("AXWindow", "Bambu Studio", [
    El("AXMenuBar", "", [El("AXMenuBarItem", "Apple", [El("AXMenu", "", [El("AXMenuItem", "About")])]),
                         El("AXMenuBarItem", "File")]),
    El("AXGroup", "panel", [El("AXStaticText", "Bambu Studio")]),
    El("AXSheet", "", [El("AXStaticText", "A new version is available. " + "Notes. " * 20), El("AXButton", "Later")]),
], sub="AXStandardWindow")
fake = {"windows": lambda pid: [win], "children": lambda el: el.kids, "name_of": lambda el: el.name,
        "attr": lambda el, n: {"AXRole": el.role, "AXSubrole": el.sub}.get(n), "frame": lambda el: None,
        "actions": lambda el: [], "enabled": lambda el: True}
real = {k: getattr(studio_mac, k) for k in (*fake, "HERE")}
real_run = studio_mac.subprocess.run
with tempfile.TemporaryDirectory() as tmp:
    for i in range(12):
        Path(tmp, f"probe_fail_20260101_0000{i:02d}.txt").write_text("old")
    try:
        for k, v in fake.items():
            setattr(studio_mac, k, v)
        studio_mac.HERE = tmp
        studio_mac._pid = 505
        studio_mac.subprocess.run = lambda *a, **kw: type("R", (), {"stdout": ps})()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.suppress(SystemExit):
            studio_mac.stuck("Bambu Studio did not open the project within 3 min.")
    finally:
        for k, v in real.items():
            setattr(studio_mac, k, v)
        studio_mac.subprocess.run = real_run
        studio_mac._pid = None
    res = json.loads(buf.getvalue().strip().splitlines()[-1])
    msg = res["error"]
    dumps = sorted(p.name for p in Path(tmp).glob("probe_fail_*.txt"))
    check(res["ok"] is False and res["pid"] == 505, "a failure with our pid")
    check(msg.startswith("Bambu Studio did not open the project within 3 min. Another Bambu Studio is running too (pid 101, 202). "
                         "Details: probe_fail_2"), f"facts first -> {msg[:160]}")
    check("Studio shows: [Bambu Studio] sheet: A new version is available." in msg and "| Later" in msg
          and msg.endswith(" ; Bambu Studio") and "Apple" not in msg and "About" not in msg,
          f"the sheet's question first, then the window, no menus -> ...{msg[-120:]}")
    check(len(msg) < 1000, f"fits the page's 1000 characters -> {len(msg)}")
    check(len(dumps) == 10 and "old" not in Path(tmp, dumps[-1]).read_text()
          and "AXSheet" in Path(tmp, dumps[-1]).read_text(), f"dump written, last 10 kept -> {len(dumps)}")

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

# ---------------------------------------------------------------- bridge 1.6: prints from HA's share
print("== bridge 1.6: copy from the share, older items' files, plate watcher")
import shutil  # noqa: E402
import zipfile  # noqa: E402
with tempfile.TemporaryDirectory() as tmp:
    share = os.path.join(tmp, "share")
    os.makedirs(os.path.join(share, "print_jobs"))
    with zipfile.ZipFile(os.path.join(share, "print_jobs", "cube.3mf"), "w") as z:
        z.writestr("Metadata/plate_1.png", b"x")
    pc_file = os.path.join(tmp, "pc", "old.3mf")
    os.makedirs(os.path.dirname(pc_file))
    shutil.copyfile(os.path.join(share, "print_jobs", "cube.3mf"), pc_file)
    b = bridge.Bridge.__new__(bridge.Bridge)
    b.cfg = {**bridge.DEFAULTS, "share_root": share, "heartbeat_s": 3600, "printer_name": "P"}
    b.host, b.dry_run, b.studio_version, b.job_title = "PC-1", True, "?", None
    b.printer_read = True
    saved_states = []
    b.save_state = lambda: saved_states.append(b.printer_read)
    b.set_status = lambda *a: None
    b._studio_version = lambda: "?"
    calls, studio = [], []
    b.api = lambda method, path, body=None, timeout=20: (calls.append((method, path, body))
                                                        or ({"items": []} if path == "/api/admin/queue" else {}))
    b.report = lambda item, state, message="", details=None: calls.append(("report", state, message))
    b.studio = lambda action, timeout, **kw: (studio.append((action, kw.get("file"), os.path.isfile(kw.get("file") or "")))
                                              or {"ok": False, "error": "no Studio here", "pid": None})
    real_here = bridge.HERE
    bridge.HERE = tmp
    try:
        check(b.share_ok(), "share reachable")
        b.run_job({"id": "q1", "title": "cube", "file": "print_jobs/cube.3mf"})
        check(studio and studio[0][0] == "prepare" and studio[0][1].startswith(os.path.join(tmp, "jobs", "q1"))
              and studio[0][2], f"Studio opens a local copy in jobs/<id> -> {studio[:1]}")
        check(not os.path.exists(os.path.join(tmp, "jobs", "q1")), "the copy is removed afterwards")
        check(("report", "failed", "no Studio here") in calls, "the driver's failure is reported")
        calls.clear()
        b.studio = lambda action, timeout, **kw: {"ok": True, "pid": None, "details": {"time": "1h21m", "grams": "27 g",
                                                                                      "printer": None, "send_enabled": False}}
        b.run_job({"id": "q3", "title": "cube", "file": "print_jobs/cube.3mf"})
        check(calls and calls[-1][1] == "refused" and "Couldn't read which printer" in calls[-1][2],
              f"Mac: printer name unreadable -> refused, says why -> {calls[-1:]}")
        b._token = lambda fresh=False: "T"
        check(b.printer_read is False and saved_states == [False] and b._headers()["X-Bridge-Confirm"] == "0",
              "1.6.5: remembered, and the app is told it can't confirm the printer (X-Bridge-Confirm: 0)")
        b.studio = lambda action, timeout, **kw: {"ok": True, "pid": None, "details": {"time": "1h", "grams": "2 g",
                                                                                      "printer": "Other", "send_enabled": True}}
        b.run_job({"id": "q4", "title": "cube", "file": "print_jobs/cube.3mf"})
        check(b.printer_read is True and b._headers()["X-Bridge-Confirm"] == "1", "read again: confirms again")
        # 1.6.6: a project made for another printer is converted before Studio opens it.
        real_conv, real_exe, conv = bridge.convert_3mf.convert, b.cfg["studio_exe"], []
        b.cfg["studio_exe"] = os.path.join(tmp, "no-studio", "bambu-studio.exe")
        check(b._headers()["X-Bridge-Convert"] == "0", "no Studio presets here: X-Bridge-Convert: 0")
        os.makedirs(os.path.join(tmp, "no-studio", "resources", "profiles", "BBL", "machine"))
        check(b._headers()["X-Bridge-Convert"] == "1", "Studio's presets here: X-Bridge-Convert: 1")
        try:
            bridge.convert_3mf.convert = lambda path, target, root: conv.append((os.path.isfile(path), target, root)) or "Bambu Lab P1S"
            calls.clear()
            b.run_job({"id": "q5", "title": "cube", "file": "print_jobs/cube.3mf", "convert_to": "Bambu Lab P2S 0.4 nozzle"})
            check(conv and conv[0][:2] == (True, "Bambu Lab P2S 0.4 nozzle") and conv[0][2].endswith(os.path.join("profiles", "BBL"))
                  and calls[-1][1] == "refused" and "Studio picked printer 'Other'" in calls[-1][2],
                  f"its copy is converted with this Studio's presets, then opened -> {conv}, {calls[-1:]}")

            def bad(path, target, root):
                raise ValueError("Bambu Studio has no P2S preset of the filament 'Overture PLA'")
            bridge.convert_3mf.convert = bad
            calls.clear()
            b.run_job({"id": "q6", "title": "cube", "file": "print_jobs/cube.3mf", "convert_to": "Bambu Lab P2S 0.4 nozzle"})
            check(calls == [("report", "refused", "Couldn't convert it for the Bambu Lab P2S 0.4 nozzle on PC-1: "
                                                   "Bambu Studio has no P2S preset of the filament 'Overture PLA'")],
                  f"can't convert: refused, says why, Studio never opened -> {calls}")
        finally:
            bridge.convert_3mf.convert, b.cfg["studio_exe"] = real_conv, real_exe
        del b._token
        b.cfg["token_file"] = os.path.join(tmp, "config", "printer_share", "bridge_token.txt")
        b.token = None
        try:
            b._token()
            check(False, "missing token file: says the config share isn't mounted")
        except RuntimeError as err:
            check("config share mounted" in str(err), f"missing token file: says the config share isn't mounted -> {err}")
        calls.clear()
        calls.clear()
        b.run_job({"id": "q2", "title": "gone", "file": "print_jobs/gone.3mf"})
        check(calls and calls[-1][1] == "refused" and "gone.3mf" in calls[-1][2] and share not in calls[-1][2],
              f"a file missing on the share: refused, by name only -> {calls[-1:]}")
        calls.clear()
        b.publish_legacy([{"id": "q_old", "file": pc_file}, {"id": "q_mac", "file": "/Users/x/other.3mf"}], "print_jobs")
        edits = [c for c in calls if c[1] == "/api/queue"]
        check(edits == [("POST", "/api/queue", {"op": "edit", "id": "q_old", "file": "print_jobs/old.3mf"})]
              and os.path.isfile(os.path.join(share, "print_jobs", "old.3mf")),
              "an older item's file on this computer is copied and the item pointed there; another computer's is left")
        # A locked Mac says so in every request (1.6.2).
        import types
        fake_q = types.ModuleType("Quartz")
        session = {"CGSSessionScreenIsLocked": True}
        fake_q.CGSessionCopyCurrentDictionary = lambda: session
        real_q, real_mac = sys.modules.get("Quartz"), bridge.IS_MAC
        sys.modules["Quartz"], bridge.IS_MAC = fake_q, True
        b._token = lambda fresh=False: "T"
        try:
            check(b._headers()["X-Bridge-Unable"] == "the Mac's screen is locked", "locked Mac: X-Bridge-Unable says so")
            session.clear()
            check(b.unable() == "", "unlocked: nothing")
            fake_q.CGSessionCopyCurrentDictionary = lambda: None
            check(b.unable() == "nobody is logged in on this Mac", "logged out: says so")
            bridge.IS_MAC = False
            check(b.unable() == "", "Windows: never")
        finally:
            bridge.IS_MAC = real_mac
            if real_q is None:
                sys.modules.pop("Quartz", None)
            else:
                sys.modules["Quartz"] = real_q
        b.cfg["claude_exe"] = os.path.join(tmp, "no-claude")
        check(not b.has_claude() and b._headers()["X-Bridge-Claude"] == "0", "no claude CLI: says so")
        b.cfg["claude_exe"] = pc_file           # any existing file stands in for the CLI
        check(b.has_claude() and b._headers()["X-Bridge-Claude"] == "1", "claude CLI there: says so")
        b.cfg["share_root"] = os.path.join(tmp, "nope")
        check(not b.share_ok(), "share not mounted: the bridge says so (and gets no prints)")
    finally:
        bridge.HERE = real_here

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
