"""Work orders: how agents hand work to each other, as JSON files on the studio volume.

    <root>/_agents/inbox/<role>/pending/<id>.json    waiting
    <root>/_agents/inbox/<role>/claimed/<id>.json    taken by one agent (claim = atomic rename)
    <root>/_agents/inbox/<role>/done/<id>.json       finished: status done | gave_up | failed + result

Same claim-by-rename idea as farmq. Stdlib only.
"""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from pathlib import Path

STATUSES = ("done", "gave_up", "failed")
SENDS = {  # who may send work to whom
    "supervisor": {"artist", "wrangler", "supervisor", "human"},
    "artist": {"supervisor"},
    "wrangler": {"supervisor"},
    "human": {"supervisor", "artist", "wrangler"},
}


def inbox(root: Path, role: str, state: str) -> Path:
    return Path(root) / "_agents" / "inbox" / role / state


def _write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def send(root: Path, from_role: str, to_role: str, kind: str, body: dict) -> str:
    if to_role not in SENDS.get(from_role, set()):
        raise PermissionError(f"{from_role} may not send work to {to_role}")
    oid = time.strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:6]
    order = {"id": oid, "kind": kind, "from": from_role, "to": to_role,
             "created": time.strftime("%Y-%m-%dT%H:%M:%S"), "body": body}
    _write_atomic(inbox(root, to_role, "pending") / f"{oid}.json", order)
    return oid


def claim(root: Path, role: str, host: str | None = None, only: str = "") -> dict | None:
    pending = inbox(root, role, "pending")
    if not pending.is_dir():
        return None
    claimed = inbox(root, role, "claimed")
    claimed.mkdir(parents=True, exist_ok=True)
    for p in sorted(pending.glob(f"{only or '*'}.json")):
        dest = claimed / p.name
        try:
            os.rename(p, dest)  # only one claimer wins
        except FileNotFoundError:
            continue
        order = json.loads(dest.read_text())
        order["claimed_by"] = host or socket.gethostname()
        order["claimed"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write_atomic(dest, order)
        return order
    return None


def park_stale(root: Path, role: str) -> list[str]:
    """Move waiting orders whose show is gone to inbox/<role>/parked, with a note. Nothing is deleted: move the
    file back to pending to bring an order back."""
    moved = []
    for p in sorted(inbox(root, role, "pending").glob("*.json")):
        try:
            order = json.loads(p.read_text())
        except ValueError:  # a broken file must not hold up the orders behind it
            dest = inbox(root, role, "parked") / p.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(p, dest)
            moved.append(p.stem)
            continue
        show = (order.get("body") or {}).get("show_dir")
        if not show or Path(show).is_dir():
            continue
        order["parked"] = {"when": time.strftime("%Y-%m-%dT%H:%M:%S"), "why": f"its show folder is gone: {show}"}
        _write_atomic(inbox(root, role, "parked") / p.name, order)
        p.unlink()  # its copy is in parked
        moved.append(order["id"])
    return moved


def finish(root: Path, role: str, order_id: str, status: str, result: dict) -> Path:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    src = inbox(root, role, "claimed") / f"{order_id}.json"
    order = json.loads(src.read_text())
    order.update(status=status, finished=time.strftime("%Y-%m-%dT%H:%M:%S"), result=result)
    dest = inbox(root, role, "done") / f"{order_id}.json"
    _write_atomic(dest, order)
    src.unlink()  # the harness moves its own order file; agents can't
    return dest
