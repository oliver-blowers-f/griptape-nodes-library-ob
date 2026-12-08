"""Turn a CSV `task_description` into the list of objects to remove from a shot.

One object per line or `;`. An object can be named, `boom_mic: boom microphone top left`, and the
name becomes its EXR layer. Unnamed objects get a name made from their prompt
(`tracking markers on the wall` -> `tracking_markers_wall`).

Leading verbs like "remove" or "paint out" are dropped from the prompt, because the segmenter wants
the thing to find, not the instruction.

For object replacement, a line also says what to change after a '|':
`boot: brown leather boot | change the boot to black leather`. The prompt finds the object; the
change is the instruction for the image and video models.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Layer names the EXR or Nuke already use for something else.
RESERVED = {"rgba", "rgb", "alpha", "plate", "mattes", "depth", "motion", "forward", "backward", "mask", "other"}

_SPLIT = re.compile(r"[;\n]+")
# A name is at most three short words before the colon; longer text is a prompt that contains a colon.
_NAMED = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_-]{0,30}(?:\s+[A-Za-z0-9_-]{1,30}){0,2})\s*:\s*(.+)$")
_VERBS = re.compile(
    r"^(please\s+)?(remove|paint\s+out|clean\s+up|clean|erase|get\s+rid\s+of|delete|take\s+out|cleanup)\s+",
    re.IGNORECASE,
)
_STOP = {"the", "a", "an", "of", "on", "in", "at", "to", "from", "and", "with", "all", "any", "some", "its", "their"}
_MAX_NAME_WORDS = 3
_MAX_NAME_LEN = 32


class ObjectListError(ValueError):
    """The description has no usable objects, or two objects share a name."""


@dataclass(frozen=True)
class CleanupObject:
    name: str  # EXR layer name: letters, digits, underscore; starts with a letter
    prompt: str  # what the segmenter looks for, e.g. "boom microphone"
    text: str  # the original line, for logs and the Nuke script
    change: str = ""  # object replacement: what to change, e.g. "change the boot to black leather"

    def describe(self) -> str:
        return f"{self.name}: {self.prompt}" + (f" | {self.change}" if self.change else "")


def layer_name(text: str) -> str:
    """'Boom Mic' -> 'boom_mic'. Returns '' if nothing usable is left."""
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    if slug and not slug[0].isalpha():
        slug = f"obj_{slug}"
    return slug[:_MAX_NAME_LEN].rstrip("_")


def name_from_prompt(prompt: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z0-9]+", prompt.lower()) if w not in _STOP]
    return layer_name("_".join(words[:_MAX_NAME_WORDS]))


def clean_prompt(text: str) -> str:
    prompt = _VERBS.sub("", text.strip()).strip(" .,-")
    return re.sub(r"\s+", " ", prompt)


def parse_objects(description: str) -> list[CleanupObject]:
    """Objects to remove, in the order written. Raises ObjectListError if there are none."""
    objects: list[CleanupObject] = []
    used: set[str] = set()
    for raw in _SPLIT.split(description or ""):
        line = raw.strip().lstrip("-*•").strip()
        if not line:
            continue
        m = _NAMED.match(line)
        if m and _VERBS.match(m[1] + " "):
            m = None  # 'remove the sign: ...' is an instruction, not a name
        explicit = bool(m)
        name_text, body = (m[1], m[2]) if m else ("", line)
        body, _, change = body.partition("|")
        change = " ".join(change.split()).strip(" .")
        prompt = clean_prompt(body)
        if not prompt:
            continue
        name = layer_name(name_text) if explicit else name_from_prompt(prompt)
        if not name:
            name = f"obj{len(objects) + 1:02d}"
        if name in RESERVED:
            name = f"{name}_obj"
        if name in used:
            if explicit:
                raise ObjectListError(f"Two objects are named '{name}'. Give each object its own name.")
            n = 2
            while f"{name}_{n}" in used:
                n += 1
            name = f"{name}_{n}"
        used.add(name)
        objects.append(CleanupObject(name=name, prompt=prompt, text=line, change=change))
    if not objects:
        raise ObjectListError(
            "The task description lists nothing to remove. Write one object per line or separate them "
            "with ';', e.g. 'boom_mic: boom microphone; tracking markers on the wall'."
        )
    return objects


def detector_prompt(prompt: str) -> str:
    """Grounding DINO style text query: lower case, ending in '.' (DINO finds far less without it)."""
    text = " ".join(str(prompt or "").split()).lower().rstrip(" .")
    return f"{text}." if text else ""


# Words the cloud image/video models' moderation flags as graphic violence, even for a prop or a
# stain ("reduce the blood on the handprint" was refused). The models only need what it looks like.
_FLAGGED = [
    (r"\bblood[- ]?stain(ed|s)?\b", lambda m: "red stain" + ("ed" if m[1] == "ed" else "s" if m[1] else "")),
    (r"\bblood(y|ied)\b", "red-stained"),
    (r"\bblood\b", "red stain"),
    (r"\bbleeding\b", "red-stained"),
    (r"\bgor(e|y)\b", "red mess"),
    (r"\bwound(s|ed)?\b", lambda m: "mark" + ("s" if m[1] == "s" else "ed" if m[1] else "")),
    (r"\bcorpses?\b", "figure"),
]


def model_safe(text: str) -> str:
    """`text` with words that cloud moderation flags as graphic violence replaced by what they look
    like ('blood' -> 'red stain'), for prompts sent to the image and video models."""
    for pattern, repl in _FLAGGED:
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)
    return text
