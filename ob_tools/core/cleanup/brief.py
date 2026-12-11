"""Turn client notes ("please remove the buoys") into the object list the cleanup workflow needs.

The cleanup workflow v002 runs a vision agent (Griptape's Describe Image node, with Claude) before
Cleanup Prep. This module makes what the agent is given and checks what it gives back:

- `reference_sheet`: first, middle and last frame of the plate, display-referred, stacked into one
  JPEG with frame numbers, so the agent can see what the notes are about.
- `instructions`: the agent's prompt: the client notes and the rules that make prompts work with
  the detector (Grounding DINO + SAM 2) and the video edit model (FLUX Video Edit).
- `read_reply`: the object lines from the agent's reply ("name: prompt", one per line), and the
  notes it couldn't turn into a removal (lines starting with '#').
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import OpenEXR
import PyOpenColorIO as ocio
from PIL import Image, ImageDraw, ImageFont

from ob_tools.core import colour
from ob_tools.core import denoise_job as djob

SHEET_WIDTH = 1280

INSTRUCTIONS = """\
You are a VFX prep supervisor. A client has written notes about what to remove from a shot. Turn \
them into the object list that our automatic cleanup tool runs on.

The image shows frames {frames} of shot {shot} (first, middle and last frame, top to bottom).

CLIENT NOTES:
<<<
{notes}
>>>

How the tool works: for each object, a text-prompted detector (Grounding DINO + SAM 2) finds it \
in every frame from your prompt, and a video edit model is then told "Remove the <prompt> from the \
video" inside a crop around it. So every prompt must work both as a detector query and as the \
object in that sentence.

Write one line per object, exactly:
name: prompt

Rules:
- name: lower case snake_case, 1-3 words, unique, e.g. buoy_left, boom_mic, sign.
- prompt: a short noun phrase (2-6 words) naming the visible thing, as it looks in these frames: \
colour, material or shape, plus position when there are several alike (left/right, near/far, \
top/bottom). Good: "left orange buoy", "black boom microphone", "white tracking marker". \
Name what it looks like, not what it means (a smeared handprint is a "red stain"). \
No verbs, no "please", no full sentences.
- Look at the frames. If the notes name a group ("the buoys", "the markers") and they are \
separate, well-spaced objects, give each its own line (buoy_left, buoy_right) so each gets its own \
layer. Many small identical things close together (a cluster of markers) can share one line.
- One connected structure is one object, named as the whole thing: a camera or dolly track (rails, sleepers and blocks together) is "metal camera dolly track", a light stand is "black light stand", a fence is "wooden fence". Never split a structure into its parts: the edit model keeps whatever part is still in view and rebuilds the rest.
- If parts of that one structure look clearly different from the rest (another material or colour), add each as a plain noun after a "+" on the same line, so the segmenter finds them too: "track: metal camera dolly track + wooden block". Use everyday nouns ("wooden plank", "wooden block"), not trade words ("sleeper", "tie"): the segmenter finds nothing for those. Only for parts attached to the structure, at most three, never for separate objects (those get their own lines).
- Write each prompt as a plain noun phrase, plus left / right / top / bottom when there are several of the same thing: "right rope", "left orange buoy". Never describe one object by another (not "rope tied to the right buoy"): the segmenter can't find relations.
- Describe the object itself, never its surroundings: "in the water", "on the ground", "in the \
sky" make the detector find the water, ground or sky.
- Include things that belong to a removed object and would be left behind if not named, as their \
own line: its rope, pole, stand, cable or shadow, if you can see them.
- Only include things you can see in the frames, or that the notes clearly ask for.
- If the notes already hold lines written as "name: prompt", keep those lines exactly as written.
- Order: biggest or most important object first.
- A note that isn't a removal (a grade, a retime, "make it look nicer"), or that names something \
you can't find in the frames, gets its own line starting with "# skipped:" and the reason.

Reply with only these lines: no introduction, no explanation, no code block.\
"""

REPLACE_INSTRUCTIONS = """\
You are a VFX paint supervisor. A client has written notes about what to change on objects in a \
shot (a colour, a material, a logo, a prop swapped for another, or an object removed and filled in \
with what is around it). Turn them into the list our automatic object replacement tool runs on.

The image shows frames {frames} of shot {shot} (first, middle and last frame, top to bottom).

CLIENT NOTES:
<<<
{notes}
>>>

