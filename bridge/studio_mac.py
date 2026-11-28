"""Drives a separate Bambu Studio window for the print bridge on macOS: the
counterpart of studio_job.ps1, through the macOS Accessibility API (pyobjc).
Never touches the user's own Studio windows: it starts its own Studio process
and only talks to that process id.

Same protocol as studio_job.ps1: one JSON object per line on stdout, {"step": ...}
progress lines, then a final {"ok": true|false, ...}.

  studio_mac.py prepare --file X.3mf [--timeout-slice 900] [--studio-exe PATH]
      open the file in a new Studio, Slice plate, Print plate, read the "Send
      print job" dialog. Final: {ok, pid, details{project, time, grams, printer,
      warnings[], send_enabled}} or {ok: false, error, pid}
  studio_mac.py send --pid N        press Send in that window's dialog, wait for it to close
  studio_mac.py close --pid N       end that Studio process (only if it is Bambu Studio)

  studio_mac.py probe [--pid N | --file X.3mf] [--click NAME]
      For setting it up on a Mac (not used by the bridge): checks the
      Accessibility permission, then writes what Studio shows to Accessibility
      (roles, names, positions, actions) to probe_<time>.txt here and prints it.
      --file opens it in a new Studio window first (left open); --pid looks at
      that Studio; neither: every running Bambu Studio (read only).
      --click NAME presses that control in the --pid/--file window, to test one
      step ("Slice plate", "Print plate"); it refuses "Send".

UNTESTED ON A REAL MAC as written (2026-11-28): Bambu Studio draws some of its
buttons itself, so they may have no Accessibility name. Run `probe` first; the
bridge's Dry run (on by default) never presses Send.

Needs: pyobjc-framework-ApplicationServices + pyobjc-framework-Quartz (install_mac.sh),
and this Python allowed under System Settings -> Privacy & Security -> Accessibility.
"""

import argparse
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SEND_DIALOG = "Send print job"
LABELS = {"Printer", "Filament", "Timelapse", "Auto Bed Leveling", "Send", "Multi-color with external"}
WARN_RE = re.compile(r"incompatib|insufficient|mismatch|not match|please|error|fail|warning|unsupported", re.I)
TIME_RE = re.compile(r"^(\d+d)?\s*(\d+h)?\s*\d+m(\d+s)?$|^\d+h$")
GRAMS_RE = re.compile(r"^[\d.,]+\s*g$")

_pid = None   # our Studio's process id, reported with every failure


# ------------------------------------------------------------------ output

def out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def step(name):
    out({"step": name})


def fail(msg, **extra):
    out({"ok": False, "error": msg, "pid": _pid, **extra})
    sys.exit(1)


# ------------------------------------------------------------------ pure parsing (tested on any OS)

def parse_send_dialog(names: list[str], send_enabled: bool) -> dict:
    """The "Send print job" dialog's texts, in tree order -> details.
    Same rules as studio_job.ps1's Read-SendDialog."""
    names = [re.sub(r"\s+", " ", n).strip() for n in names if n and n.strip() and n not in ("panel", "control")]
    time_ = next((n for n in names if TIME_RE.match(n)), None)
    grams = next((n for n in names if GRAMS_RE.match(n)), None)
    warnings = [n for n in names if (len(n) > 38 or WARN_RE.search(n)) and n not in LABELS]
    printer = None
    if "Printer" in names:
        i = names.index("Printer")
        if i + 1 < len(names):
            printer = names[i + 1]
    return {"project": names[0] if names else None, "time": time_, "grams": grams, "printer": printer,
            "warnings": warnings, "send_enabled": bool(send_enabled)}


def is_main_title(title: str, stem: str | None) -> bool:
    """Our project's main window: "<project> - BambuStudio" (as on Windows) or a
    title naming the file; never the empty "Untitled" start window or the send
    dialog. Without a stem (a process we already know is ours) any other titled window."""
    title = (title or "").strip()
    if not title or title.lower().startswith("untitled") or title == SEND_DIALOG:
        return False
    if stem is None:       # send/close/probe: our own process, so its project window
        return True
    if re.search(r" - Bambu ?Studio$", title):
        return True
    return bool(stem) and stem.lower() in title.lower()


def backup_dirs(temp_root: str, pid: int) -> list[str]:
    """Studio's per-process project backup folders (<temp>/bamboo_model/<day>/<time>#<pid>#<n>)."""
    return [d for d in glob.glob(os.path.join(temp_root, "bamboo_model", "*", f"*#{pid}#*")) if os.path.isdir(d)]


