"""Two-layer project memory as Markdown, the same files a Basic Memory MCP server serves to agents.

    ~/CSStudio/memory/          studio memory: what every show teaches (house rules, prompt lessons)
      rules/*.md                only Oliver edits these (made read-only on disk)
      observations/*.md         agents append what happened on each run
    <work_dir>/memory/          show memory: this show's client notes, look rules, outcomes
      rules/*.md
      observations/*.md

`read_memory` gives an agent prompt both layers (show rules after studio rules, so they win where
they differ) plus the latest observations. A rule can end in a label, `{planner, artist; cleanup, comp}`: who reads it, and on
which tasks. Without one everybody reads it, always. Notes of a role are read by that role only. `observe` appends one dated line. `seed_studio` writes the
lessons learned on Pine the first time. Stdlib only.
"""

from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path
from typing import Iterable

STUDIO_DEFAULT = "~/CSStudio/memory"
MAX_OBSERVATIONS = 30
READERS = ("planner", "supervisor", "artist")
WORDS = 1500  # what one job gets to read; rules always count, notes fill what is left
_LABEL = re.compile(r"\s*\{([a-z, ]+)(?:;([a-z0-9_, -]*))?\}\s*$")

SEED_RULES = {
    "prompt-rules.md": """\
---
title: Prompt rules
type: rules
tags: [prompts, sam3, moderation]
---

# Prompt rules (learned on Pine, 2026-12)

- Object prompts are 2-4 plain everyday words: colour, material, shape, plus left/right/top/bottom.
- One connected structure is one object, named as the whole thing ("railway track", not rails and sleepers).
- Trade words find nothing in SAM 3: "sleeper" fails, "plank" or "wooden block" works.
- Never describe one object by another ("rope tied to the buoy") or by its surroundings ("in the water").
- Never use violent or graphic words in any model prompt: Griptape Cloud moderation refuses them.
  "blood" -> "red stain", "weapon" -> "prop".
- Brief examples get copied word for word by agents: keep examples generic.
""",
    "pipeline-rules.md": """\
---
title: Pipeline rules
type: rules
tags: [pipeline, flow]
---

# Pipeline rules

- Every shot runs Denoise, then Lens, then its task(s), then Compositing.
- Compositing is always the last task. Every other task goes before it, also a new one without a workflow yet (a grade, a sky), and
  Compositing takes all of their results.
- Flow's explicit approval is ground truth for which version is used; never pick "latest" on its own.
- Objects whose masks overlap are chained: removals first, nearer first, each made from the previous comp.
- Object replacement (LTX) takes at most 241 frames and 1920x1080; refuse longer shots up front.
- Every step that makes an output also writes a Nuke script beside it (see nuke-script-rules).
- Everything is versioned; nothing is overwritten. A new plate for a shot already in the show is
  published as the next plate version (plate v002), and every step after it runs again into its next
  version (Denoise v002, Lens v002 ...). Old versions and old approvals stay; approvals made on an
  earlier plate never feed the new chain. Adding shots to an existing show never touches its other shots.
- A fix for one shot must not break others: check earlier shots before re-running paid steps.
""",
    "delivery-rules.md": """\
---
title: Delivery rules
type: rules
tags: [delivery, resolution]
---

# Delivery rules

- Deliver every shot at its plate's resolution unless the brief names another size.
- A model's size limit (LTX: 1920x1080) is a processing step: scale down for the model, scale the result
  back up and comp it over the full-resolution plate. Never deliver at the model's size.
- Don't ask the supervisor to confirm a resize.
- Before asking for a reference, look for it in the show's shots and the shot's elements.
""",
    "nuke-script-rules.md": """\
---
title: Nuke script rules
type: rules
tags: [nuke, pipeline, artists]
---

# Nuke script rules

- EVERY step writes a Nuke script (.nk) beside its output, so an artist can open any version and carry on.
- The script is ready to work in: the artist does comp work only, never script setup.
- Neat, labelled and close to Oliver's template layout; nodes named after the task (e.g. REPLACE_OUT).
- Merges: elements go into A, plates into B.
- Read and Write nodes use the shot's colourspace from the Kickoff CSV (e.g. ACES2065-1).
- A Write node is pre-pointed at the next version's render path for that task.
- Regenerating a script keeps the old one as .nk.old.
""",
}


def studio_root(path: str = "") -> Path:
    """The studio memory's folder. On a studio machine ($STUDIO_ROOT) the default is the shared one, which the agents read too;
    a project that still names the old folder in someone's home gets the shared one as well."""
    here = Path(os.path.expanduser(path or os.environ.get("CSSTUDIO_MEMORY", STUDIO_DEFAULT)))
    shared = Path(os.environ["STUDIO_ROOT"]) / "memory" if os.environ.get("STUDIO_ROOT") else None
    if shared and here == Path(os.path.expanduser(STUDIO_DEFAULT)) and any((shared / "rules").glob("*.md")):
        return shared
    return here


def ensure(root: Path) -> Path:
    (root / "rules").mkdir(parents=True, exist_ok=True)
    (root / "observations").mkdir(parents=True, exist_ok=True)
    return root


def seed_studio(root: Path) -> list[Path]:
    """Write the Pine lessons as studio rules where they don't exist yet; lock rules read-only."""
    ensure(root)
    made = []
    for name, text in SEED_RULES.items():
        p = root / "rules" / name
        if not p.exists():
            p.write_text(text)
            made.append(p)
        p.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    return made


def _body(path: Path) -> str:
    text = path.read_text(errors="replace")
    return re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.DOTALL).strip()


