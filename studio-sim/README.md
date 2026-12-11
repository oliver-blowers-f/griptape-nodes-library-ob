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
