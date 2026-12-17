"""The Artist agent's queue: one order at a time, each in a process of its own with a time limit.

An order that hangs is stopped, with everything it started; one whose process dies is closed as failed. Either way the next
order is taken at once. A closed order never runs again by itself: stuck.py tells Flow, and a person can send it back.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import orders

LIMIT = float(os.environ.get("CSSTUDIO_ORDER_LIMIT") or 60 * 60)  # seconds; a build stops itself after 40 minutes
_child: subprocess.Popen | None = None
_skip: set[str] = set()  # orders whose process died before taking them: the fault is the agent's, so they wait for its restart


def _kill(p: subprocess.Popen) -> None:
    """The process and what it started (the Griptape engine)."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # already gone
        pass
    p.wait()


def stop_with_child() -> None:
    """Stopping the service stops the order it is running too."""
    def leave(*_: Any) -> None:
        if _child and _child.poll() is None:
            _kill(_child)
        os._exit(0)

    signal.signal(signal.SIGTERM, leave)


def _close(root: Path, role: str, path: Path, status: str, why: str) -> bool:
    """Finish the order in `path` (claimed) as `status`. False when it can't be read; it is then parked."""
    from .agent import close  # noqa: PLC0415 - slow to import

    try:
        order = json.loads(path.read_text())
    except FileNotFoundError:
        return False  # it finished after all
    except ValueError:
        dest = orders.inbox(root, role, "parked") / path.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, dest)
        return False
    close(role, order, root, {"status": status, "reason": why, "summary": why})
    return True


def recover(root: Path, role: str, host: str) -> list[str]:
    """Orders this machine was working on when it stopped. They may have queued a job already, so they aren't run again."""
    out = []
    for p in sorted(orders.inbox(root, role, "claimed").glob("*.json")):
        try:
            mine = json.loads(p.read_text()).get("claimed_by") in (None, host)
        except ValueError:
            mine = True
        if mine:
            _close(root, role, p, "failed", "the agent was restarted while it was working on this")
            out.append(p.stem)
    return out


def command(root: Path, role: str, oid: str) -> list[str]:
    return [sys.executable, "-m", "ob_tools.agents", "--role", role, "--root", str(root), "--once", "--order", oid]


def run_next(root: Path, role: str, host: str, limit: float = 0, cmd: Any = command) -> dict[str, Any] | None:
    """Run the oldest waiting order. Returns how it ended, or None when there is none."""
    global _child  # noqa: PLW0603 - the signal handler needs it
    waiting = [p for p in sorted(orders.inbox(root, role, "pending").glob("*.json")) if p.stem not in _skip]
    if not waiting:
        return None
    oid, limit = waiting[0].stem, limit or LIMIT
    claimed, done = (orders.inbox(root, role, s) / f"{oid}.json" for s in ("claimed", "done"))
    _child = subprocess.Popen(cmd(root, role, oid), stdin=subprocess.DEVNULL, start_new_session=True)
    why, status = "", "failed"
    try:
        rc = _child.wait(timeout=limit)
        why = f"the agent's process stopped early (exit {rc})"
    except subprocess.TimeoutExpired:
        status, why = "gave_up", f"it wasn't finished after {limit / 60:.0f} minutes, so it was stopped"
    _kill(_child)  # also whatever a finished order left running
    if claimed.is_file():
        _close(root, role, claimed, status, why)
    elif not done.is_file():
        _skip.add(oid)
        return {"order": oid, "status": "not taken", "why": why}
    return {"order": oid, "status": json.loads(done.read_text())["status"]} if done.is_file() else {"order": oid, "status": "unreadable, parked"}