# ------------------------------------------------------------------ Accessibility

def _ax():
    try:
        import ApplicationServices as AS
    except ImportError:
        fail("pyobjc is missing: run bridge/install_mac.sh (it installs pyobjc-framework-ApplicationServices).")
    return AS


def trusted(prompt=False) -> bool:
    AS = _ax()
    if prompt:
        return bool(AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: True}))
    return bool(AS.AXIsProcessTrusted())


def need_trust():
    if not trusted():
        fail("This Python may not use Accessibility. Allow it under System Settings -> Privacy & Security -> "
             f"Accessibility: {os.path.realpath(sys.executable)} (then restart the bridge).")


def attr(el, name):
    AS = _ax()
    err, val = AS.AXUIElementCopyAttributeValue(el, name, None)
    return val if err == 0 else None


def actions(el) -> list[str]:
    AS = _ax()
    err, names = AS.AXUIElementCopyActionNames(el, None)
    return list(names or []) if err == 0 else []


def name_of(el) -> str:
    for a in ("AXTitle", "AXDescription", "AXValue", "AXLabel"):
        v = attr(el, a)
        if isinstance(v, str) and v.strip():
            return re.sub(r"\s+", " ", v).strip()
    return ""


def enabled(el) -> bool:
    v = attr(el, "AXEnabled")
    return True if v is None else bool(v)


def frame(el):
    """(x, y, w, h) on screen, or None."""
    AS = _ax()
    pos, size = attr(el, "AXPosition"), attr(el, "AXSize")
    if pos is None or size is None:
        return None
    try:
        ok1, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
        ok2, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
    except Exception:  # noqa: BLE001 (pyobjc signature differences: no position rather than no probe)
        return None
    return (p.x, p.y, s.width, s.height) if ok1 and ok2 else None


def app_el(pid):
    AS = _ax()
    app = AS.AXUIElementCreateApplication(pid)
    AS.AXUIElementSetMessagingTimeout(app, 3.0)   # a busy (slicing) Studio must not hang us
    return app


def windows(pid) -> list:
    return list(attr(app_el(pid), "AXWindows") or [])


def children(el) -> list:
    return list(attr(el, "AXChildren") or [])


def walk(root, max_depth=20, limit=4000):
    """(element, depth) breadth-first."""
    queue, n = [(root, 0)], 0
    while queue:
        el, d = queue.pop(0)
        for c in children(el):
            n += 1
            if n > limit:
                return
            yield c, d + 1
            if d + 1 < max_depth:
                queue.append((c, d + 1))


def find(root, name, max_depth=20):
    for el, _ in walk(root, max_depth):
        if name_of(el) == name:
            return el
    return None


def find_control(pid, main, name):
    """A button by name in our main window, else the same item in our menu bar."""
    el = find(main, name) if main is not None else None
    if el is None:
        bar = attr(app_el(pid), "AXMenuBar")
        if bar is not None:
            el = find(bar, name, 8)
    return el


def texts(root, max_depth=16) -> list[str]:
    return [n for n in (name_of(el) for el, _ in walk(root, max_depth)) if n]


def press(el, pid):
    """AXPress (no mouse movement); else a click event sent to our process only."""
    AS = _ax()
    if "AXPress" in actions(el):
        if AS.AXUIElementPerformAction(el, "AXPress") == 0:
            return
    f = frame(el)
    if not f:
        raise RuntimeError(f"can't press '{name_of(el)}': no AXPress and no position")
    import Quartz
    x, y = f[0] + f[2] / 2, f[1] + f[3] / 2
    for kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
        Quartz.CGEventPostToPid(pid, Quartz.CGEventCreateMouseEvent(None, kind, (x, y), Quartz.kCGMouseButtonLeft))
        time.sleep(0.08)


