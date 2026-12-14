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
- 2026-12-14 09:31 Supervisor desktop showed "WebSocket disconnected". Cause: the stack was stopped cleanly on
  2026-12-11 16:38 (Selkies "stopped by signal"; no OOM, restarts=0) and only came back when Docker Desktop
  started (09:14) and the containers started at 09:29:40. The open tab lost its socket while super was down and
  didn't reconnect. super is healthy now (Selkies up on 3001 inside, https://localhost:3002 returns 200, 606 MB /
  6 GB). No restart or change needed. Fix: reload the tab. To avoid it, start Docker Desktop and wait for the
  containers to be Up before opening the desktops.
- 2026-12-14 09:45 Griptape Nodes in the XFCE Applications menu (artist + super). Added image/bin/csstudio-griptape
  and image/share/griptape-nodes.desktop (installed to /usr/share/applications, Categories=Graphics, icon
  applications-graphics; desktop-file-validate passes on both). Use: Applications menu > Graphics > Griptape Nodes.
  First click per machine: `gtn init --no-interactive` with the key from /run/secrets/griptape_key, workspace
  /mnt/studio/work/<hostname>/griptape, standard library downloaded there; OB TOOLING registered from a writable
  rsync copy /config/ob-tools (no .venv/.git/__pycache__/studio-sim); config in /config/.config/griptape_nodes.
  Then an xfce4-terminal "Griptape Nodes engine" runs `gtn engine` (close it to stop the engine), and Chromium opens
  https://nodes.griptape.ai once the log says "Engine is ready". Clicking again while the engine runs just opens
  the editor. Log: /config/.local/state/csstudio-griptape.log. /config/.cache is root-owned in the volume, so the
  launcher points XDG_CACHE_HOME/UV_CACHE_DIR at /config/.local/cache.
  VERIFIED on artist (run as abc on DISPLAY :1): engine 0.117.0 / app 0.109.0 ready, signed in as Oliver's account,
  OB TOOLING v0.9.2 + standard library 0.93.0 loaded (OB TOOLING flagged FLAWED: "installs components older than..."
  dependency warning, same family as the Mac; it still loads), terminal + Chromium windows opened. Test engine
  stopped afterwards. Super: workspace writable, not yet run (first click configures it).
  UNVERIFIED: signing in to auth.cloud.griptape.ai inside the desktop Chromium (Oliver does this once per desktop)
  and the editor attaching to that machine's engine; with engines on the Mac + super + artist on one account,
  check the editor's engine picker selects the right one. OB TOOLING's torch/transformers deps were not exercised.

