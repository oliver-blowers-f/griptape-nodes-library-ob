# Studio sim progress

Spec: https://claude.ai/artifact/SgdaxKXLzGfrpsVQ39FPV5 (Claude Doc, decisions in its Questions table).

## Decisions (Oliver, 2026-12-11)
- All three machines are containers from ONE shared image; farm on CPU; optional Mac GPU worker later.
- Colima (no Docker Desktop licence). VM ceiling 28 GB of 64 GB.
- Studio = named Docker volume `studio` at /mnt/studio + Samba container for the Mac (smb://localhost:1445/studio).
- Own farm queue (farmq), no Deadline / AWS for now. New Flow project for the sim. No fal.ai in tests.
- Kickoff runs on the SUPERVISOR machine. All three machines have Flow access and upload to Flow.
- Artist + supervisor: browser desktop with their own Griptape engine.

## Deviation from the spec (to confirm with Oliver)
- The shared image is based on LinuxServer **webtop (Ubuntu 24.04, XFCE)**, not Rocky Linux 9: it is the only
  verified arm64 browser-desktop base, and using it for all three machines keeps it ONE image. The farm just
  skips the desktop (compose overrides its entrypoint). Rocky parity can come back when moving to AWS.

## Log
- 2026-12-11 16:30 Phase 1 files written (cloud session): compose.yaml, image/Dockerfile, requirements,
  csstudio-init / csstudio-farm entrypoints, supervisor dashboard service, farmq.py + 7 tests (pass).
  NOT yet built or run on the Mac.
- 2026-12-11 16:20 Mac session: Docker found = **Docker Desktop 4.102.0** (engine 29.10.1, compose v5.8.1), already
  running; VM set to 8 GB RAM / 18 CPU. No Colima, no Homebrew. CLI is in ~/.docker/bin (not on PATH in non-login
  shells: `export PATH=$HOME/.docker/bin:$PATH`). Used Docker Desktop instead of Colima for this first build.
  flow_key + griptape_cloud_key present; CA copied to image/certs/csstudio-ca.crt. `docker compose build` started.
- 2026-12-11 16:30 Build 1 FAILED: `E: Unable to locate package python3.12` - the `webtop:ubuntu-xfce` tag is now
  **Ubuntu 26.04 (Python 3.14)**, and torch 2.7.0 has no 3.14 wheels. Fix in image/Dockerfile: apt no longer
  installs python; `uv` (copied from ghcr.io/astral-sh/uv) installs standalone Python 3.12 into
  /opt/csstudio/python and builds the venv (UV_NATIVE_TLS=1 for the corporate CA). Build 2 started.
- 2026-12-11 16:40 Build 2 OK (image 3b088d6e5440, 4.96 GB). `up -d`: farm crash-looped, two fixes:
  1. `Security violation: Requested utility csstudio-farm does not match executable name: /usr/lib/cargo/bin/coreutils/env`
     (26.04's Rust coreutils `env`) -> shebangs now `#!/bin/bash` (csstudio-farm, csstudio-init) and
     `#!/opt/csstudio/venv/bin/python` (farmq.py; also avoids the system Python 3.14).
  2. `/bin/bash: /opt/csstudio/bin/csstudio-farm: Permission denied` - repo files are mode 600 on the Mac, so uid 1000
     could not read them -> Dockerfile final RUN now `chmod 755` the scripts and farmq dir.
  **Smoke test PASSED**: all 4 machines up (nas healthy); farm/super/artist/init share image id 3b088d6e5440;
  `hello` job done on farm-w2 (log shows "hello from the farm"); :8090 queue page, :8080 dashboard, https :3001 and
  :3002 desktops all HTTP 200; venv Python 3.12.16, torch 2.7.0+cpu, OpenEXR/OCIO/shotgun_api3 import; artist
  /mnt/studio is read-only and /mnt/studio/work writable (compose volume subpath works). Idle RAM: artist 496 MB,
  super 462 MB, farm 56 MB, nas 22 MB. Not checked: Finder SMB mount, desktops in a browser.
  Note: Docker Desktop VM is 8 GB, so farm's 14g mem_limit is really capped at ~7.7 GB. Raise to 28 GB in
  Docker Desktop > Settings > Resources (or move to Colima) before real jobs.

- 2026-12-11 16:40 Paused by Oliver. Agreed: stay on Ubuntu for the sim (Nuke stays on the Mac: Foundry ships Linux
  Nuke for x86_64 only, the containers are aarch64; Rocky 9 when moving to AWS). Viewing: install the desktops as
  Chrome apps and use *.localhost names; proxy / VNC-RDP is optional later. NEXT (Oliver): Griptape on the image.
  The griptape-nodes 0.109.0 package is already in the venv; what's left is engine setup (see step 0 below).

## Next steps
0. NEXT: Griptape engine in the image: non-interactive `griptape-nodes init` (API key from
   /run/secrets/griptape_key, workspace on the volume, register /opt/ob-tools library), start the engine as a
   webtop service on super + artist (not farm), confirm the web editor connects to each; farm runs workflows headless.
1. DONE 2026-12-11 (Docker Desktop): build + smoke test. Left: Finder SMB mount, open desktops in browser,
   decide Docker Desktop vs Colima and raise VM memory to 28 GB.
3. Phase 1 real job: copy a 10-frame Pine shot into the volume, run Denoise + Lens on the farm via farmq
   (run_batch.py with GTN_PYTHON=/opt/csstudio/venv/bin/python); measure time and memory (`docker stats`).
4. Phase 2: bridge writes farmq jobs instead of starting run_batch (flow_bridge.py change), path map,
   new Flow project, FLOW_BRIDGE=1. Per-machine Flow script users (csstudio_farm/_super/_artist).
5. Phase 3: Griptape engine on super + artist desktops (check editor connects; 3 engines one account),
   Kickoff from super, Nuke filename filter on the Mac (/mnt/studio -> /Volumes/studio).

## Unverified assumptions to check on first build
- `dockurr/samba` image env vars (NAME/USER/PASS/UID/GID) and macOS Finder on port 1445.
- Compose `volume.subpath` support in Colima's Docker (artist work/ mount); fallback: second named volume.
- torch 2.7.0 / OpenEXR / opencolorio arm64 wheels install cleanly; `shotgun_api3` from PyPI.
- Corporate proxy may also block `docker pull` inside Colima; then add the CA to the Colima VM.
