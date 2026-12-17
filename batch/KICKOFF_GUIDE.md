# Kickoff: CSV to comp

One Griptape canvas (`workflows/kickoff-workflow-v001.py`) takes a CSV of plates and briefs and ends
with a new Flow project whose shots run Denoise -> Lens -> task(s) -> Compositing on their own.

## CSV
One row per shot. Required: `plate_path` (EXR #### / %04d pattern), `brief` (plain words).
Optional: `elements` (folder of extra plates/elements; if blank, a folder named after the shot or
`elements/` near the plate is searched), `shot` (else taken from the file name, else counted in 10s:
`<show>_001_0010`), `colourspace`, `first_frame`, `last_frame`, `spend_cap_shot` (USD).

## Working directory
    <wd>/project.json            shots, Flow ids, settings
    <wd>/publish/<shot>/plate/v001/   plate copy (read-only; 10 frames while testing)
    <wd>/publish/<shot>/<task>/v###/  every output that reached Flow (read-only copy)
    <wd>/work/<shot>/<task>/v###/     where tasks write
    <wd>/plans/<shot>.plan.json   the planner's plan (edit before approving if needed)
    <wd>/memory/                  show rules (rules/) and observations
    <wd>/runs/                    bridge runs, costs.csv, bridge.log
    <wd>/flow_config.json         this project's bridge settings (autopilot on)

## Run it
1. Kickoff Project: project name, CSV, working dir (test_frames 10). Run the canvas.
2. Read Kickoff Review Plans' table. Edit any plan file. Tick `approve` and run again
   (ingest and plans are kept; nothing is copied or planned twice).
3. Kickoff Provision Flow makes the project from **CS Studio Template** (its pages come with it),
   the shots and tasks; Kickoff Start Bridge starts the bridge (log: `<wd>/runs/bridge.log`).
4. Denoise starts at once. Each finished step queues the next without approval, except
   Replacement Look, which waits for its approval in Flow. Run Kickoff Progress any time.
5. Stop the bridge: Kickoff Start Bridge with `stop` ticked.

On the farm (Kickoff v005, Hand to Supervisor) there is no bridge. A shot with a Replacement Look stops after it;
set that **task** (not only its Version) to Approved in Flow and the rest is queued as `<shot>_after_replace_look`.
Log: `<wd>/supervisor/resume.log`.

## Spend caps
`spend_cap_project` on Kickoff Project, and "Cap $" per shot in the shot list (CSV: `spend_cap_shot`), in USD. Blank or 0 =
no limit. The farm checks both before each paid step and stops the shot once a cap is reached: the Flow task is
failed with the reason and the farm page says "spend cap". Free steps always run. A step that starts under the cap can end
over it. Costs are estimates at list price where Griptape Cloud gives none; a step whose price is unknown counts as $0.
To change a shot's cap later, edit it and run Kickoff Project: a blank keeps the old cap, 0 removes it. The project cap can be
raised, but 0 keeps the old one. Resubmitting a stopped shot runs (and pays for) its earlier steps again.

## Missing workflows
If a brief needs a task with no workflow (e.g. Key), the plan says so, the Flow task is made but
stays Waiting, and a build spec is written to `workflows/drafts/<name>-spec.md`. Build it in
Griptape's chat with the `cs-studio-workflow-builder` skill.

On the farm the Artist agent can build it instead (local Qwen, no cloud cost). It is paused until you say so:
- In the supervisor machine, from `/config/ob-tools`: `python -m ob_tools.agents unpause` (or `pause`); the artist machine can't change it.
  One order by hand in the artist machine, also while paused: `python -m ob_tools.agents --role artist --once --order <id>`.
- Result: `<wd>/work/<shot>/<task>/workflows/<task>-draft-v###.py` and a `.md` beside it with the graph, the paid nodes and the estimated cost.
- The `.md` ends with the command that starts the **one-frame test** on the farm. Only that frame is made and reported to the shot's
  placeholder task in Flow. Set that **task** to Approved and the full shot runs, built on the approved frame (not paid for again).
- A paid draft needs a budget: Cap $ for the shot, or a project cap. Here blank means it doesn't run (unlike the studio's own workflows).

## Needs
- The bridge's Python (`~/.csstudio-flow-venv`, shotgun_api3) and `batch/flow_config.json`.
- A Flow project named **CS Studio Template** with the pages CS Studio Shots, Review and CS Studio Costs.
- The Flow script key must be allowed to create Projects.
