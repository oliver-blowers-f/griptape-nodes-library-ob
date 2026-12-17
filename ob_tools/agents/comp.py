"""Comp for a shot that one task made whole: a generated (full GenAI) or an edited plate.

    comp_order(order, root)   a `comp_task` order -> {"status": "done", ...}: the farm job queued, or the budget it needs

resume.py sends the order once the picture is approved in Flow. What is added (ob_tools/core/finish.py does the pixels):

  generate   LTX SDR to HDR (paid), scaled up to the delivery size, then film grain
  edit       back through the plate's lens (the Lens task's STMap), then film grain. Free.

The grain is measured on the shot's own plate (plate minus denoised plate). A shot without a usable one borrows the grain
of the nearest shot in its sequence, and the Version says which. The job must fit the spend caps, like all agent work.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from . import draft

REPO = Path(__file__).resolve().parents[2]
FINISH = {n: REPO / "workflows" / f"finish-{f'hdr{n}-' if n else ''}grain-workflow-v002.py" for n in (0, 1, 2)}
FLOW_TASK = "Compositing"


def _frames(pattern: str) -> int:
    from ob_tools.core.reference import frames_on_disk  # noqa: PLC0415

    return len(frames_on_disk(pattern)) if pattern else 0


def _sequence(shot: str) -> str:
    """test02_001_0010 -> test02_001: shots of one sequence share everything before the last number."""
    return re.sub(r"[_-]?\d+[A-Za-z]?$", "", shot)


def denoised(show: Path, shot: str) -> str:
    """The shot's newest denoised plate, as a #### pattern, or ''."""
    for folder in sorted((show / "work" / shot / "denoise").glob("v[0-9]*"), reverse=True):
        for p in sorted(folder.glob("*.exr")):
            if m := re.search(r"(\d+)\.exr$", p.name):
                return str(folder / f"{p.name[:m.start()]}{'#' * len(m[1])}.exr")
    return ""


def neighbours(shots: list[str], shot: str) -> list[str]:
    """The other shots of the sequence, nearest first."""
    mine = sorted(s for s in shots if _sequence(s) == _sequence(shot))
    if shot not in mine:
        return mine
    at = mine.index(shot)
    return sorted((s for s in mine if s != shot), key=lambda s: abs(mine.index(s) - at))


def find_grain(show: Path, shot: str, usable: Callable[[str, str], str]) -> dict[str, str]:
    """{"shot", "plate", "clean", "said"}: whose grain to use. `usable` -> why a plate can't be used, or ''."""
    recs = {r["shot"]: r for r in json.loads((show / "project.json").read_text()).get("shots") or [] if r.get("shot")}
    why_not = ""
    for name in [shot, *neighbours(list(recs), shot)]:
        plate, clean = str((recs.get(name) or {}).get("plate") or ""), denoised(show, name)
        bad = "it has no plate" if not plate else "it has no denoised plate" if not clean else usable(plate, clean)
        if not bad:
            said = "Grain: from this shot's own plate." if name == shot else (
                f"Grain: borrowed from {name}, the nearest shot with usable grain, because this shot has none ({why_not}).")
            return {"shot": name, "plate": plate, "clean": clean, "said": said}
        why_not = why_not or bad
    return {"shot": "", "plate": "", "clean": "", "said": f"Grain: none added. No plate in this sequence has usable grain ({why_not})."}


def _usable(plate: str, clean: str) -> str:
    from ob_tools.core import finish  # noqa: PLC0415

    try:
        finish.grain_plate(plate, clean)
    except (finish.FinishError, OSError, RuntimeError, ValueError) as e:
        return str(e)
    return ""


def lens_map(show: Path, shot: str, plate: str, size: tuple[int, int]) -> tuple[str, str]:
    """(the redistort STMap of the plate the edit was made on, what to say about it)."""
    from ob_tools.core.recomp import STMAP_SUFFIX, read_exr  # noqa: PLC0415

    folders = [Path(plate).parent, *sorted((show / "work" / shot / "lens_distortion").glob("v[0-9]*"), reverse=True)]
    for folder in folders:
        for path in sorted(folder.glob(f"*{STMAP_SUFFIX}")):
            (x0, y0), (x1, y1) = read_exr(str(path))[0]["displayWindow"]
            if (int(x1 - x0) + 1, int(y1 - y0) + 1) == tuple(size):
                return str(path), "Lens: the plate's distortion is back on."
            return "", f"Lens: not put back. The picture is {size[0]}x{size[1]} and the lens was solved at {int(x1 - x0) + 1}x{int(y1 - y0) + 1}."
    return "", "Lens: not put back, because the Lens task left no redistort map for this shot."


def price_hint(frames: int, delivery: dict[str, Any], fps: float = 24.0) -> str:
    """What the comp of a generated shot will cost, for the person who approves the picture."""
    from . import revise  # noqa: PLC0415 - revise uses this module

    size = (int(delivery.get("width") or 2560), int(delivery.get("height") or 1440))
    try:
        return f" Approving it starts Compositing, about ${revise.hdr_plan(list(range(frames)), size, fps)['usd']:.2f}."
    except Exception:  # noqa: BLE001 - a length LTX can't take is the comp's problem, not this text's
        return ""


