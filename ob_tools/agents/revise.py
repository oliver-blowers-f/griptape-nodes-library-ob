"""Answer feedback: the Artist agent looks at the notes, the drawings and the shot, and picks how to fix it.

    revise_order(order, root)   a `revise_task` order (feedback.py) -> {"status": "done"|"gave_up", ...}

The local Qwen chooses one fix from those possible for this shot:

  shot_edit   Nano Banana changes one frame, then LTX Shot Edit carries it through the existing clip
  from_before the same, on the picture the task started from: its camera move, framing and timing come back
  finish      the version as it is, plus HDR (LTX SDR to HDR, in two blended parts when it is long) and/or film grain
  reprompt    the same workflow again with better prompts (a new still and a new clip)
  rebuild     the sidebar agent builds a changed workflow (build_workflow.py)
  rerun       a studio task (cleanup, replace, ...) again with changed object lines
  ask         a question, when the note can't be acted on

The first answer is only a plan with its price. A person answers it in the note's thread (budget.py): corrections come back
here as `talk` for a new plan, and a go-ahead as the `choice` to run (Oliver, 2026-12-16). Then the whole shot is made in
one run, if its whole cost fits the cap. Planning is free. HDR, upscale and grain belong to Compositing, so a note that only
asks for those is answered, not run.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import build_workflow, comp, draft, feedback, memory, roles
from .resume import _batch_imports, studio_path

SHOT_EDIT = build_workflow.REPO / "workflows" / "revise-shot-edit-workflow-v001.py"
STILL_NODE, EDIT_NODE, SIZE_NODE, WRITE_NODE = "Nano Banana (edit one frame)", "LTX Shot Edit", "Resize to delivery", "Write shot"
MAX_EDIT_FRAMES = 241  # LTX Shot Edit's limits: frames, and the clip it is sent (15 MB encoded is about 11 MB of file)
MAX_CLIP_BYTES = 10_500_000
SHORTEST = 24  # frames: a shorter clip is held on its last frame, and the result cut back to the shot's length
HDR_SIZE = (2560, 1440)
HDR_SIZES = {"1440p": HDR_SIZE, "1080p": (1920, 1080)}
TESTED = re.compile(r"-tested-\d{8}T\d{6}$")

FIXES = {
    "shot_edit": "keep this clip and change one thing in it. An image model changes one frame, then a video model carries the change "
                 "through the clip.",
    "from_before": "start again from the picture this task was given, the plate or the cleaned-up plate. An image model gives one frame of it the "
                   "look this task is for, then a video model carries that through the real footage, so camera, framing and timing are the plate's own.",
    "finish": "keep the picture exactly as it is and only add HDR (LTX SDR to HDR) and/or film grain.",
    "reprompt": "make the shot again with the same workflow and better prompts.",
    "rebuild": "have the workflow itself changed, then make the shot again.",
    "rerun": "run this studio task again with changed object lines.",
    "ask": "ask the supervisor one question.",
}


# ------------------------------------------------------------------ what there is to work from
def base_of(show: Path, shot: str, output: str) -> dict[str, Any]:
    """How the current version was made, in studio paths: its task record, and the draft behind it if it was one."""
    made = feedback.find_job(show, shot, output)
    if not made:
        raise ValueError(f"no farm job on record made {output}")
    rep, done = _with_prompts(show, shot, made)
    spec = _studio(rep["spec"], feedback.path_pairs(show))
    i = [t["task"] for t in rep["tasks"]].index(done["task"])
    task = spec["tasks"][i]
    out = {"spec": spec, "task": task, "rest": spec["tasks"][i:], "plate": studio_path(done.get("plate") or spec["plate"], feedback.path_pairs(show)),
           "cost": float((done.get("cost") or {}).get("usd") or 0), "draft": None, "set": {}, "inputs": {},
           "done": [*(spec.get("done") or []), *([t["task"], studio_path(t["output"], feedback.path_pairs(show))] for t in rep["tasks"][:i])]}
    if task.get("comp"):  # a finished comp: only its HDR and grain are made there
        return {**out, "comp": task["comp"]}
    if task.get("entry"):
        wf = Path(task["entry"]["workflow"])
        was = task.get("revise") or {}
        out.update(draft=wf.with_name(TESTED.sub("", wf.stem) + ".py"), set=was.get("set") or {}, inputs=task["entry"].get("inputs") or {})
    return out


def _with_prompts(show: Path, shot: str, made: tuple[dict[str, Any], dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """A version written again from a saved video has no prompts in its workflow: then the newest one before it that has."""
    def entry(rep: dict[str, Any], done: dict[str, Any]) -> dict[str, Any]:
        return next((t for t in rep["spec"]["tasks"] if t["task"] == done["task"]), {}).get("entry") or {}

    def usable(rep: dict[str, Any], done: dict[str, Any]) -> bool:
        path = Path(studio_path(entry(rep, done).get("workflow") or "", pairs))
        path = path.with_name(TESTED.sub("", path.stem) + ".py") if path.name else path
        return path.is_file() and bool(prompt_nodes(draft.read(path), {}))

    pairs = feedback.path_pairs(show)
    if "-from-saved-video" not in (entry(*made).get("workflow") or ""):
        return made
    for p in sorted((show / "supervisor" / "chain").glob("*.json"), reverse=True):
        rep = feedback._read(p)  # noqa: SLF001
        for t in rep.get("tasks") or []:
            if rep.get("shot") == shot and t["task"] == made[1]["task"] and t.get("status") == "ok" and usable(rep, t):
                return rep, t
    return made


def _studio(value: Any, pairs: list[list[str]]) -> Any:
    if isinstance(value, dict):
        return {k: _studio(v, pairs) for k, v in value.items()}
    if isinstance(value, list):
        return [_studio(v, pairs) for v in value]
    return studio_path(value, pairs) if isinstance(value, str) else value


def _view(pattern: str, only: set[int] | None = None, whole: bool = False):  # noqa: ANN202
    """(frame number, picture) per frame, through the display transform the review movies use. `whole` includes the
    lens overscan: what an edit starts from, because its result is written back over all of it."""
    _batch_imports()
    import os  # noqa: PLC0415

    import make_proxy as mp  # noqa: PLC0415
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    proc = mp._processor(os.environ.get("OCIO", "").strip() or mp.DEFAULT_CONFIG, mp.DEFAULT_COLOURSPACE, mp.DEFAULT_DISPLAY, mp.DEFAULT_VIEW)
    for number, path in mp.sequence_frames(pattern):
        if only is not None and number not in only:
            continue
        rgb = np.ascontiguousarray(np.nan_to_num((mp._rgb if whole else mp._picture)(path), nan=0.0, posinf=0.0, neginf=0.0), dtype=np.float32)
        proc.applyRGB(rgb)
        yield number, Image.fromarray((np.clip(rgb, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8), "RGB")


def frame_numbers(pattern: str) -> list[int]:
    _batch_imports()
    import make_proxy as mp  # noqa: PLC0415

    return [n for n, _ in mp.sequence_frames(pattern)]


def shape_of(pattern: str) -> tuple[tuple[int, int], float]:
    """(size with the overscan, frame rate) of a sequence. LTX takes 20-30 fps; anything else counts as 24."""
    _batch_imports()
    import make_proxy as mp  # noqa: PLC0415
    import OpenEXR  # noqa: PLC0415

    h = OpenEXR.File(str(mp.sequence_frames(pattern)[0][1]), header_only=True).header()
    (x0, y0), (x1, y1) = h["dataWindow"]
    try:
        rate = h.get("framesPerSecond") or 24.0
        fps = float(rate[0]) / float(rate[1]) if isinstance(rate, (tuple, list)) else float(getattr(rate, "n", rate)) / float(getattr(rate, "d", 1))
    except (TypeError, ValueError, ZeroDivisionError, IndexError):
        fps = 24.0
    return (int(x1 - x0) + 1, int(y1 - y0) + 1), fps if 20 <= fps <= 30 else 24.0


def make_clip(pattern: str, out: Path, fps: float) -> Path:
    """The current version as a clip LTX Shot Edit takes, as good as its size limit allows."""
    _batch_imports()
    import make_proxy as mp  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    master, p, ffmpeg = out.with_name("master.mp4"), None, mp.find_ffmpeg()
    count = 0
    for count, (_, img) in enumerate(_view(pattern, whole=True), 1):  # noqa: B007
        if p is None:
            scale = min(1.0, 1920 / max(img.size), 1080 / min(img.size))
            size = tuple(int(round(x * scale / 2)) * 2 for x in img.size)
            p = subprocess.Popen(mp.ffmpeg_command(ffmpeg, *size, fps, master, crf=10), stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        last = img.resize(size, Image.Resampling.LANCZOS).tobytes()
        p.stdin.write(last)
    for _ in range(SHORTEST - count):
        p.stdin.write(last)
    p.stdin.close()
    if p.wait():
        raise RuntimeError(f"ffmpeg couldn't write {master}")
    return squeeze(ffmpeg, master, out)


def squeeze(ffmpeg: str, master: Path, out: Path) -> Path:
    """The best quality that fits what LTX takes as an upload."""
    for crf in range(12, 40, 3):
        subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(master), "-c:v", "libx264", "-preset", "slow", "-crf", str(crf), "-pix_fmt", "yuv420p",
                        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-movflags", "+faststart", str(out)], check=True)
        if out.stat().st_size <= MAX_CLIP_BYTES:
            return out
    raise RuntimeError(f"{master} can't be made small enough for LTX")


def hdr_plan(numbers: list[int], size: tuple[int, int], fps: float, most: str = "1440p") -> dict[str, Any]:
    """How a version goes through LTX HDR: clip size, the frames of each part, the seconds billed and the price."""
    from ob_tools.core import finish  # noqa: PLC0415

    _batch_imports()
    import cloud_cost  # noqa: PLC0415

    box = HDR_SIZES.get(most, HDR_SIZE)
    scale = min(1.0, box[0] / max(size), box[1] / min(size))
    width, height = (int(round(x * scale / 2)) * 2 for x in size)
    if scale < 1 and abs(width / height / (box[0] / box[1]) - 1) < 0.01:  # overscan is a hair off 16:9
        width, height = box
    ranges = finish.parts(len(numbers), finish.frame_limit(width, height))
    seconds = [finish.padded(b - a) / fps for a, b in ranges]
    return {"size": (width, height), "parts": ranges, "seconds": seconds, "usd": cloud_cost.hdr_price(sum(seconds), width, height)}


def options_for(choice: dict[str, Any], label: str, usd: float, numbers: list[int], size: tuple[int, int], fps: float) -> list[dict[str, Any]]:
    """What a fix could cost, as asked first: HDR can also be made smaller."""
    if choice["fix"] != "finish" or not choice["hdr"]:
        return [{"label": label, "usd": round(usd, 2), "choice": choice}]
    out = {}
    for name in HDR_SIZES:
        p = hdr_plan(numbers, size, fps, name)
        out.setdefault(p["size"], {"label": f"HDR at {name}" + (", scaled up to the delivery size" if p["size"][0] < min(size[0], HDR_SIZE[0]) else ""),
                                   "usd": round(p["usd"], 2), "choice": {**choice, "hdr_size": name}})
    return list(out.values())


def make_hdr_clips(pattern: str, plan: dict[str, Any], folder: Path, fps: float) -> list[Path]:
    """Each part as a clip, padded with its last frame to the length LTX works in."""
    _batch_imports()
    import make_proxy as mp  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415

    from ob_tools.core import finish  # noqa: PLC0415

    ffmpeg, out = mp.find_ffmpeg(), []
    numbers = frame_numbers(pattern)
    for k, (a, b) in enumerate(plan["parts"]):
        master, clip = folder / f"hdr_master_{k + 1}.mp4", folder / f"clip_{k + 1}.mp4"
        p = subprocess.Popen(mp.ffmpeg_command(ffmpeg, *plan["size"], fps, master, crf=8), stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        data = b""
        for _, img in _view(pattern, set(numbers[a:b]), whole=True):
            data = img.resize(plan["size"], Image.Resampling.LANCZOS).tobytes()
            p.stdin.write(data)
        p.stdin.write(data * (finish.padded(b - a) - (b - a)))
        p.stdin.close()
        if p.wait():
            raise RuntimeError(f"ffmpeg couldn't write {master}")
        out.append(squeeze(ffmpeg, master, clip))
    return out


def pictures(body: dict[str, Any], base: dict[str, Any], numbers: list[int], folder: Path) -> list[tuple[str, Path]]:
    """What the agent looks at: the drawings, the shot's frames, and the references."""
    out = []
    wanted = {numbers[0], numbers[len(numbers) // 2], numbers[-1]} if numbers else set()
    for n in body["notes"]:
        for d in n["drawings"][:4]:
            out.append((f"Drawing by {n['by']} on frame {d['frame']}" if d["frame"] else f"Picture attached by {n['by']}", Path(d["path"])))
            wanted |= {d["frame"]} & set(numbers)
    for number, img in _view(body["current"], wanted):
        img.thumbnail((1280, 1280))
        img.save(folder / f"current_{number}.jpg", quality=90)
        out.append((f"The shot now, frame {number}", folder / f"current_{number}.jpg"))
    if before := _before(base):
        first = frame_numbers(before)
        for number, img in _view(before, {first[0], first[-1]}):
            img.thumbnail((1280, 1280))
            img.save(folder / f"before_{number}.jpg", quality=90)
            out.append((f"The picture this task started from, frame {number}", folder / f"before_{number}.jpg"))
    for i, r in enumerate(base["spec"].get("references") or []):
        ref = frame_numbers(r["path"]) if "#" in (r.get("path") or "") else []
        for _, img in _view(r["path"], set(ref[:1])) if ref else ():
            img.save(folder / f"reference_{i + 1}.jpg", quality=92)
            out.append((f"Reference {i + 1}: {r.get('mention') or ''}", folder / f"reference_{i + 1}.jpg"))
    return out


# ------------------------------------------------------------------ the choice
def _before(base: dict[str, Any]) -> str:
    """The picture an edit of the plate started from, when it can go through LTX Shot Edit. '' for a shot that is made from nothing."""
    if not base["draft"] or base.get("comp") or (base["task"].get("then_comp") or {}).get("kind") != "edit" or not feedback.by_hand.frames_exist(base["plate"]):
        return ""
    (w, h), n = shape_of(base["plate"])[0], len(frame_numbers(base["plate"]))
    return base["plate"] if 0 < n <= MAX_EDIT_FRAMES and abs(w / h / (16 / 9) - 1) < 0.01 else ""


def possible(base: dict[str, Any], numbers: list[int], size: tuple[int, int] = (16, 9), prompts: dict[str, str] | None = None) -> list[str]:
    """The fixes there are. `prompts`: those of the workflow; without any there is nothing to rewrite."""
    if base.get("comp"):
        return ["finish", "ask"]
    out = []
    if 20 <= len(numbers) <= MAX_EDIT_FRAMES and abs(size[0] / size[1] / (16 / 9) - 1) < 0.01:  # the still is made 16:9
        out.append("shot_edit")
    if _before(base):
        out.append("from_before")
    out += ["finish", *(["reprompt"] if prompts is None or prompts else []), "rebuild"] if base["draft"] else ["rerun"]
    return [*out, "ask"]


def prompt_nodes(g: draft.Graph, set_: dict[str, Any]) -> dict[str, str]:
    return {n.name: (set_.get(n.name) or {}).get("prompt") or n.values["prompt"] for n in g.nodes.values()
            if isinstance(n.values.get("prompt"), str) and n.values["prompt"].strip()}


def costs(base: dict[str, Any], numbers: list[int], g: draft.Graph | None, fps: float = 24.0) -> dict[str, tuple[float, float]]:
    """fix -> (first step, the rest) in USD at list price."""
    still, second = draft.PRICES["GoogleImageGeneration"]["usd"], draft.PRICES["LTXVideoShotEdit"]["usd"]
    out = {"shot_edit": (still, round(second * len(numbers) / fps, 3)), "rerun": (base["cost"], 0.0)}
    if before := _before(base):
        out["from_before"] = (still, round(second * max(SHORTEST, len(frame_numbers(before))) / fps, 3))
    if g:
        paid = {n.type: draft.price(n) is not None for n in g.nodes.values()}
        out["reprompt"] = (draft.estimate(g, paid, test=True)["usd"], _full(base, len(numbers) / fps, draft.estimate(g, paid)["usd"], g))
    return out


def _full(base: dict[str, Any], length: float, usd: float, g: draft.Graph) -> float:
    if g.of_type("LTXVideoShotEdit"):  # billed by the second of the clip, which the graph doesn't hold
        seconds = float((base["inputs"].get("Start Flow") or {}).get("clip_seconds") or length)
        return round(draft.PRICES["LTXVideoShotEdit"]["usd"] * seconds, 3)
    return usd


EDITS = ("shot_edit", "from_before")


# What kind of note it is decides the fix. A small local model answers that far better than "which fix is best?".
KINDS = {
    "one_thing": ("shot_edit", "One object or area looks wrong (its colour, material, shape, what it is) and the rest can stay: the same framing, "
                               "camera move and timing. Example: 'the boat should be red', 'that hill should look like the reference'."),
    "lost_the_plate": ("from_before", "The version no longer matches the plate or the version before it (the cleaned-up one): the camera move, framing, timing "
                                      "or the things in the shot are different from there. Choose this whenever the notes compare it with the plate, the original or "
                                      "the cleanup version, also when they name other things as well."),
    "camera_or_timing": ("reprompt", "The camera move, speed, framing, composition, timing or length is wrong, or the whole shot's look is wrong."),
    "finishing": ("finish", "The picture is approved as it is, and the note only asks for HDR (SDR to HDR) and/or film grain on top of it. Example: "
                            "'looks great, add some grain', 'take this output to HDR'."),
    "workflow": ("rebuild", "The note asks for another way of making the shot: another model, an extra step."),
    "objects": ("rerun", "The wrong thing was removed or replaced, something was missed, or an object needs another result."),
    "unclear": ("ask", "The note doesn't say what is wrong or what it should be instead, so anything you did would be a guess."),
}
_TEXT = {"type": "string"}
CAMERA = ["keep", "static", "dolly_in", "dolly_out", "dolly_left", "dolly_right", "jib_up", "jib_down"]  # LTX image to video's camera_motion
CLIP, LENGTHS = "LTXImageToVideoGeneration", (6, 8, 10)  # seconds every LTX model offers
PEOPLE_SEE = {"color_mode": draft.INVERSE, "display": "sRGB - Display", "view": "ACES 2.0 - SDR 100 nits (Rec.709)"}
FIELDS: dict[str, dict[str, Any]] = {
    "shot_edit": {"frame": {"type": "integer"}, "use_reference": {"type": "boolean"}, "still_prompt": _TEXT, "edit_prompt": _TEXT},
    "from_before": {"frame": {"type": "integer"}, "use_reference": {"type": "boolean"}, "still_prompt": _TEXT, "edit_prompt": _TEXT},
    "reprompt": {"prompts": {"type": "array", "minItems": 1, "items": {"type": "object", "required": ["node", "prompt"], "properties": {
        "node": _TEXT, "prompt": _TEXT}}}, "camera": {"type": "string", "enum": CAMERA}},
    "finish": {"hdr": {"type": "boolean"}, "grain": {"type": "string", "enum": ["none", "light", "medium", "heavy"]}},
    "rebuild": {"changes": _TEXT}, "rerun": {"description": _TEXT}, "ask": {"question": _TEXT},
}
HOW = {
    "shot_edit": """frame = a frame number where the thing to change is clearest and largest. still_prompt = instructions to the image model
for that one frame: what to change and into what, described in detail, and that everything else stays exactly as it is (framing, camera,
horizon, water, sky, light). The image model sees that frame as "the first image". use_reference = true when the notes or the brief point to a
reference: the model then also sees it as "the second image", so say what to take from it and what not to copy. edit_prompt = one short
sentence for the video model with only the change itself, starting with replace, change, add, remove or relight, such as "Change the jacket from
blue to red." Never mention the camera or its move: the clip already has it.""",
    "from_before": """The work starts again from the pictures called "the picture this task started from", so nothing of the version that was sent back
is left. frame = the number of a frame of it that shows the most of the shot. still_prompt = instructions to the image model for that one frame: the
whole change this task is for (see the brief) with everything the notes ask for, described in detail (the light, the sky, how dark, how strong each
light source or fire is), and that the framing, the camera and every object stay exactly as they are. The image model sees that frame as "the first
image". use_reference = false, unless the notes point to a reference picture. edit_prompt = one short sentence for the video model with the same
change, starting with relight, change or replace. Never mention the camera or its move: the footage already has it.""",
    "reprompt": """prompts = the complete new prompt for each node you change, with the exact node names as above. Leave out nodes that don't
change. The prompts used now gave the version that was sent back, so never copy one: write it anew. Describe what is seen, not the note, and keep
what already worked. When the camera must move, the prompt of the first frame says only what is in view before the move (for a pan up over water to an
island: the camera looks steeply down, water fills the whole frame, no horizon and no sky), and the video prompt says where the camera starts, how it
moves and what fills the frame at the end, with the revealed thing large and clear (take its look from the reference picture). camera = the video model's own
camera setting: keep when the notes don't ask for another move; jib_up for a pan, tilt or rise upwards, jib_down for one downwards.""",
    "finish": "hdr = true when the notes ask for HDR. grain = how much film grain they ask for ('a little' is light); none when they don't mention grain.",
    "rebuild": "changes = what the workflow must do differently.",
    "rerun": "description = the complete new task description, one line per object, in the same form as the one used now.",
    "ask": "question = one specific, friendly question that would let you start.",
}


def schema(fields: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "required": list(fields), "properties": fields}


def _talk(body: dict[str, Any]) -> str:
    said = "\n".join(f"- You proposed: {t['plan']}\n  The supervisor answered: {t['answer']}" for t in body.get("talk") or [])
    return f"You have already talked about this. Follow the supervisor's last answer, and keep what they didn't object to:\n{said}\n\n" if said else ""


def _about_comp(base: dict[str, Any]) -> str:
    c = base.get("comp")
    return "" if not c else f"""This is the finished comp. Here only the film grain (now: {c['grain']}) and the HDR pass can change. Set hdr to true only
when the HDR itself must be made again, which is paid; new grain alone is free. When the note is about anything else in the picture, choose unclear and ask
the supervisor to send back the task '{c.get('after') or 'before Compositing'}' instead.
"""


def question_for(body: dict[str, Any], base: dict[str, Any], numbers: list[int], prompts: dict[str, str], shown: list[str]) -> str:
    notes = "\n".join(f"- {n['by']}{' on ' + n['version'] if n['version'] else ''}: {n['text'] or '(drawing only)'}" for n in body["notes"])
    return f"""You are the artist on VFX shot {body['shot']}, task '{body['flow_task']}'. The supervisor sent it back with these notes:
{notes}

{_talk(body)}{_about_comp(base)}The shot's brief: {base['spec'].get('brief') or base['task'].get('description') or '(none)'}
The current version has {len(numbers)} frames{f' ({numbers[0]}-{numbers[-1]})' if numbers else ''}.
Prompts used now: {json.dumps(prompts, indent=1) if prompts else '(none)'}
Task description used now: {base['task'].get('description') if not base['draft'] else '(see the brief)'}
Pictures, in order: {'; '.join(f'{i + 1}. {s}' for i, s in enumerate(shown)) or 'none'}
"""


LONGEST = 3000  # tokens in one answer: a plan needs a few hundred, and without a limit a small model can repeat itself for ever


def _qwen(cfg: roles.RoleConfig, text: str, images: list[Path], fields: dict[str, Any]) -> dict[str, Any]:
    pictures_ = [base64.b64encode(p.read_bytes()).decode() for p in images]
    for again in range(3):
        req = urllib.request.Request(f"{cfg.host}/api/chat", headers={"Content-Type": "application/json"}, data=json.dumps({
            "model": cfg.model, "stream": False, "think": False, "format": schema(fields),
            "options": {"num_ctx": cfg.num_ctx, "num_predict": LONGEST, "temperature": cfg.temperature + 0.3 * again},
            "messages": [{"role": "user", "content": text, "images": pictures_}]}).encode())
        with urllib.request.urlopen(req, timeout=900) as r:  # noqa: S310 - the studio's own Ollama
            answer = json.loads(r.read())["message"]["content"]
        try:
            return json.loads(answer)
        except ValueError:  # cut off in the middle
            continue
    raise ValueError("the local model gave no usable answer three times")


def choose(text: str, can: list[str], ask: Callable[[str, dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """Two narrow questions: what kind of note is it, then only the fields its fix needs."""
    kinds = {k: what for k, (fix, what) in KINDS.items() if fix in can}
    first = ask(text + "\nFirst decide only what kind of note this is:\n" + "\n".join(f"- {k}: {w}" for k, w in kinds.items())
                + "\n\nAnswer in JSON: understood (the notes in your own words, one sentence), says_what_to_change (true only when "
                "the notes or drawings themselves name what is wrong or what it should become; false for a doubt, a mood or a general dislike, "
                "such as 'hmm' or 'not there yet'), kind, why (one sentence), seconds (the new length of the shot when the notes ask for another length, otherwise 0).",
                {"understood": _TEXT, "seconds": {"type": "number"}, "says_what_to_change": {"type": "boolean"}, "kind": {"type": "string", "enum": list(kinds)}, "why": _TEXT})
    fix = "ask" if first.get("says_what_to_change") is False else KINDS.get(str(first.get("kind")), ("",))[0]
    if fix not in can:
        return {**first, "fix": fix}
    more = ask(f"{text}\nYou understood: {first.get('understood')}\nThe fix: {FIXES[fix]}\n\nAnswer in JSON with these fields.\n{HOW[fix]}", FIELDS[fix])
    return {**first, "fix": fix, **{k: v for k, v in more.items() if k in FIELDS[fix]}}


def wrong(choice: dict[str, Any], can: list[str], numbers: list[int], prompts: dict[str, str]) -> str:
    """What is missing in an answer, or ''."""
    fix = choice.get("fix")
    if fix not in can:
        return f"fix must be one of: {', '.join(can)}"
    needs = {"shot_edit": ("still_prompt", "edit_prompt"), "from_before": ("still_prompt", "edit_prompt"), "rebuild": ("changes",), "rerun": ("description",), "ask": ("question",)}
    missing = [k for k in needs.get(fix, ()) if not str(choice.get(k) or "").strip()]
    if missing:
        return f"{fix} also needs: {', '.join(missing)}"
    if fix in EDITS and choice.get("frame") not in numbers:
        return f"frame must be a frame number from {numbers[0]} to {numbers[-1]}"
    if fix == "finish" and not choice.get("hdr") and choice.get("grain") in (None, "none"):
        return "finish needs hdr true, or an amount of grain"
    if fix == "reprompt":
        new = {p.get("node"): p.get("prompt") for p in choice.get("prompts") or []}
        if not new or any(k not in prompts or not str(v).strip() for k, v in new.items()):
            return f"reprompt needs prompts for one or more of these nodes, by exact name: {', '.join(prompts)}"
        if all(str(v).strip() == prompts[k].strip() for k, v in new.items()) and not (choice.get("seconds") and choice.get("camera", "keep") == "keep"):
            return ("the prompts are the same as before, and those gave the version that was sent back. Rewrite them so that the first frame and the "
                    "move make what the notes and the brief ask for plainly visible")
    return ""


# ------------------------------------------------------------------ the job
def new_length(body: dict[str, Any], choice: dict[str, Any], fps: float) -> int:
    """The frames the notes ask for, or 0. Only a length that is really written there counts."""
    seconds = float(choice.get("seconds") or 0)
    said = " ".join([*(n["text"] for n in body["notes"]), *(t["answer"] for t in body.get("talk") or [])])
    return round(seconds * fps) if seconds > 0 and any(abs(float(x) - seconds) < 0.01 for x in re.findall(r"\d+(?:\.\d+)?", said)) else 0


def clip_rate(g: draft.Graph | None, fps: float) -> float:
    """The frame rate the new clip is made at: its length in frames follows from that, not from the version before it."""
    n = g.of_type(CLIP) if g else None
    return float(n.values.get("fps") or fps) if n else fps


def settings(g: draft.Graph, choice: dict[str, Any], frames: int, fps: float) -> dict[str, dict[str, Any]]:
    """What a reprompt changes besides the prompts: the camera move, a clip long enough, and EXRs that look like the clip."""
    out: dict[str, dict[str, Any]] = {}
    for n in g.nodes.values():
        new: dict[str, Any] = {}
        if n.type == CLIP:
            if choice.get("camera") in CAMERA[1:]:
                new["camera_motion"] = choice["camera"]
            if frames and (longer := next((s for s in LENGTHS if s * fps >= frames), 0)) > float(n.values.get("duration") or 0):
                new["duration"] = longer
        if n.type == "MovToEXR" and n.values.get("color_mode") != draft.INVERSE:
            new = dict(PEOPLE_SEE)
        if new:
            out[n.name] = new
    return out


def _text(value: Any) -> str:
    return re.sub(r"[{}]", "", str(value)).strip()  # braces are placeholders in a job


def carry(was: dict[str, Any], task: dict[str, Any]) -> None:
    """What a shot's task keeps from version to version: what follows its approval, and its length."""
    if was.get("then_comp"):
        task["then_comp"] = was["then_comp"]
    if frames := (was.get("entry") or {}).get("frames"):
        task["entry"]["frames"] = frames


LOOK_OF = {"cleanup_paint": "cleanup_look", "replace": "replace_look"}  # these only carry on what the look made: its objects, masks and picture


def _objects(description: str) -> int:
    return max(1, sum(bool(x.strip()) for x in description.splitlines()))


def rerun_tasks(show: Path, base: dict[str, Any], description: str) -> tuple[list[dict[str, Any]], str, list[list[str]]]:
    """(tasks, plate, done) to run a studio task again with other object lines, each paid task with its price. Starts at the look."""
    _batch_imports()
    import farm_chain as fc  # noqa: PLC0415

    rest, plate, done = list(base["rest"]), base["plate"], list(base["done"])
    was = base["task"].get("description") or ""
    prices = {rest[0]["task"]: base["cost"]}
    look = LOOK_OF.get(rest[0]["task"])
    at = next((i for i, d in enumerate(done) if d[0] == look), None)
    if at is not None:
        before = [o for t, o in done[:at] if t not in fc.ELEMENT_TASKS and t not in fc.MULTI_INPUT_TASKS]
        rest = [{"task": look, "description": was}, *rest]
        made = feedback.find_job(show, base["spec"]["shot"], done[at][1])
        prices[look] = float(((made[1].get("cost") if made else None) or {}).get("usd") or 0)
        plate, done = before[-1] if before else plate, done[:at]
    more = _objects(description) / _objects(was)
    out = []
    for i, t in enumerate(rest):
        t = {**t, "description": description} if i == 0 or (t.get("description") or "") == was and was else dict(t)
        if prices.get(t["task"]):
            t["estimate_usd"] = round(prices[t["task"]] * more, 4)
        out.append(t)
    return out, plate, done


def make_job(body: dict[str, Any], base: dict[str, Any], choice: dict[str, Any], numbers: list[int], folder: Path,
             price: tuple[float, float], remark: str, fps: float = 24.0) -> dict[str, Any]:
    """The farm job for a shot_edit, a reprompt or a rerun."""
    if choice["fix"] == "rerun":
        tasks, plate, done = rerun_tasks(Path(body["show_dir"]), base, _text(choice["description"]))
        for t in tasks:
            if "estimate_usd" in t or t is tasks[0]:
                t.update(estimate_usd=t.get("estimate_usd", price[0]), remark=remark, revise={"fix": "rerun"})
        return {**base["spec"], "plate": plate, "done": done, "tasks": tasks}
    work = Path(body["work_dir"])
    wf = draft.next_draft(work, body["task"])
    wf.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SHOT_EDIT if choice["fix"] in EDITS else base["draft"], wf)
    g = draft.read(wf)
    spec = draft.gate_spec({**body, "plate": base["plate"], "references": base["spec"].get("references") or [], "plan_tasks": []}, wf, g,
                           brief=base["spec"].get("brief") or "", paid={})
    test = spec["tasks"][0]
    if choice["fix"] in EDITS:
        _batch_imports()
        import flow_bridge as fb  # noqa: PLC0415

        source = body["current"] if choice["fix"] == "shot_edit" else base["plate"]
        numbers = frame_numbers(source)
        seconds = max(SHORTEST, len(numbers)) / fps
        spec["plate"] = source  # size, frame numbers and overscan of the picture that is changed
        frame = folder / f"frame_{choice['frame']}.png"
        next(_view(source, {choice["frame"]}, whole=True))[1].save(frame)
        ref = folder / "reference_1.jpg"
        width, height = fb._display_size(source)
        inputs = {"frame": str(frame), "reference": str(ref if choice.get("use_reference") and ref.is_file() else frame),
                  "clip": str(make_clip(source, folder / "clip.mp4", fps)), "keyframe_time": f"{numbers.index(choice['frame']) / fps:.3f}",
                  "clip_seconds": f"{seconds:.3f}"}
        set_ = {STILL_NODE: {"prompt": _text(choice["still_prompt"])}, EDIT_NODE: {"prompt": _text(choice["edit_prompt"])},
                SIZE_NODE: {"target_width": width, "target_height": height}}
        if len(numbers) < SHORTEST:
            set_[WRITE_NODE] = {"max_frames": len(numbers)}
    else:
        inputs = {k: v for k, v in (base["inputs"].get("Start Flow") or {}).items() if k not in draft.START_VALUES}
        set_ = {k: dict(v) for k, v in base["set"].items()}
        for p in choice["prompts"]:
            set_.setdefault(p["node"], {})["prompt"] = _text(p["prompt"])
        for name, new in settings(g, choice, int(choice.get("frames") or 0), clip_rate(g, fps)).items():
            set_.setdefault(name, {}).update(new)
    for t in (test, test["full"]):
        t["entry"]["inputs"]["Start Flow"].update(inputs)
        t.update(remark=remark, revise={"fix": choice["fix"], "set": set_})
        carry(base["task"], t)
        if choice.get("frames"):
            t["entry"]["frames"] = choice["frames"]
    test["entry"]["set"] = set_
    return draft.straight_through(spec, price)


def over_budget(show: Path, shot: str, task: str, planned: float) -> str:
    """Why the whole fix doesn't fit the caps, or ''."""
    _batch_imports()
    import farm_chain as fc  # noqa: PLC0415

    return fc.over_cap(show, shot, task, draft=True, planned=planned) if planned else ""


def _submit(spec: dict[str, Any], path: Path) -> str:
    from .supervise import farmq_command  # noqa: PLC0415 - supervise imports the watcher

    p = subprocess.run(farmq_command(path, spec, name=path.stem), capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f"farmq refused the job: {(p.stdout + p.stderr).strip()[-300:]}")
    return p.stdout.strip() or "queued"


def rebuild(order: dict[str, Any], root: Path, base: dict[str, Any], choice: dict[str, Any]) -> dict[str, Any]:
    """The sidebar agent builds a changed draft; (its job spec is the third output)."""
    b = order["body"]
    body = {**b, "plate": base["plate"], "references": base["spec"].get("references") or [], "plan_tasks": [],
            "summary": f"{base['spec'].get('brief') or ''}\n\nThis shot was made before and sent back. The supervisor's notes: "
                       + " / ".join(n["text"] for n in b["notes"]) + f"\nWhat to do differently: {_text(choice['changes'])}\n"
                       "Build the workflow again with that change and keep the rest. The workflow that was used:\n"
                       + draft.describe(draft.read(base["draft"]), longest=2000)}
    return build_workflow.build_order({**order, "body": body}, root, queue=False)


def revise_order(order: dict[str, Any], root: Path, ask: Callable | None = None, submit: Callable | None = None,
                 dry_run: bool = False) -> dict[str, Any]:
    body, root = order["body"], Path(root)
    show, shot = Path(body["show_dir"]), body["shot"]
    folder = Path(body["work_dir"]) / "revise" / f"{time.strftime('%Y%m%dT%H%M%S')}_{order['id'][-6:]}"
    folder.mkdir(parents=True)
    base = base_of(show, shot, body.get("made_from") or body["current"])
    numbers = frame_numbers(body["current"])
    g = draft.read(base["draft"]) if base["draft"] else None
    size, fps = shape_of(body["current"])
    prompts = prompt_nodes(g, base["set"]) if g else {}
    can, price = possible(base, numbers, size, prompts), costs(base, numbers, g, fps)
    seen = pictures(body, base, numbers, folder)
    text = memory.for_prompt(root, body) + question_for(body, base, numbers, prompts, [s for s, _ in seen])
    cfg = roles.load("artist", root)
    if body.get("choice"):  # parked for a budget before, and picked since
        ask = lambda t: body["choice"]  # noqa: E731
    ask = ask or (lambda t: choose(t, can, lambda q, fields: _qwen(cfg, q, [p for _, p in seen], fields)))
    log: dict[str, Any] = {"order": order["id"], "question": text, "pictures": [[s, str(p)] for s, p in seen], "answers": []}
    choice, bad = {}, "no answer"
    for _ in range(3):
        choice = ask(text if not log["answers"] else f"{text}\n\nYour last answer can't be used: {bad}. Answer again.")
        bad = wrong(choice, can, frame_numbers(base["plate"]) if choice.get("fix") == "from_before" and "from_before" in can else numbers, prompts)
        log["answers"].append({**choice, "problem": bad})
        if not bad:
            break
    (folder / "choice.json").write_text(json.dumps(log, indent=2))
    if bad:
        return {"status": "done", "options": [], "reason": f"I couldn't work out a fix ({bad}). Could you put the note another way?", "tried": str(folder)}
    if not base.get("comp") and (frames := new_length(body, choice, clip_rate(g, fps) if choice["fix"] == "reprompt" else fps)):
        if frames > max(LENGTHS) * clip_rate(g, fps):
            return {"status": "done", "options": [], "fix": "ask", "reason": f"The longest clip I can make here is {max(LENGTHS)} seconds. Shall I make it that long?"}
        choice["frames"] = frames
    if choice["fix"] == "reprompt" and g:
        for name, new in settings(g, choice, int(choice.get("frames") or 0), clip_rate(g, fps)).items():
            g.nodes[name].values.update(new)
        price["reprompt"] = costs(base, numbers, g, fps)["reprompt"]
    if choice["fix"] == "rerun":
        price["rerun"] = (sum(t.get("estimate_usd") or 0 for t in rerun_tasks(show, base, _text(choice["description"]))[0]), 0.0)
    plan = f"{choice['understood'].strip()} {choice['why'].strip()}"
    if body.get("made_from") and (choice["fix"] in ("reprompt", "rebuild", "rerun", "from_before") or (choice["fix"] == "finish" and choice.get("hdr"))):
        plan += f" This makes it again from the agent's own {Path(body['made_from']).parent.name}: the artist's work in {body['version']} is not in it."
    if choice["fix"] == "ask":
        return {"status": "done", "options": [], "reason": choice["question"].strip(), "tried": plan, "fix": "ask"}
    if choice["fix"] == "finish" and not base.get("comp"):
        after = ("This version is the proxy: the upscale, HDR and grain are added in Compositing. If the picture is right, set this task to Approved "
                 "and Compositing starts." if base["task"].get("then_comp") else
                 "HDR and grain belong to Compositing, and this shot was planned before it had that step. Run Kickoff for the shot again to add it.")
        return {"status": "done", "options": [], "fix": "finish", "tried": plan, "reason": f"{choice['understood'].strip()} {after}"}
    quoted = " / ".join(n["text"] for n in body["notes"] if n["text"])
    label = {"shot_edit": f"change frame {choice.get('frame')}, then carry it through the clip (LTX Shot Edit)",
             "from_before": f"start again from {Path(base['plate']).parent.parent.name.replace('_', ' ')}, change frame {choice.get('frame')} and carry that "
                            "through the real footage (LTX Shot Edit), so the camera move stays the plate's own",
             "finish": " and ".join([*(["HDR"] if choice.get("hdr") else []), *([f"{choice.get('grain')} film grain"] if choice.get("grain") != "none" else [])])
                       + " on this version as it is",
             "reprompt": "make the shot again with new prompts" + (f", the camera set to {choice['camera'].replace('_', ' ')}" if choice.get("camera") in CAMERA[1:] else "")
                         + (f", {choice['frames']} frames long" if choice.get("frames") else ""),
             "rebuild": "change the workflow, then make the shot again",
             "rerun": "run the task again with changed object lines"}[choice["fix"]]
    remark = f"Feedback: \"{quoted}\"\nFix: {label}. {choice['why'].strip()}"
    if choice["fix"] == "rebuild":
        built = {"status": "done", "outputs": ["", "", choice["built"]]} if choice.get("built") else rebuild(order, root, base, choice)
        if built["status"] != "done":
            return built
        path = Path(built["outputs"][2])
        spec = json.loads(path.read_text())
        test = spec["tasks"][0]
        price["rebuild"] = (test["estimate_usd"], test["full"]["estimate_usd"])
        test["full"].update(remark=remark, revise={"fix": "rebuild", "set": {}})
        carry(base["task"], test["full"])
        spec = draft.straight_through(spec, price["rebuild"])
    if choice["fix"] == "finish":
        picture = base["comp"]["current"]  # the approved picture: HDR always starts from that, never from a comp
        numbers, (size, fps) = frame_numbers(picture), shape_of(picture)
        price["finish"] = (hdr_plan(numbers, size, fps, choice.get("hdr_size", "1440p"))["usd"] if choice["hdr"] else 0.0, 0.0)
    first, rest = price[choice["fix"]]
    why_not = over_budget(show, shot, body["task"], first + rest)
    cost = f"about ${first + rest:.2f}"
    out = {"fix": choice["fix"], "choice": str(folder / "choice.json"), "cost_usd": round(first + rest, 2)}
    if choice["fix"] == "rebuild" and (unpriced := spec["tasks"][0].get("unpriced")) and not dry_run:
        return {**out, "status": "done", "options": [], "tried": plan, "ask_price": {"spec": spec, "usd": round(first + rest, 2)},
                "reason": f"My plan: {label}. {plan} " + build_workflow.price_question(unpriced)}
    if not dry_run and (why_not or not body.get("choice")):
        options = options_for(choice, label, first + rest, numbers, size, fps)
        if choice["fix"] == "rebuild":  # already built: the same workflow runs after the go-ahead
            options[0]["choice"] = {**choice, "built": str(path)}
        return {**out, "status": "done", "options": options, "tried": plan, "summary": f"My plan: {label}. {plan}"}
    if choice["fix"] == "finish":
        hdr_size = choice.get("hdr_size") or base["comp"].get("hdr_size", "1440p")
        spec, _ = comp.make_spec(base["comp"], folder, hdr_size, choice["grain"], choice["hdr"], "" if choice["hdr"] else body["current"])
        spec["tasks"][0].update(remark=f"{remark}\n{spec['tasks'][0]['remark']}", revise={"fix": "finish"})
        path = folder / "job.json" if dry_run else show / "supervisor" / "jobs" / f"{shot}_comp_revise_{folder.name}.json"
    elif choice["fix"] != "rebuild":
        spec = make_job(body, base, choice, numbers, folder, price[choice["fix"]], remark, fps)
        path = folder / "job.json" if dry_run else show / "supervisor" / "jobs" / f"{shot}_{body['task']}_revise_{folder.name}.json"
    path.write_text(json.dumps(spec, indent=2))
    out["spec"] = str(path)
    if dry_run:
        return {**out, "status": "done", "summary": f"Dry run, nothing queued. Plan: {label}. {plan} It costs {cost}.", "over_cap": why_not}
    return {**out, "status": "done", "summary": f"Started: {label}. It costs {cost}. The new Version appears here when it is done.", "outputs": [str(path)],
            "farmq": (submit or _submit)(spec, path)}


def main(argv: list[str]) -> int:
    """python -m ob_tools.agents.revise <order.json>: what the agent would do with an order. Queues nothing."""
    if len(argv) != 1:
        print(main.__doc__)
        return 2
    print(json.dumps(revise_order(json.loads(Path(argv[0]).read_text()), roles.studio_root(), dry_run=True), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
