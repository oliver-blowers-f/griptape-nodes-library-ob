"""Nuke script for a cleanup EXR: the plate with each element merged over it, one switchable Merge each.

The artist disables an element's Merge (or its Dissolve to 0) to drop it; nothing else needs redoing.
If a redistort STMap is given, the comp also goes back through it to the plate's lens.

Stack rule in .nk files: for a node with `inputs N`, the item pushed first becomes input 0. Merge2's
input 0 is B (background), input 1 is A, so each Merge pushes the comp first, then the element.
"""

from __future__ import annotations

from collections.abc import Sequence

from ob_tools.core.cleanup.combine import MATTES_LAYER, PLATE_LAYER
from ob_tools.core.cleanup.objects import CleanupObject


def _nk_path(path: str) -> str:
    return str(path).replace("\\", "/").replace('"', '\\"')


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
) -> str:
    """A .nk script that reads the cleanup EXR and rebuilds its comp, one Merge per object."""
    read_range = f"first {first}\n last {last}\n origfirst {first}\n origlast {last}\n origset true"
    summary = "\\n".join(f"{o.name}: {_text(o.prompt)}" for o in objects)
    note = _text(f"CS Studio cleanup {shot}".strip()) + "\\n" + summary
    note += "\\n\\nDisable an element's Merge to drop it from the comp."
    if notes:
        note += "\\n" + _text(notes)

    parts = [
        f"""#! nuke script written by OB TOOLING Cleanup
version 14.0
Root {{
 inputs 0
 first_frame {first}
 last_frame {last}
 format "{width} {height} 0 0 {width} {height} 1 cs_studio_cleanup"
}}
StickyNote {{
 inputs 0
 name CleanupInfo
 label "{note}"
 xpos 300
 ypos -400
}}
Read {{
 inputs 0
 file "{_nk_path(exr)}"
 {read_range}
 name CleanupEXR
 xpos 0
 ypos -400
}}
set N_read [stack 0]
Shuffle {{
 in {PLATE_LAYER}
 alpha white
 name Plate
 label "{PLATE_LAYER}"
 xpos 0
 ypos -300
}}
"""
    ]
    y = -300
    for i, obj in enumerate(objects):
        y += 100
        x = 200 + 150 * (i % 3)
        parts.append(
            f"""push $N_read
Shuffle {{
 in {obj.name}
 name Element_{obj.name}
 label "{_text(obj.prompt)}"
 xpos {x}
 ypos {y - 50}
}}
Merge2 {{
 inputs 2
 name Over_{obj.name}
 label "{obj.name}"
 xpos 0
 ypos {y}
}}
"""
        )
    parts.append(
        f"""set N_comp [stack 0]
push $N_read
Shuffle {{
 in {MATTES_LAYER}
 name Mattes
 label "{MATTES_LAYER} (view a channel per object)"
 xpos -250
 ypos -300
}}
push $N_comp
"""
    )
    y += 100
    if redistort_stmap:
        parts.append(
            f"""Read {{
 inputs 0
 file "{_nk_path(redistort_stmap)}"
 raw true
 name RedistortSTMap
 xpos -250
 ypos {y}
}}
set N_rmap [stack 0]
push $N_rmap
push $N_comp
STMap {{
 inputs 2
 uv rgb
 name Redistort
 label "back to the plate's lens"
 xpos 0
 ypos {y}
}}
"""
        )
        y += 100
    parts.append(
        f"""Viewer {{
 frame_range {first}-{last}
 name Viewer1
 xpos 0
 ypos {y + 100}
}}
"""
    )
    return "".join(parts)
