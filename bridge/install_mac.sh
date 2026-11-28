#!/bin/bash
# Sets up the Printer Share print bridge on a Mac (run again after moving the folder):
#  - .venv with pystray, Pillow and pyobjc (menu-bar icon, image checks, Accessibility)
#  - LaunchAgent ~/Library/LaunchAgents/com.sirprintsalot.bridge.plist: starts the
#    bridge at login and restarts it after a crash. Quit from the menu-bar icon
#    exits normally, so it stays quit (until the next login; the bridge itself
#    stays quit until the Mac restarts).
#  - starts it now (--no-start: only at the next login)
# The Windows counterpart is install.ps1.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.sirprintsalot.bridge"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
START=1
[ "${1:-}" = "--no-start" ] && START=0

# Python 3.10+: local.json "python" (repo root), else python3 on PATH.
PY="$(plutil -extract python raw -o - "$HERE/../local.json" 2>/dev/null || true)"
[ -n "$PY" ] || PY="$(command -v python3 || true)"
if [ -z "$PY" ] || ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "Needs Python 3.10 or newer (python.org installer or Homebrew), or set \"python\" in local.json." >&2
    exit 1
fi
[ -x "$HERE/.venv/bin/python" ] || "$PY" -m venv "$HERE/.venv"
"$HERE/.venv/bin/python" -m pip install --quiet --disable-pip-version-check \
    pystray Pillow pyobjc-framework-Cocoa pyobjc-framework-Quartz pyobjc-framework-ApplicationServices

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$HERE/.venv/bin/python</string>
        <string>$HERE/bridge.py</string>
    </array>
    <key>WorkingDirectory</key><string>$HERE</string>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
    <key>ThrottleInterval</key><integer>60</integer>
    <key>ProcessType</key><string>Interactive</string>
    <key>LimitLoadToSessionType</key><string>Aqua</string>
    <key>EnvironmentVariables</key>
    <dict><key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
    <key>StandardOutPath</key><string>$HERE/launchd.log</string>
    <key>StandardErrorPath</key><string>$HERE/launchd.log</string>
</dict>
</plist>
EOF
echo "LaunchAgent: $PLIST"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "$START" = 1 ]; then
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    echo "Started (menu-bar icon)."
fi

REAL="$("$HERE/.venv/bin/python" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
cat <<EOF

Still to do by hand:
 1. Accessibility (only for the print button): System Settings -> Privacy & Security ->
    Accessibility -> + -> Cmd+Shift+G, paste: $REAL
    and switch it on. Then: launchctl kickstart -k gui/$(id -u)/$LABEL
    (a Python update can change that path: allow the new one then).
 2. The token: mount Home Assistant's config share in Finder (Go -> Connect to Server ->
    smb://<ha_host>/config) and add it to Login Items, or copy
    printer_share/bridge_token.txt somewhere and set "token_file" in local.json.
 3. Check what Bambu Studio shows to Accessibility before switching Dry run off:
    $HERE/.venv/bin/python $HERE/studio_mac.py probe --file /path/to/a/single-plate.3mf
EOF
