# CS Studio: running the batch from Flow

This guide connects the CS Studio batch runner to **Autodesk Flow Production Tracking** (the new
name for ShotGrid). No Flow experience is assumed. Do steps 1 to 6 once; step 7 is the everyday use.

## How it works

```
 Flow                                   Your Mac (later: the AWS farm)
 ----                                   ------------------------------
 You set Key / Roto / Cleanup tasks     flow_bridge.py checks Flow every few minutes
 to the status "CS Queued"   ───────►   finds the queued tasks, reads each shot's plate
                                        path, colourspace, frame range and task description
 Status turns "CS Running"   ◄───────   writes shots.csv and starts run_batch.py
                                        (denoise -> lens -> key / roto / cleanup)
 Status turns "CS Done" or   ◄───────   when the batch finishes, sets each task's status,
 "CS Failed", with a note               adds a note (output path, or why it failed)
 and the output path                    and fills in the task's "CS Output" field
```

Nothing in Flow has to call your Mac. The bridge asks Flow what's waiting, so it works behind
the studio firewall with no web server. To run a task again, set it back to **CS Queued**.

### Words you'll meet in Flow

| Flow word | What it means here |
|---|---|
| **Site** | Your studio's Flow address, e.g. `https://yourstudio.shotgrid.autodesk.com` |
| **Shot** | One shot (SH010). Holds shot-wide info: plate path, colourspace, frame range |
| **Task** | One job on a shot: "Cleanup", "Roto", "Key". Each has a **Status** |
| **Status** | The coloured pill on a task (wtg, ip, fin...). Each has a short **code** and a name |
| **Field** | A column. Custom fields you add get a code starting `sg_`, e.g. "CS Plate Path" becomes `sg_cs_plate_path` |
| **Script** | A login for programs instead of people, with an **API key** (its password) |
| **Admin** | A person who can add statuses, fields and scripts. Steps 2 to 4 need one |

---

## 1. Check what you can do

1. Open your Flow site and sign in.
2. Click your **profile picture (top right)**. If the menu has an **Admin** section with items
   like **Site Preferences**, **Scripts** and **Status List**, you are an Admin and can do every
   step yourself.
3. If not, send your Flow admin the box below. It's everything they need to do for you.

> **For the Flow admin:** please add (a) Task statuses `csq` CS Queued, `csr` CS Running,
> `csd` CS Done, `csf` CS Failed, enabled on the Task Status field; (b) Shot text fields
> "CS Plate Path" and "CS Colourspace", and Task text field "CS Output" (and "Description" on
> Task if it doesn't exist); (c) a Script named `csstudio_batch` (permission group API Admin or
> one that can read Shots/Tasks/Versions and update Tasks and create Notes), and send me its
> Application Key privately.

## 2. Add the four CS statuses

Statuses are made once for the whole site, then switched on for the Task status field.

**Make the statuses**

1. Profile picture → **Admin** → **Status List** (some sites call the page **Statuses**).
2. Click **+ Status** (top left) and create these four, one at a time:

   | Code | Name | Suggested colour |
   |---|---|---|
   | `csq` | CS Queued | blue |
   | `csr` | CS Running | orange |
   | `csd` | CS Done | green |
   | `csf` | CS Failed | red |

   The **code** must match exactly; the name and colour are up to you. (If you pick other codes,
   put them in `statuses` in `flow_config.json`.)

**Switch them on for tasks**

1. Open any project → **Tasks** page (top menu: Project → Tasks, or the Tasks tab).
2. Hover over the **Status** column header, click the small **▾** arrow → **Configure Field...**
3. In the list of statuses, tick the four CS ones → **Save**. They now appear in every task's
   status menu.

## 3. Add the fields

**On Shots**

1. Open a project's **Shots** page.
2. Click the **+** at the far right end of the column headers → **Add new field** (or
   **Create new field**).
3. Make **CS Plate Path**, type **Text**. Apply it to all projects when asked. Flow names it
   `sg_cs_plate_path`.
4. Make **CS Colourspace**, type **Text** (e.g. `ACEScg`; leave blank to read it from the EXR).
5. Check the Shot already has **Head In** and **Tail Out** (frame range with handles). If your
   site uses **Cut In / Cut Out** instead, change `first_frame_field` / `last_frame_field` in the
   config to `sg_cut_in` / `sg_cut_out`. If they're empty the whole plate is processed.

**On Tasks**

1. Open the **Tasks** page and add a **Text** field **CS Output**. The bridge writes the result
   path here.
2. Look for a **Description** column (click **+** → you'll see it if it exists). This is where
   people write *what to remove* for Cleanup, e.g. `boom: boom mic top left; sign on the wall`.
   If it doesn't exist, add a Text field called **Description**.

> **Already store plates somewhere else?** If plates are Versions with **Path to Frames** filled
> in, or Published Files of type "Plate", skip CS Plate Path and set `plate` in the config to
> `{"source": "version"}` or `{"source": "published_file", "types": ["Plate"]}`.

To fill CS Plate Path for many shots at once, use the Shots page's **Import** (paste a two-column
list: Shot Code, CS Plate Path) from the page's **⋯ / More** menu.