def wait_for(probe, seconds, step_s=1.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        v = probe()
        if v:
            return v
        time.sleep(step_s)
    return None


def alive(pid) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def main_window(pid, stem=None):
    found = [(w, name_of(w)) for w in windows(pid)]
    for w, title in found:      # "<project> - BambuStudio" first, so a question dialog isn't taken for it
        if re.search(r" - Bambu ?Studio$", title) and is_main_title(title, stem):
            return w
    for w, title in found:
        if is_main_title(title, stem):
            return w
    return None


def send_dialog(pid, main):
    for w in windows(pid):
        if name_of(w) == SEND_DIALOG:
            return w
    return find(main, SEND_DIALOG, 6) if main is not None else None


def dialog_texts(pid, main) -> list[str]:
    """Any other window (a question or error) of our Studio: its texts."""
    main_title = name_of(main) if main is not None else None
    found = []
    for w in windows(pid):
        title = name_of(w)
        if title in (SEND_DIALOG, main_title):
            continue
        found.append(f"[{title}] " + " | ".join(texts(w, 10)[:12]))
    return found


def is_studio(pid) -> bool:
    try:
        comm = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "bambu" in comm.lower()


def user_temp() -> str:
    """The per-user temp folder GUI apps use (launchd may not set TMPDIR)."""
    try:
        t = subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True, timeout=10).stdout.strip()
        if t:
            return t
    except (OSError, subprocess.SubprocessError):
        pass
    return os.environ.get("TMPDIR") or "/tmp"


