# CS Studio sim

Three studio machines on the Mac, all from **one image** (`csstudio:latest`), sharing one Docker volume:

| Machine | Container | Open it at | Storage |
| --- | --- | --- | --- |
| Render farm | `farm` | http://localhost:8090 (queue page) | `/mnt/studio` read-write |
| Supervisor / Producer | `super` | https://localhost:3002 (desktop), http://localhost:8080 (dashboard) | `/mnt/studio` read-write (Kickoff ingests plates) |
| Artist | `artist` | https://localhost:3001 (desktop) | `/mnt/studio` read-only, `/mnt/studio/work` read-write |
| Studio share | `nas` | Finder: `smb://csstudio@localhost:1445/studio` (password `csstudio`) | serves the volume |

Spec: https://claude.ai/artifact/SgdaxKXLzGfrpsVQ39FPV5 · progress: [PROGRESS.md](PROGRESS.md)

## One-time setup (Mac)

```bash
brew install colima docker docker-compose
mkdir -p ~/.docker/cli-plugins && ln -sfn "$(brew --prefix)/opt/docker-compose/bin/docker-compose" ~/.docker/cli-plugins/docker-compose
colima start --vm-type vz --cpu 6 --memory 28 --disk 120
```

The Linux VM only takes memory as the containers use it; 28 GB is a ceiling, not a reservation.

Corporate CA (the office proxy breaks TLS without it):

```bash
cp ~/.config/csstudio/ca-bundle.pem image/certs/csstudio-ca.crt
```

Secrets are read from `~/.config/csstudio/flow_key` and `~/.config/csstudio/griptape_cloud_key` (never copied into the image).

## Start / stop

```bash
cd ~/Documents/GitHub/griptape-nodes-library-ob/studio-sim
docker compose up -d --build     # first build downloads ~3-4 GB (PyTorch CPU)
docker compose ps
docker compose down              # stop; the studio volume survives
docker compose down -v           # stop AND wipe the studio volume
```

The repo itself is mounted read-only at `/opt/ob-tools` in every machine, so library changes need no rebuild.

## Smoke test (phase 1)

```bash
docker compose exec farm farmq submit --name hello -- python -c "print('hello from the farm')"
open http://localhost:8090        # job goes pending -> running -> done; click "log"
```

Image-sharing check: `docker compose images` shows the same image id for `farm`, `super` and `artist`.

## Farm queue (farmq)

`farmq` is our own tiny farm: jobs are JSON files in `/mnt/studio/_farm/queue/{pending,running,done,failed}`,
workers claim a job by renaming it (so two workers never take the same job), a failed job retries once,
logs go to `_farm/logs/`. Pools: `cpu` (farm workers) and `gpu` (optional worker on the Mac, phase 4).

```bash
farmq submit [--pool cpu] [--name NAME] [--meta flow_task=123] -- <command...>
farmq list | farmq requeue <job_id> | farmq worker --pool gpu --name mac
```

Tests: `python -m pytest studio-sim/tests`.

### Send a workflow to the farm (artist + supervisor desktops)

- **Applications > Graphics > Send workflow to farm**: pick a saved workflow (`.py`, starts in
  `/mnt/studio/work/<machine>/griptape`), give a job name, choose the pool (`cpu` = farm container,
  `gpu` = the Mac worker below). It shows the job id; watch it at http://farm.localhost:8090.
- Or in the file manager: right-click a `.py` > **Send to farm**.
- Or in a terminal: `farmq submit-workflow WORKFLOW.py [--pool cpu|gpu] [--name N] [--set "Node.param=value"]`.

The workflow must be on the studio share. The farm runs it headless with `csstudio-run-workflow`
(Griptape config in `/mnt/studio/_farm/home`, workspace `/mnt/studio/_farm/griptape`, OB TOOLING registered).
Results: `_farm/jobs/<id>.result.json`, log `_farm/logs/<id>.log`.

### Results come back into your graph

Jobs sent from Griptape's **Publish > CS Studio Farm** (or Send to farm) record which machine sent them
(`submitter_host`: the hostname, `mac` on the Mac), the workflow and a `submit_id`. When the job finishes:

1. The farm writes `_farm/results/<job>.json` (every node's output values, encoded with Griptape's own value
   codec) and saves a copy of the workflow with those values filled in as `<workflow>_farm_<job>.py` next to
   the original (in `/mnt/studio/work/<machine>/griptape`), so it shows in Griptape's workflow list.
   Outputs that use the workflow's default `{outputs}` folder already land next to the workflow.
2. OB TOOLING, loaded in your Griptape Nodes app, watches the farm for your machine's finished jobs
   (every 5 s, background thread; only where the farm is reachable: `/mnt/studio/_farm` or the Mac's
   `~/CSStudio/share/_farm`). If that workflow is **open**, it puts the values onto the matching nodes and
   marks them resolved, the same events a local run sends, so the graph looks as if it rendered here.
   Save to keep them. A notification says "Results loaded into your open graph".
3. If the workflow isn't open (or its nodes changed), a notification offers **Open saved copy**, which opens
   the filled-in copy in Griptape. Failed jobs get a notification with the log path.

Each job is delivered once (state in `~/.local/state/ob_tools/farm_delivered.json`); jobs older than 24 h
are ignored. Turn the watcher off with `OB_FARM_WATCHER=0`. After updating OB TOOLING, quit and reopen the
Griptape Nodes app so it loads the new library.

### GPU worker on the Mac

```bash
bash studio-sim/mac/gpu-worker.sh
```

Mounts the share at `~/CSStudio/share` if needed (`SMB_PASS=...` if you changed it), then works the `gpu`
pool with the Griptape Nodes app's own Python and the Mac's existing Griptape config (OB TOOLING,
keys), with MPS. Paths `/mnt/studio/...` are mapped to the share. Ctrl-C stops it; the share stays mounted
(`umount ~/CSStudio/share` to remove it).