How the tool works: for each object, a text-prompted segmenter (SAM 3) finds it in every frame from \
your prompt. An image model then edits one still of a crop around it with your change instruction, \
and a video model carries that edit through the shot. Only the object (and what changes right next \
to it, like its shadow) is replaced; the rest stays the original plate.

Write one line per object, exactly:
name: prompt | change

Rules:
- name: lower case snake_case, 1-3 words, unique, e.g. boot_left, mug, sign.
- prompt: a short noun phrase (2-4 words) naming the object as it looks NOW in these frames, so \
the segmenter finds it: the plain noun with at most one or two words of colour, material or shape, \
plus left / right / top / bottom when there are several alike. Good: "brown leather boot", "left \
red mug", "red stain". No verbs, no full sentences, no piled-up adjectives. Name what it LOOKS \
like, not what it means: a smeared bloody handprint looks like a "red stain", a graffiti tag like \
"black paint", so the segmenter recognises it. Never \
describe one object by another ("boot on the man" is wrong), and never its surroundings.
- change: one short instruction starting with a verb (change, replace, make, add, remove), naming \
the object and the result, e.g. "change the boot to black leather instead of brown". A removal is \
a change too: "remove the beetle and fill in the bark where it was". Say only what \
changes; everything else about the object (shape, lighting, position) stays as it is. \
Describe the result the way a photographer would, so the image model makes it look real: the \
material, colour, finish and surface detail the notes imply (worn, matte, glossy, scuffed, natural \
creases), never things the notes don't ask for. One sentence. \
Describe the change by how it looks, never with violent or gory words: the image model refuses \
"blood", "wound" or "gore", so write "red stain", "red marks", "dark patch".
- If parts of the object look clearly different (a sole, a lace, a handle), add each as a plain \
noun after a "+" in the prompt so the segmenter finds them too: "brown leather boot + boot sole". \
Only for parts attached to it, at most three.
- A structure made of several pieces (a track with rails and sleepers, a row of posts) is ONE \
object, its prompt starting with the WHOLE structure, then its parts: "track: railway track + \
steel rail + wooden plank". Never left/right pieces ("steel rail left + steel rail right"), never \
a part alone as the main prompt.
- Use everyday nouns the segmenter knows, not trade words: "wooden plank" or "wooden block", not \
"sleeper" or "tie" (the segmenter finds nothing for "wooden sleeper").
- If the notes name a group ("the boots") and they are separate, well-spaced objects, give each \
its own line (boot_left, boot_right) with the same change.
- Only include things you can see in the frames.
- If the notes already hold lines written as "name: prompt | change", keep them exactly as written.
- Order: biggest or most important object first.
- A note that isn't a change to an object you can see (a grade, a retime, something not in the \
frames) gets its own line starting with "# skipped:" and the reason.

