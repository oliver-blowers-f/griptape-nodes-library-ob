"""Two-layer project memory as Markdown, the same files a Basic Memory MCP server serves to agents.

    ~/CSStudio/memory/          studio memory: what every show teaches (house rules, prompt lessons)
      rules/*.md                only Oliver edits these (made read-only on disk)
      observations/*.md         agents append what happened on each run
    <work_dir>/memory/          show memory: this show's client notes, look rules, outcomes
      rules/*.md
      observations/*.md

`read_memory` gives an agent prompt both layers (show rules after studio rules, so they win where
they differ) plus the latest observations. `observe` appends one dated line. `seed_studio` writes the
lessons learned on Pine the first time. Stdlib only.
"""

from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path

STUDIO_DEFAULT = "~/CSStudio/memory"
MAX_OBSERVATIONS = 30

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
    return Path(os.path.expanduser(path or os.environ.get("CSSTUDIO_MEMORY", STUDIO_DEFAULT)))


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


def _rules(root: Path) -> list[str]:
    folder = root / "rules"
    return [_body(p) for p in sorted(folder.glob("*.md"))] if folder.is_dir() else []


def _observations(root: Path, limit: int) -> list[str]:
    folder = root / "observations"
    lines: list[str] = []
    for p in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        lines += [ln.strip() for ln in _body(p).splitlines() if ln.strip().startswith("- ")]
    return lines[-limit:]


def read_memory(studio: Path | None, show: Path | None, limit: int = MAX_OBSERVATIONS) -> str:
    """Prompt text: studio rules, show rules (these win), then recent observations from both."""
    parts: list[str] = []
    if studio and studio.is_dir():
        parts += ["STUDIO RULES:", *_rules(studio)]
    if show and show.is_dir():
        r = _rules(show)
        if r:
            parts += ["SHOW RULES (win over studio rules):", *r]
    obs = (_observations(studio, limit) if studio else []) + (_observations(show, limit) if show else [])
    if obs:
        parts += ["RECENT OBSERVATIONS:", *obs[-limit:]]
    return "\n\n".join(parts)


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
