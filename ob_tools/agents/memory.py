"""Agent memory with write rules enforced here, not by the agent.

    <root>/memory/rules/*.md               studio rules: everyone reads, only people edit (read-only on disk)
    <root>/memory/observations/inbox.md    studio inbox: any agent proposes a rule; Oliver promotes it
    <root>/memory/roles/<role>/notes.md    role notebook: that role appends and reads; nobody else
    <show>/memory/rules/*.md               show rules (people)
    <show>/memory/observations/agents.md   show notes: only the supervisor appends

A rule can say who reads it and on which tasks (ob_tools.core.kickoff.memory.label). A job reads at most WORDS words: all its
rules, then the notes on this kind of task, then the newest others.

Notes are one dated line each, tagged with a task type so an agent can read just what applies.
Same folders as ob_tools.core.kickoff.memory (studio rules + observations). People read and change all of it on the
supervisor dashboard's Memory page (ob_tools.core.memory_page).
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from ob_tools.core.kickoff import memory as km

ROLE_READERS_MAX = 40  # newest notes per role shown to an agent


def mem_root(root: Path) -> Path:
    return Path(root) / "memory"


def _lines(p: Path, tag: str | None, limit: int) -> list[str]:
    if not p.is_file():
        return []
    out = [l for l in p.read_text(errors="replace").splitlines() if l.startswith("- ")]
    if tag:
        out = [l for l in out if km.on_task(re.findall(r"\[([^\]]*)\]", l[:60])[:1], tag)]
    return out[-limit:]


def read_context(root: Path, role: str, tag: str | None = None, show_dir: Path | None = None) -> str:
    """Everything an agent of `role` should know before starting, as one Markdown string."""
    m = mem_root(root)
    parts: list[str] = []
    if rules := km._rules(m, role, tag):
        parts.append("# Studio rules (must follow)\n\n" + "\n\n".join(rules))
    show = Path(show_dir) / "memory" if show_dir else None
    if show and (srules := km._rules(show, role, tag)):
        parts.append("# Show rules (win over studio rules)\n\n" + "\n\n".join(srules))
    for title, file, only in (("Show notes", show / "observations" / "agents.md" if show else None, None),
                              ("Your role's notes", m / "roles" / role / "notes.md", tag)):
        if file and (notes := km.fill(_lines(file, only, ROLE_READERS_MAX), km._count(parts), tag)):
            parts.append(f"# {title}\n\n" + "\n".join(notes))
    return "\n\n".join(parts)


def for_prompt(root: Path, body: dict, role: str = "artist") -> str:
    """read_context for an order, as the first part of a prompt; '' when there is nothing to know."""
    show = Path(body["show_dir"]) if body.get("show_dir") else None
    known = read_context(root, role, body.get("task"), show)
    return f"What the studio has learned. Where the work below says something else, the work below wins.\n\n{known}\n\n---\n\n" if known else ""


def _append(path: Path, line: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(line + "\n")
    return path


LEAD = re.compile(r"^(?:[-*]\s*)?(?:\d{4}-\d{2}-\d{2}\s*)?(?:\[[^\]]*\]\s*)?")


def add_note(root: Path, role: str, layer: str, text: str, tag: str = "general",
             show_dir: Path | None = None, order_id: str | None = None) -> Path:
    """Append one note. layer: role | studio_inbox | show. Anything else is refused.

    A date or [tag] the model typed itself is stripped (the harness adds both); the order id is added
    so a person can check the note against what the order really did.
    """
    text = LEAD.sub("", " ".join(str(text).split()), count=1).strip()
    if not text:
        raise ValueError("empty note")
    if len(text) > 600:
        raise ValueError("notes are one line, at most 600 characters")
    tag = re.sub(r"[^a-z0-9_-]", "", str(tag).lower()) or "general"
    line = f"- {time.strftime('%Y-%m-%d')} [{tag}] {text}" + (f" (order {order_id})" if order_id else "")
    m = mem_root(root)
    if layer == "role":
        return _append(m / "roles" / role / "notes.md", line)
    if layer == "studio_inbox":
        return _append(m / "observations" / "inbox.md", f"{line} (proposed by {role})")
    if layer == "show":
        if role != "supervisor":
            raise PermissionError("only the supervisor writes show notes")
        if not show_dir:
            raise ValueError("show notes need the show folder")
        return _append(Path(show_dir) / "memory" / "observations" / "agents.md", line)
    raise PermissionError(f"no agent writes to {layer!r}; studio rules are edited by people only")
