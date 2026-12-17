"""csstudio-agent: python -m ob_tools.agents --role artist [--once] [--poll 10]

Claims work orders for one role from <root>/_agents/inbox/<role>/pending and runs them one at a time.
With --service each order runs in a process of its own with a time limit (service.py), so none can hold up the next.
`send` puts an order in by hand: python -m ob_tools.agents send --to supervisor --kind plan_show --body '{...}'
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from pathlib import Path

from . import build_workflow, orders, roles, service


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="csstudio-agent")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "send", "pause", "unpause"])
    ap.add_argument("--role", choices=roles.ROLES)
    ap.add_argument("--root", default=None)
    ap.add_argument("--once", action="store_true", help="one order, also when the role is paused")
    ap.add_argument("--order", default="", help="with --once: this order only")
    ap.add_argument("--service", action="store_true", help="artist: park orders of shows that are gone, and wait while paused")
    ap.add_argument("--poll", type=float, default=10.0)
    ap.add_argument("--to", choices=roles.ROLES)
    ap.add_argument("--kind", default="task")
    ap.add_argument("--body", default="{}")
    a = ap.parse_args(argv)
    root = Path(a.root) if a.root else roles.studio_root()
    if a.cmd == "send":
        print(orders.send(root, "human", a.to, a.kind, json.loads(a.body)))
        return 0
    if a.cmd in ("pause", "unpause"):
        build_workflow.set_paused(root, a.cmd == "pause")
        print(f"artist agent: {a.cmd}d")
        return 0
    if not a.role:
        ap.error("--role is required")
    from .agent import run_order

    host = socket.gethostname()
    was = None
    if a.service:
        service.stop_with_child()
        for oid in service.recover(root, a.role, host):
            print(f"{oid}: was left unfinished when the agent stopped, closed as failed", flush=True)
    while True:
        if a.service and a.role == "artist":
            for oid in orders.park_stale(root, a.role):
                print(f"parked {oid}: its show is gone, or it can't be read", flush=True)
            now = build_workflow.paused(root)
            if now != was:
                print("paused: not taking orders" if now else "taking orders", flush=True)
                was = now
            if now:
                time.sleep(a.poll)
                continue
        if a.service:
            said = service.run_next(root, a.role, host)
            if said:
                print(json.dumps(said), flush=True)
            else:
                time.sleep(a.poll)
            continue
        order = orders.claim(root, a.role, host, a.order)
        if order:
            done = run_order(a.role, order, root)
            print(json.dumps({"order": done["id"], "status": done["status"]}), flush=True)
        elif a.once:
            return 0
        if a.once and order:
            return 0
        if not order:
            time.sleep(a.poll)


if __name__ == "__main__":
    sys.exit(main())