Reply with only these lines: no introduction, no explanation, no code block.\
"""

MODES = {"cleanup": INSTRUCTIONS, "replace": REPLACE_INSTRUCTIONS}

_FENCE = re.compile(r"^\s*```")
_OBJECT_LINE = re.compile(r"^\s*[-*•]?\s*([A-Za-z][A-Za-z0-9_ -]{0,40})\s*:\s*(\S.*)$")


class BriefError(ValueError):
    """The notes or the plate can't be briefed, or the agent's reply holds no objects."""


def instructions(notes: str, shot: str, frames: list[int], mode: str = "cleanup") -> str:
    notes = (notes or "").strip()
    if not notes:
        raise BriefError("No client notes. Put what to remove or change in the task's description in Flow.")
    shown = ", ".join(str(f) for f in frames) if frames else "of the plate"
    return MODES.get(mode, INSTRUCTIONS).format(notes=notes, shot=shot or "this shot", frames=shown)


def check_changes(description: str) -> None:
    """Object replacement: every object line must say what to change ('name: prompt | change')."""
    from ob_tools.core.cleanup.objects import parse_objects  # noqa: PLC0415

    missing = [o.name for o in parse_objects(description) if not o.change]
    if missing:
        raise BriefError(
            f"No change given for {', '.join(missing)}. Object replacement needs 'name: prompt | change', "
            "e.g. 'boot: brown leather boot | change the boot to black leather'."
        )


def pick_frames(frames: list[tuple[int | None, Path]], count: int = 3) -> list[tuple[int | None, Path]]:
    """First, middle and last (fewer if the plate is shorter)."""
    if len(frames) <= count:
        return list(frames)
    idx = sorted({round(i * (len(frames) - 1) / (count - 1)) for i in range(count)})
    return [frames[i] for i in idx]


def _display(config: ocio.Config, src: str) -> ocio.CPUProcessor:
    display = config.getDefaultDisplay()
    view = config.getDefaultView(display)
    return config.getProcessor(ocio.DisplayViewTransform(src=src, display=display, view=view)).getDefaultCPUProcessor()


def reference_sheet(  # noqa: PLR0913
    plate: str,
    out_path: str | Path,
    *,
    input_colorspace: str = "auto",
    start_frame: int = 0,
    max_frames: int = 0,
    width: int = SHEET_WIDTH,
) -> tuple[Path, list[int]]:
    """Write the first/middle/last frames as one labelled JPEG. Returns (path, frame numbers)."""
    frames = djob.exr_frames(plate, start_frame, max_frames)
    if not frames:
        raise BriefError(f"No frames found for {plate}.")
    picked = pick_frames(frames)
    config = colour.load_config(colour.config_source())
    header = OpenEXR.File(str(picked[0][1]), header_only=True).header()
    plan = djob.plan_exr(config, header, input_colorspace, "auto", {})
    proc = _display(config, plan.input_colorspace)
    tiles = []
    numbers = []
    for i, (number, path) in enumerate(picked):
        _, ch = djob.read_exr(Path(path))
        names = djob.rgb_names(ch, Path(path))
        rgb = np.ascontiguousarray(np.stack([ch[n] for n in names], axis=-1), dtype=np.float32)
        rgb = np.nan_to_num(rgb, nan=0.0, posinf=0.0, neginf=0.0)
        proc.applyRGB(rgb)
        img = Image.fromarray((np.clip(rgb, 0, 1) * 255 + 0.5).astype(np.uint8), "RGB")
        img = img.resize((width, max(2, round(img.height * width / img.width))), Image.Resampling.LANCZOS)
        label = f"frame {number if number is not None else i}"
        draw = ImageDraw.Draw(img)
        size = max(14, img.height // 22)
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:  # Pillow < 10.1
            font = ImageFont.load_default()
        box = draw.textbbox((0, 0), label, font=font)
        draw.rectangle((0, 0, box[2] + size, box[3] + size // 2), fill=(0, 0, 0))
        draw.text((size // 2, size // 4), label, font=font, fill=(240, 240, 240))
        tiles.append(img)
        numbers.append(number if number is not None else i)
    sheet = Image.new("RGB", (width, sum(t.height for t in tiles) + 6 * (len(tiles) - 1)), (20, 20, 20))
    y = 0
    for t in tiles:
        sheet.paste(t, (0, y))
        y += t.height + 6
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, quality=90)
    return out, numbers


def read_reply(text: str) -> tuple[str, list[str]]:
    """(object lines as a task description, skipped notes) from the agent's reply.

    Keeps lines shaped `name: prompt`; drops code fences, headings and chatter; collects
    `# skipped: ...` lines. Raises BriefError when no object is left.
    """
    objects: list[str] = []
    skipped: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or _FENCE.match(line):
            continue
        if line.startswith("#"):
            note = line.lstrip("#").strip()
            note = re.sub(r"^skipped\s*:\s*", "", note, flags=re.IGNORECASE)
            if note:
                skipped.append(note)
            continue
        m = _OBJECT_LINE.match(line)
        if not m:
            continue
        name = re.sub(r"[^a-z0-9]+", "_", m[1].strip().lower()).strip("_")
        prompt = m[2].strip().strip("\"'").rstrip(".").strip()
        if name and prompt:
            line_out = f"{name}: {prompt}"
            find = prompt.split("|", 1)[0].strip().lower()
            if line_out in objects or any(o.split(":", 1)[1].split("|", 1)[0].strip().lower() == find for o in objects):
                continue  # the agent repeated itself, or gave the same object twice (same thing to find = same mask)
            base, n = name, 2
            while any(o.split(":", 1)[0] == name for o in objects):
                name = f"{base}_{n}"  # the agent gave two objects one name: keep both
                n += 1
            objects.append(f"{name}: {prompt}")
    if not objects:
        why = f" It skipped: {'; '.join(skipped)}." if skipped else ""
        raise BriefError(f"The agent found nothing to act on in the notes.{why} Reply was: {text.strip()[:300]!r}")
    return "\n".join(objects), skipped