def label(point: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """(the point without its label, who reads it: empty = everybody, on which tasks: empty = all)."""
    m = _LABEL.search(point)
    who = {w.strip() for w in m[1].split(",") if w.strip()} if m else set()
    if not m or not who or not who <= {*READERS, "everyone"}:
        return point, (), ()
    tags = tuple(dict.fromkeys(t.strip() for t in (m[2] or "").split(",") if t.strip()))
    return point[: m.start()], () if "everyone" in who or who == set(READERS) else tuple(r for r in READERS if r in who), tags


def labelled(text: str, who: Iterable[str] = (), tags: Iterable[str] = ()) -> str:
    who, tags = [r for r in READERS if r in set(who)], list(tags)
    who = [] if len(who) == len(READERS) else who
    if not who and not tags:
        return text
    return f"{text} {{{', '.join(who) or 'everyone'}{'; ' + ', '.join(tags) if tags else ''}}}"


def on_task(tags: Iterable[str], task: str | None) -> bool:
    """Whether something tagged `tags` is for `task` (night_grade is a grade task). No tags or no task: yes."""
    tags = [t for t in tags if t]
    return not tags or not task or any(t in ("general", task) or t in task.split("_") for t in tags)


def only_for(text: str, who: str, task: str | None = None) -> str:
    """A rules file as `who` reads it: the points for others are left out, and headings that have nothing under them."""
    out: list[str] = []
    lines, i = text.splitlines(), 0
    while i < len(lines):
        j = i + 1
        if lines[i].strip() and not lines[i].startswith("#"):
            while j < len(lines) and lines[j].strip() and not lines[j].startswith(("- ", "#")):
                j += 1
            point, readers, tags = label("\n".join(lines[i:j]))
            if (not readers or who in readers) and on_task(tags, task):
                out.append(point)
        else:
            out.append(lines[i])
        i = j
    kept: list[str] = []
    for n, line in enumerate(out):
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            below = next((x for x in out[n + 1 :] if x.strip() and not (x.startswith("#") and len(x) - len(x.lstrip("#")) > level)), "#")
            if below.startswith("#"):
                continue
        kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def fill(notes: list[str], used: int, task: str | None = None, words: int = WORDS) -> list[str]:
    """The notes (oldest first) that still fit after `used` words: those on this very task first, then the newest."""
    def mine(n: int) -> bool:
        m = re.search(r"\[([^\]]*)\]", notes[n][:60])
        return bool(task and m and m[1] != "general" and on_task([m[1]], task))

    keep, left = set(), words - used
    for n in sorted(range(len(notes)), key=lambda n: (mine(n), n), reverse=True):
        size = len(notes[n].split())
        if size > left:
            break
        keep.add(n)
        left -= size
    return [x for n, x in enumerate(notes) if n in keep]


def _rules(root: Path, who: str, task: str | None = None) -> list[str]:
    folder = root / "rules"
    return [t for p in sorted(folder.glob("*.md")) if (t := only_for(_body(p), who, task))] if folder.is_dir() else []


def _observations(root: Path, limit: int) -> list[str]:
    folder = root / "observations"
    lines: list[str] = []
    for p in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        if p.name == "inbox.md":  # suggestions a person hasn't accepted
            continue
        lines += [ln.strip() for ln in _body(p).splitlines() if ln.strip().startswith("- ")]
    return lines[-limit:]


def read_memory(studio: Path | None, show: Path | None, limit: int = MAX_OBSERVATIONS, who: str = "planner") -> str:
    """The planner's prompt text: studio rules, show rules (these win), its notes, then recent observations from both."""
    parts: list[str] = []
    if studio and studio.is_dir():
        parts += ["STUDIO RULES:", *_rules(studio, who)]
    if show and show.is_dir():
        r = _rules(show, who)
        if r:
            parts += ["SHOW RULES (win over studio rules):", *r]
    notes = studio / "roles" / who / "notes.md" if studio else None
    own = [ln for ln in notes.read_text(errors="replace").splitlines() if ln.startswith("- ")] if notes and notes.is_file() else []
    if own := fill(own[-limit:], _count(parts)):
        parts += [f"{who.upper()}'S NOTES:", *own]
    obs = (_observations(studio, limit) if studio else []) + (_observations(show, limit) if show else [])
    if obs := fill(obs[-limit:], _count(parts)):
        parts += ["RECENT OBSERVATIONS:", *obs]
    return "\n\n".join(parts)


def _count(parts: list[str]) -> int:
    return sum(len(p.split()) for p in parts)


def observe(root: Path, topic: str, line: str) -> Path:
    """Append one dated observation line to observations/<topic>.md (made with front matter)."""
    ensure(root)
    slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-") or "general"
    p = root / "observations" / f"{slug}.md"
    if not p.exists():
        p.write_text(f"---\ntitle: {topic}\ntype: observations\n---\n\n# {topic}\n\n")
    with p.open("a") as fh:
        fh.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {line.strip()}\n")
    return p


def write_show_brief(show: Path, project: str, notes: str) -> Path:
    """The show's own rules file from the producer's project notes (e.g. client look preferences)."""
    ensure(show)
    p = show / "rules" / "show-brief.md"
    if p.is_file():  # an existing show: new notes are added under the old ones, never replace them
        text = p.read_text()
        if notes.strip() in text:
            return p
        p.write_text(text.rstrip("\n") + f"\n\n## Added {time.strftime('%Y-%m-%d')}\n\n{notes.strip()}\n")
        return p
    p.write_text(f"---\ntitle: {project} show brief\ntype: rules\n---\n\n# {project}\n\n{notes.strip()}\n")
    return p
