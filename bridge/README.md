# Printer Share print bridge

Makes the ▶ button on the page's "Up next" queue start a real print,
by driving **Bambu Studio on this PC**. The printer stays in cloud mode (Bambu
Handy keeps working): Studio signs the print command itself, nothing is bypassed.
It also tells the Claude session named on a queue item what happened to its print.

Runs on **Windows** (tray icon, `install.ps1`) and **macOS** (menu-bar icon,
`install_mac.sh`, bridge 1.5). See [On a Mac](#on-a-mac) for what differs there.

## How a print goes

1. Someone presses ▶ on a queue item that has a `file` (a single-plate `.3mf` on
   this PC). The page only allows it when the plate is marked clear, the printer
   is online and idle, and this bridge is online.
2. The bridge (polling `/api/bridge/next` every 4 s) claims it, starts **its own**
   Bambu Studio window with the file (Studio's `single_instance` is off, so the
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
   that delivers the event to that session with SendMessage.

## File list and previews (bridge 1.2, Printer Share 1.17)

Every 10 min (`files_every_s`) the bridge sends the `.3mf` files under
`file_roots` (local.json, in order;
`pc_files.py`) to `/api/bridge/files`: path, plate count and, for sliced files,
plate 1's time, grams and filaments. The app uses it for **↻ Re-print** on a
history entry (a `.3mf` with the job's name; the first root and shallowest
folder win) and for the queue rows' details. When `/api/bridge/next` lists
`want_thumbs`, the bridge posts that file's `Metadata/plate_1.png` and (1.3,
Printer Share 2.4.1) `Metadata/top_1.png` to `/api/bridge/thumb`. The queue
rows show the top view cropped to the parts and turned 90° counter-clockwise,
which is how the printer camera sees the plate; plate_1.png is drawn from
another corner, so it is what a click enlarges. Files with more than one plate
are listed, but ▶ refuses them.
`python pc_files.py FOLDER...` shows what would be sent.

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
| `pc_files.py` | .3mf file list + previews for the app |
| `install.ps1` | Windows: creates `.venv` (pystray, Pillow), sets autostart, starts it |
| `install_mac.sh` | macOS: creates `.venv` (+ pyobjc), LaunchAgent, starts it |
| `../local.json` | this PC's values: `ha_host`, `public_url`, `printer_name` (the printer's name in Studio), `file_roots`, `python`, `notify_cwd`; optional `token_file`, `shares` (see `../local.example.json`) |
| `config.json` | optional overrides of `DEFAULTS` in bridge.py (git-ignored) |
| `state.json` | dry run / paused / last relayed event |
| `bridge.log` | log (rotating, 1 MB) |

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

- This PC on and logged in; Bambu Studio installed and signed in.
- `claude` CLI signed in for notifications (failed ones, e.g. at the usage
  limit, are retried every 30 min for ~6 h). The normal sign-in can expire; for
  unattended use run `claude setup-token` once.
- Queue items with `file` (absolute path of a single-plate .3mf) and, for
  notifications, `session` (the Claude session's name).

Limitations: plate 1 only (one plate per queue item); Studio may change its UI
in an update (the bridge then fails with what it saw and leaves nothing printed).

## On a Mac

Everything except the Studio driver is the same code: file list and previews,
plate watch, Claude notifications, Dry run / Pause / Quit (menu-bar icon, no Dock
icon). Differences:

- **Install**: `local.json` with Mac paths (see `../local.example.json`), then
  `bash bridge/install_mac.sh`. Needs Python 3.10+ (python.org or Homebrew).
  Autostart is the LaunchAgent `~/Library/LaunchAgents/com.sirprintsalot.bridge.plist`:
  at login, restarted after a crash, not after Quit. Restart it with
  `launchctl kickstart -k gui/$(id -u)/com.sirprintsalot.bridge`; its own output
  goes to `launchd.log`.
- **Token**: mount Home Assistant's `config` share in Finder (Go → Connect to
  Server → `smb://<ha_host>/config`, add it to Login Items so it comes back after
  a restart), or copy `bridge_token.txt` and set `token_file`.
- **▶ needs Accessibility**: allow the Python that `install_mac.sh` prints under
  System Settings → Privacy & Security → Accessibility. `studio_mac.py` starts
  its own Studio process (Studio's *single instance* preference must be off) and
  presses Slice plate / Print plate / Send through Accessibility (AXPress; if a
  control can't be pressed that way, a click is sent to that Studio process
  only, the mouse doesn't move). It also finds Slice plate / Print plate in
  Studio's menu bar if the buttons have no Accessibility name.
- **Not tested on a real Mac yet** (2026-11-28). Before switching Dry run off, run
  `.venv/bin/python studio_mac.py probe --file <a single-plate .3mf>`: it opens
  its own Studio window and writes what Accessibility sees to `probe_<time>.txt`.
  Then `probe --pid <that pid> --click "Slice plate"`, and after slicing
  `--click "Print plate"`, then probe again to see the Send dialog (probe never
  presses Send). If the names differ from the Windows ones (`Slice plate`,
  `Print plate`, `Send print job`, `Send`, `Printer`), adjust `studio_mac.py`.
  If Studio's own buttons don't show up at all, the driver needs another way
  (e.g. recognising the text on screen); ▶ then fails with a clear message and
  prints nothing.
- **When ▶ fails** (bridge 1.5.1+), the message on the page says what Studio
  showed: its windows' texts without the menu bar, a question attached to a
  window marked `sheet:`, and whether another Bambu Studio was running. The full
  Accessibility tree of that moment is saved as `probe_fail_<time>.txt` in the
  bridge folder (the last 10 are kept).
- **The Mac must be awake** for ▶, the file list and the plate watch, like the
  PC. A MacBook that sleeps with the lid closed takes the bridge offline (the
  page shows it).
