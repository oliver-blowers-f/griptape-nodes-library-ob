# CS Studio: running Griptape workflows from Flow

This connects the CS Studio batch runner to **Autodesk Flow Production Tracking** (ShotGrid).
Every Griptape workflow is its own Flow task on the shot, and a task's status is what starts it.

## How it works

```
 Shot PINE_0010 (template "CS Studio - Cleanup")

   Denoise ──► Lens ──► Cleanup          (Flow task dependencies)

 1. Set Denoise to  Run In Griptape
 2. Bridge picks it up:  Running In Griptape  → runs the Denoise workflow on the shot's plate
 3. Finished:            Pending Review  (CS Output = the denoised frames, note with paths and log)
    or failed:           Griptape Failed (note says why; assign it to an artist as normal)
 4. You set Denoise to   Approved  → the bridge sets Lens to Run In Griptape,
                                     with Denoise's CS Output as its input plate
 5. ...same for Lens, then Cleanup.
```

- The **first** task in a chain reads the shot's **CS Plate Path**. Every later task reads its
  upstream task's **CS Output**, so each step works on the approved result of the one before.
  Flow decides what was approved: if the upstream task has an approved Version, its Path to
  Frames is used instead of the CS Output (the newest approved one if there are several), so a
  later test run that nobody approved is never picked up. No approved Version: the CS Output.