def make_spec(body: dict[str, Any], folder: Path, hdr_size: str = "1440p", grain: str = "medium", hdr: bool | None = None,
              regrain: str = "", usable: Callable[[str, str], str] = _usable) -> tuple[dict[str, Any], float]:
    """(the farm job, its price). `regrain` names a finished comp whose grain is swapped, so nothing is paid for again."""
    from . import revise  # noqa: PLC0415 - revise uses this module

    show, shot = Path(body["show_dir"]), body["shot"]
    source = regrain or body["current"]
    numbers, (picture, fps) = revise.frame_numbers(source), revise.shape_of(source)
    hdr = body["kind"] == "generate" if hdr is None else hdr
    plan = revise.hdr_plan(numbers, picture, fps, hdr_size) if hdr and not regrain else None
    _, display = _display(source)
    want = body.get("delivery") or {}
    size = (int(want.get("width") or display[0]), int(want.get("height") or display[1]))
    found = find_grain(show, shot, usable) if grain != "none" else {"plate": "", "clean": "", "said": "Grain: none."}
    stmap, lens = ("", "")
    if body["kind"] == "edit" and not regrain:
        stmap, lens = lens_map(show, shot, body.get("undistorted") or "", display)
    inputs = {"grain": grain if found["plate"] else "none", "grain_plate": found["plate"], "grain_clean": found["clean"], "stmap": stmap,
              "delivery_size": f"{size[0]}x{size[1]}"}
    if plan:
        inputs.update({f"clip_{i + 1}": str(c) for i, c in enumerate(revise.make_hdr_clips(source, plan, folder, fps))},
                      clip_seconds=",".join(f"{s:.4f}" for s in plan["seconds"]), clip_size="{}x{}".format(*plan["size"]))
    wf = draft.next_draft(Path(body["work_dir"]), "comp")
    wf.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FINISH[len(plan["parts"]) if plan else 0], wf)
    usd = round(plan["usd"], 4) if plan else 0.0
    did = [f"HDR made at {plan['size'][0]}x{plan['size'][1]}, delivered at {size[0]}x{size[1]}." if plan else
           ("The grain was changed; the picture and its HDR are the same." if regrain else f"Delivered at {size[0]}x{size[1]}."), lens, found["said"]]
    remark = " ".join(x for x in (f"Comp of {body.get('after') or 'the approved picture'}.", *did) if x)
    keep = {k: v for k, v in body.items() if k not in ("choice", "hdr_size")}
    task = {"task": "comp", "description": "", "flow_task": FLOW_TASK, "paid": bool(plan), "estimate_usd": usd, "remark": remark,
            "comp": {**keep, "hdr_size": hdr_size, "grain": grain},
            "entry": {"label": FLOW_TASK, "workflow": str(wf), "inputs": {"Start Flow": {**draft.START_VALUES, **inputs}}, "frames": len(numbers),
                      "publish": {"comp_exr": "End Flow.output_path"}}}
    return {"shot": shot, "show_dir": str(show), "plate": source, "colourspace": "auto", "first_frame": "", "last_frame": "", "pool": "gpu",
            "output_template": f"{show}/work/{{shot}}/{{task}}/v###/{{shot}}_{{task}}.####.exr", "brief": body.get("brief") or "", "references": [],
            "flow": str(show / "flow_config.json") if (show / "flow_config.json").is_file() else "", "tasks": [task]}, usd


def _display(pattern: str) -> tuple[None, tuple[int, int]]:
    from ob_tools.core.recomp import read_exr  # noqa: PLC0415
    from ob_tools.core.reference import frames_on_disk  # noqa: PLC0415

    (x0, y0), (x1, y1) = read_exr(str(frames_on_disk(pattern)[0][1]))[0]["displayWindow"]
    return None, (int(x1 - x0) + 1, int(y1 - y0) + 1)


def options(body: dict[str, Any]) -> list[dict[str, Any]]:
    """What the comp can cost, dearest first."""
    from . import revise  # noqa: PLC0415 - revise uses this module

    if body["kind"] != "generate":
        return [{"label": "Compositing", "usd": 0.0, "choice": {}}]
    numbers, (size, fps) = revise.frame_numbers(body["current"]), revise.shape_of(body["current"])
    rows = revise.options_for({"fix": "finish", "hdr": True}, "", 0.0, numbers, size, fps)
    return [{"label": f"Compositing, {o['label']}", "usd": o["usd"], "choice": {"hdr_size": o["choice"]["hdr_size"]}} for o in rows]


def comp_order(order: dict[str, Any], root: Path, submit: Callable | None = None,
               usable: Callable[[str, str], str] = _usable) -> dict[str, Any]:
    from . import revise  # noqa: PLC0415 - revise uses this module

    body = order["body"]
    show, shot = Path(body["show_dir"]), body["shot"]
    rows = options(body)
    pick = next((o for o in rows if o["choice"].get("hdr_size") == body["hdr_size"]), rows[0]) if body.get("hdr_size") else rows[0]
    if why := revise.over_budget(show, shot, "comp", pick["usd"]):
        return {"status": "done", "needs_budget": rows, "reason": f"The picture is approved, and Compositing is next, but {why}.",
                "comp": {k: v for k, v in body.items() if k != "hdr_size"}}
    folder = Path(body["work_dir"]) / "comp" / f"{time.strftime('%Y%m%dT%H%M%S')}_{order['id'][-6:]}"
    folder.mkdir(parents=True)
    spec, usd = make_spec(body, folder, pick["choice"].get("hdr_size", "1440p"), usable=usable)
    path = show / "supervisor" / "jobs" / f"{shot}_comp_{folder.name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec, indent=2))
    return {"status": "done", "summary": f"Compositing queued, about ${usd:.2f}.", "outputs": [str(path)], "cost_usd": usd,
            "farmq": (submit or revise._submit)(spec, path)}  # noqa: SLF001
