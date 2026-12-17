#!/bin/bash
# Start the Mac GPU worker by itself after a login or a restart. Run once; safe to run again.
#
#     bash studio-sim/mac/install-autostart.sh            install
#     bash studio-sim/mac/install-autostart.sh remove     undo
#
# It adds one LaunchAgent for this user, com.csstudio.gpu-worker. If a worker already runs, the new one waits for it.
# It runs from the copy in ~/CSStudio/worker (sync-worker.sh), because macOS keeps login items out of Documents.
set -euo pipefail
NAME=com.csstudio.gpu-worker
PLIST=$HOME/Library/LaunchAgents/$NAME.plist
WORKER=$HOME/CSStudio/worker/ob-tools/studio-sim/mac/gpu-worker.sh
LOG=$HOME/CSStudio/gpu-worker.log

if [ "${1:-}" = remove ]; then
    launchctl bootout "gui/$(id -u)/$NAME" 2>/dev/null || true
    [ -f "$PLIST" ] && mv "$PLIST" "$HOME/CSStudio/$NAME.plist.removed-$(date +%Y%m%d%H%M%S)"
    echo "The GPU worker no longer starts by itself."
    exit 0
fi

[ -f "$WORKER" ] || { echo "Run sync-worker.sh first." >&2; exit 1; }
mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
cat >"$PLIST" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$NAME</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$WORKER</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
XML
plutil -lint "$PLIST"
launchctl bootout "gui/$(id -u)/$NAME" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed. The GPU worker starts by itself from now on. Log: $LOG"
