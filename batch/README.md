# CS Studio batch runner

Run Griptape Nodes workflows over a list of shots. A CSV says which plates to process and which
tasks each shot needs; every shot is denoised first, then each extra task runs its own workflow.

## Tasks

| task | workflow | what it writes |
|---|---|---|
| Denoise | `workflows/denoise-exr-griptape-workflow-v002.py` | the denoised plate. Always runs. |
| Lens distortion | `workflows/lens-undistort-workflow-v001.py` | the undistorted plate (EXR with overscan), undistort and redistort STMaps, the lens as JSON and a `.nk` script, all in one version folder |
| Cleanup/Prep | `workflows/cleanup-workflow-v001.py` | removes every object in `task_description` from the (undistorted, denoised) plate: a layered EXR (`rgba` comp, `PLATE`, one `<name>` RGBA layer per object whose alpha is its matte) and a `.nk` script. Objects that fail are left out and listed in `cleanup_missing`; running the shot again redoes only those. |
| Key, Roto | not yet | kept in the CSV and skipped until their workflow is added |

Lens distortion runs on the **denoised** plate (or the source plate when Denoise isn't run, e.g.
`--tasks lens`), and later tasks get the undistorted plate as `{plate}`. It is ticked by default
for new shots in the editor, but the runner only runs it for shots whose `tasks` column lists it:
a hand-made CSV with just `Denoise` gets no lens step. To force it for every shot, add
`"lens_distortion"` to `always_run` in `tasks.json`.

The lens is estimated by AnyCalib from a few frames of the range being processed, so a short
frame range gives a rougher estimate than the whole shot.

```
batch/
  csv_editor.html       make / edit the shots CSV in a browser (no install, works offline)
  run_batch.py          reads the CSV and runs the workflows (plain python3, no packages)
  gtn_run_workflow.py   runs one saved workflow headless inside the Griptape engine's Python
  tasks.json            which workflow each task uses, and how CSV columns feed it
  example_shots.csv     a 3-frame smoke test on the Griptape test plate
```

## 1. Make the CSV

Open `batch/csv_editor.html` in a browser (double-click it). Add shots one by one or paste a
list of plate paths, tick the tasks, then **Export CSV**. Work is kept in the browser between
visits, and you can import a CSV to edit it.

Columns (the runner also accepts the names in brackets for hand-made CSVs):

| column | meaning |
|---|---|
| `shot` | shot name, used in output names (`SH010_denoise.####.exr`) |
| `plate_path` (Path to Frames) | `/path/plate.####.exr`, `%04d`, one frame of the sequence, or a .mov |
| `colourspace` | OCIO name, e.g. `ACEScg`. Blank or `auto` reads the file's colourspace attribute (else ACEScg) |
| `first_frame`, `last_frame` | optional frame range; blank = every frame on disk |
| `tasks` (Task Names) | `;`-separated: Denoise, Lens distortion, Key, Roto, Cleanup/Prep |
| `task_description` | what Cleanup/Prep removes: one object per line or `;`, optionally named, e.g. `boom_mic: boom microphone; tracking markers on the wall` |
| `notes` | free text, carried along |
| `denoise_output`, `lens_distortion_output`, `key_output`, `roto_output`, `cleanup_output` (`<Task> output`) | where that task writes; blank = the default (see below) |

### Output paths

Every task writes to a `####` file pattern **relative to the plate's folder** (absolute paths and
`~` work too). A blank output cell uses the task's `output` in `tasks.json`, else `default_output`:

```
../prep/{task}/v###/{shot}_{task}.####.exr
```

so a plate at `/shots/SH010/plates/SH010_plate.####.exr` is denoised to
`/shots/SH010/prep/denoise/v001/SH010_denoise.####.exr`.

- `{shot}`, `{task}` (the task id, e.g. `lens_distortion`), `{plate_name}` (the plate's file name
  without frame number or extension, e.g. `SH010_plate`), and any other placeholder below.
- `v###` is the next version not yet on disk (v001, v002, ...), picked once per shot and task when
  the batch starts, so a rerun never overwrites an earlier one.
- A path ending in `/` is a folder: frames are named `{shot}_{task}.####.exr` inside it.
- A path without `v###` is written exactly there, replacing frames already there.
- A plain `####` follows the plate's padding: a `%06d` / `######` plate gives `######` outputs.
  Any other token (`#####`, `%05d`) is used as written.

The editor's **Default output** field fills the cells you leave blank when it exports, and shows
where the first shot's outputs will go. `--dry-run` prints every resolved output path and checks
the folders can be written.

