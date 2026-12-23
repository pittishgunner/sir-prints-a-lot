"""Printer Share print bridge (tray app on Windows, menu-bar app on macOS).

Turns the "Print" button on the page's queue into a real print, via
Bambu Studio on this computer (the printer stays in cloud mode; Studio signs the
command itself). Also tells the Claude session named on a queue item when its
print is sent, refused, started, finished or failed (only sessions that run on
this computer: the app sends each event to one bridge).

1.6 (app 2.10): print files live on Home Assistant's share; queue items name
them by their path there ("print_jobs/x.3mf"). More than one computer may run
a bridge: whichever polls first takes a print. Each one is known by its host
name and says in every request whether it reaches the share (X-Bridge-Share).

Loop (every few seconds):
  GET  /api/bridge/next      heartbeat + the next requested print (claimed by this host),
                             who watches the plate, and older items whose file is still
                             on one computer (copied to the share here when it is this one)
  copy the .3mf              from the share to jobs/ here (share_files.py), so a network
                             hiccup can't break it while Studio works
  run the Studio driver      own Studio window: open -> slice -> read send dialog
                             (studio_job.ps1 on Windows, studio_mac.py on macOS)
  GET  /api/bridge/status    plate clear / printer idle, re-checked before Send; also
                             every 30 s while working (heartbeat: a silent bridge's print fails after 5 min)
  run the driver's send      press Send; wait for the printer to start
  POST /api/bridge/report    each step, shown live on the page
  GET  /api/bridge/events    relayed to sessions with a short headless `claude -p`

Safety: never touches the user's own Studio windows (only processes it
started); refuses when Studio shows a warning or Send is disabled, when the
printer name isn't the configured one, when the plate isn't marked clear or the
printer is busy. "Dry run" (tray menu, on until switched off) does everything
except pressing Send.

Plate watch (only the bridge the app names, plate_watcher): while the plate is marked "needs clearing" and the printer is
idle, a camera frame is checked (plate_check.py: Haiku compares it with
frames/ref_empty.jpg) a few seconds after the door closes and every 5 min;
two empty answers in a row mark the plate clear. It never starts a print.

Auth: the token the app writes to /config/printer_share/bridge_token.txt, read
over Samba (local.json "token_file" / "shares" for other paths); the app
accepts it only from the LAN.

Autostart, Windows: scheduled task "Printer Share - print bridge" (install.ps1):
at logon and every 5 min, base pythonw.exe + this file. A second copy exits at
once (named mutex), so the 5-minute run only restarts it after a crash.
macOS: LaunchAgent (install_mac.sh): at login, restarted after a crash (lock
file instead of the mutex). Quit stays quit until the computer restarts.
Log: bridge.log here.
"""

import json
import logging
import logging.handlers
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
import zipfile

import claude_sessions
import convert_3mf
import share_files

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
HERE = os.path.dirname(os.path.abspath(__file__))
VENV_SITE = os.path.join(HERE, ".venv", "Lib", "site-packages")
if IS_WIN and os.path.isdir(VENV_SITE):  # autostart uses the base pythonw (no console pop-up); macOS runs the venv's python
    import site
    site.addsitedir(VENV_SITE)

VERSION = "1.6.7"
CONFIG_FILE = os.path.join(HERE, "config.json")
STATE_FILE = os.path.join(HERE, "state.json")
LOG_FILE = os.path.join(HERE, "bridge.log")
LOCK_FILE = os.path.join(HERE, "bridge.lock")      # macOS single-instance lock
MUTEX_NAME = "Local\\PrinterShareBridge"
NO_WINDOW = 0x08000000 if IS_WIN else 0            # CREATE_NO_WINDOW: no console flashes on Windows