- Outputs are versioned beside the original plate: `<plate folder>/../prep/<task>/v###/`.
- To re-run a task, set it to **Run In Griptape** again (it writes the next v###).
- A task only unlocks when **all** its upstream tasks are Approved (or Final). Set
  `auto_queue_next` to `false` in `flow_config.json` if you'd rather start each step by hand.
- The bridge asks Flow what's waiting every few minutes, so nothing in Flow has to reach your Mac.

## What's set up in Flow

| Item | Value |
|---|---|
| Task statuses | `csq` Run In Griptape, `csr` Running In Griptape, `csf` Griptape Failed, plus `rev` Pending Review, `apr` Approved and `omt` Omitted (an upstream task set to Omitted is ignored: it doesn't hold up the next task) |
| Shot fields | **CS Plate Path** `sg_cs_plate_path` (`/path/plate.######.exr`), **CS Colourspace** `sg_cs_colourspace` (blank or `auto` reads the EXR) |
| Shot frame range | **Head In / Tail Out** (`sg_head_in`, `sg_tail_out`); blank = whole plate |
| Task fields | **Description** `sg_description` (Cleanup: the client notes as written, e.g. `Please remove the buoys and their ropes`; see Cleanup notes below), **CS Output** `sg_cs_output` (written by the bridge), **CS Cost** `sg_cs_cost` (Float or Currency, USD; written by the bridge, optional; the task's total over all its runs, with Nano Banana Pro and LTX Shot Edit at list price because Griptape Cloud reports no cost for them) |
| Pipeline steps | Denoise, Lens, Key, Roto, Cleanup, Replacement Look, Object Replacement, Comp (the Compositing tasks) |
| Task templates | **CS Studio - Cleanup / Roto / Key**: Denoise → Lens → that task. **CS Studio - Full Prep**: Denoise → Lens → Key, Roto and Cleanup. **CS Studio - Object Replacement**: Denoise → Lens → Replacement Look → Object Replacement. Cleanup, Full Prep and Object Replacement end with **Compositing** |
| Script | `csstudio_batch` (API key on the Mac in `~/.config/csstudio/flow_key`, never in the repo) |

To add CS Studio work to an existing shot, apply one of the templates to it (Shot page → **⋯** →
**Apply Task Template**, or set the Task Template field), then fill in CS Plate Path.

## Running the bridge on the Mac

The bridge needs `shotgun_api3`. On the MacBook Pro it lives in `~/.csstudio-flow-venv`
(built from Griptape's bundled Python, because the system python3 needs Xcode tools):

```
cd ~/Documents/GitHub/griptape-nodes-library-ob
cp batch/flow_config.example.json batch/flow_config.json     # once; it's git-ignored
~/.csstudio-flow-venv/bin/python batch/flow_bridge.py check            # connection + setup, changes nothing
~/.csstudio-flow-venv/bin/python batch/flow_bridge.py run --dry-run    # what would run, changes nothing
~/.csstudio-flow-venv/bin/python batch/flow_bridge.py run              # one pass
~/.csstudio-flow-venv/bin/python batch/flow_bridge.py watch --every 300   # keep checking every 5 min
```

Behind the office TLS proxy, set `ca_certs` in `flow_config.json` (or `SSL_CERT_FILE`) to the CA
bundle exported from the macOS keychain.

Main settings in `flow_config.json`:

| Setting | Meaning |
|---|---|
| `projects` | which projects to watch, e.g. `["Pine"]`; `[]` = all |
| `statuses` | status codes for queued / running / done / failed |
| `approved_statuses`, `auto_queue_next` | which statuses unlock the next task, and whether to queue it automatically |
| `task_map` | extra Flow task names → batch task (`{"Paint": "cleanup"}`); Denoise, Lens, Key, Roto, Cleanup already match |
| `plate` | where the first task's plate comes from: a Shot field (default), the latest Version's Path to Frames, or a Published File |
| `post_notes` | add a note to the task per result |
| `create_versions`, `nuke_script_field`, `write_nuke_script`, `version_department` | make a review Version per finished task: name `<shot>_<task>_v###`, Path to Frames, first/last frame and frame range from the frames on disk, the Nuke script in **CS Nuke Script** (`sg_cs_nuke_script`, a Version text field; with `write_nuke_script`, a task that publishes no .nk, like Denoise, gets a `<name>.nk` Read-node script written beside its frames), linked to the shot and task, Department "CS Studio" (plate lookups from Versions skip these) |

**When something fails:** the task's note has the error and the log path. Fix it and set the task
back to Run In Griptape, or assign it to an artist. If the network dropped while reporting, re-send
with `flow_bridge.py report ~/CSStudio/flow_runs/<run>/<shot>__<task>__<id>`.

**Proxy movies** (`upload_movie`, default on): each review Version gets `<name>_proxy.mov` beside its
frames, made by `batch/make_proxy.py` with the repo `.venv` Python (OpenEXR + OpenColorIO + Pillow) and
Griptape's ffmpeg: the ACES studio OCIO config, scene colourspace (CS Colourspace, blank/auto = ACEScg)
-> **sRGB - Display / ACES 2.0 - SDR 100 nits (Rec.709)**, H.264 yuv420p, max 1920 wide, `proxy_fps`
(24), frame number burned in. It is set as Path to Movie and uploaded to Uploaded Movie so it plays in
Flow. If it fails the task still goes to Pending Review; the note says why. The `version` command adds
a movie to an existing Version that has none.

To add the review Version for tasks that finished before Versions were turned on (changes no
status, posts no note, never duplicates):
`flow_bridge.py version [--dry-run] ~/CSStudio/flow_runs/<run>/<shot>__<task>__<id> ...`

**Cloud cost** (`report_cost`, default on): after each job the bridge finds the Griptape Cloud
generations in its log (FLUX Video Edit and any other model called through the Griptape proxy) and
reads each one's cost from Griptape Cloud. Local work (denoise, lens, SAM) costs nothing there; its
time is the job's seconds. The total goes:

- in the task's note: `Cloud cost: $0.18 (18 credits; flux-video-edit-v1 x3)`
- in the Task field **CS Cost** (`cost_field`, `sg_cs_cost`) in USD, if the field exists. Add it as a
  Float or Currency field on Task; Flow can then total it per shot, sequence or project (column summary)
- in `~/CSStudio/flow_runs/costs.csv` (`cost_ledger`): one row per job with time, run, project,
  shot, task, status, seconds, generations, credits, USD and models, to sort or pivot for a producer

Failed jobs are counted too: the generations were still paid for. Providers report credits;
`cost_usd_per_credit` (0.01, Black Forest Labs' rate) turns them into USD. Check it against the
Griptape Cloud bill. To price finished runs without touching Flow:
`flow_bridge.py cost ~/CSStudio/flow_runs/<run> ...`

## Cleanup notes (workflow v002 and later)

Paste the client's notes into the Cleanup task's **Description** as they are. Before anything is
removed, a Claude vision agent (Griptape **Describe Image**, `claude-sonnet-5-5` through Griptape
Cloud) looks at the first, middle and last frame and turns the notes into one `name: prompt` line
per object, e.g. "Please remove the buoys" became `buoy_left`, `buoy_right`, `rope_left`,
`rope_right` on PINE_0020. Each object gets its own EXR layer, as before.

- The task's note lists the objects the agent made (**Objects (from the client notes)**) and any
  note it did not act on, such as a grade request (**Not removed**).
- If the notes name nothing it can see ("remove the red car" on a shot with no car), the task goes
  to Griptape Failed before any paid edit, and the note says why.
- Exact `name: prompt` lines still work; the agent keeps them. To skip the agent entirely, point
  `cleanup` in `tasks.json` back at `cleanup-workflow-v001.py`.
- The agent's own Claude usage is billed by Griptape Cloud but is not in **CS Cost** (only paid
  generations, such as FLUX edits, are logged with a cost).

## Masks and the graph (workflow v003, current)

v003 finds each object with Meta's **SAM 3** on the Mac (Apple GPU, free, about 0.7 s a frame at
proxy size) instead of Grounding DINO + SAM 2. SAM 3 understands whole phrases ("metal camera
dolly track"), so structures are masked as one object. The graph runs in two loops so each stage
can be checked:

1. **For Each Object** (mask + crop, no cost): Cleanup Object → **Video Mask (SAM 3)** → Cleanup
   Crop. The SAM 3 node shows a red-tinted **preview** of its mask; Crop shows the crop clip and
   its crop mask. All are kept in the job's `_work_*/<object>/` folder
   (`<object>_sam3_preview.mp4`, `<object>_sam3_mask.mp4`, `<object>_crop.mp4`, `<object>_crop_mask.mp4`).
2. **Cleanup Ready**: passes on the objects that got a crop and lists the rest with the reason
   (e.g. SAM 3 found nothing for the prompt). If none got one, the task fails before any paid edit.
3. **For Each Edit** (paid): Cleanup Edit Item → FLUX Video Edit → Cleanup Element.

An object SAM 3 can't find is left out of the comp (and listed as missing) instead of stopping the
shot. Position words pick one instance: "left orange buoy" keeps the leftmost buoy when SAM 3
finds several. If nothing scores 0.5, instances scoring 0.3 or more are used and the node says so.

**Parts of one structure** that look different go after `+` on the same line:
`track: metal camera dolly track + wooden block`. Each part is searched on its own and kept only
where it touches the main mask, so firewood elsewhere isn't taken for a "wooden block". The notes
agent writes these itself when it sees attached parts.

**Optional settings, all off by default** (set them on the node in the graph, or per run with
`set` in a job file, e.g. `{"Cleanup Crop": {"max_tiles": 2}}`):

| Node | Setting | What it does | Cost |
|---|---|---|---|
| Video Mask (SAM 3) | `refine` | Crops to the object, runs SAM 3 again close up and adds what it finds touching the mask (thin bits the first pass missed). Never removes mask. Skipped when the object fills most of the frame. Small gain on PINE_0020 (+3% on a rope). | about 2x SAM time, free |
| Video Mask (SAM 3) | `smooth_frames` (0-3) | Each pixel takes the majority over that many frames either side: one-frame holes and extra bits go. Frames where the object moves fast keep their own mask. | free |
| Cleanup Crop | `max_tiles` (1-4) | A crop the edit model would shrink (e.g. the PINE_0040 track, 1920x768 sent at 1408x544) is cut into overlapping tiles sent at full resolution, edited one by one, and joined in Cleanup Element. Tiles with no mask aren't sent. | one paid edit per tile |

**Scene-locked matte (on by default, cleanup and object replacement):** a matte made from each frame's mask has
edges that wander, and the patch edge crawls with them: SAM 3's mask and the "what the edit also
changed" extension come out a little different every frame, a moving camera changes the view of the
ground (PINE_0040), and a moving object drags the edge across a still surface (the beetle on
PINE_0030). Cleanup Element now tracks the surface the object sits on through the crop clip (a
flat-surface track fitted to the background level with the object's lower half and below it, within
12% of the crop's diagonal, so a distant background moving differently doesn't pull it; no extra cost
or model), carries
every frame's matte into one reference frame, combines them into the object's whole footprint on
the scene, and carries that back to every frame. On a locked-off shot that is the union of the
mattes (the beetle's whole path); with a moving camera the footprint rides with the ground. The
object's own mask is always kept; extension bits are kept where they hold for 5% of the frames (and
3 at least), so one-off blobs go. The edit video is still the patch (FLUX / LTX), only its matte
changes. The task note says how far the edge moved against the background before (px/frame) and
how much bigger the footprint is. It falls back to the per-frame matte when the background can't be
tracked on more than 10% of the frames (too little texture, too much of the crop covered, a cut, or
an object so close to the camera that the ground under it isn't flat enough, as on PINE_0050) or when the path would be more
than 8x the object's size. Off: `scene_locked_matte` on Cleanup Element. Object Replacement uses it
too (its video pass ends in the same Cleanup Element). Strong parallax (objects at very different depths across the crop) needs the depth
version (phase 2).

SAM 3 weights (`facebook/sam3`, gated on Hugging Face, ~3.4 GB) are cached in
`~/.cache/huggingface`; the node only asks for Griptape's `HF_TOKEN` if they're missing. To go
back, point `cleanup` in `tasks.json` at `cleanup-workflow-v002.py`.

### Mask coverage check

Every Cleanup, Replacement Look and Object Replacement note has a line like `Mask coverage: 3.9% of
the frame (track 3.9%); v003: 3.9%`: how much of the frame each object's mask covers, and the
run it is compared with. That is the last run of the same task on the shot whose Flow task was
approved; before any approval, the earlier run whose masks covered the most. When the masks, or an
object of the same name, cover less than 60% of that run's, the note says **CHECK THE MASKS** and
names both prompts. This usually means the brief's wording lost part of the object (PINE_0040:
"railway track + steel rail" covered 3.9%, "steel rail + wooden sleeper" 1.4% and missed the
sleepers). Pin a line that worked by writing it exactly in the Description. The history is
`coverage.json` beside the version folders; `check_masks: false` in `flow_config.json` turns it off.

## Object replacement (two tasks: the look, then the shot)

For a change to an object rather than a removal: a colour, a material, a logo, a prop swapped.
Put the client's note in the **Replacement Look** task's Description, e.g. `Change the boot to
black leather instead of brown`.

1. **Replacement Look** (workflow `replace-look-workflow-v001.py`). The notes agent writes one
   `name: prompt | change` line per object (`boot: brown leather boot | change the boot to black
   leather instead of brown`); exact lines like that also work. SAM 3 masks each object, a crop is
   cut around it in one of Nano Banana's aspect ratios (so nothing is stretched), and **Nano Banana
   Pro** (`gemini-3-pro-image`, 2K) edits one still of the crop: the frame where the object is
   biggest. The output is a few EXR frames (one per still) with each look comped over the plate,
   same layers as cleanup, plus `look.json` beside them. Kickoff shows run on by themselves; elsewhere review that Version; approve it or run
   the task again (a new still each time).
2. **Object Replacement** (workflow `replace-workflow-v001.py`), downstream of the look. Its input
   is the approved look output. **LTX Shot Edit** gets each object's crop clip (at most 1920x1080,
   20-30 fps) with the approved still as its one keyframe, at that frame's time, and carries the
   change through the shot. Elements, the layered EXR and the Nuke script are made as for cleanup.

**Overlapping objects are chained.** When two objects' masks touch at some point in the shot (a
beetle crawling over a handprint), editing both on the original plate gives patches that each
still hold the other object. So the batch edits in stages, as a paint artist would: removals
first, then each object that overlaps an earlier one is edited on the earlier result. A later
stage gets a fresh look still made on that result (same `name: prompt | change` line, one more
Nano Banana call) and its own LTX run. The task's EXR is then combined as usual: `PLATE` is the
original plate, one layer per object, later stages on top. The header's `prepbuddy/chain` says
the order (e.g. `bloody_handprint > bug`). A later element was made over the earlier ones, so
inside the overlap it already shows them fixed. The stage outputs stay in `_chain/` beside the
output. Objects that don't overlap still run together in one stage. To turn chaining off, remove
`chain` from the `replace` task in `tasks.json`.

Limits: shots longer than **241 frames** are refused (LTX's limit; set a shorter Head In / Tail
Out). One keyframe per object. Only the object, and what changes right next to it, replaces the
plate; the rest stays the original. Compositing goes after Object Replacement.

## Compositing (the final step)

The **Compositing** task (step Comp, workflow `comp-workflow-v001.py`, node **Comp Regrain**) does
the recomp a compositor would do in Nuke, with nothing to click:

1. Every upstream **Cleanup** and **Object Replacement** output is read (Cleanup at the bottom,
   replacements on top). Each element layer is premultiplied and merged, in the EXR's order.
2. The merged elements go back through the lens with the Lens task's redistort STMap (found from
   the EXR headers, next to the Lens output) and over the **denoised** plate.
3. **Regrain**, like DasGrain: the grain is the original plate minus the denoised plate. Its
   strength against brightness is measured over 10 frames spread through the shot (DasGrain's
   Analyze). Where the comp changed the plate (a difference of the comp and the denoised plate,
   x100, clamped, blurred 5: as in a Nuke Difference → Grade → Blur), grain from a sample box is
   scattered in cells, at the strength the new pixels need. The box is picked automatically: the
   flattest area the comp doesn't touch. Everywhere else the output is the **original plate**, bit
   for bit.

To set the box by hand, put DasGrain's box knob values in the task's Description:
`grain box: 86 918 526 1304 @ 1037` (x y r t in Nuke's y-up pixels, then the frame). The box used is
in the task's note and the EXR header.

In a graph of your own, **Comp Regrain** also takes `plate` and `denoised` (EXR #### patterns) to
use instead of the ones the element EXRs name, and `comp`: a finished comp (e.g. from Nuke) to
regrain as it is, with no elements (it then needs `plate` and `denoised`). The grain box is still
picked automatically at run time unless `task_description` sets it; the box used comes out of the
node's `grain_box` output.

The output EXR: RGB = the final comp, `PLATE`, `GRAIN` (the grain added), `REGRAIN.mask`, and each
element redistorted (unpremultiplied, as in the prep EXRs). The Nuke script rebuilds the comp from
the prep EXRs (see **Nuke scripts** below) and renders it as it is, DasGrain included.

### Nuke scripts

Every task's Nuke script opens ready to work in: nothing to set up, only comp work, then render.

- **Merges are A over B**: the element is A, what it goes onto (the plate, the elements below, the
  denoised plate) is B. Scripts are written from a node graph wired by name, so A/B can't swap.
- **Labelled backdrops**, one per stage, a sticky note with what the script is and where it
  renders, and Dots so lines run straight.
- **Reads in the right colourspace**: the one the EXR header names (CS Studio EXRs are tagged
  ACEScg), in Nuke 18's ACES 2.0 CG config (working space ACEScg). Writes use the same colourspace.
- **A Write that already points at the next version folder** of the task's output, same file name
  (e.g. cleanup `v009` → `v010`), with its frame range and folders made on render.

Per task:

- **Cleanup / Object Replacement**: the EXR → `PLATE` → each element Shuffled out, a "fix here"
  Dot (paint or roto above it), Premult, merged over the plate. Each fixed element is copied back
  into its layer, so the Write (all layers, metadata kept) gives the multilayer EXR Compositing
  reads. Disable an element's Merge to drop it. A Lens preview branch shows the comp in the
  plate's lens (not rendered).
- **Compositing**: as the recomp template: elements Shuffled, Premulted and merged, back through
  the Lens STMap, over the denoised plate; Difference → Grade ×100 → Blur 5 as the regrain mask;
  **DasGrain already set up**: the sample box and frame Griptape picked, scatter on, and its grain
  analysis filled in (computed the way its Analyze button does it, within about 1%), so there is
  no Analyze step. Then COMP OUT → Write. A Read of Griptape's render sits beside it to compare.
  DasGrain is taken from your ToolSet (`~/.nuke/ToolSets/DasGrain.nk`, or `$CSSTUDIO_DASGRAIN`);
  without it the script says so and the Write renders the comp without grain.
- **Lens**: STMap undistort/redistort beside the fitted LensDistortion (with a difference check),
  the Griptape undistort to compare, and a Write of the STMap undistort.
- **Denoise** (and any task that writes no script): a Read and a Write to the next version.

Compositing waits until **all** its upstream tasks are approved. On a shot that only needs
Cleanup, set its Object Replacement task (and Replacement Look) to **Omitted** and Compositing
runs on the Cleanup alone (do that before approving the Cleanup; afterwards, set Compositing to
Run In Griptape yourself). No denoise upstream: no grain is put back (none was taken out).

## Cost page (graphs of Griptape Cloud spend)

Each job's note carries that run's cost in five Note fields, so a Flow page can graph spend:
**CS Run Cost** `sg_cs_run_cost` (currency, USD), **CS Job** `sg_cs_job` (e.g. Object Replacement),
**CS Shot** `sg_cs_shot`, **CS Models** `sg_cs_models`, **CS Result** `sg_cs_result` (ok / failed).
The note's Date Created is the run's date. Make the fields once and fill the past runs from the
ledger (costs.csv) with:

    python3 batch/flow_bridge.py cost-fields --dry-run   # what it would make and fill
    python3 batch/flow_bridge.py cost-fields

Flow's API can't lay out a page, so the page itself is made in Flow (Project > Pages > Create
page, a canvas page, e.g. "CS Studio Costs"), with Note graphs filtered to CS Run Cost is not empty:
spend over time (sum of CS Run Cost by Date Created, by week or day, stacked by CS Job), by CS Job,
by CS Shot, and ok vs failed (CS Result: what failed runs cost). A Task grid with CS Cost summed per
shot gives the running totals per task.

## Later: faster triggers

Polling every few minutes is the simplest thing that works from a desk Mac. On the AWS setup, a
Flow **webhook** on task status changes (Admin → Webhooks) can call API Gateway/Lambda, which
submits the same per-task job to Deadline Cloud; the statuses and templates stay exactly the same.

## How far a shot runs by itself

- **Cleanup, replacement and other studio workflows** run all the way to Compositing. No step waits for an approval frame.
- **A shot that needs a new workflow** (the Artist agent builds it) runs to its own task and stops there. Approve that task and Compositing starts.
  - *Full GenAI*: Denoise, the GenAI task, Compositing. There is no Lens task. What you see on the GenAI task is a **proxy**, and its description says
    so: judge the picture, not the finish. Compositing scales it up, adds HDR (paid, LTX) and puts film grain on.
  - *Edits* (reframe, extension, retime, stabilise): Denoise, Lens, the edit, Compositing. Compositing puts the lens distortion and the grain back. Free.
- **Grain** comes from the shot's own plate (plate minus denoised plate). Without usable grain there, it comes from the nearest shot in the sequence;
  the Version's description names that shot.
- **QC** starts when Compositing is **Approved**. The QC task gets a list of checks with pass or fail, and pictures of problem frames. If
  something fails, a note on Compositing says what the agent would do. It waits for your go.
- A GenAI shot is as long as its plate, unless the brief gives a length. LTX has minimum lengths, so extra frames are made and cut off.

Every run makes one Version. Its description starts with what was made and why, the length, the cost and what to look at; the run's files
and logs are below "Run details".

**Keeping a new workflow.** When you approve a new workflow's picture, a note on the task offers to keep it. Reply `promote` and it goes into
the studio library. Similar shots then use it with prompts of their own, and run through to Compositing without stopping.

## After a note: the agent or an artist

The agent or an artist uploads a Version, you leave your notes on it, and then you choose who gets it:

- **The agent:** set the Version (or its task) to **Revise In Griptape**, see below. This works on an artist's Version too; the plan says so when the artist's work would not be in the new one.
- **An artist:** set the task to **In Progress** and assign a person. The agent stays out of it, and a plan it had waiting there is off.

A note on its own starts nothing. An artist's Version is reviewed like any other: approve it and the next step starts from it, whether the agent
had failed the task or not. Its **Path to Frames** must point at the EXR frames on the studio share. Approving the newest Version is enough while its task is in review.

## Send a shot back with notes (Revise In Griptape)

1. On the Version in Flow, draw on the frame and write a note saying what is wrong and what it should be.
2. Set that **Version** to **Revise In Griptape** (or the task: that means its newest Version, with all new notes). Nothing happens before that, so half-written notes are safe.
3. Within a minute the task goes to In Progress. The Artist agent (local Qwen) looks at the notes, the drawings, the shot and its references, and
   replies on your note with its **plan and the price**. Nothing has started yet, and the task is back in Pending Review.
4. Reply in that thread:
   - `go`, `yes`, `approved`, a thumbs up, or an option number starts it. Only a plain yes does: "yes, but darker" counts as a correction.
   - Anything else is a correction. You get a new plan, as often as you like.
   - `wait` or `no` leaves it.
5. After a go, the whole shot is made in one run and comes back as one new Version, Pending Review.

It picks one of: change one thing in the clip (Nano Banana + LTX Shot Edit), do the same on the plate or cleaned-up plate again (when a version lost the plate's camera move), make the shot again with better prompts, change the workflow,
run a studio task again with new object lines, or ask you a question. On a finished comp it can change the grain (free) or make the HDR again (paid).
New notes on a task with a waiting plan replace that plan. If a step has no known price, it asks for one: reply `$0.50`, then `go`.
The agent only works while it isn't paused: `python -m ob_tools.agents unpause` (or `pause`) on the supervisor machine.

## Give a job its budget (Needs Budget)

Caps live in Flow: **CS Cap** on the Shot and **CS Project Cap** on the Project (USD). Kickoff fills them when they are empty; after that change them
in Flow. Agents only read them. Blank means: the cap from Kickoff counts.

1. A fix or farm job that doesn't fit its cap isn't started. Its task goes to **Needs Budget**, with a note that lists the options and their prices.
2. To go ahead, raise **CS Cap** on the shot. If there are several options, reply to the note with the number you want first.
3. Within about a minute the job goes on, once, and the task is In Progress. Without a reply it takes the cheapest option that fits.
   A *plan* from your notes is different: it needs both, your go and enough budget.