## 4. Make a Script key

1. Profile picture → **Admin** → **Scripts** → **+ Script**.
2. **Script Name:** `csstudio_batch`. Permission Group: **API Admin** (default). Save.
3. Open the new script and copy the **Application Key**. Treat it like a password: don't paste it
   in chat, email or the repo. (Some sites only show it once; if you lose it, generate a new one.)
4. On your Mac, copy the key to the clipboard, then in Terminal:

   ```
   mkdir -p ~/.config/csstudio
   pbpaste > ~/.config/csstudio/flow_key
   chmod 600 ~/.config/csstudio/flow_key
   ```

   The bridge reads it from there (or from `$CSSTUDIO_FLOW_KEY` if you prefer an env var).

## 5. Install and configure the bridge

In Terminal, from the repo folder (`~/Documents/GitHub/griptape-nodes-library-ob`):

```
python3 -m pip install --user shotgun_api3
cp batch/flow_config.example.json batch/flow_config.json
open -e batch/flow_config.json
```

If pip can't find it: `python3 -m pip install --user git+https://github.com/shotgunsoftware/python-api.git`.

In `flow_config.json` set:

| Setting | What to put |
|---|---|
| `site` | your site address |
| `script_name` | `csstudio_batch` |
| `projects` | `[]` for every project, or e.g. `["Demo Project"]` to limit it while testing |
| `task_map` | only for task names the bridge can't guess. Key, Roto, Cleanup, Prep, Paint already work. Example: `{"Comp Prep": "cleanup", "Rotoscoping": "roto"}` |
| `add_tasks` | batch tasks every Flow shot gets; `["lens_distortion"]` undistorts before key/roto/cleanup. Denoise always runs |
| `plate` | where the plate path lives (step 3) |
| `post_notes` | `true` adds a note on the task after each run (people following the task get notified) |
| `create_versions` | `true` also makes a Version per result so it shows in Flow's media |
| `work_dir` | where run folders go (default `~/CSStudio/flow_runs`) |

`flow_config.json` holds no secrets, but it is site-specific, so it is git-ignored.

## 6. Test it

```
python3 batch/flow_bridge.py check
```

It connects, checks the four statuses and the fields exist, and lists what is queued. Fix
anything marked **MISSING**, then:

1. In Flow, pick one test shot. Fill in **CS Plate Path** (e.g. `/Volumes/jobs/demo/SH010/plate/SH010_plate.####.exr`).
2. Set its **Cleanup** task's Description (e.g. `boom mic`) and its status to **CS Queued**.
3. `python3 batch/flow_bridge.py run --dry-run` shows exactly what would run, and writes the CSV,
   **without changing Flow**.
4. `python3 batch/flow_bridge.py run` does it for real. Watch the task go CS Running → CS Done
   (or CS Failed) and read the note.

## 7. Everyday use

**Queue work (coordinator or artist):**

1. Open the project's **Tasks** page. Filter to the tasks you want (e.g. Task Name is Cleanup,
   Status is ready to start).
2. Select several rows (click the first, Shift-click the last), then change the **Status** cell
   on one of them to **CS Queued**. Flow asks whether to apply it to all selected rows: yes.

**Run the queue (on the Mac with Griptape):**

```
python3 batch/flow_bridge.py watch --every 300
```

leaves a Terminal window checking Flow every 5 minutes and running whatever is queued, one batch
at a time. Ctrl+C stops it. Close the Griptape Nodes app first if the GPU is short on memory.

**Make a queue page in Flow (optional, handy):** on the Tasks page add a filter
*Status is any of CS Queued, CS Running, CS Done, CS Failed*, then **Save Page As...**
"CS Studio queue". Group by Status to see everything at a glance.

**When something fails:** the task's note says why (no plate, plate not found, or the batch's
error and log path). Fix it and set the task back to **CS Queued**. If the Mac lost network while
reporting, re-send the results with `python3 batch/flow_bridge.py report ~/CSStudio/flow_runs/<run folder>`.

## Later: other ways to trigger (not needed now)

- **Action Menu Item (AMI):** a custom right-click entry such as "Send to CS Studio" on tasks.
  Admin → Action Menu Items. It opens a URL with the selected task ids, so it needs a small web
  service to receive it. Setting the status (step 7) does the same job with no extra server.
- **Webhooks:** Flow calls a URL the moment a status changes (Admin → Webhooks). Faster than
  polling, but the URL must be reachable from the internet over HTTPS, which a desk Mac isn't.
  This fits the AWS setup: Webhook → API Gateway/Lambda → a Deadline Cloud job running the same
  batch, with the bridge's `report` step at the end.
- **Event daemon (shotgunEvents):** a always-on service that reacts to Flow events. Also an AWS
  option; the bridge's status flow stays the same, so moving later changes nothing for artists.
