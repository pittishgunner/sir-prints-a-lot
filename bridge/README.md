# Printer Share print bridge

Makes the ▶ button on the page's "Up next" queue start a real print,
by driving **Bambu Studio on this computer**. More than one computer may run
it (bridge 1.6, app 2.10): whichever is online and free takes the print. The printer stays in cloud mode (Bambu
Handy keeps working): Studio signs the print command itself, nothing is bypassed.
It also tells the Claude session named on a queue item what happened to its print.

Runs on **Windows** (tray icon, `install.ps1`) and **macOS** (menu-bar icon,
`install_mac.sh`, bridge 1.5). See [On a Mac](#on-a-mac) for what differs there.

## How a print goes

1. Someone presses ▶ on a queue item that has a `file` (a single-plate `.3mf` on
   Home Assistant's share, named by its path there: `print_jobs/cube.3mf`). The
   page only allows it when the plate is marked clear, the printer is online and
   idle, and a print bridge is online.
2. A bridge (polling `/api/bridge/next` every 4 s) claims it, copies the file
   from its mount of the share to `jobs/<item>/` here (a network hiccup can't
   break it while Studio works; removed afterwards), starts **its own**
   Bambu Studio window with that copy (Studio's `single_instance` is off, so the
   user's Studio windows are never touched), presses **Slice plate**, then
   **Print plate**, and reads the **Send print job** dialog: time, grams,
   printer, warnings, whether Send is enabled.
3. It refuses (shown on the page as "Not sent" with the reason) when Studio
   shows any warning or Send is disabled, when the printer isn't
   `printer_name`, or when the plate/printer state changed meanwhile.
4. Otherwise it presses **Send**, waits until the printer reports
   prepare/running, reports "Sent", and closes its Studio window. If the printer
   doesn't start within 7 min, the window is left open for a look.
5. Every step shows live on the queue item. Events (sent, refused, failed,
   started, finished, cancelled) are stored by the app (MariaDB since
   Printer Share 1.16; read-only copy `/config/printer_share/export/events.json`); for
   items with a `session`, the bridge runs a short headless `claude -p` (Haiku)
   that delivers the event to that session with SendMessage. Delivered = SendMessage
   took it (read from the run's tool calls, not from Haiku's words, 1.6.7); that is
   never sent twice. An event a newer one of the same item has overtaken is dropped.

## Print files on HA's share (bridge 1.6, app 2.10)

Queued files live on Home Assistant's `share`, in the app's print folder
(option `print_folder`, default `print_jobs`). The app reads them itself
(plates, time, grams, colours, previews, re-print matches), so no computer has to
send lists, and every bridge reaches the same files:

- **This computer's mount of the share**: `\<ha_host>\share` on Windows,
  `/Volumes/share` on a Mac (Finder: Go → Connect to Server →
  `smb://<ha_host>/share`, and add it to Login Items), or local.json
  `shares`.`share`. Every request says whether it is there (`X-Bridge-Share`); a
  bridge without it gets no prints and the page says so.
- **Queueing**: `pshare.py queue add "..." --file <local .3mf>` copies the file
  to `<share>/print_jobs/` (the same file is reused; another file of that name
  that a queued item still uses gets `_2`). Re-sliced? `queue edit ID --file` again.
- **Items from before 2.10** name a computer's own path: the bridge on that
  computer copies the file to the share and points the item there by itself
  (`legacy_files` in `/api/bridge/next`).

## Several computers

- Each bridge is known by its host name. Any online bridge that is 1.6 or newer
  and reaches the share may take a print; the claim is locked, so only one gets it,
  and only that one may report on it.
- While it works (slicing can take 15 min) it sends a heartbeat every 30 s; a
  bridge silent for 5 min while working: the print is marked failed with its name.
- One bridge watches the plate on the camera (`plate_watcher`, it keeps the job
  while online), so the camera isn't asked twice.
- Notifications: an item's Claude session runs on the computer that queued it
  (pshare sends its host name); only that computer's bridge tells it. Items
  without one are told by the plate watcher.
- The **`claude` CLI** is needed for notifications and the camera plate check. A
  bridge without it (1.6.4) says so: another bridge with it does both, and it skips them.
- A bridge in **Dry run** (1.6.3) leaves prints to a live bridge that is online,
  and takes them only when it is the only one, so a test setup never steals a real print.
- Quitting one bridge is fine: another online one takes the next print.

## Plate watch (camera)

While the plate is marked "needs clearing" and the printer is idle, the bridge
grabs a camera frame (`/api/bridge/frame`) 8 s after the door closes and every
5 min (15 min after 6 "not empty" answers in a row). Two "empty" answers 6 s
apart mark the plate clear (`/api/bridge/plate`), shown as "✓ Plate clear
(camera)". It never starts a print. `plate_check.py`:

1. **Local comparison (free, ~1 s)**: the frame is aligned (scale + shift; the bed
   stops at a different height after each print) to each empty-plate reference
   `frames/ref_empty*.jpg`; clearly different pixels inside the plate (minus an
   edge margin) are counted after an erosion that drops crumbs and texture
   noise. ≤ 40 = empty, ≥ 250 = not empty.
2. **In between only**: Haiku (`claude -p`, Read tool) compares the frame with the
   reference. Uses your Claude plan; if it's unavailable (usage limit) the answer
   is "not empty", i.e. you click "Plate cleared" yourself as before.

Calibration (2026-11-17, 13 frames): empty plate and plates with a filament
crumb 0; empty plate with the bed lower 119 (now a learned reference → 0); parts,
also dark grey on the dark plate, 341–11541; missing plate (bare heatbed) 5166.

**Learning**: when you mark the plate clear by hand while the printer is idle,
the bridge takes a frame; if it scores between 40 and 250 (nearly clean, bed at a
new height) it's kept as another reference (newest 8 kept; `ref_empty.jpg` is
never removed). A frame with something clearly on it is never learned. Retake
`ref_empty.jpg` if the camera or the plate changes. Every decision's frame is kept
as `frames/check_<time>_<empty|not>.jpg` (last 40).

## Files

| File | What |
|---|---|
| `bridge.py` | tray / menu-bar app: loop, job steps, notifications (pystray) |
| `studio_job.ps1` | Windows Studio driver: `prepare` / `send` / `close` (JSON lines on stdout) |
| `uia.ps1` | Windows UI Automation helpers; clicks are posted to the control, the mouse doesn't move |
| `studio_mac.py` | macOS Studio driver (Accessibility, pyobjc): same actions and output, plus `probe` |
| `convert_3mf.py` | 1.6.6: a project made for another printer (a MakerWorld profile for a P1S, say) converted for this one with this computer's Studio presets (`resources/profiles/BBL`; on a Mac `Contents/Resources/profiles/BBL`), as switching the printer in Studio does |
| `claude_sessions.py` | 1.6.7: names of the Claude sessions running here, finding the one meant (also used by pshare) |
| `share_files.py` | HA's share from this computer: its mount, share paths, copying a file there (also used by pshare) |
| `install.ps1` | Windows: creates `.venv` (pystray, Pillow), sets autostart, starts it |
| `install_mac.sh` | macOS: creates `.venv` (+ pyobjc), LaunchAgent, starts it |
| `../local.json` | this PC's values: `ha_host`, `public_url`, `printer_name` (the printer's name in Studio), `python`, `notify_cwd`; optional `token_file`, `shares` (see `../local.example.json`) |
| `config.json` | optional overrides of `DEFAULTS` in bridge.py (git-ignored) |
| `state.json` | dry run / paused / last relayed event |
| `bridge.log` | log (rotating, 1 MB) |
| `jobs/` | the local copy of the file being printed (git-ignored, removed after each print) |

Autostart: scheduled task **Printer Share - print bridge** (install.ps1): at logon
(1 min delay) and every 5 min it runs the base `pythonw.exe` with `bridge.py`. A
copy that finds the bridge running exits at once (named mutex), so the 5-minute
run restarts it after a crash or a failed start (tested: back within 3½ min).
Quit in the tray stays quit until the PC restarts. (Until 2026-11-17 it used a
Run-key entry and a localhost port lock; that start failed silently after a reboot.)

## Tray menu

Status line · current job · **Dry run** (on by default: everything except
pressing Send; the item shows "Not sent: Dry run …") · **Pause** (the page
shows the bridge offline) · Open Printer Share · Open log · Quit.
Icon: green = online, blue = working, red = can't reach the app, grey = paused,
amber dot = dry run.

## Auth

`/api/bridge/*` accepts only the token in
`\\<ha_host>\config\printer_share\bridge_token.txt` (the app creates it; on a Mac
`/Volumes/config/printer_share/bridge_token.txt`, or local.json `token_file`)
and only from the LAN (requests through Cloudflare are refused).

## Needs

- This computer on and logged in, with HA's share mounted; Bambu Studio installed and signed in.
- `claude` CLI signed in for notifications (when Claude couldn't run,
  e.g. at the usage limit, they are retried every 30 min for ~6 h). The normal sign-in can expire; for
  unattended use run `claude setup-token` once.
- Queue items with `file` (a single-plate .3mf on HA's share) and, for
  notifications, `session` (the Claude session's name; `pshare.py ... --session me`
  = the session running it, a shortened name is completed).

Limitations: plate 1 only (one plate per queue item); Studio may change its UI
in an update (the bridge then fails with what it saw and leaves nothing printed).

## On a Mac

Everything except the Studio driver is the same code: file list and previews,
plate watch, Claude notifications, Dry run / Pause / Quit (menu-bar icon, no Dock
icon). Differences:

- **Install**: `local.json` with Mac paths (see `../local.example.json`), then
  `bash bridge/install_mac.sh`. Needs Python 3.10+ **from python.org**: Homebrew's
  Python is blocked by macOS's Local Network permission ("No route to host" while
  curl works, even with its switch on); python.org's (Developer ID signed) works.
  Autostart is the LaunchAgent `~/Library/LaunchAgents/com.sirprintsalot.bridge.plist`:
  at login, restarted after a crash, not after Quit. Restart it with
  `launchctl kickstart -k gui/$(id -u)/com.sirprintsalot.bridge`; its own output
  goes to `launchd.log`.
- **Token**: mount Home Assistant's `config` share in Finder (Go → Connect to
  Server → `smb://<ha_host>/config`, add it to Login Items so it comes back after
  a restart), or copy `bridge_token.txt` and set `token_file`. A Mac sometimes drops
  SMB mounts on its own (no restart, Login Items don't bring them back until the next
  login): the bridge then logs "No token at … is HA's config share mounted?" and the
  page shows the share missing. Connect to both shares again in Finder.
