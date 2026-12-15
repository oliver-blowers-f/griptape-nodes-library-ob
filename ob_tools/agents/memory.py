"""Agent memory with write rules enforced here, not by the agent.

    <root>/memory/rules/*.md               studio rules: everyone reads, only people edit (read-only on disk)
    <root>/memory/observations/inbox.md    studio inbox: any agent proposes a rule; Oliver promotes it
    <root>/memory/roles/<role>/notes.md    role notebook: that role appends, every role reads
    <show>/memory/rules/*.md               show rules (people)
    <show>/memory/observations/agents.md   show notes: only the supervisor appends

Notes are one dated line each, tagged with a task type so an agent can read just what applies.
Same folders as ob_tools.core.kickoff.memory (studio rules + observations).
"""

from __future__ import annotations

import re
import time
from pathlib import Path

ROLE_READERS_MAX = 40  # newest notes per role shown to an agent


def mem_root(root: Path) -> Path:
    return Path(root) / "memory"


def _body(p: Path) -> str:
    return re.sub(r"\A---\n.*?\n---\n", "", p.read_text(errors="replace"), flags=re.DOTALL).strip()


def _lines(p: Path, tag: str | None, limit: int) -> list[str]:
    if not p.is_file():
        return []
    out = [l for l in p.read_text(errors="replace").splitlines() if l.startswith("- ")]
    if tag:
        out = [l for l in out if f"[{tag}]" in l or "[general]" in l]
    return out[-limit:]


def read_context(root: Path, role: str, tag: str | None = None, show_dir: Path | None = None) -> str:
    """Everything an agent of `role` should know before starting, as one Markdown string."""
    m = mem_root(root)
    parts: list[str] = []
    rules = sorted((m / "rules").glob("*.md")) if (m / "rules").is_dir() else []
    if rules:
        parts.append("# Studio rules (must follow)\n\n" + "\n\n".join(_body(p) for p in rules))
    if show_dir:
        srules = sorted((Path(show_dir) / "memory" / "rules").glob("*.md"))
        if srules:
            parts.append("# Show rules (win over studio rules)\n\n" + "\n\n".join(_body(p) for p in srules))
        snotes = _lines(Path(show_dir) / "memory" / "observations" / "agents.md", None, ROLE_READERS_MAX)
        if snotes:
            parts.append("# Show notes\n\n" + "\n".join(snotes))
    roles_dir = m / "roles"
    for r in sorted(p.name for p in roles_dir.iterdir()) if roles_dir.is_dir() else []:
        notes = _lines(roles_dir / r / "notes.md", tag, ROLE_READERS_MAX)
        if notes:
            title = "Your role's notes" if r == role else f"Notes from the {r} role"
            parts.append(f"# {title}\n\n" + "\n".join(notes))
    return "\n\n".join(parts)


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
