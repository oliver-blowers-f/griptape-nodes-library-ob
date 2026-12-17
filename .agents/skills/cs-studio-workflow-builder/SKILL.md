---
name: cs-studio-workflow-builder
description: Build a new CS Studio prep workflow (a Kickoff "missing workflow") in Griptape Nodes from its build spec in workflows/drafts/, following the CS Studio workflow contract.
---

# CS Studio workflow builder

Use this when Oliver asks to build a workflow the Kickoff planner listed as missing
(a `workflows/drafts/<name>-spec.md` file in the OB TOOLING repo).

The headless Artist agent (ob_tools/agents/build_workflow.py) uses this skill too. For it: the order in the
message replaces the build spec, the examples are in this skill's `references/` folder, it only builds the graph
(no running, no saving), and sections 3 and 4 are for people.

## 1. Read first
- The build spec: `workflows/drafts/<name>-spec.md` (why it is needed, what it should do, which shots).
- An existing workflow of the same shape to copy from: `workflows/cleanup-workflow-v003.py`
  (agent + loop), `workflows/comp-workflow-v001.py` (single node), `workflows/replace-workflow-v001.py`.
- `batch/tasks.json`: how tasks map to workflows and which Start Flow inputs the runner sets.

## 2. The contract (every CS Studio workflow)
- Start Flow inputs (strings): `plate` (EXR #### pattern, scene-linear ACEScg, already denoised and
  undistorted), `output_file` (EXR #### pattern to write), `shot`, `task_description` (the plan's
  object lines or the brief).
- End Flow outputs: `test_frame` (new workflows: one finished EXR frame at delivery size, made before any video
  generation; a person approves it in Flow before the full shot runs, and the full shot is built from that same
  still), `output_path` (EXR #### pattern written), `nuke_script` (optional .nk path),
  `result_details` (text), plus the success/failure control paths.
- Pixels outside the change stay bit-exact plate. Write EXR HALF, ZIP, same frame numbers as the plate.
- Element outputs (anything Compositing should layer) are RGBA with the change inside its alpha.
- Nuke scripts: elements always into A, plates into B; neat, labelled, with a Write node pointed at
  the render path.
- Model prompts: 2-4 plain words per object; avoid violent words (Griptape Cloud moderation).
- An image or a video becomes delivery EXRs with MOV to EXR (`MovToEXR`): `video` takes an image or a video,
  `reference_exr` = the plate (sets size, frame numbers, colourspace and metadata), `output_file` = Start Flow's
  `output_file`, and `output_path` is what End Flow gets. Use one for `test_frame` and one for `output_path`.
- To show a plate or reference EXR to an image model, make it a viewable image first (Read EXR gives one).
- Resize a still to delivery with Rescale Image on `fill`, not `fit`: models are rarely exactly 16:9, and `fit` pads with black lines.
- The test frame is the clip's first frame. If the brief reveals something with a camera move, it must not be visible in that frame yet.
- Nano Banana Pro (`GoogleImageGeneration`) makes and edits stills; LTX (`LTXImageToVideoGeneration`,
  `LTXVideoShotEdit`) makes or edits video. Every generation costs money: use as few as the brief allows.
- Prefer OB TOOLING and Griptape standard nodes. If a step needs new node code, stop and tell
  Oliver: that is the point to bring in Claude Code.

## 3. Build and test
1. Build the graph on a new canvas; test on ONE shot's 10-frame plate from a Kickoff working dir
   (`<workdir>/publish/<shot>/plate/v001/`), writing to `<workdir>/work/<shot>/<name>/v001/`.
2. Check the output in a viewer: frame count, alpha, plate untouched outside the change.
3. Save as `workflows/<name>-workflow-v001.py` in the OB TOOLING repo.

## 4. Promote (only when Oliver says so)
1. Add to `batch/tasks.json`: `"<name>": {"label": ..., "workflow": "../workflows/<name>-workflow-v001.py", "inputs": {...}}`
   following the other tasks; element tasks also go in `ELEMENT_TASKS` in `batch/flow_bridge.py`
   and `ob_tools/core/kickoff/plan.py` (`FLOW_TASKS`, `ORDER`).
2. Create the Flow Step with the same name if it doesn't exist.
3. Mark the spec done (add `Status: built, <date>` at the top). Drafts are never run before this.