- 2026-12-14 10:36 "Send to farm" + Mac GPU worker. Added image/bin/csstudio-run-workflow (farm's FARM_RUN_WORKFLOW:
  one-time headless setup via `csstudio-griptape --setup` with GTN_WORKSPACE=/mnt/studio/_farm/griptape, HOME
  /mnt/studio/_farm/home, flock'd; then `gtn libraries sync` if the standard library is missing, because a headless
  run does NOT download it and every node becomes a placeholder; then gtn_run_workflow.py). csstudio-griptape now
  honours GTN_WORKSPACE. Desktops: image/bin/csstudio-send-to-farm (zenity chooser in work/<host>/griptape, name +
  cpu/gpu form, `farmq submit-workflow`, notify + info with job id and http://farm.localhost:8090), menu entry
  "Send workflow to farm" (Graphics), Thunar right-click "Send to farm" on *.py via /custom-cont-init.d/
  50-csstudio-thunar (merges into /config/.config/Thunar/uca.xml). zenity + libnotify-bin in the image. compose:
  FARM_RUN_WORKFLOW on farm; artist mounts subpath _farm/queue/pending read-write (rest of _farm stays read-only).
  mac/gpu-worker.sh: mounts //csstudio@localhost:1445/studio at ~/CSStudio/share, Griptape app Python, the app's
  XDG config (OB TOOLING), GT_CLOUD_API_KEY from ~/.config/csstudio/griptape_cloud_key, MPS fallback,
  `farmq worker --pool gpu --name mac-gpu`. README sections added. Rebuilt, `up -d farm super artist`.
  VERIFIED: 11 farmq tests pass (in farm container). Test workflow /mnt/studio/work/artist/griptape/farm-hello.py
  (Start Flow -> End Flow, passes `shot`), submitted as abc from artist: cpu job done on farm-w1/w2 (shot sh010,
  sh030 after rebuild), gpu job done on mac-gpu over the share (sh020, 3.3 s). Worker stopped; share left mounted.
  UNVERIFIED: the zenity dialogs / menu / Thunar click by hand (desktop file validates, uca.xml entry present),
  a real GPU workload (NAFNet/SAM) on mac-gpu, Thunar picking up uca.xml if it was already running at start.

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
- 2026-12-14 10:10 Griptape Nodes DESKTOP app installed (artist + super). The griptape-nodes-desktop GitHub repo is
  not public; griptapenodes.com/griptape-nodes-desktop links S3 builds: macOS arm64/x64 .dmg, Windows x64 Setup.exe,
  Linux x64 AND arm64 AppImage (`ai.griptape.nodes.desktop-linux-arm64-stable.AppImage`, 281 MB, app 0.33.0; bundles
  engine 0.117.0, its own Python, git and editor 135). The site shows a EULA before download (data-eula), so the
  app is used under Griptape's EULA. Dockerfile downloads it, `--appimage-extract` to /opt/griptape-nodes-desktop
  (818 MB, no FUSE needed), icon to /usr/share/pixmaps. New launcher image/bin/csstudio-griptape-desktop: runs
  `csstudio-griptape --setup` (same workspace/OB TOOLING/key config in ~/.config/griptape_nodes), then AppRun
  --no-sandbox with APPIMAGE=AppRun (its Velopack updater crashes without $APPIMAGE) and
  GTN_DESKTOP_DISABLE_UPDATES=1 (update by rebuilding the image). Log: /config/.local/state/griptape-nodes-desktop.log.
  Menu: Applications > Graphics > "Griptape Nodes" (desktop app) and "Griptape Nodes (browser)" (old launcher).
  Rebuilt, `up -d super artist` (farm not restarted; it's on the old image until next up).
  VERIFIED on artist as abc on DISPLAY :1: app alive 30 s, no crash, opens to Sign In (Activate with a License /
  Log in with Griptape Cloud), EngineService starting; then closed. dbus "system_bus_socket" errors are harmless.
  UNVERIFIED: sign-in, whether the app's engine reads ~/.config/griptape_nodes (OB TOOLING + /mnt/studio workspace)
  or keeps its own settings, and running the browser-launcher engine and the app at once (don't: likely port clash).
- 2026-12-14 10:57 Desktop app sign-in window never opened. CAUSE (log): the app skips xdg-open on Linux and
  spawns `chromium-browser` directly; the real /usr/bin/chromium-browser has no --no-sandbox and exits
  ("No usable sandbox"). Also the app registers gtn:// (its Auth0 PKCE callback, APP_URL_SCHEME=gtn) to
  griptape-nodes.desktop = the BROWSER-editor launcher, so the callback would have missed the app. FIX:
  image/bin/chromium-browser shim (/opt/csstudio/bin is ahead of /usr/bin; execs the webtop's /usr/bin/chromium
  wrapper, which adds --no-sandbox); griptape-nodes-desktop.desktop gets MimeType=x-scheme-handler/gtn; launcher
  sets CHROME_DESKTOP=griptape-nodes-desktop.desktop, runs `xdg-mime default ... x-scheme-handler/gtn`, and skips
  --setup for a gtn:// arg (hands URL to running instance). Copied into running super + artist, xdg-mime set,
  update-desktop-database; image rebuilt (containers NOT restarted). VERIFIED: chromium-browser opens a window
  on super :1 (needs XAUTHORITY=/config/.XDG/Xauthority from a docker exec shell). UNVERIFIED: full sign-in
  round trip (gtn:// callback reaching the running app).
- 2026-12-14 11:35 "CS Studio Farm" publish target in OB TOOLING (Publish menu of the desktop app). Engine 0.117 API
  (same in 0.106): LibraryManager.on_register_event_handler(PublishWorkflowRequest, handler, library_data,
  PublishWorkflowRegisteredEventData(display_name, get_publish_options, ...)) from an AdvancedNodeLibrary; dialog
  field values reach the handler as request.metadata (keyed by field name); engine saves the workflow before
  calling the handler. NEW: ob_tools/advanced_library.py (registered via "advanced_library_path" in
  griptape-nodes-library.json; registers only when a farm root with queue/ exists: $FARM_ROOT, /mnt/studio/_farm or
  ~/CSStudio/share/_farm, and farmq.py is found; never raises at load), ob_tools/publishers/farm.py (pure logic:
  options Pool cpu|gpu + Job name, path check /mnt/studio or ~/CSStudio/share -> /mnt/studio, farmq
  submit_workflow, message with job id + http://farm.localhost:8090), tests/test_farm_publisher.py (8 tests).
  Library json backup: scratchpad only (one-line change). VERIFIED: repo tests 319 passed/38 skipped before,
  327/38 after. Mac .venv engine 0.106 registers OB TOOLING (3.1 s) with publisher 'CS Studio Farm' (share is
  mounted, so it shows on the Mac too). Artist: library re-synced into /config/ob-tools (super too); headless
  bundled engine 0.117 loaded OB TOOLING (created /config/ob-tools/.venv, 692 MB), got options, published
  farm-hello -> job 20261214T113005_0b7ac2 done on farm-w2 (GTN_BATCH_RESULT ok). UNVERIFIED: the GUI Publish
  dialog itself (running desktop apps on super/artist must be restarted to load the new library code).
- 2026-12-14 13:50 "CS Studio Farm" missing from the desktop app's Publish menu on super/artist. CAUSE: the desktop
  app runs its engine with its OWN XDG_CONFIG_HOME (~/.config/Griptape Nodes/xdg_config_home), so it never read the
  launcher's ~/.config/griptape_nodes config; its onboarding set workspace /config/Documents/GriptapeNodes and
  registered only standard + diffusers, so OB TOOLING (and the publisher) never loaded. Code was fine.
  FIX: image/bin/csstudio-griptape gains `register CONF` (shared) and `--setup-app`: after the app's onboarding,
  writes workspace /mnt/studio/work/<host>/griptape + OB TOOLING into the app's config and its gtn-workspace.json
  (the farm can only read workflows saved on /mnt/studio). csstudio-griptape-desktop calls --setup-app on every start.
  Copied into running super + artist and applied (both configs now list /config/ob-tools/...). Copied super's
  nano_banana_singleimg_flow.py into the new workspace (old one untouched at /config/Documents/GriptapeNodes).
  Repo tests 338 passed/38 skipped. Image NOT rebuilt (scripts in image/bin; next build picks them up).
  Mac app config already registers the repo library and the share's _farm/queue exists, so it should list the
  target there; its workspace is ~/Documents/GriptapeNodes, so Mac publishes need the workflow saved under
  ~/CSStudio/share. UNVERIFIED: GUI menu after app restart (apps were open; not killed).
- 2026-12-14 14:30 Farm results back into the submitter's graph (Oliver picked "fill my open graph, saved copy
  backup"). NEW ob_tools/publishers/farm_results.py (pure: submitter_host ($CSSTUDIO_HOST, 'mac' on macOS, else
  short hostname), job meta {workflow_name, workflow_file (/mnt/studio path), submitter_host, submit_id},
  saved-copy path, results serialisation, pending_deliveries (own host, done/failed, not delivered, < 24 h),
  DeliveryState (~/.local/state/ob_tools/farm_delivered.json), plan_values, notify argv: notify-send -A/-w,
  zenity, osascript dialog on the Mac). NEW ob_tools/farm_watcher.py (daemon thread, 5 s poll; applies values
  on the engine loop via run_coroutine_threadsafe: engine.open_workflows + workflow_registry.absolute_path to
  find the open workflow, runtime.objects for nodes, decode_value, parameter_output_values, state RESOLVED,
  ParameterValueUpdateEvent + NodeResolvedEvent via runtime.execution_event; "Open saved copy" =
  RefreshWorkflowRegistryRequest + OpenWorkflowRequest(workflow_id); fallback opens the folder).
  advanced_library starts it from after_library_nodes_loaded (only when farm.available(); never raises).
  publishers/farm.py submit() records the meta; csstudio-send-to-farm passes the same meta.
  farmq.workflow_argv adds spec["farm"] {job_id, root, meta, path_map}; run_job copies farm_results /
  saved_copy / result_file from the runner's record onto the job. batch/gtn_run_workflow.py: only for
  spec["farm"] jobs, after the run writes _farm/results/<job>.json (engine try_encode per output, control
  params skipped, unencodable noted) and SaveWorkflowRequest(display_name "<name> (farm <job>)") then moves the
  file to <workflow>_farm_<job>.py next to the original (mapped for the Mac GPU worker); sets
  OB_FARM_WATCHER=0 so batch/farm runs never start a watcher. Outputs: workflows' {outputs} are already
  workflow-relative (nano banana run wrote into work/super/griptape/outputs), so no workspace override.
  Tests: repo 338 -> 356 passed (38 skipped), farmq 11 -> 12. LIVE: farmq.py + csstudio-send-to-farm copied
  into farm/super/artist, OB TOOLING re-synced into /config/ob-tools (super, artist), farm restarted (workers
  reload farmq; resyncs its library copy), image rebuilt (containers not recreated).
  VERIFIED: farm job 20261214T141621_8b2e7c (farm-hello, shot sh777) -> results json + saved copy with
  resolution='resolved' and is_output values. Headless engine 0.117 on artist with farm-hello open:
  _start_farm_watcher() + publisher submit -> job 20261214T142301_c1d74a done -> watcher thread applied it
  (End Flow resolved, ParameterValueUpdateEvent + NodeResolvedEvent emitted); not-open case -> notification
  with copy; open_copy opened the copy as a second open workflow. Test jobs marked delivered in artist's
  state file; their two farm-hello_farm_*.py copies are left in work/artist/griptape as examples.
  NOT VERIFIED: the editor redrawing the values in the GUI (needs the app restarted on super/artist/Mac so it
  loads the new OB TOOLING), the notification popups/click on the desktops, the Mac (engine 0.106 in .venv
  has no open_workflows: falls back to notification), after_library_nodes_loaded starting it in the app
  (headless LocalWorkflowExecutor here didn't load libraries; the publisher uses the same hook and works).

