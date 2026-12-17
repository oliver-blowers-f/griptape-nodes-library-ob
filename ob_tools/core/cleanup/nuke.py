"""Nuke script for a cleanup / object replacement EXR, laid out to work in and render straight away.

    CleanupEXR (ReplaceEXR for Object Replacement; the OUT Dot, Write and sticky are named the same
    way) -> Plate (the PLATE layer, the clean plate the elements go over)
       each element: Shuffle out -> [fix it here] -> Premult -> merged over the plate (A over B)
       each (fixed) element copied back into its layer -> Write (all layers, next version folder)
       preview: the comp back through the Lens task's redistort STMap (not rendered)

Elements are unpremultiplied (the whole clean patch, alpha = matte). The artist disables an
element's Merge to drop it, or fixes it between its Shuffle and its "fix here" Dot: the fix goes into
the comp (rgba) and back into the element's layer, which is what the Compositing task reads. The
Write renders the same multilayer EXR the task wrote, with its metadata, one version up.
Wiring is by name through ob_tools.core.nukescript (Merge2 inputs: B first, then A).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ob_tools.core import nukescript as nks
from ob_tools.core.cleanup.combine import PLATE_LAYER
from ob_tools.core.cleanup.objects import CleanupObject


def _text(text: str) -> str:
    return (
        str(text)
        .replace("\\", "/")
        .replace('"', "'")
        .replace("[", "(")
        .replace("]", ")")
        .replace("{", "(")
        .replace("}", ")")
    )


def _tag(task: str) -> str:
    """Node-name word for a task: 'Object Replacement' -> 'Replace', 'Cleanup' -> 'Cleanup'."""
    return "Replace" if "replac" in task.lower() else "Cleanup"


def cleanup_script(
    *,
    exr: str,
    first: int,
    last: int,
    width: int,
    height: int,
    objects: Sequence[CleanupObject],
    shot: str = "",
    redistort_stmap: str = "",
    notes: str = "",
    task: str = "Cleanup",
) -> str:
    """A .nk script that reads the task's EXR (Cleanup or Object Replacement), rebuilds its comp (one Merge per object) and renders
    it, with every element layer, to the next version folder."""
    s = nks.Script(first, last, width, height)
    col = 180
    cs = nks.exr_colorspace(exr)
    tag = _tag(task)  # "Cleanup" / "Replace": node names say which task's script this is
    rd = nks.read(s, f"{tag}EXR", exr, x=0, y=0, label=f"{task} {Path(exr).parent.name}")
    bus = nks.dot(s, "Dot_exr", rd, x=0, y=130)
    plate = nks.shuffle_out(s, "Plate", bus, PLATE_LAYER, x=0, y=200, alpha=False, label="PLATE (clean plate)")
    src_nodes, el_nodes, store_nodes = [rd, bus], [], []
    trunk, fixed = plate, {}
    n = len(objects)
    for i, obj in enumerate(objects):
        x = col * (i + 1)
        bus = nks.dot(s, f"Dot_{obj.name}_in", bus, x=x, y=130)
        sh = nks.shuffle_out(s, f"Element_{obj.name}", bus, obj.name, x=x, y=200, label=_text(obj.prompt))
        fix = nks.dot(s, f"Fix_{obj.name}", sh, x=x, y=290, label="fix here")
        pm = s.node("Premult", f"Premult_{obj.name}", [fix], x=x, y=340)
        y = 420 + 70 * i
        a = nks.dot(s, f"Dot_{obj.name}", pm, x=x, y=y + 7)
        trunk = nks.merge_over(s, f"Over_{obj.name}", trunk, a, x=0, y=y, label=f"{obj.name} over the plate")
        fixed[obj.name] = fix
        el_nodes += [bus, sh, fix, pm, a, trunk]
    y = 420 + 70 * max(n - 1, 0) + 200
    for i, obj in enumerate(objects):
        x = col * (i + 1) + 80
        side = nks.dot(s, f"Dot_{obj.name}_keep", fixed[obj.name], x=x, y=290)
        down = nks.dot(s, f"Dot_{obj.name}_store", side, x=x, y=y + 7)
        el_nodes.append(side)
        trunk = nks.copy_in(s, f"Store_{obj.name}", trunk, down, obj.name, x=0, y=y, label=f"fixed {obj.name} into its layer")
        store_nodes += [down, trunk]
        y += 60
    y += 140
    out = nks.dot(s, f"{tag.upper()}_OUT", trunk, x=0, y=y + 20, label=f"{tag.upper()} OUT")
    write_to = nks.next_version(exr)
    wr = nks.write(s, f"Write_{tag.lower()}", out, write_to, x=0, y=y + 80, channels="all", colorspace=cs,
                   label="renders to " + Path(write_to).parent.name + " (all layers)")  # fmt: skip
    viewer_in: list[str | None] = [out]
    preview = []
    if redistort_stmap:
        pdot = nks.dot(s, "Dot_preview", out, x=-col * 2, y=y + 20 + 7 - 7)
        rmap = nks.read(s, "RedistortSTMap", redistort_stmap, x=-col * 3, y=y + 20, raw=True, label="Lens task's redistort STMap")
        st = s.node("STMap", "Redistort_preview", [pdot, rmap], x=-col * 2, y=y + 120, uv="rgb", label="in the plate's lens (preview only)")
        viewer_in.append(st)
        preview = [pdot, rmap, st]
    viewer = s.node("Viewer", "Viewer1", viewer_in, x=0, y=y + 200, frame_range=f"{first}-{last}")
    summary = "\n".join(f"{o.name}: {_text(o.prompt)}" for o in objects)
    info = _text(f"CS Studio {task.lower()} {shot}".strip()) + "\n" + summary
    info += "\n\nFix an element above its 'fix' Dot; disable its Merge to drop it."
    info += f"\nWrite_{tag.lower()} renders every layer to {nks.short_path(write_to)}"
    if notes:
        info += "\n" + _text(notes)
    s.sticky(f"{tag}Info", info, x=col * (n + 1) + 120, y=0)
    s.backdrop(f"{task} EXR: elements over the plate", src_nodes + [plate, *el_nodes], nks.TEAL)
    s.backdrop("Fixed elements back into their layers", store_nodes, nks.PURPLE)
    s.backdrop("Render", [out, wr, viewer], nks.RED)
    s.backdrop("Lens preview", preview, nks.OLIVE)
    return s.text(task)
