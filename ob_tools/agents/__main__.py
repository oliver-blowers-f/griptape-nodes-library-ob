"""csstudio-agent: python -m ob_tools.agents --role artist [--once] [--poll 10]

Claims work orders for one role from <root>/_agents/inbox/<role>/pending and runs them one at a time.
`send` puts an order in by hand: python -m ob_tools.agents send --to supervisor --kind plan_show --body '{...}'
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from pathlib import Path

from . import orders, roles


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="csstudio-agent")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "send"])
    ap.add_argument("--role", choices=roles.ROLES)
    ap.add_argument("--root", default=None)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--poll", type=float, default=10.0)
    ap.add_argument("--to", choices=roles.ROLES)
    ap.add_argument("--kind", default="task")
    ap.add_argument("--body", default="{}")
    a = ap.parse_args(argv)
    root = Path(a.root) if a.root else roles.studio_root()
    if a.cmd == "send":
        print(orders.send(root, "human", a.to, a.kind, json.loads(a.body)))
        return 0
    if not a.role:
        ap.error("--role is required")
    from .agent import run_order

    host = socket.gethostname()
    while True:
        order = orders.claim(root, a.role, host)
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
