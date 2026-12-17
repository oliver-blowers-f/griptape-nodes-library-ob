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

- 2026-12-14 15:40 Local Qwen agents + Kickoff planner on Qwen (Oliver: keep running costs to hardware and Griptape,
  no Claude in the loop). NEW ob_tools/agents/ (Griptape Agent on OllamaPromptDriver, qwen4:35b-a3b-q4_K_M, num_ctx
  32768 per request): roles.py (supervisor/artist/wrangler read/write roots, <root>/_agents/roles.json overrides),
  guard.py (read inside read roots, create NEW files only inside write roots, no delete/rename/overwrite; refusals
  to <root>/_agents/audit/<role>.jsonl), orders.py (JSON work orders, claim by rename, pending/claimed/done),
  memory.py (role notes, studio inbox, show notes), tools.py, agent.py, CLI `python -m ob_tools.agents`.
  NEW ob_tools/core/kickoff/qwen.py + node KickoffPlanQwen "Kickoff Plan Shot (Qwen)" (ob_tools/nodes/kickoff_qwen.py,
  registered after KickoffShotBrief; library 0.9.2 -> 0.9.3). NEW batch/qwen_replan_check.py. `ollama` (0.6.5)
  added to image/requirements.txt (not rebuilt) and installed into the running super + artist venvs and repo .venv.
  Tests: 12 new; repo 356 -> 368 passed (38 skipped).
  VERIFIED: re-plan of pine05 + pine06 with Qwen (~/CSStudio/qwen_check/20261214T153328/report.md): 10 shots, same
  task list on 9, 0 parse failures, 139 s model time (5.7-22.2 s/shot, ~100 tok/s). Differs on pine05_001_0030: Qwen
  read "reduce the red stain" as cleanup, Claude as replace_look (and Qwen asked about it). Qwen also merged
  pine05_001_0020's buoys + ropes into 2 objects (Claude: 4). Agent smoke test, artist role, real Qwen: order
  20261214T153630_fc381d done in 19.2 s (plan_v001.md + role note); order 20261214T153659_0d6a08 asked for a write
  into publish/ -> refused by the guard, logged in _agents/audit/artist.jsonl, file written in work/ instead and
  escalated to supervisor (order 20261214T153712_805a62 left pending). Scratch show /mnt/studio/shows/agent_test.
  NOT WORKING: the harness inside the artist container. Artist mounts /mnt/studio read-only (only work/ and
  _farm/queue/pending are writable), so it can't create _agents/, claim orders or write memory/ or shows/*/work.
  The smoke test ran the artist role in super (same image, same guard). Needs a decision on artist mounts or on
  where agent inboxes, memory and show work folders live.
- 2026-12-14 15:55 Ingest folder for the pipeline-flexibility test: /mnt/studio/ingest/pine_agents_test/ (Mac:
  ~/CSStudio/share/ingest/pine_agents_test/). plates/sh_0010..sh_0050 = full v001 Pine plates (145/45/145/101/145
  frames, 8.2 GB, files 444 / dirs 555, owner abc) + briefs.csv (plate_path,brief,colourspace,first_frame; Oliver's
  5 briefs verbatim; ACES2065-1; first_frame 1076 on sh_0030/sh_0050 as in the pine05/06 CSV). Kickoff's
  read_shot_csv in super parses all 5 rows and finds every plate. Kickoff not run.
