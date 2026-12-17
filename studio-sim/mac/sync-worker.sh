#!/bin/bash
# Copy the GPU worker's code to ~/CSStudio/worker, where a login item may read it (macOS keeps login items out of Documents).
# Part of every update, beside the copies to the machines:
#
#     bash studio-sim/mac/sync-worker.sh
#
# Copies this repo and Griptape's libraries; nothing is deleted, and the Griptape app keeps using its own in Documents.
# It waits for nothing: while the Mac worker runs a job it stops, so a job never sees half an update.
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
TO=$HOME/CSStudio/worker
LIBS=${GRIPTAPE_LIBRARIES:-$HOME/Documents/GriptapeNodes/libraries}
RUNNING=$HOME/CSStudio/share/_farm/queue/running

[ "$REPO" != "$TO/ob-tools" ] || { echo "Run this from the repo, not from the copy." >&2; exit 1; }
if [ -d "$RUNNING" ] && grep -lqs mac-gpu "$RUNNING"/*.json; then
    echo "The Mac worker is running a job. Try again when it's done." >&2
    exit 1
fi
mkdir -p "$TO/ob-tools" "$TO/GriptapeNodes"
[ -d "$TO/GriptapeNodes/libraries" ] || cp -Rpc "$LIBS" "$TO/GriptapeNodes/libraries"   # clones: no extra disk space
rsync -a --exclude __pycache__ "$LIBS/" "$TO/GriptapeNodes/libraries/"
rsync -a --exclude .git --exclude __pycache__ --exclude '*.bak-p2' --exclude /GriptapeNodes "$REPO/" "$TO/ob-tools/"
# The worker's own Griptape settings: the app's, with the library folders swapped for the copies. The file with the
# keys is linked, not copied, so a key changed in the app counts here too. Nothing of the app's is written.
APP="$HOME/Library/Application Support/Griptape Nodes/xdg_config_home/griptape_nodes"
CONF=$TO/config/griptape_nodes
mkdir -p "$CONF"
sed -e "s#$REPO/#$TO/ob-tools/#g" -e "s#$(dirname "$LIBS")#$TO/GriptapeNodes#g" "$APP/griptape_nodes_config.json" >"$CONF/griptape_nodes_config.json"
chmod 600 "$CONF/griptape_nodes_config.json"
[ -e "$CONF/.env" ] || ln -s "$APP/.env" "$CONF/.env"
echo "Copied to $TO. Restart the worker to use it: launchctl kickstart -k gui/$(id -u)/com.csstudio.gpu-worker"