def launch(studio_exe, path) -> int:
    if not os.path.isfile(studio_exe):
        fail(f"Bambu Studio not found at {studio_exe} (set studio_exe in bridge/config.json).")
    # Started directly (not with `open`), so it is a new process of its own; it
    # keeps running after this driver exits.
    p = subprocess.Popen([studio_exe, path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    return p.pid


# ------------------------------------------------------------------ actions

def do_prepare(a):
    global _pid
    path = a.file or ""
    if not os.path.isfile(path):
        fail(f"File not found: {path}")
    if not path.lower().endswith(".3mf"):
        fail(f"Not a .3mf file: {path}")
    need_trust()
    step("opening")
    _pid = launch(a.studio_exe, path)
    stem = os.path.splitext(os.path.basename(path))[0]
    main = wait_for(lambda: main_window(_pid, stem) or (not alive(_pid) and "gone"), 180)
    if main == "gone":
        fail("Bambu Studio closed right away. Is its 'single instance' preference on? It must be off, "
             "so the bridge gets a window of its own.")
    if main is None:
        fail("Bambu Studio did not open the project within 3 min. " + " ; ".join(dialog_texts(_pid, None)))
    time.sleep(6)   # project load finishes after the title changes
    d = dialog_texts(_pid, main)
    if d:
        fail("Bambu Studio asked something while opening: " + " ; ".join(d))

    step("slicing")
    slice_btn = wait_for(lambda: (lambda e: e if e is not None and enabled(e) else None)(find_control(_pid, main, "Slice plate")), 60)
    if slice_btn is None:
        fail('The "Slice plate" button was not found or not enabled (run studio_mac.py probe to see what Studio shows).')
    press(slice_btn, _pid)

    def sliced():
        pp = find_control(_pid, main, "Print plate")
        if pp is not None and enabled(pp):
            return pp
        d = dialog_texts(_pid, main)
        return {"dialog": d} if d else None
    plate = wait_for(sliced, a.timeout_slice, 1.5)
    if plate is None:
        fail(f"Slicing did not finish within {a.timeout_slice // 60} min.")
    if isinstance(plate, dict):
        fail("Bambu Studio reported while slicing: " + " ; ".join(plate["dialog"]))

    step("ready")
    time.sleep(2)
    press(plate, _pid)
    dlg = wait_for(lambda: send_dialog(_pid, main), 90)
    if dlg is None:
        fail("The send dialog did not open. " + " ; ".join(dialog_texts(_pid, main)))
    time.sleep(4)   # printer list and filament mapping fill in
    send = find(dlg, "Send", 16)
    out({"ok": True, "pid": _pid,
         "details": parse_send_dialog(texts(dlg, 16), send is not None and enabled(send))})


def do_send(a):
    global _pid
    _pid = a.pid
    need_trust()
    main = main_window(a.pid)
    if main is None:
        fail("That Bambu Studio window is gone.")
    dlg = send_dialog(a.pid, main)
    if dlg is None:
        fail("The send dialog is not open any more.")
    send = find(dlg, "Send", 16)
    if send is None or not enabled(send):
        fail("The Send button is not enabled.")
    step("sending")
    press(send, a.pid)
    # The dialog shows upload progress and closes when the job is handed over.
    closed = wait_for(lambda: send_dialog(a.pid, main) is None, 300, 2)
    if not closed:
        d = send_dialog(a.pid, main)
        found = [t for t in texts(d, 16) if re.search(r"fail|error|timeout|retry|unable|cannot|success", t, re.I)] if d is not None else []
        fail("The send dialog was still open after 5 min.", texts=found)
    out({"ok": True, "texts": dialog_texts(a.pid, main)})


def do_close(a):
    global _pid
    _pid = a.pid
    if a.pid and alive(a.pid) and is_studio(a.pid):
        os.kill(a.pid, signal.SIGTERM)
        if wait_for(lambda: not alive(a.pid), 8, 0.5) is None:
            os.kill(a.pid, signal.SIGKILL)
            time.sleep(1)
    # Studio keeps a project backup per process and deletes it only on a
    # normal exit; remove the one our window left behind.
    for d in backup_dirs(user_temp(), a.pid):
        shutil.rmtree(d, ignore_errors=True)
    out({"ok": True})


def tree_lines(root, max_depth=14) -> list[str]:
    lines = []
    for el, d in walk(root, max_depth):
        f = frame(el)
        where = f"[{int(f[0])},{int(f[1])} {int(f[2])}x{int(f[3])}]" if f else "[?]"
        acts = ",".join(a for a in actions(el) if a in ("AXPress", "AXPick", "AXShowMenu", "AXConfirm"))
        lines.append(f"{'  ' * d}{attr(el, 'AXRole') or '?'} '{name_of(el)}' {where} en={enabled(el)}"
                     + (f" actions={acts}" if acts else ""))
    return lines


def do_probe(a):
    global _pid
    exe = os.path.realpath(sys.executable)
    lines = [f"studio_mac.py probe {time.strftime('%Y-%m-%d %H:%M:%S')}", f"python: {exe}"]
    if not trusted(prompt=True):
        print("\n".join(lines))
        print("Accessibility: NOT allowed. System Settings -> Privacy & Security -> Accessibility -> + ->"
              f" add {exe} (Cmd+Shift+G pastes a path), switch it on, run the probe again.")
        sys.exit(1)
    lines.append("Accessibility: allowed")
    if a.file:
        _pid = launch(a.studio_exe, a.file)
        stem = os.path.splitext(os.path.basename(a.file))[0]
        if wait_for(lambda: main_window(_pid, stem), 180) is None:
            lines.append("(no main window found within 3 min; dumping what there is)")
        else:
            time.sleep(6)
        pids = [_pid]
    elif a.pid:
        pids = [a.pid]
    else:
        found = subprocess.run(["pgrep", "-if", "bambu ?studio"], capture_output=True, text=True).stdout.split()
        pids = [int(p) for p in found if p.isdigit() and int(p) != os.getpid()]
    if a.click:
        if a.click.strip().lower() == "send":
            sys.exit("probe never presses Send.")
        if len(pids) != 1 or not (a.pid or a.file):
            sys.exit("--click needs --pid N or --file X.3mf (one window of the bridge's own).")
        el = find_control(pids[0], main_window(pids[0]), a.click)
        if el is None:
            lines.append(f"--click: '{a.click}' NOT found")
        else:
            press(el, pids[0])
            lines.append(f"--click: pressed '{a.click}'")
            time.sleep(3)
    for pid in pids:
        lines.append(f"\n=== Bambu Studio pid {pid} (title must match: '<project> - BambuStudio' or the file name)")
        for w in windows(pid):
            lines.append(f"-- window '{name_of(w)}' {frame(w)}")
            lines += tree_lines(w)
        bar = attr(app_el(pid), "AXMenuBar")
        if bar is not None:
            lines.append("-- menu bar")
            lines += tree_lines(bar, 6)
    if not pids:
        lines.append("No Bambu Studio is running. Use --file X.3mf to open one.")
    report = "\n".join(lines)
    dst = os.path.join(HERE, f"probe_{time.strftime('%Y%m%d_%H%M%S')}.txt")
    with open(dst, "w", encoding="utf-8") as f:
        f.write(report + "\n")
    print(report)
    print(f"\nSaved to {dst}" + (f"; the Studio window (pid {_pid}) stays open: close it yourself." if a.file else ""))


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("action", choices=["prepare", "send", "close", "probe"])
    p.add_argument("--file")
    p.add_argument("--pid", type=int)
    p.add_argument("--studio-exe", default="/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")
    p.add_argument("--timeout-slice", type=int, default=900)
    p.add_argument("--click")
    a = p.parse_args()
    if sys.platform != "darwin":
        fail("studio_mac.py runs on macOS only (Windows uses studio_job.ps1).")
    try:
        {"prepare": do_prepare, "send": do_send, "close": do_close, "probe": do_probe}[a.action](a)
    except SystemExit:
        raise
    except Exception as err:  # noqa: BLE001
        fail(f"Studio driver error: {type(err).__name__}: {err}")


if __name__ == "__main__":
    main()