- 2026-12-14 15:55 Mac libraries on the studio machines (applied 15:51 on Oliver's OK). Mac has standard 0.92.1,
  diffusers 0.10.0, advanced-media 0.73.0 (+ patches/advanced-media-dino-sam2-device-dropdown.patch), opencolorio
  1.0.0, openexr 0.5.0, flow-production-tracking 0.2.0, OB TOOLING. Containers have standard 0.93.0 (d7215d80,
  newer than the Mac's fcd9f94f) everywhere, diffusers 0.10.0 only in super's desktop app, OB TOOLING.
  NEW image/share/gtn-libraries.json (the Mac set: standard/diffusers/advanced-media by @stable like the Mac config,
  opencolorio/openexr/FPT pinned to the Mac's commits) + image/bin/csstudio-libraries (additive only: adds missing
  libraries to a config, clones missing ones, applies the SAM2 device patch, never moves/updates/deletes an
  existing library). csstudio-griptape --setup / --setup-app call it; Dockerfile copies the manifest. Files copied
  into the running super/artist/farm (configs backed up as *.bak-20261214-1550) and run on: farm headless config
  (/mnt/studio/_farm/griptape/libraries), super + artist browser/headless config (work/<host>/griptape/libraries)
  and desktop-app config (/config/Documents/GriptapeNodes/libraries). Added diffusers + advanced-media (Mac's
  commits b856fa50 / ac3164cf, SAM2 device patch applied) and opencolorio/openexr/FPT at the Mac's commits;
  standard left at 0.93.0 (newer than the Mac's 0.92.1); super's desktop-app diffusers (219b5683) left as it was.
  VERIFIED headless engine 0.117 load (LoadLibrariesRequest) in super/artist/farm: all 7 libraries load. GOOD:
  OpenColorIO, FPT. FLAWED: OB TOOLING (torch shadows engine torch), OpenEXR + standard (deprecated-node warnings),
  Diffusers + Advanced Media (load, but "needs compute cuda, mps": their nodes can't execute on the CPU-only ARM64
  containers; GPU work stays on the Mac gpu worker). Farm's OB TOOLING copy then refreshed to 0.9.3 (rsync
  without --delete; a --delete dry run listed nothing to remove). farm-hello jobs 20261214T155305_187ab1 and
  20261214T155358_9f72e4 (after the 0.9.3 refresh) done on farm-w1.
  Image not rebuilt (next build picks the files up). Desktop apps need a restart to load the new libraries.
- 2026-12-14 16:05 Artist agents run in the ARTIST container (Oliver's decision card 15:59: "Artist container, narrow
  write"). compose.yaml: artist keeps /mnt/studio read-only and gets volume-subpath rw mounts (same style as work/
  and the farm queue) for _agents/inbox/artist, _agents/inbox/supervisor/pending (send only), _agents/audit,
  memory/roles/artist, memory/observations and shows (shot work folders; publish/ is protected by Kickoff's
  444/555 on disk; agent_test's hand-made publish set to 444/555 too, the only show). Folders created first, then
  `docker compose up -d --no-deps artist` (recreated only artist; it picked up the current image). Recreating drops
  live /opt changes, so re-applied: csstudio-libraries + gtn-libraries.json + csstudio-griptape, `ollama` 0.6.5 in
  /opt/csstudio/venv (all already in the image files; a rebuild makes them stick). /config (OB TOOLING 0.9.3 copy,
  Griptape configs) and the library clones on the volume survived.
  VERIFIED in artist: desktop https://localhost:3001 -> 200; headless engine loads all 7 libraries (same fitness as
  before). As abc, OS refuses (Read-only file system / Permission denied): memory/studio, mkdir memory/rules,
  memory/roles/supervisor, _agents/inbox/wrangler, _agents/inbox/supervisor/claimed, ingest/, publish/,
  shows/agent_test/publish/sh0010/x; the shot work folder is writable. Real Qwen orders run in artist:
  20261214T160117_aeafa2 done 18.8 s (plan_v002.md + role note, no refusals); 20261214T160136_1cf096 done 18.9 s,
  publish write refused by the guard + audit log, overwrite of work/approved.txt refused ("agents never
  overwrite"), escalated to supervisor (20261214T160152_b4a6c0 pending, with 20261214T153712_805a62).
  CAVEATS: publish/ read-only is by file mode, so a process running as abc could chmod it back (the agent tools
  can't); memory notes: the model writes its own "date [tag]" prefix, so lines get it twice, and one note counts
  attempts wrongly ("third confirmation").
- 2026-12-14 16:07 Agent note fix (memory.py strips a model-typed date/[tag] and appends "(order <id>)"; MemoryTool
  passes the order id; add_note told to write only what tool results confirmed; +1 test): repo 369 passed / 38 skipped;
  OB TOOLING resynced into super/artist/farm (no --delete; dry run: nothing to delete); order 20261214T160623_604e91
  in artist done 11.7 s, note now single-prefixed with its order id.

## 2026-12-14 16:20 — Kickoff v004 on Qwen + farm one-task research

- `workflows/kickoff-workflow-v004.py`: v003 with "Plan Shot (Claude)" (Describe Image) replaced by
  KickoffPlanQwen "Plan Shot (Qwen)" at the same spot in the For Each group. Wired reference_image and
  prompt from Kickoff Shot Brief, reply -> Kickoff Write Plan.reply. The Claude provider/model values are gone.
  A copy (is_template false) is in ~/Documents/GriptapeNodes. Library 0.9.3 -> 0.9.4, v004 listed after v003.
- Headless build in super: v003 and v004 both 13 nodes, 0 placeholders, 24 connections, 0 errors.
- `CSSTUDIO_OLLAMA_HOST=http://host.docker.internal:11434` in compose's shared env, plus a default in
  csstudio-griptape, csstudio-griptape-desktop and csstudio-run-workflow (also copied live into super/artist/farm).
- Dry Kickoff in super (job: /mnt/studio/work/super/griptape/kickoff_dry/job.json, approve off,
  Provision dry_run on): 125 s wall, Qwen 107 s over 5 shots. Stopped at Review; nothing reached Flow.
  Show folder: /mnt/studio/shows/pine_agents_test (24-frame test plates in publish, 5 plans in plans/).
  0010 + 0050 -> missing_workflows (genai_shot_replace, static_conversion); 0020/0040 cleanup; 0030 replace_look+replace.
- Research (no build): farm one-task = `farmq submit ... run_batch.py <1-row csv> --tasks <id>` (what the
  bridge itself does), output template ../../../../work/{shot}/{task}/v###/. See the report for details.

## 2026-12-14 16:25 — Agents phase 2: Supervisor routing (dry)

- Added ob_tools/agents/route.py, supervise.py, tests/test_route.py; orders.py updated (supervisor may send
  to "human"; old copy kept as orders.py.bak-p2). Tests: 379 passed, then 387 with farm_chain's.
- New batch/farm_chain.py (+ tests/test_farm_chain.py, run_batch mocked): runs a Supervisor job spec's tasks
  in order, one run_batch.py call each like flow_bridge (one-row CSV, tasks.json, --runs-dir
  <show>/supervisor/batch_runs/<shot>, --tasks <id>); plate hand-off, comp elements as upstream_elements;
  stops at the first failure; report in <show>/supervisor/chain/. No Flow.
- Synced into super/artist (/config/ob-tools) and farm (/mnt/studio/_farm/home/ob-tools); /opt/ob-tools is the repo mount.
- Dry `supervise /mnt/studio/shows/pine_agents_test --all` in super: 0020/0030/0040 -> farm (pool gpu),
  0010/0050 -> artist (2 build_task orders). Nothing submitted, no order run. farm_chain --dry-run on 0030: planned denoise.

## 2026-12-14 16:45 — 0040 farm run; cleanup = Nano + LTX on the chain; 10 test frames

- Real run (Oliver, 16:26): 0040 chain on the Mac GPU worker (farmq job 20261214T162823_eb3e22, attempts 1):
  denoise 64.6 s, lens 19.9 s, cleanup (FLUX) 256.6 s $0.03, comp 60.4 s; all ok. Fixes: farmq maps command
  jobs' argv/cwd through FARM_PATH_MAP; gpu-worker.sh maps /opt/ob-tools and the container python; farm_chain maps spec paths.
- Oliver (16:40): the chain's cleanup is Cleanup Look -> Cleanup Paint, like Flow. supervise.run_tasks reuses
  kickoff plan.flow_tasks (removals fold into replace; >241-frame shots keep FLUX cleanup). Note: plan.frame_count
  is the ingested count, so that rule only triggers on full-length ingests.
- Test frames: Kickoff default and minimum 24 -> 10 (ingest.py, node message, kickoff-workflow-v004 + GriptapeNodes copy).
  LTX Shot Edit has no frame minimum (max 241, 20-30 fps); Nano Banana works on stills.
- Tests 394 passed / 38 skipped. Synced to super/artist/farm. Dry supervise (orders to a scratch root
  /mnt/studio/work/super/supervise_dry): 0020/0040 -> denoise, lens, cleanup_look, cleanup_paint, comp.

## 2026-12-14 17:00 — Flow project pine_agents_test (id 355) + farm chain Flow reporting

- Oliver (decision 16:46): plans approved (approved_by "Oliver (decision 16:46)"; originals in
  shows/pine_agents_test/_backup_plans_20261214). Provisioned with Kickoff's provision code from CS Studio Template:
  1 sequence, 5 shots, 21 tasks, all wtg (no csq, no bridge). Shot plate paths are the Mac's (~/CSStudio/share/...).
  Show flow_config.json written by kickoff_flow.bridge_config.
- New batch/farm_flow_report.py (runs in ~/.csstudio-flow-venv, calls flow_bridge.report_job). farm_chain reports
  each ok/failed task when the spec has "flow" (supervise adds <show>/flow_config.json) or --flow-config;
  no Flow Python / Flow down -> logged in the chain report, chain carries on. Only the Mac can report (key + venv).
- Backfilled 0040: Versions 8079 denoise, 8080 lens, 8081 cleanup (FLUX, on Cleanup Paint, remark
  "FLUX cleanup (pre-switch) test run"), 8082 comp; tasks -> rev, CS Output = publish copies; Cleanup Look left wtg.

## 2026-12-14 17:15 — Approve one shot is enough; Kickoff v005 with "Hand to Supervisor"

- Nothing needed all plans approved (Review passes with >=1, Provision skips unapproved shots); now says
  "waiting for approval: <shot> (provisioned on a later run once approved)". Test: a later-approved shot is added, earlier untouched.
- New node KickoffHandToSupervisor (submit default on, resubmit default off) + workflows/kickoff-workflow-v005.py
  (v004 with Start Bridge replaced by it); library 0.9.5; copies in ~/Documents/GriptapeNodes and super /config/Documents/GriptapeNodes.
  Headless build in super: 13 nodes, 0 placeholders, 24 connections.
- supervise: remembers what it handed on (supervisor/handed.json; pine_agents_test seeded with 0040 + the 2 artist orders),
  farm chains queued with --attempts 1. farm_flow_report maps container paths in a show's flow_config.json.
- Super can reach Flow: flow_key secret linked to ~/.config/csstudio/flow_key, CA bundle copied (+ compose mount),
  CSSTUDIO_FLOW_PYTHON (compose + launchers), flow_call falls back to the engine's python.
- Test ingest: /mnt/studio/ingest/pine_agents_test2/briefs.csv (0020, 0040). Tests 407 passed / 38 skipped.

## 2026-12-15 10:45 — Kickoff looks for references, asks in text boxes, delivers at plate size (library 0.9.6)

- New ob_tools/core/kickoff/references.py: shots named in a brief are looked up in the show's CSV shots, elements in the
  shot's elements folder, paths on disk. Found -> plan.references; not found -> plan.missing_inputs (text box on the card:
  path, "shot 30" or note; a path is copied into publish/<shot>/elements). plan.delivery = plate size unless the brief names one.
- Planner prompt: lists all shots, asks for "references", states delivery, no resize/file questions. Any that slip through are dropped.
- Review Plans completes plans made before this (approvals kept). Supervise passes references, notes, still_missing, delivery to
  farm jobs and artist orders. New memory rule file delivery-rules.md (Mac + super); existing rule files untouched.
- Not built: scaling to a delivery size other than the plate's (the card warns).
- Qwen re-plan of test01 in scratch /mnt/studio/work/super/replan_check_20261215: 0010 finds shot 20, no questions, 2560x1440.
- Tests 428 passed / 38 skipped; v005 builds in super. Backups: scratchpad p7.

## 2026-12-15 10:22 — Reply box for every planner question (library 0.9.7; Oliver's card 10:18)

- Review Plans card: each question has a reply box. Saved on the next run in plan.answers [{question, answer, when}] and with the
  shot in project.json, so a re-plan passes them to Qwen and answered questions (also reworded) aren't asked again.
- Sent with farm job specs and artist orders ("answers"). Not put in farm task descriptions: parse_objects reads every line as an
  object. The card says to edit the Remove/Replace lines when an answer changes them. Answering a "4K?" question sets plan.delivery.
- Boxes no longer redraw the card while typing, so moving from one box to the next keeps focus.
- Tests 432 passed / 38 skipped; v005 builds in super. Backups: scratchpad p8.

## 2026-12-15 10:50 — Farm address from super; first real Kickoff v005 run (test02)

- Oliver's run queued 3 farm jobs (0020, 0030, 0040), one per shot. The canvas said http://localhost:8090, which is dead inside
  super; now http://farm:8090 (super) and localhost (Mac). Kickoff Progress says "running on the farm" instead of "bridge NOT running".
- OPEN: the farm chain runs Replacement Look -> Object Replacement without waiting for the look's approval in Flow (the bridge waits).

## 2026-12-15 10:49 — Farm waits for Replacement Look approval (closes the OPEN item above)

- batch/farm_chain.py stops after a task in the show config's autopilot_wait (replace_look; cleanup_look doesn't wait) and writes
  status "waiting_approval" plus the rest of the job to supervisor/chain/. The farm job itself shows as done.
- ob_tools/agents/resume.py (`supervise <show> --resume [--watch|--start]`): once the look's Flow TASK is apr/fin, queues
  `<shot>_after_replace_look` from the newest approved Version. Reads Flow only. supervisor/resume.json = what was sent, resume.log = log.
  Holds on: look not reported to Flow, next task already queued/running, frames missing, shot resubmitted since.
- Hand to Supervisor starts the watcher (one per show, outlives the app). studio-sim/image/services/svc-csstudio-resume starts it
  again when super starts: in the image from the next build, NOT installed in the running container, not tested on a restart.
- Tests: tests/test_resume_chain.py (25). Checked in super against real Flow, read-only, with a dummy farmq.
  Scratch: /mnt/studio/work/super/resume_check_20261215 (its test watcher may still be running; it has nothing to send).

## 2026-12-15 10:56 — Farm page: refresh button, progress bars, task lists

- studio-sim/farmq/farmq.py: the page polls /api/status every 5 s (Refresh, Pause); bar per job, elapsed time, est. cost, "needs approval",
  click a job for its tasks with time/cost/log. /api/jobs is unchanged. Task logs: only .log files on the studio volume.
- batch/farm_chain.py writes <show>/supervisor/progress/<job spec>.json as each task starts and ends (live now; no worker restart needed).
  Frames n/m come from counting the running task's new EXRs; not for looks, and paid steps write theirs at the end.
- test02's three finished jobs got progress files made from their chain reports.
- NOT LIVE YET on :8090 (or super's :8080): the farm container runs its own copy of farmq.py, and csstudio-farm exits if the page process stops, so
  it takes: docker cp studio-sim/farmq/farmq.py csstudio-sim-farm-1:/opt/csstudio/farmq/farmq.py; docker restart csstudio-sim-farm-1.
  An image rebuild includes it too. Tests: tests/test_farm_progress.py (13).

## 2026-12-15 11:00 — New farm page live; why the artist agent never started (nothing built yet)

- Farm page copied into csstudio-sim-farm-1 and restarted on Oliver's OK (queue empty). Super's :8080 page still runs the old copy.
- Artist agent: nothing starts it. `python -m ob_tools.agents --role artist` was only ever run by hand (14 Dec); no service in compose or the image.
  Ollama, model, packages and folder permissions are fine from artist.
- Starting it wouldn't be enough: its tools are text files, notes and orders only. It can't build, run or look at a workflow.
- Caps: spend_cap_shot (briefs CSV / CSV editor "Cap $") becomes the order's budget_usd but nothing enforces it; spend_cap_project is
  checked only by flow_bridge.py, so NOT on farm chains. test02 has neither set.
- Inbox: 2 stale pine_agents_test orders (show moved to shows/_old) ahead of test02's 2. Flow: 0010/0050 Denoise sit on csq with no runner.

## 2026-12-15 11:02 — Spend caps work on the farm

- batch/farm_chain.py: over_cap() before each paid step (same list as flow_bridge.CLOUD_TASKS), caps read live from project.json; spent() joins
  runs/costs.csv, chain reports and progress files, each run once. Stop = chain status "over_cap", Flow task failed with the reason, farm job failed.
  Blank/0 = no limit. Unreadable project.json stops paid steps. Steps with an unknown price count as $0.
- Kickoff Project now takes a changed "Cap $" for a shot already in the show (ingest.update_caps): blank keeps it, 0 removes it.
- Farm page label "spend cap" is in studio-sim/farmq/farmq.py but NOT in the running farm container yet (shows "failed" until the next copy + restart).
- Tests: tests/test_farm_caps.py (14). No paid runs, no Flow writes.

## 2026-12-15 11:04 — Artist desktop app has no engine: licence sessions

- main.log 09:52:51: "Session allocation denied: No sessions available". Super's app was running then; same on 14 Dec 11:40. Signed in fine.
- Headless runs use the API key secret, not a licence session: farm-hello in artist ran with the app's engine down
  (/mnt/studio/work/artist/headless_check_20261215). Nothing changed.

## 2026-12-15 11:16 — Griptape's sidebar agent runs headless on local Qwen (research, nothing installed)

- It lives in the engine: retained_mode/managers/agent_manager.py (RunAgentRequest -> AgentManager), agents/pydantic_ai/runner.py.
  Tools = the engine's own MCP server (servers/mcp.py SUPPORTED_REQUEST_EVENTS), also started headless on :8125/mcp.
- Providers: griptape_cloud (default, billed), ollama, lmstudio, anthropic, custom... (drivers/cloud_models.py). Config agent.providers / agent.active_provider.
- Test in artist: /mnt/studio/work/artist/sidebar_agent_check_20261215 (sidebar.py, own config, NO Griptape key, licence not used).
  run 1: no workflow open -> every graph call refused, agent stopped and asked. Fix: OpenWorkflowRequest(create_flow=True), then
  send RunAgentRequest through that WorkflowRuntime. run 2: 3 nodes in 42 s, ran headless twice with new values, right output.
  run 3: Start -> DenoiseNAFNet -> LensUndistort -> End in 114 s with the cs-studio-workflow-builder skill; wiring checked, not run.
- Running/resolving nodes and closing workflows need approval (GTN_APPROVAL_REQUIRED_REQUESTS): our script decides, so it is where the spend check goes.

## 2026-12-15 11:50 — Artist agent builds workflow drafts (local Qwen); one-frame test, approved in Flow, before the full shot

- New: ob_tools/agents/{draft,build_workflow}.py; changed agent, orders, resume, __main__, batch/{farm_chain,farm_flow_report,run_batch,
  gtn_run_workflow}.py, cs-studio-workflow-builder skill (test_frame). Guide: batch/KICKOFF_GUIDE.md "Missing workflows". Suite 524 passed, 38 skipped.
- Building: Griptape's sidebar agent in its own engine process, no keys, every run refused. ~4-7 min a draft. Fixes found on the way: the engine
  allows one wrong tool call in a row (raised to 6 in our process only); exact example paths in the brief.
- Gate: one frame -> Flow (placeholder task) -> Approved -> full shot from a copy with the approved still locked. Rehearsed free with colour bars in
  artist (work/artist/gate_check_20261215). NOT yet run with a paid node or reported to the real Flow. The test frame is the clip's OPENING frame.
- Paid drafts need a cap set (blank = doesn't run), their estimate must fit in it, and it counts as spent when Griptape gives no price.
- test02 0010: draft v001 (LTX 2.3 Pro 1440p 8 s) and v002 (LTX 2.5 Pro 1080p 6 s, enlarged), not run. No cap set.
  Use v001. v002 passed the check of the time, but its EXR writers aren't matched to the plate (no reference_exr); draft.check now catches that.
- Artist service: studio-sim/image/services/svc-csstudio-artist, PAUSED by default, in the image source only (not in the running machine).
- Orders: 2 stale pine_agents_test orders moved to _agents/inbox/artist/parked. 0050's order still pending. No Flow writes, no paid runs.

## 2026-12-15 11:55 — 0010 one-frame test ran for real (Oliver's OK): $0.13, waiting for approval in Flow

- Cap set to $2 in project.json (backup project.json.bak-20261215-cap). test02's approval watcher runs in super (pid 24688, --every 60).
- Farm job 20261215T114806_1d7c6d: Denoise 27 s, Lens 14 s, draft v001's frame 37 s. Flow task Genai Full Shot = rev; watcher waits for Approved.
- Frame: work/test02_001_0010/genai_full_shot/v001/…001001.exr. The island is already in full view, so a pan up reveals nothing. Also black bars of
  6-7 px top/bottom (Nano Banana's 2752x1536 isn't exactly 16:9, the resize step pads): only in the overscan, the visible 2560x1440 is clean,
  but the still that goes to LTX has them (5 and 3 px).
- The gate works with a real paid node and real Flow. NOT yet proven: the approval -> full shot step with the paid LTX node.

## 2026-12-15 12:02 — 0010 draft v003 one-frame test: water only, waiting for approval in Flow ($0.13; 0010 total $0.27 of $2)

- v003 = v001 with new still/video prompts (opens on water, island out of frame above) and Rescale `fill` instead of `fit` (no black lines).
- Flow: Version test02_001_0010_genai_full_shot_v002 (id 8211), rev. v001's Version (8180) untouched. Single-frame Versions get no thumbnail/movie.
- Bug fixed: farm_chain.run_batch took the last run folder BY NAME, so a repeated/resumed shot (steps numbered from 01 again) read an older 03_<task>
  result. This run was first reported to Flow with v001's frame (extra note 7663) and its cost missed; re-reported from the existing frame, no new render.
  Old chain record: shows/test02/supervisor/corrected_20261215/. Other shots had one run each, so weren't affected.
- resume.py: the approved Version picks which test goes on (v001's frame -> draft v001, v002's -> draft v003). Watcher restarted (pid 24840).
- Suite 527 passed, 38 skipped. Synced to super, artist, farm. Not yet proven: approval -> full shot with the paid LTX node (~$1.28).

## 2026-12-15 13:32 — Single-frame Versions get a picture in Flow

- flow_bridge.attach_still + make_proxy.py --still: one frame, or a sequence whose movie can't be made, uploads a JPEG (<name>_still.jpg beside the
  frames, same ACES 2.0 SDR sRGB transform, cropped to the display window) as thumbnail and Uploaded Movie. Re-sending a report adds a missing one.
  Cause: a path to one frame has no ####, so it counted as 0 frames and was skipped.
- Uploaded to 0010's Genai Full Shot Versions v001 (8180) and v002 (8211), read back OK. Task status not touched (rev).
- Suite 532 passed, 38 skipped. Synced to super, artist, farm.

## 2026-12-15 13:45 — 0010 pan-up: the whole chain proven (Qwen draft -> one frame -> Approved in Flow -> full shot), $1.55 of $2

- Oliver approved in Flow; watcher queued draft v003 at 13:36:39 (refused v001's test). Job 20261215T133639_2dcf71: 1 m 55 s to make, Flow report done 13:41:24.
  The locked still was reused (no second Nano Banana call). LTX 2.3 Pro took ~1 min.
- Flow Version test02_001_0010_genai_full_shot_v003 (8244), rev, with movie: 201 frames 1001-1201, 2560x1440 picture (2590x1458 with Lens overscan), 25 fps.
- Clip: water only, island enters at the top about halfway, ends with island and sky in the top third. Frame 1 matches the approved still; no flicker.
  Softer than the still from the middle on. LTX's island is a grassy dome with a small white building, not shot 20's dark pines and rock.
- OPEN: LTX's price isn't in batch/cloud_cost.py, so Flow's cost field and costs.csv miss the $1.28 (Flow shows $0.26). The cap does count it (our estimate).

## 2026-12-15 13:50 — LTX image-to-video has list prices in the cost report

- batch/cloud_cost.py: LTX 2.3 and 2.5, Fast and Pro, priced from the model/duration/resolution in the job's own log. One table, also used by draft.py's
  estimates. With Nano Banana Pro that covers the models agent-built drafts have used; anything else still says "cost unknown".
- test02 runs/costs.csv: 0010's full shot 0.00 -> 1.28 (backup costs.csv.bak-20261215). New jobs report it by themselves.
- NOT done, needs Oliver's OK: Flow still has the old numbers (task 6192 cost 0.26, should be 1.55; Version 8244's description).
- Suite 541 passed, 38 skipped. Synced to super, artist, farm. No paid runs, no Flow writes.

## 2026-12-15 15:30 — Flow feedback loop: notes + drawings -> Artist agent -> new Version

- Flow (Oliver's choice on a card): new Task status "Revise In Griptape" (code csv), after Griptape Failed. In every project, test02 and the template included.
- ob_tools/agents/feedback.py (in the approval watcher): collects people's new notes and drawings, sends one `revise_task` order, posts the
  agent's answer as a reply. State: <show>/supervisor/feedback.json. ob_tools/agents/revise.py (artist): two narrow questions to Qwen
  (what kind of note, then that fix's fields), price, cap check, farm job. `python -m ob_tools.agents.revise order.json` = dry run.
- workflows/revise-shot-edit-workflow-v001.py: one frame edited by Nano Banana (approved in Flow), then LTX Shot Edit on the existing clip.
- farm_chain: agent-started jobs need a cap and must fit in it; every report keeps its path_map. gtn_run_workflow logs clip_seconds, so Shot Edit gets a price.
- Free tests: Qwen on five made-up notes; the Shot Edit workflow on the Mac engine with its two paid nodes bypassed, their requests built but not sent.
  Found that way: clips over LTX's size limit, 24 fps for a 25 fps shot, 1.2 % zoom from the lens overscan. Fixed.
- NOT proven: a paid Shot Edit, a real Flow note with a drawing (how Flow names a drawing's file, and so its frame number, is my assumption; a drawing still reaches the agent if it is wrong).
- Rehearsal files: /mnt/studio/work/artist/revise_dry.

## 2026-12-15 16:25 — Revise In Griptape is a Version status too

- Flow: csv added to Version.sg_status_list (all projects). A Version sent back is the one that gets fixed, with only its own notes (plus notes on the
  task alone); it then goes to Viewed, the task to In Progress. The task status still works: newest Version, all new notes.
- First real send-back: note 7762 on 0010's v003 (drawing on frame 188), order 20261215T161612_d913bb. Drawing names are annot_version_<id>.<frame>.png, as assumed.

## 2026-12-15 16:40 — first real send-back worked; Mac GPU worker restarts by itself

- 0010 note 7762 -> Shot Edit, test frame v004 in Flow (rev): pine-covered island, land on the right gone. $0.134, total $1.68 of $3. Full shot about $0.80 on approval.
- The worker died at 14:45: BlockingIOError from the share while listing the queue. farmq now retries; gpu-worker.sh restarts it after 10 s, one at a time (lockf).
  A job that used all its attempts goes to failed on a restart, never back to pending (no double payment). Tested by killing an idle worker.
  It doesn't start at login: after a reboot run `bash studio-sim/mac/gpu-worker.sh`. The containers' own farmq copy gets this with the next image build.
- Flow numbers drawings from 0: annot .188 = frame 1189. Fixed.

## 2026-12-15 17:15 — revisions run straight through; new "finish" fix (HDR + grain)

- Oliver 16:54: no first-frame check on revisions. revise.straight_through drops the gate; only a new workflow's first run still stops at one frame.
- Note 7861 on v005 (LTX HDR, then a little grain): the old code had the sidebar agent rebuild the shot and called it $0.13, because HDR had no price. v006 is
  that stray test frame ($0.13): don't approve it.
- A node without a price now blocks an agent's step ("unpriced" in the job; revise.py and farm_chain.py both stop).
- New fix "finish": workflows finish-{hdr1-,hdr2-,}grain-workflow-v001.py, node Finish HDR + Grain (ob_tools/core/finish.py). Over 193 frames at 1440p goes in two
  parts with a 9-frame blend; each part is matched to the source's mid tones. HDR list price $0.40/s at 1440p until 2026-12-31, then $0.80.
- 0010 cap 3 -> 6 (Oliver's card 16:58; backup project.json.bak-20261215-cap6). Job 20261215T171246_03e90b, estimate $3.36.

## 2026-12-15 17:20 — budget requests in Flow (live)

- ob_tools/agents/budget.py, called from feedback.poll: caps Flow -> project.json each pass (Flow wins when filled; without the fields the local caps hold),
  jobs that don't fit are parked as Needs Budget (csb) with costed options, resumed once when the cap is raised. State: <show>/supervisor/budget.json.
- Covers the agent's fixes and farm jobs that stop at the cap. A new draft without any cap still waits for Kickoff's cap, as before.
- Added in Flow at 17:20 with Oliver's OK (site-wide; 0010 CS Cap = $6, all others blank): Status csb "Needs Budget" for Tasks and Versions, Shot field sg_cs_spend_cap (CS Cap), Project field sg_cs_project_cap.

- 2026-12-16 11:20 Rules from Oliver (10:40): no approval frames, one Version per run, new workflows stop before Compositing, plans wait for a go in Flow.
  - Duplicate Versions: each agent run made one Version for its test frame and one for the shot, with the same name pattern, status and description.
  - batch/stage.py: a worker on the share runs from ~/CSStudio/stage, checks the frames, copies with retries and compares. A failed paid node's
    result is downloaded from Griptape Cloud again (gtn_run_workflow.salvage).
  - plan.py: a new task is "generate" (no Lens; Denoise stays because plate minus denoised plate is the grain) or "edit"; Compositing and QC tasks follow it.
  - ob_tools/agents/comp.py + core/finish.py + workflows/finish-*-v002.py: the comp of a whole picture (HDR, size, lens, plate grain, neighbour's grain).
  - ob_tools/agents/budget.py: verdict() decides what a reply means; corrections go back as `talk`; missing prices are asked for.
  - ob_tools/agents/qc.py + core/qc.py: the QC agent. ob_tools/agents/promote.py + core/kickoff/library.py: <studio>/_library.
  - Shots kicked off before this have no Compositing/QC task for a new workflow: run Kickoff for them again.
  - Free trial on 8 real frames of 0010 and the lens of 0020 (<studio>/_farm/trial_20261216): grain 1.1x the plate's, lens back within 0.3%. No paid run yet.
  - Autostart: image rebuilt with the artist and watcher services (old one: csstudio:before-20261216); the containers still run the old image.
    studio-sim/mac/install-autostart.sh is written, not installed.
  - 11:06 live: watcher and artist agent restarted on the new code; 680 tests pass. test02's autopilot_wait is now [] (backup beside it). A failed QC stays at Pending Review (this Flow site has no On Hold).
  - 11:13 Oliver's OK: super, artist and farm recreated on csstudio:latest (nas untouched); watcher, artist agent and farm came up by themselves.
    The Mac login item was tried and removed: macOS blocks login items from reading Documents (exit 126). Needs the worker's code outside
    Documents, or Full Disk Access for /bin/bash. Until then start the GPU worker by hand after a Mac restart.
  - 11:21 Oliver's OK: the Mac GPU worker runs from ~/CSStudio/worker (code + Griptape libraries + its own settings folder; keys file linked) as the
    login item com.csstudio.gpu-worker. Free job passed with nothing read from Documents. **Update routine: after the rsync to the machines, also run
    `bash studio-sim/mac/sync-worker.sh`, then `launchctl kickstart -k gui/$(id -u)/com.csstudio.gpu-worker` (only when idle).** New libraries: same.
- 2026-12-16 11:27 Nuke scripts name every file relative to the script's own folder, with project_directory set to that folder (Oliver, 11:17).
  - nukescript.portable/save, used by all writers (pick-up, comp, lens, cleanup/replace). The publish copy and the Mac's local staging recompute
    the paths for where the script ends up. A file off the studio share stays absolute, named in a red note (ABSOLUTE_PATHS) in the script.
  - Fixed on the way: since this morning's local staging, a comp/lens/cleanup Write would have pointed at <name>_nuke beside the frames, not at the next version.
  - Checked on the 38 scripts of test02 (read only, not rewritten): all resolve to the same files, on the Mac and on Linux. Not opened in Nuke: no
    command-line licence on this Mac. Backfill of old scripts: offered, not done.
- 2026-12-16 11:40 Memory page (Oliver's OK, 11:33), built and tested; live since 11:50.
  - ob_tools/core/memory_page.py + .html, served by farmq on the supervisor dashboard: http://localhost:8080/memory (Mac), http://super:8080/memory (super).
    Add, edit, remove (bin, put back), accept or dismiss suggestions, see what each agent reads. Only opens under those host names; changes need the page itself.
  - The artist's prompts (new workflow, revise, promoted) now start with the memory; they had none before. QC's picture check still has none, on purpose.
  - The planner also reads the supervisor's notes, and no longer reads suggestions nobody accepted.
  - To switch on: rsync to the machines; copy /config/CSStudio/memory/rules to /mnt/studio/memory/rules (the old folder stays, with a pointer);
    put the five notes of 2026-12-14 in the bin; new farmq.py into super, restart the dashboard, watcher and artist agent; sync-worker.sh; rebuild the image.
  - The Mac's own ~/CSStudio/memory is separate and used only by Kickoff on the Mac. It has one more pipeline rule (a client may change a brief).
- 2026-12-16 11:50 Compositing is always last (Oliver, 11:42: test03_001_0040 had night_grade after it). Live, 719 tests pass.
  - Plan, card, Flow and farm: Denoise, Lens, Cleanup, the new task(s), Compositing, QC. Compositing depends on every element and new task.
  - A new task after a cleanup works on the cleaned picture (the element EXR's RGB), and comp on its approved result. Before, the farm would have
    run comp first, the grade on the uncleaned plate, and the cleanup without its object lines.
  - Several new tasks on one shot run one after the other; only the first order is sent at hand-off, resume.py sends the next after each approval.
  - An agent-built workflow with no paid nodes no longer needs a cap. Paid ones still do; test03 has none set.
  - Known limit: a missing key or roto is put before comp in Flow, but comp isn't started for it by itself (comp can't use a matte yet).
  - Shared rules: /mnt/studio/memory/rules, with the new rule; old copy and MOVED.md in super's /config/CSStudio/memory; five notes in the bin.
    Image rebuilt (dashboard). Files from before: scratchpad p19, farmq.py.before-20261216 in super. Griptape in super must be reopened to load it.
- 2026-12-16 12:40 test03_001_0050 stabilise_reframe failed at 0 s: copying an agent-built workflow off the share also copied its 'archived' flag, which
  macOS refuses. Fixed (contents only) in run_batch.py and cleanup/look.py; a crash there now says why in the results. Live on the Mac worker.
  - It would have hit every agent-built workflow and the new comp on the Mac, night_grade on 0040 included. Nothing was re-run.
  - The 0050 draft is no use either: one Python node that holds one frame (the water freezes) and can't read ###### names. Oliver to decide.
  - A draft with the agent's own Python is no longer treated as free, so it needs a cap again. Artist machine gets this when its order is done.
- 2026-12-16 12:43 Agent-led 0050 (Oliver, 12:39). All three test03 drafts were built by Griptape's own chat agent on local Qwen; there is no fallback.
  - 0050 went back to the agent (order 20261216T124220_df591d) with what was wrong; it starts from the Lens v001 output.
  - New: `ask_first` on a build order, or Python the agent wrote in a draft, means the draft waits for a "go" on a Flow note. A correction there builds it again.
  - Fixed: orders sent just before a show's watcher started were taken for old ones, so 0010 and 0040 never asked for their budget. Both notes are in Flow now.
  - The agent is told that frame numbers can have six digits, and not to hand in a frozen frame as a static shot.
  - The libraries have no tracker or stabiliser node, so it may well give up. Then it needs a tool node, not another try. 726 tests pass.
- 2026-12-16 13:23 0050: the agent gave up at its 40-minute limit with no new draft saved. Nothing ran and nothing was spent. Its first try already said
  there is no tracker node. Asked Oliver about a Stabilise node for the agent to use. Not retried. A give-up isn't reported in Flow yet.
- 2026-12-16 14:31 A job the agent can't finish no longer holds anything up (Oliver, 14:22). No Stabilise node (Oliver chose No); 0050 waits for a human artist.
  - `agents/service.py`: each order runs in its own process, 60 minutes at most (CSSTUDIO_ORDER_LIMIT). A hang or crash closes the order and the next one starts.
    An order cut off by a restart is closed as failed, not run again. If the agent itself can't start, orders stay in the queue.
  - `agents/stuck.py` (in the show's watcher): Flow task to Griptape Failed, a note with why and what waits for it, supervisor/needs_artist.md, and the
    supervisor's gave_up order closed. Planned steps that never ran (Denoise, Lens, Cleanup) are queued. Tried again only on a person's reply.
  - `batch/farm_chain.py`: after a failed step only the steps that need it are "blocked"; the others run. A step that dies before starting now reaches Flow.
  - One shot's error no longer stops the watcher's other approvals. 739 tests pass; tried on the artist machine with a hanging order.
  - Not covered: a hung render on the Mac's farm worker has no time limit. A human's hand-made 0050 doesn't start Compositing by itself.
- 2026-12-16 14:43 Hand-made fixes carry on by themselves (Oliver, 14:34 "Yes please!" to the coordinator's offer). `agents/by_hand.py`, in the show's watcher:
  - For a task the agent gave up on, or a farm step that fails from now on: a Nuke script `<shot>_<task>_artist.nk` and a how-to on the task's note.
  - The artist's approved Version (or the task, when it has one Version) starts the next new task, Compositing, or the farm steps that were blocked; caps hold.
    Each approved Version is used once; farm-made Versions don't count; a wrong Path to Frames is answered on the note. The agent's thread closes.
  - 0050 has its script and note. Nothing was approved or rendered, so the whole route has only run in tests and as a dry run on 0050. 746 tests pass.
  - The rule about unfinished jobs was accepted on the Memory page at 14:36 (it sits under Delivery rules). The hand-made part is a new suggestion there.
- 2026-12-16 14:56 Memory page: an accepted suggestion was saved as a rule, but its suggestion card also went to the bin, so it looked thrown away. It no longer does,
  and accepting one that is already a rule adds no second copy. Both lessons from today were saved each time, so they are now in Delivery and in Pipeline rules.
  The doubles and the two put-back suggestions are left for Oliver: agents don't edit the rules.
- 2026-12-16 15:15 Memories per agent (live). A studio or show rule can say who reads it and on which tasks ("{planner, artist; cleanup}" at its end, set on the Memory page).
  Each agent reads the rules for everyone, its own, and only its own notes; notes fill up to 1,500 words, this task's first, then the newest. A person shares a note with everyone.
  The suggested sorting of today's rules waits on the Memory page (memory/page/readers.json); until Oliver accepts, everyone reads every rule.
  Who uses it: the planner and the artist. The supervisor follows fixed code and QC's question to Qwen reads no memory yet, so QC is not a reader on the page.
  Free check on local Qwen (pine05, pine06, test03; 14 shots; full twice, scoped once): same steps in the same order on every shot; only names of new workflows differed,
  as they also do between two runs with full memory. With the sorting the planner reads 308 words instead of 621, the artist 415 instead of 624. Tests: 754 passed.
- 2026-12-16 15:03 test03: Oliver gave 0010 and 0040 a $4 cap each (set in Flow on their word); both went on from the watcher.
- 2026-12-16 15:25 test03: 0010 Genai Full Shot v001 in review ($1.15), but no pan up and no island in the 10 frames (the island fades in at about 2 s of the 6 s clip).
  0040: cleanup in review; Night Grade failed after the paid LTX step: the draft never connects "LTX Night Video" to "MOV to EXR (shot)".video. The video is kept in
  ~/CSStudio/stage/05_night_grade_20261216_151227__test03_001_0040__night_grade/workflow/outputs/videos and fits the shot. Asked Oliver: finish from it (free) and add a draft check.
- 2026-12-16 15:40 Draft check: a MovToEXR without a video, or a paid node whose result nothing uses, is now a problem the agent must fix before the draft is priced or run (the 0040 night grade case). Live on the artist machine.
- 2026-12-16 15:50 0040 Night Grade v002 (Oliver's yes, free, from the saved video) is in review but wrong: 145 frames and too dark. Causes, both fixed and live: (1) only fully generated
  shots were cut to the plate's length; now every edit is, except a retime/speed/slow/extend/trim; (2) the draft wrote the clip as plain video colour; a MovToEXR after a paid node must now use
  "inverse display/view" (draft.check and the prompt). 0010 v001 has the same colour problem. Corrected 10 frames for 0040 checked in scratch (brightness 49.3 against the clip's 50.1);
  waiting for Oliver's yes to publish them as v003. Tests: 756 passed.
- 2026-12-16 16:00 "Everything waits and I have left notes" (Oliver): a note alone did nothing, the status "Revise In Griptape" was needed too. Now a person's note on the newest Version of a task in
  review is sent to the artist two minutes after the last note (feedback.noted; notes from before this existed stay as they are). Planning is free and still waits for "go".
  Also: a revision can change the length (from the clip's own frame rate, 144 frames for 6 s at 24 fps), LTX's camera setting and the EXR colour; unchanged prompts are refused; "Go to the first plan you sent" is a go.
  test03: 0040 Night Grade v003 (10 frames, right brightness, free, asked for in Oliver's note 8125; lesson in roles/artist/notes.md). 0010 revision running ($1.15, Oliver's go of 15:54 for the first plan;
  that plan's 150 frames would have failed after paying, so the corrected one runs). 0020 plan waits for a cap of $0.43 and a go. 0050 waits for a person. Tests: 766 passed.
- 2026-12-16 16:16 Oliver reversed the 16:00 change ("if I decide to assign an artist, it won't automatically go to the agent"): a note alone starts nothing. **Revise In Griptape** (Version or task) sends it to the agent;
  **In Progress + a person assigned** keeps the agent out and closes its waiting plan (budget.poll). An artist's Version can be revised by the agent (feedback.newest_job: the way the agent made the task before) and,
  approved, starts the next step (resume.to_comp); by_hand leaves tasks alone that the farm has made since. Approving the newest Version is enough while its task is in review (0040 v003 was approved at 15:53 and nothing started).
  revise.py: local model answers are capped at 3,000 tokens and asked again (one ran to 32k tokens); no "new prompts" for a workflow without prompts; new fix `from_before`: the edit starts again from the plate or cleaned-up plate
  through LTX Shot Edit, for versions that lost the plate's camera move; clips under 24 frames are held, the result is cut back. Never run on the farm yet: 0040's plan ($0.23) waits for Oliver's go.
  test03: 0010 v003 rendering (Oliver's Go 16:14, $1.15). 0020 waits for a cap of $0.43 and a go. 0050 needs a person. Tests: 779 passed.
- 2026-12-16 16:45 test03_001_0010 v004 (free, Oliver's card "Yes, make v004"): v003's saved video enlarged 1.7%, rounded black corners and top line gone on all 144 frames. New `ob_tools/core/borders.py`: run_batch checks every
  generated shot (then_comp kind "generate"; never edits, they must stay on the plate), enlarges up to 3% per side, says so in the Flow note. Notes on a version made "-from-saved-video" go back to the workflow with the prompts
  (revise._with_prompts). Tests: 790 passed.

- 16 Dec 17:00: a rerun with changed objects now starts at the look (Cleanup Look / Replace Look), which makes the masks, and is priced per object (`revise.rerun_tasks`). Found on test03 0020 v002: ropes added to Cleanup Paint alone were ignored ($0.08). Live, 792 tests pass. Not run on the farm yet; waits for Oliver (needs CS Cap of about $1.50 on 0020).
- CS Cap set on Oliver's word at 16:53: 0010 $6, 0020 $1. Oliver's lesson on Nano Banana + LTX Shot Edit for look changes is in the Memory page Inbox.
- 16 Dec 17:10 (Oliver): every finished version now has the Griptape workflow that made it, `<shot>_<task>_workflow.py`, beside the frames and .nk, in work/ and publish/ (`run_batch.save_workflow`). Its path is in the Version description ("files: workflow=..."). Guidance added to the artist's notes. test03's versions filled in from the staged copies; Flow not touched. Live, 794 tests pass. Oliver said no to the 0020 rope rerun: it stays at v002.