## 2. Run it

From the repo folder in Terminal:

```
python3 batch/run_batch.py ~/Downloads/shots.csv --dry-run   # check the CSV and plates, show the plan
python3 batch/run_batch.py ~/Downloads/shots.csv             # run it
```

Useful options: `--shots SH010 SH020` and `--tasks denoise` to run a subset, `--stop-on-error`,
`--timeout 3600` (seconds per task), `--project /path/griptape-nodes-project.yml` to run in a
different Griptape project, and `--python` if the Griptape engine isn't found
automatically (it looks in `/Applications/Griptape Nodes.app` first; `GTN_PYTHON` also works).

Outputs go to the paths above (see Output paths). Each run also makes a folder in `batch_runs/`
next to the CSV with:

- `results.csv` / `results.json`: one line per shot and task: ok / failed / skipped, time, what the
  workflow wrote (`output`), where it was told to write (`output_file`), its other files (`files`:
  for the lens step, `nuke_script=...; undistort_stmap=...; redistort_stmap=...; lens_json=...`), error
- `logs/SH010__denoise.log`: the engine's full log for that shot and task
- `jobs/`: exactly what was sent to each workflow, and what came back
- `shots.csv`: a copy of the CSV that was run

Shots run one after another (one GPU), each task in its own engine process, so a crash on one
shot doesn't stop the batch. Close the Griptape Nodes app first if the GPU is short on memory.

## 3. Adding a task

1. Build the workflow in Griptape Nodes with a **Start Flow** that takes the plate and an
   **End Flow** that returns the result (wire the node's output into End Flow, as in the denoise
   workflow). Save it and copy it into `workflows/`.
2. In `tasks.json`, point the task's `workflow` at it and fill in:
   - `inputs`: values for Start Flow parameters. `{"$sequence": "{plate}", "first": ..., "last": ...}`
     turns a plate path into a Griptape Sequence (for a Start Flow input typed Sequence); plain
     strings are passed as they are.
   - `set`: any node parameter to set per shot, by node name as shown in the editor,
     e.g. `"Denoise (NAFNet)": {"output_file": "{output}"}`. Pass `{output}` (this task's resolved
     output path) to the node that writes the result, so it lands where the CSV says. Nodes that
     only take a file name (a project output) will still write into the workflow's `outputs/`.
     `{"$frame_index": "{plate}", "first": "{first_frame}"}` and
     `{"$frame_count": "{plate}", "first": "{first_frame}", "last": "{last_frame}"}` give a node's
     start/count settings for the CSV's frame range (Denoise uses these).
   - `output`: this task's default output path, if it should differ from `default_output`.
   - `publish`: End Flow outputs to keep for later tasks. Denoise publishes `plate`, so every
     task after it gets the denoised plate as `{plate}` (the original stays `{source_plate}`).
   - `after`: tasks that must succeed first.
3. Tasks run in the order they appear in `tasks.json`; `always_run` tasks run for every shot.

Placeholders: `{shot}`, `{shot_name}`, `{plate}`, `{source_plate}`, `{colourspace}`,
`{first_frame}`, `{last_frame}`, `{task_description}`, `{notes}`, `{output}` and `{output_dir}`
(this task's output), `{denoise_output}` etc. (every task's output for the shot), any extra CSV
column, and anything an earlier task published. A string that is only a placeholder keeps its type
(numbers stay numbers, blanks become null).

The runner clears the outputs a workflow was saved with before it runs, and checks a task's
published files were written during the run, so a failed run can't report the previous run's
output as its own.

Re-saving a workflow from the editor is fine: values set here override what was saved. Running a
workflow in the app is unchanged: with `output_file` empty, Denoise (NAFNet) and MOV to EXR still
write a new versioned folder in the project's outputs (next to the workflow file). If you
rename a node, update its name in `tasks.json`.

## Running from Flow (ShotGrid)

`flow_bridge.py` takes Key / Roto / Cleanup tasks set to **CS Queued** in Flow Production
Tracking, writes the shots CSV from the shot's plate path, colourspace, frame range and task
description, runs this batch, and sets each task to **CS Done** or **CS Failed** with a note and
the output path. Setup (statuses, fields, script key) and everyday use are in
[FLOW_GUIDE.md](FLOW_GUIDE.md).

```
python3 batch/flow_bridge.py check            # test the Flow setup
python3 batch/flow_bridge.py run --dry-run    # show what would run, change nothing
python3 batch/flow_bridge.py watch            # check Flow every 5 minutes and run what's queued
```