- **A Mac doesn't send prints yet**: Studio doesn't show the printer it picked to
  Accessibility, so the bridge refuses every print. Since 1.6.5 it tells the app,
  which gives prints to another bridge when one is online (the page's tooltip says
  "can't read Studio's printer").
- **▶ needs Accessibility**: allow the Python that `install_mac.sh` prints under
  System Settings → Privacy & Security → Accessibility. `studio_mac.py` starts
  its own Studio process (Studio's *single instance* preference must be off) and
  presses Slice plate / Print plate / Send through Accessibility (AXPress; if a
  control can't be pressed that way, a click is sent to that Studio process
  only, the mouse doesn't move). It also finds Slice plate / Print plate in
  Studio's menu bar if the buttons have no Accessibility name.
- **Accessibility**: allow the exact interpreter `install_mac.sh` prints
  (`.../Versions/3.13/bin/python3.13`); adding `Python.app` alone is not enough.
  Run from a terminal or a Claude session, `studio_mac.py` uses *that* app's
  Accessibility permission instead, so test what the bridge sees as a launchd job.
- **What Studio shows a Mac** (Studio 02.09, macOS 27, tested 2026-12-02): the
  project window (title = file name) and the left sidebar are visible to
  Accessibility; the top toolbar (Slice plate, Print plate) and 3D view are not,
  nor in the menu bar. So the driver sends Studio's own shortcuts to its Studio
  process only: **Cmd+R** slices, **Cmd+Shift+G** opens the "Send print job" dialog
  (it never sends; asked every 10 s until the plate is sliced). The dialog's time,
  grams, plate and status texts are readable, but **the printer name and the Send
  button are not**: until that is solved, a Mac bridge refuses every print with
  "Couldn't read which printer Studio picked" (nothing is sent). Probe:
  `.venv/bin/python studio_mac.py probe --file <a single-plate .3mf>` writes what
  Accessibility sees to `probe_<time>.txt` (it never presses Send).
- **A locked Mac can't print**: Studio ignores the keys the driver sends while the
  screen is locked (screenshots still work). From bridge 1.6.2 a locked Mac, or one
  nobody is logged in to, tells the app and gets no prints (another computer's
  bridge takes them; the page's "Print bridge" line says why).
- **When ▶ fails** (bridge 1.5.1+), the message on the page says what Studio
  showed: its windows' texts without the menu bar, a question attached to a
  window marked `sheet:`, and whether another Bambu Studio was running. The full
  Accessibility tree of that moment is saved as `probe_fail_<time>.txt` in the
  bridge folder (the last 10 are kept).
- **The Mac must be awake** for ▶, the file list and the plate watch, like the
  PC. A MacBook that sleeps with the lid closed takes the bridge offline (the
  page shows it).
