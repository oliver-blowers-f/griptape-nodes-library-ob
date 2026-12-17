#!/bin/bash
# CS Studio sim: run a farm GPU worker natively on this Mac (Metal/MPS), working the same queue as the
# farm container over the Samba share. Ctrl-C stops it. If the worker stops by itself it is started again after 10 s;
# only one can run at a time (a second one would take the first one's job for a lost one).
#   bash studio-sim/mac/gpu-worker.sh            (SMB_PASS=... if you changed the share password)
set -euo pipefail
if [ -z "${GPU_WORKER_LOCKED:-}" ]; then
    mkdir -p "$HOME/CSStudio"
    GPU_WORKER_LOCKED=1 exec /usr/bin/lockf -k -t 0 "$HOME/CSStudio/gpu-worker.lock" /bin/bash "$0" "$@"
fi
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)                 # griptape-nodes-library-ob (OB TOOLING)
SHARE=$HOME/CSStudio/share

# 1. Studio share (no admin needed for a mount in your home folder).
if ! mount | grep -q " on $SHARE "; then
    mkdir -p "$SHARE"
    mount_smbfs "//csstudio:${SMB_PASS:-csstudio}@localhost:1445/studio" "$SHARE"
fi
[ -d "$SHARE/_farm/queue/pending" ] || { echo "No farm queue at $SHARE/_farm (is the stack up?)" >&2; exit 1; }

# 2. Griptape's own Python (same candidates as batch/run_batch.py).
PY=${GTN_PYTHON:-}
if [ -z "$PY" ]; then
    for c in "/Applications/Griptape Nodes.app/Contents/Resources/engine-bundle/python/bin/python3" \
             "$HOME/Applications/Griptape Nodes.app/Contents/Resources/engine-bundle/python/bin/python3" \
             /Applications/Griptape\ Nodes.app/Contents/Resources/engine-bundle/*/bin/python3 \
             "$HOME/.local/share/uv/tools/griptape-nodes/bin/python" \
             "$HOME/.local/share/uv/tools/griptape-nodes-engine/bin/python"; do
        [ -x "$c" ] && "$c" -c "import griptape_nodes" 2>/dev/null && { PY=$c; break; }
    done
fi
[ -n "$PY" ] || { echo "Couldn't find Griptape Nodes' Python; set GTN_PYTHON" >&2; exit 1; }

# 3. The Mac's existing Griptape config (desktop app's XDG folders: OB TOOLING already registered).
APP=$HOME/"Library/Application Support/Griptape Nodes"
# Run from the copy (sync-worker.sh), it uses the copy's settings and libraries: macOS keeps login items out of Documents.
[ "$REPO" = "$HOME/CSStudio/worker/ob-tools" ] && export XDG_CONFIG_HOME=$HOME/CSStudio/worker/config
[ -d "$APP/xdg_config_home" ] && export XDG_CONFIG_HOME=${XDG_CONFIG_HOME:-$APP/xdg_config_home}
[ -d "$APP/xdg_data_home" ] && export XDG_DATA_HOME=${XDG_DATA_HOME:-$APP/xdg_data_home}
KEYF=$HOME/.config/csstudio/griptape_cloud_key
[ -z "${GT_CLOUD_API_KEY:-}" ] && [ -s "$KEYF" ] && export GT_CLOUD_API_KEY=$(tr -d '[:space:]' <"$KEYF")

export FARM_ROOT=$SHARE/_farm
# Studio paths, plus the container tools a command job names (farm_chain via supervise.py).
export FARM_PATH_MAP="/mnt/studio=$SHARE;/opt/ob-tools=$REPO;/opt/csstudio/venv/bin/python=$PY"
export FARM_RUN_WORKFLOW="$(printf '%q' "$PY") $(printf '%q' "$REPO/batch/gtn_run_workflow.py")"
export PYTORCH_ENABLE_MPS_FALLBACK=1
echo "GPU worker mac-gpu: queue $FARM_ROOT, python $PY"
child=
trap '[ -n "$child" ] && kill "$child" 2>/dev/null; exit 0' INT TERM
while true; do
    "$PY" "$REPO/studio-sim/farmq/farmq.py" worker --pool gpu --name mac-gpu &
    child=$!
    wait "$child" || echo "$(date '+%Y-%m-%d %H:%M:%S') worker stopped (exit $?), starting it again in 10 s"
    sleep 10
done