def _local() -> dict:
    """This PC's own values (repo root local.json, git-ignored; see local.example.json)."""
    try:
        with open(os.path.join(os.path.dirname(HERE), "local.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


LOCAL = _local()
HA_HOST = LOCAL.get("ha_host") or ""


def share_path(share: str, *parts: str) -> str:
    """A file on one of Home Assistant's Samba shares ("config", "share"):
    local.json "shares" {"config": "/Volumes/config"} when set, else
    \\\\ha_host\\<share> on Windows and /Volumes/<share> on a Mac (the share
    mounted in Finder: Go -> Connect to Server -> smb://ha_host/<share>)."""
    root = (LOCAL.get("shares") or {}).get(share)
    if not root:
        if IS_WIN:
            if not HA_HOST:
                return ""
            root = "\\\\" + HA_HOST + "\\" + share
        else:
            root = "/Volumes/" + share
    return os.path.join(root, *parts)


def _mac_studio() -> str:
    """Bambu Studio's program inside its .app bundle."""
    for apps in ("/Applications", os.path.expanduser("~/Applications")):
        for name in ("BambuStudio.app", "Bambu Studio.app"):
            macos = os.path.join(apps, name, "Contents", "MacOS")
            if os.path.isdir(macos):
                exact = os.path.join(macos, "BambuStudio")
                if os.path.isfile(exact):
                    return exact
                found = sorted(os.listdir(macos))
                if found:
                    return os.path.join(macos, found[0])
    return "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"


def _claude() -> str:
    if IS_WIN:
        return os.path.expanduser(r"~\.local\bin\claude.exe")
    # launchd starts the bridge with a bare PATH: look in the usual places.
    for path in ("~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if os.path.isfile(os.path.expanduser(path)):
            return os.path.expanduser(path)
    return shutil.which("claude") or "claude"


DEFAULTS = {
    # From local.json unless config.json (same keys) says otherwise.
    "server": f"http://{HA_HOST}:8766" if HA_HOST else "",
    "public_url": LOCAL.get("public_url") or "",
    "token_file": LOCAL.get("token_file") or share_path("config", "printer_share", "bridge_token.txt"),
    "studio_exe": _mac_studio() if IS_MAC else r"C:\Program Files\Bambu Studio\bambu-studio.exe",
    "printer_name": LOCAL.get("printer_name") or "",     # the printer's name in Bambu Studio (a safety check)
    "powershell": r"C:\Program Files\PowerShell\7\pwsh.exe",   # Windows only
    "claude_exe": _claude(),
    "notify_cwd": LOCAL.get("notify_cwd") or os.path.expanduser("~"),   # where the notify `claude -p` runs
    "notify_model": "haiku",
    "notify_types": ["sent", "refused", "failed", "started", "finished", "cancelled"],
    "poll_seconds": 4,
    "start_timeout_s": 420,
    "slice_timeout_s": 900,
    "plate_watch": True,           # mark the plate clear when the camera shows it empty
    "plate_check_every_s": 300,
    "plate_check_slow_s": 900,     # after many "not empty" answers in a row
    "share_root": share_files.share_root(HA_HOST, LOCAL, IS_WIN),   # this computer's mount of HA's share
    "heartbeat_s": 30,             # while a print is being prepared or sent
}
ACTIVE = {"running", "prepare", "pause", "init", "slicing"}
NOTIFY_RETRY_S = 1800
# How often one notification is tried: Claude couldn't run (usage limit, error, timeout): ~6 h;
# it ran but nothing was sent: a little, the session is probably closed.
NOTIFY_TRIES = {"failed": 13, "refused": 3, "no_session": 3}

log = logging.getLogger("bridge")


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def notify_outcome(stdout: str, returncode: int | None) -> tuple[str, str]:
    """What a notify run did, from its tool calls (`--output-format stream-json`), never from
    what Haiku says about it (1.6.7: its free text read as a failure sent one message ten times).
    returncode None = stopped at the timeout. (outcome, detail for the log):
      delivered   SendMessage took the message, or may have (called, but no answer seen):
                  never send it again, whatever happened to the run afterwards
      refused     SendMessage was called and only answered with errors
      no_session  the run ended well without sending: most likely no such session
      failed      Claude didn't get to do it: usage limit, CLI error, timeout"""
    calls, sent, final = {}, set(), None
    for line in (stdout or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("type") == "result":
            final = d
            continue
        msg = d.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name") == "SendMessage":
                calls[b.get("id")] = str((b.get("input") or {}).get("to"))
                sent.add(b.get("id"))
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                text = b.get("content")
                if isinstance(text, list):
                    text = " ".join(str(t.get("text", "")) for t in text if isinstance(t, dict))
                if b.get("is_error") or re.search(r'"success"\s*:\s*false', str(text)):
                    sent.discard(b["tool_use_id"])
    answer = " ".join(str((final or {}).get("result") or "").split())[-200:]
    if sent:
        return "delivered", "to " + ", ".join(sorted({f"'{calls[i]}'" for i in sent}))
    if returncode is None:
        return "failed", "timeout"
    if returncode or final is None or final.get("is_error"):
        return "failed", answer or f"exit code {returncode}, no result"
    return ("refused" if calls else "no_session"), answer


class Bridge:
    def __init__(self):
        self.cfg = {**DEFAULTS, **load_json(CONFIG_FILE, {})}
        st = load_json(STATE_FILE, {})
        self.dry_run = st.get("dry_run", True)
        self.paused = st.get("paused", False)
        self.quit = st.get("quit", False)
        self.quit_at = st.get("quit_at", 0)
        self.events_seq = st.get("events_seq")
        # 1.6.5: the last time Studio prepared a print here, could the driver read which printer
        # it picked? A Mac's Studio doesn't show it to Accessibility (1.6.1), so a Mac starts at no.
        # The app gives prints to a bridge that can confirm it first (X-Bridge-Confirm).
        self.printer_read = st.get("printer_read", not IS_MAC)
        self.status_text = "Starting…"
        self.state = "starting"          # starting | idle | working | error | paused
        self.job_title = None
        self.token = None
        self.stop = threading.Event()
        self.notify_q: "queue.Queue[dict]" = queue.Queue()
        self._sent_recently: dict[str, float] = {}
        self._last_event: dict[str, int] = {}     # item -> seq of its newest event to tell
        self.on_change = lambda: None
        self.studio_version = self._studio_version()
        self.host = platform.node()

    # -------------------------------------------------------- persistence / ui
    def unable(self) -> str:
        """Why this computer can't run Studio for a print right now ("" = it can). A locked
        Mac ignores the keys the driver sends Studio (tested 2026-12-02), so it must not
        claim a print another computer could send."""
        if not IS_MAC:
            return ""
        try:
            import Quartz
            session = Quartz.CGSessionCopyCurrentDictionary()
        except Exception:  # noqa: BLE001 (no pyobjc: the driver says so when it runs)
            return ""
        if session is None:
            return "nobody is logged in on this Mac"
        if session.get("CGSSessionScreenIsLocked"):
            return "the Mac's screen is locked"
        return ""

    def has_claude(self) -> bool:
        """The `claude` CLI is here: needed to tell Claude sessions what happened and for the
        camera plate check. Without it the app gives those jobs to another bridge (1.6.4)."""
        exe = self.cfg.get("claude_exe") or ""
        return bool(exe) and (os.path.isfile(exe) or bool(shutil.which(exe)))

    def can_convert(self) -> bool:
        """1.6.6: Studio's system presets are here, so a project made for another printer can be
        converted for this one (convert_3mf.py). The app gives such prints only to bridges that can."""
        return os.path.isdir(os.path.join(convert_3mf.profiles_dir(self.cfg["studio_exe"]), "machine"))

    def share_ok(self) -> bool:
        root = self.cfg.get("share_root") or ""
        return bool(root) and os.path.isdir(root)

    def save_state(self):
        save_json(STATE_FILE, {"dry_run": self.dry_run, "paused": self.paused, "quit": self.quit,
                               "quit_at": self.quit_at, "events_seq": self.events_seq,
                               "printer_read": self.printer_read})

    def set_status(self, state, text):
        self.state, self.status_text = state, text
        self.on_change()

    def _studio_version(self):
        if not IS_WIN:
            import plistlib   # Contents/MacOS/<exe> -> Contents/Info.plist
            try:
                with open(os.path.join(os.path.dirname(os.path.dirname(self.cfg["studio_exe"])), "Info.plist"), "rb") as f:
                    return str(plistlib.load(f).get("CFBundleShortVersionString") or "?")
            except (OSError, ValueError):
                return "?"
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                root = winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")
            except OSError:
                continue
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    k = winreg.OpenKey(root, winreg.EnumKey(root, i))
                    if winreg.QueryValueEx(k, "DisplayName")[0] == "Bambu Studio":
                        return winreg.QueryValueEx(k, "DisplayVersion")[0]
                except OSError:
                    continue
        return "?"

    # -------------------------------------------------------- HTTP
    def _token(self, fresh=False):
        if fresh or not self.token:
            try:
                with open(self.cfg["token_file"], encoding="utf-8") as f:
                    self.token = f.read().strip()
            except FileNotFoundError:
                # Usually HA's config share isn't mounted (any more): a Mac drops SMB mounts now and
                # then, and Login Items only mount them again at the next login.
                raise RuntimeError(f"No token at {self.cfg['token_file']}: is HA's config share mounted? "
                                   "(Mac: Finder → Go → Connect to Server → smb://<ha_host>/config)") from None
        return self.token

    def _headers(self, fresh=False) -> dict:
        """Who is asking: every request to the app carries them (the app knows each bridge by its host)."""
        return {"X-Bridge-Token": self._token(fresh=fresh), "X-Bridge-Host": platform.node(), "X-Bridge-Version": VERSION,
                "X-Bridge-Studio": self.studio_version, "X-Bridge-Share": "ok" if self.share_ok() else "missing",
                "X-Bridge-Unable": self.unable(), "X-Bridge-Dry": "1" if self.dry_run else "0",
                "X-Bridge-Claude": "1" if self.has_claude() else "0",
                "X-Bridge-Confirm": "1" if self.printer_read else "0",
                "X-Bridge-Convert": "1" if self.can_convert() else "0"}

    def api(self, method, path, body=None, timeout=20):
        for attempt in (0, 1):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(self.cfg["server"].rstrip("/") + path, data=data, method=method,
                                         headers={**self._headers(fresh=attempt == 1), "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read() or b"null")
            except urllib.error.HTTPError as err:
                if err.code == 403 and attempt == 0:
                    continue  # token rotated? read it again once
                raise RuntimeError(f"HTTP {err.code}: {err.read()[:200].decode(errors='replace')}") from None

    def report(self, item, state, message="", details=None):
        log.info("[%s] %s %s", item.get("title"), state, message)
        try:
            self.api("POST", "/api/bridge/report", {"id": item["id"], "state": state, "message": message,
                                                    "details": details or {}})
        except Exception as err:  # noqa: BLE001
            log.warning("Report failed: %s", err)

    # -------------------------------------------------------- Studio driver
    def studio(self, action, timeout, **kw):
        """Runs the Studio driver (studio_job.ps1 / studio_mac.py, same JSON-lines
        protocol); yields progress steps via callback, returns the final object."""
        if IS_WIN:
            args = [self.cfg["powershell"] if os.path.exists(self.cfg["powershell"]) else "powershell",
                    "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", os.path.join(HERE, "studio_job.ps1"), "-Action", action,
                    "-StudioExe", self.cfg["studio_exe"], "-TimeoutSlice", str(self.cfg["slice_timeout_s"])]
            if "file" in kw:
                args += ["-File", kw["file"]]
            if "pid" in kw:
                args += ["-ProcessId", str(kw["pid"])]
        else:
            args = [sys.executable, os.path.join(HERE, "studio_mac.py"), action,
                    "--studio-exe", self.cfg["studio_exe"], "--timeout-slice", str(self.cfg["slice_timeout_s"])]
            if "file" in kw:
                args += ["--file", kw["file"]]
            if "pid" in kw:
                args += ["--pid", str(kw["pid"])]
        on_step = kw.get("on_step") or (lambda s: None)
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        final, deadline = None, time.time() + timeout
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if "step" in obj and "ok" not in obj:
                    on_step(obj["step"])
                else:
                    final = obj
            proc.wait(timeout=max(1, deadline - time.time()))
        finally:
            timer.cancel()
        if final is None:
            err = (proc.stderr.read() or "").strip()[-400:]
            return {"ok": False, "error": f"Studio driver gave no result ({action}). {err}"}
        return final

    def close_studio(self, pid):
        if pid:
            self.studio("close", 60, pid=pid)

    # -------------------------------------------------------- one print
    def run_job(self, item):
        title = item.get("title") or "?"
        self.job_title = title
        self.set_status("working", f"Printing request: {title}")
        version = self._studio_version()    # Studio may have updated itself since the bridge started
        if version != self.studio_version:
            log.info("Bambu Studio is now %s (was %s)", version, self.studio_version)
            self.studio_version = version
        pid = None
        keep_open = False
        work = os.path.join(HERE, "jobs", str(item.get("id") or "job"))
        beat = threading.Event()
        threading.Thread(target=self._heartbeat, args=(beat,), daemon=True).start()
        try:
            rel = item.get("file") or ""
            try:
                path = share_files.fetch(rel, self.cfg["share_root"], work)
            except (OSError, ValueError) as err:
                # Only the name: the message shows on the page, folders can be private.
                return self.report(item, "refused", f"Couldn't copy {rel.split('/')[-1] or '(no file)'} from HA's share "
                                                    f"on {self.host}: {type(err).__name__}")
            if item.get("convert_to"):
                # 1.6.6: made for another printer (a MakerWorld profile): what switching the printer in Studio does.
                try:
                    made_for = convert_3mf.convert(path, item["convert_to"], convert_3mf.profiles_dir(self.cfg["studio_exe"]))
                except (OSError, ValueError, KeyError, zipfile.BadZipFile) as err:
                    return self.report(item, "refused", f"Couldn't convert it for the {item['convert_to']} on {self.host}: {err}")
                log.info("[%s] converted from the %s for the %s", item.get("title"), made_for, item["convert_to"])
            self.report(item, "opening", f"Opening it in Bambu Studio on {self.host}")
            res = self.studio("prepare", self.cfg["slice_timeout_s"] + 400, file=path,
                              on_step=lambda s: self.report(item, s, {"slicing": "Slicing", "ready": "Opening the send dialog"}.get(s, s)))
            pid = res.get("pid")
            if not res.get("ok"):
                return self.report(item, "failed", res.get("error") or "Studio driver failed")
            d = res.get("details") or {}
            details = {"time": d.get("time"), "grams": d.get("grams"), "printer": d.get("printer"),
                       "warnings": d.get("warnings") or [], "send_enabled": d.get("send_enabled")}
            summary = " · ".join(x for x in (d.get("time"), d.get("grams")) if x)
            if self.printer_read != bool(d.get("printer")):
                self.printer_read = bool(d.get("printer"))
                self.save_state()
                log.info("Studio's printer name %s here", "is readable" if self.printer_read else "can't be read")
            if not d.get("printer"):
                # A Mac's Studio 02.09 doesn't show the printer name (or Send) to Accessibility.
                return self.report(item, "refused", f"Couldn't read which printer Studio picked on {self.host}, "
                                                    f"so it wasn't sent ({summary or 'sliced'}).", details)
            if (d.get("printer") or "") != self.cfg["printer_name"]:
                return self.report(item, "refused", f"Studio picked printer '{d.get('printer')}', not '{self.cfg['printer_name']}'.", details)
            if not d.get("send_enabled"):
                why = " / ".join(details["warnings"]) or "Studio's Send button is disabled."
                return self.report(item, "refused", f"Studio won't send it: {why}", details)
            if details["warnings"]:
                return self.report(item, "refused", "Studio shows a warning: " + " / ".join(details["warnings"]), details)
            st = self.api("GET", "/api/bridge/status")
            if st.get("blockers"):
                return self.report(item, "refused", "Not sent: " + ", ".join(st["blockers"]) + ".", details)
            if self.dry_run:
                return self.report(item, "refused", f"Dry run: checked everything ({summary}, printer {d.get('printer')}), Send not pressed.", details)

            self.report(item, "sending", f"Sending ({summary})", details)
            res = self.studio("send", 400, pid=pid)
            if not res.get("ok"):
                keep_open = True
                return self.report(item, "failed", (res.get("error") or "Send failed") + " The Studio window is left open.", details)
            # Wait for the printer to pick it up.
            deadline = time.time() + self.cfg["start_timeout_s"]
            while time.time() < deadline:
                st = self.api("GET", "/api/bridge/status")
                if st.get("print_status") in ACTIVE:
                    self.report(item, "sent", f"Sent; the printer is {st.get('print_status')} ({summary}).", details)
                    time.sleep(20)  # let Studio finish its own bookkeeping
                    return
                time.sleep(5)
            keep_open = True
            self.report(item, "failed", f"Sent, but the printer hasn't started within {self.cfg['start_timeout_s'] // 60} min. "
                                        "Check the printer and the Studio window (left open).", details)
        except Exception as err:  # noqa: BLE001
            log.exception("Job failed")
            self.report(item, "failed", f"Bridge error: {err}")
        finally:
            beat.set()
            if pid and not keep_open:
                self.close_studio(pid)
            if not keep_open:
                shutil.rmtree(work, ignore_errors=True)
            self.job_title = None

    def _heartbeat(self, done):
        """While a print is being prepared or sent (slicing can take 15 min): tell
        the app this bridge is alive, or it marks the print failed after 5 min."""
        while not done.wait(self.cfg["heartbeat_s"]):
            try:
                self.api("GET", "/api/bridge/status")
            except Exception as err:  # noqa: BLE001
                log.info("Heartbeat failed: %s", err)

    def publish_legacy(self, items, folder):
        """Queue items from before 2.10 name a file on one computer: the bridge
        on that computer copies it to HA's share and points the item there."""
        for it in items:
            path = it.get("file") or ""
            if not os.path.isfile(path):
                continue          # another computer's file
            try:
                names = {i.get("file") for i in self.api("GET", "/api/admin/queue").get("items", [])
                         if i.get("status") != "done" and i.get("id") != it.get("id")}
                rel = share_files.publish(path, self.cfg["share_root"], folder, lambda r: r in names)
                self.api("POST", "/api/queue", {"op": "edit", "id": it["id"], "file": rel})
                log.info("Copied %s to the share as %s (queue item %s)", os.path.basename(path), rel, it["id"])
            except Exception as err:  # noqa: BLE001
                log.warning("Copying %s to the share failed: %s", os.path.basename(path), err)

    # -------------------------------------------------------- notifications
    def queue_events(self, seq):
        if self.events_seq is None:       # first run: don't replay history
            self.events_seq = seq
            self.save_state()
            return
        if seq <= self.events_seq:
            return
        data = self.api("GET", f"/api/bridge/events?after={self.events_seq}")
        for ev in data.get("events", []):
            if not ev.get("session") or ev.get("type") not in self.cfg["notify_types"]:
                continue
            # "started" right after the bridge's own "sent" says nothing new.
            if ev.get("type") == "started" and self._sent_recently.get(ev.get("item"), 0) > time.time() - 900:
                continue
            if ev.get("type") == "sent":
                self._sent_recently[ev.get("item")] = time.time()
            if ev.get("item"):
                self._last_event[ev["item"]] = ev.get("seq", 0)
            self.notify_q.put(ev)
        self.events_seq = data.get("seq", seq)
        self.save_state()

    def notifier(self):
        while not self.stop.is_set():
            try:
                ev = self.notify_q.get(timeout=1)
            except queue.Empty:
                continue
            if self.outdated(ev):
                log.info("Not telling '%s' about %s %s: something newer happened to it", ev["session"],
                         ev.get("title"), ev.get("type"))
                continue
            if ev.get("_retry_at", 0) > time.time():
                self.notify_q.put(ev)
                self.stop.wait(5)
                continue
            if not self.has_claude():
                log.info("No claude CLI here (%s): not telling '%s' about %s %s", self.cfg["claude_exe"],
                         ev["session"], ev.get("title"), ev.get("type"))
                continue
            outcome, detail = self.notify(ev)
            log.info("Notify '%s' about %s %s: %s (%s)", ev["session"], ev.get("title"), ev.get("type"), outcome, detail)
            tries = ev.get("_tries", 0) + 1
            if tries < NOTIFY_TRIES.get(outcome, 0):
                ev.update(_tries=tries, _retry_at=time.time() + NOTIFY_RETRY_S)
                log.info("Will retry that notification in %d min (attempt %d)", NOTIFY_RETRY_S // 60, tries + 1)
                self.notify_q.put(ev)

    def outdated(self, ev) -> bool:
        """A newer event of the same item waits or was told (e.g. "sent" once it has finished)."""
        return self._last_event.get(ev.get("item"), 0) > ev.get("seq", 0)

    def notify(self, ev) -> tuple[str, str]:
        """Tell one event to its Claude session. Returns notify_outcome()."""
        # The session's name exactly as it is now (diacritics, case), so Haiku has nothing to guess.
        session = claude_sessions.match(ev["session"], [s["name"] for s in claude_sessions.running()]) or ev["session"]
        text = (f"[Printer Share print bridge] Queue item '{ev.get('title')}' ({ev.get('item')}): {ev.get('type').upper()}. "
                f"{ev.get('message') or ''} (at {ev.get('at')}). Queue and comments: tools/pshare/pshare.py queue / prints.")
        prompt = (f'Deliver one message with the SendMessage tool to the session named "{session}" '
                  f"(call ListAgents first if the name does not resolve). The message text is exactly:\n{text}\n"
                  "Send it once, and only to a session with exactly that name. Do nothing else. "
                  "Afterwards reply DONE, or NOT FOUND if no such session exists.")
        try:
            out = subprocess.run([self.cfg["claude_exe"], "-p", "--model", self.cfg["notify_model"],
                                  "--permission-mode", "dontAsk", "--allowedTools", "SendMessage ListAgents ToolSearch",
                                  "--no-session-persistence", "--output-format", "stream-json", "--verbose", prompt],
                                 cwd=self.cfg["notify_cwd"], capture_output=True, stdin=subprocess.DEVNULL, text=True,
                                 timeout=240, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired as err:      # it may have sent the message before it hung
            got = err.stdout or ""
            return notify_outcome(got.decode("utf-8", "replace") if isinstance(got, bytes) else got, None)
        except (OSError, subprocess.SubprocessError) as err:
            return "failed", str(err)
        outcome, detail = notify_outcome(out.stdout, out.returncode)
        if outcome == "failed" and (out.stderr or "").strip():
            detail += " | " + " ".join(out.stderr.split())[-200:]
        return outcome, detail

    # -------------------------------------------------------- plate watch
    def frame(self, path):
        req = urllib.request.Request(self.cfg["server"].rstrip("/") + "/api/bridge/frame",
                                     headers=self._headers())
        with urllib.request.urlopen(req, timeout=30) as resp, open(path, "wb") as f:
            f.write(resp.read())

    def plate_watcher(self):
        import plate_check
        frames = os.path.join(HERE, "frames")
        os.makedirs(frames, exist_ok=True)
        last_door, next_check, misses = None, 0.0, 0
        last_plate, auto_cleared_at = None, 0.0
        while not self.stop.is_set():
            self.stop.wait(5)
            if self.paused or not self.cfg["plate_watch"] or self.job_title or not self.has_claude():
                continue          # the camera check asks Claude (Haiku): no CLI, no check
            try:
                st = self.api("GET", "/api/bridge/status")
            except Exception:  # noqa: BLE001
                continue
            if st.get("plate_watcher") not in (None, self.host):
                last_plate, last_door, misses, next_check = st.get("plate_clear"), st.get("door"), 0, 0.0
                continue          # another computer's bridge watches the plate
            plate = st.get("plate_clear")
            if (last_plate == "off" and plate == "on" and time.time() - auto_cleared_at > 60
                    and st.get("print_status") not in ACTIVE):
                self._learn_reference(plate_check, frames)   # the user cleared it by hand
            last_plate = plate
            need = plate == "off" and st.get("print_status") not in ACTIVE and st.get("online") == "on"
            door = st.get("door")
            if not need:
                last_door, misses, next_check = door, 0, 0.0
                continue
            now = time.time()
            if last_door == "on" and door == "off":
                next_check = now + 8          # door just closed: look shortly
            last_door = door
            if now < next_check:
                continue
            results = []
            for n in range(2):                # two frames, both must say empty
                path = os.path.join(frames, "current.jpg")
                try:
                    self.frame(path)
                except Exception as err:  # noqa: BLE001
                    log.info("Plate check: no camera frame (%s)", err)
                    results = []
                    break
                res = plate_check.check(path, self.cfg["claude_exe"], self.cfg["notify_model"])
                keep = os.path.join(frames, f"check_{time.strftime('%Y%m%d_%H%M%S')}_{'empty' if res['empty'] else 'not'}.jpg")
                os.replace(path, keep)
                results.append(res)
                if not res["empty"]:
                    break
                if n == 0:
                    self.stop.wait(6)
            self._prune_frames(frames)
            if len(results) == 2 and all(r["empty"] for r in results):
                log.info("Plate check: empty (%s), marking the plate clear", results[-1]["reason"])
                try:
                    self.api("POST", "/api/bridge/plate", {"clear": True, "reason": results[-1]["reason"]})
                    auto_cleared_at = time.time()
                except Exception as err:  # noqa: BLE001
                    log.warning("Marking the plate clear failed: %s", err)
                misses = 0
            else:
                misses += 1
                if results:
                    log.info("Plate check: not empty (%s)", results[-1]["reason"])
            next_check = time.time() + (self.cfg["plate_check_slow_s"] if misses >= 6 else self.cfg["plate_check_every_s"])

    def _learn_reference(self, plate_check, frames):
        """The user marked the plate clear: if the camera frame is nearly
        clean (bed at a new height), keep it as another empty reference. A
        frame with something clearly on it is never learned."""
        self.stop.wait(8)
        path = os.path.join(frames, "manual_clear.jpg")
        try:
            self.frame(path)
            score = plate_check.local_score(path)
        except Exception as err:  # noqa: BLE001
            log.info("Learning skipped: %s", err)
            return
        if plate_check.EMPTY_MAX < score < plate_check.NOT_EMPTY_MIN:
            log.info("Plate cleared by hand; learned a new empty reference (score %d): %s", score,
                     os.path.basename(plate_check.add_reference(path)))
        else:
            log.info("Plate cleared by hand; frame score %d, %s", score,
                     "already known" if score <= plate_check.EMPTY_MAX else "not learned (something may be on it)")
        try:
            os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _prune_frames(folder, keep=40):
        shots = sorted(f for f in os.listdir(folder) if f.startswith("check_"))
        for f in shots[:-keep]:
            try:
                os.remove(os.path.join(folder, f))
            except OSError:
                pass

    # -------------------------------------------------------- main loop
    def loop(self):
        while not self.stop.is_set():
            if self.paused:
                self.set_status("paused", "Paused (the page shows the bridge offline)")
                self.stop.wait(3)
                continue
            try:
                res = self.api("GET", "/api/bridge/next")
                if res.get("events_seq") is not None:
                    self.queue_events(res["events_seq"])
                if res.get("legacy_files"):
                    self.publish_legacy(res["legacy_files"], res.get("print_folder") or "print_jobs")
                if res.get("job"):
                    self.run_job(res["job"])
                    continue
                st = res.get("status") or {}
                if not self.share_ok():
                    self.set_status("error", f"HA's share isn't reachable at {self.cfg['share_root'] or '(unknown)'}: no prints")
                elif self.unable():
                    self.set_status("paused", f"No prints while {self.unable()}")
                elif res.get("usable") is False:
                    self.set_status("error", "The app doesn't give this bridge prints (see the page's Print bridge line)")
                else:
                    self.set_status("idle", f"Online{' · DRY RUN' if self.dry_run else ''} · printer {st.get('print_status') or '?'}"
                                            f" · plate {'clear' if st.get('plate_clear') == 'on' else 'not clear'}")
            except Exception as err:  # noqa: BLE001
                log.warning("Poll failed: %s", err)
                self.set_status("error", f"Can't reach Printer Share: {err}"[:120])
                self.stop.wait(20)
                continue
            self.stop.wait(self.cfg["poll_seconds"])


# ------------------------------------------------------------ tray

COLORS = {"starting": (150, 150, 150), "idle": (0, 174, 66), "working": (76, 157, 255),
          "error": (255, 91, 91), "paused": (110, 110, 110)}


def icon_image(color, dry):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(32, 33, 37, 255))
    d.rectangle((18, 16, 46, 30), outline=color, width=5)      # printer head
    d.line((32, 30, 32, 40), fill=color, width=5)
    d.line((14, 48, 50, 48), fill=color, width=6)               # bed
    if dry:
        d.ellipse((42, 2, 62, 22), fill=(255, 176, 32, 255))     # amber dot = dry run
    return img


def single_instance() -> bool:
    """False when another bridge already runs. Windows: a named mutex (a
    localhost port lock failed silently at logon on 2026-11-17, probably a port
    Windows reserved at boot). macOS: an flock on bridge.lock, released by the
    OS when the process ends, even after a crash."""
    if not IS_WIN:
        import fcntl
        fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        globals()["_LOCK"] = fd     # keep it for the process lifetime
        return True
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    handle = k32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return True   # can't tell; better run than not
    if k32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
        return False
    globals()["_MUTEX"] = handle    # keep it for the process lifetime
    return True


def main():
    if not single_instance():
        return                      # the 5-minute watchdog run: already running
    handler = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler], format="%(asctime)s %(levelname)s %(message)s")
    try:
        run()
    except Exception:  # noqa: BLE001
        log.exception("Print bridge crashed")
        raise


def parse_boottime(text: str) -> float | None:
    """`sysctl -n kern.boottime` -> epoch seconds ("{ sec = 1764320000, usec = 0 } Fri Nov 28 ...")."""
    m = re.search(r"\bsec\s*=\s*(\d+)", text or "")
    return float(m.group(1)) if m else None


def booted_at() -> float:
    if not IS_WIN:
        try:
            out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        return parse_boottime(out) or time.time()   # unknown: treat as just booted, so a quit doesn't stick forever
    import ctypes
    ctypes.windll.kernel32.GetTickCount64.restype = ctypes.c_ulonglong
    return time.time() - ctypes.windll.kernel32.GetTickCount64() / 1000


def run():
    b = Bridge()
    if not b.cfg["server"] or not b.cfg["token_file"]:
        log.error("No Home Assistant address: set ha_host in local.json (repo root, see local.example.json) "
                  "or server + token_file in bridge/config.json")
        return
    if b.quit:
        if b.quit_at > booted_at():
            return                  # quit from the tray: stays quit until the next restart
        b.quit = False
        b.save_state()
    log.info("Print bridge %s starting (dry run %s, Studio %s)", VERSION, b.dry_run, b.studio_version)
    threading.Thread(target=b.loop, daemon=True).start()
    threading.Thread(target=b.notifier, daemon=True).start()
    sys.path.insert(0, HERE)
    threading.Thread(target=b.plate_watcher, daemon=True).start()

    import pystray
    from pystray import Menu, MenuItem as Item

    def toggle_dry(icon, _):
        b.dry_run = not b.dry_run
        b.save_state()
        log.info("Dry run %s", b.dry_run)
        refresh()

    def toggle_pause(icon, _):
        b.paused = not b.paused
        b.save_state()
        refresh()

    def quit_app(icon, _):
        b.quit, b.quit_at = True, time.time()   # the watchdog won't restart it until the next restart
        b.save_state()
        log.info("Quit from the tray")
        b.stop.set()
        icon.stop()

    icon = pystray.Icon("PrinterShareBridge", icon_image(COLORS["starting"], b.dry_run), "Printer Share print bridge",
                        Menu(Item(lambda _: b.status_text, None, enabled=False),
                             Item(lambda _: f"Working on: {b.job_title}" if b.job_title else "No print in progress", None, enabled=False),
                             Menu.SEPARATOR,
                             Item("Dry run (don't press Send)", toggle_dry, checked=lambda _: b.dry_run),
                             Item("Pause bridge", toggle_pause, checked=lambda _: b.paused),
                             Menu.SEPARATOR,
                             Item("Open Printer Share", lambda *_: webbrowser.open(b.cfg["public_url"])),
                             Item("Open log", lambda *_: open_file(LOG_FILE)),
                             Item("Quit", quit_app)))

    def _refresh():
        icon.icon = icon_image(COLORS.get(b.state, COLORS["starting"]), b.dry_run)
        icon.title = ("Print bridge: " + b.status_text)[:120]
        try:
            icon.update_menu()
        except Exception:  # noqa: BLE001
            pass

    def refresh():
        if IS_MAC:   # AppKit may only be touched on the main thread; the loops call this from theirs
            from PyObjCTools import AppHelper
            AppHelper.callAfter(_refresh)
        else:
            _refresh()

    b.on_change = refresh
    if IS_MAC:
        try:   # menu-bar icon only, no Dock icon ("accessory" app)
            from AppKit import NSApplication
            NSApplication.sharedApplication().setActivationPolicy_(1)
        except Exception:  # noqa: BLE001
            pass
    icon.run()


def open_file(path):
    if IS_WIN:
        os.startfile(path)
    else:
        subprocess.Popen(["open", path])


if __name__ == "__main__":
    main()
