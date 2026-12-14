"""CS Studio Farm publish target: queue a saved workflow on the studio farm (farmq).

Pure logic here; the engine-facing glue lives in ob_tools/advanced_library.py and imports griptape_nodes
lazily. Nothing in this module imports anything heavy, so library load stays fast on every machine.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

STUDIO_ROOT = "/mnt/studio"
MAC_SHARE = "~/CSStudio/share"  # the Mac's SMB mount of the studio volume
WATCH_URL = "http://farm.localhost:8090"
POOLS = ("cpu", "gpu")
FIELD_POOL = "farm_pool"
FIELD_NAME = "farm_job_name"
FARMQ_CANDIDATES = (
    "/opt/csstudio/farmq/farmq.py",  # studio-sim image
    str(Path(__file__).resolve().parents[2] / "studio-sim" / "farmq" / "farmq.py"),  # repo checkout (Mac)
)


def find_farm_root(env: dict | None = None) -> Path | None:
    """The farm root this machine can reach, or None (then the target does not register)."""
    env = os.environ if env is None else env
    candidates = [env.get("FARM_ROOT"), f"{STUDIO_ROOT}/_farm", f"{MAC_SHARE}/_farm"]
    for c in candidates:
        if c:
            p = Path(os.path.expanduser(c))
            if (p / "queue").is_dir():
                return p
    return None


def find_farmq() -> str | None:
    for c in FARMQ_CANDIDATES:
        if Path(c).is_file():
            return c
    return None


def load_farmq(path: str | None = None):
    path = path or find_farmq()
    if not path:
        raise RuntimeError("farmq.py not found (looked in " + ", ".join(FARMQ_CANDIDATES) + ")")
    spec = importlib.util.spec_from_file_location("ob_farmq", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def available(env: dict | None = None) -> bool:
    return find_farm_root(env) is not None and find_farmq() is not None


def studio_path(path: str, home: str | None = None) -> str | None:
    """The workflow's path as the farm sees it (/mnt/studio/...), or None if the farm can't read it."""
    p = os.path.normpath(os.path.expanduser(str(path)))
    if p == STUDIO_ROOT or p.startswith(STUDIO_ROOT + "/"):
        return p
    share = os.path.normpath(MAC_SHARE.replace("~", home or os.path.expanduser("~"), 1))
    if p.startswith(share + "/"):
        return STUDIO_ROOT + p[len(share):]
    return None


def options(workflow_name: str | None, current: dict | None = None) -> list[dict]:
    """Publish dialog fields as plain dicts (turned into PublishOptionField by the glue)."""
    current = current or {}
    pool = current.get(FIELD_POOL) if current.get(FIELD_POOL) in POOLS else "cpu"
    return [
        {"name": FIELD_POOL, "label": "Pool", "field_type": "dropdown", "choices": list(POOLS),
         "default_value": pool, "tooltip": "cpu: Linux farm workers. gpu: the Mac GPU worker."},
        {"name": FIELD_NAME, "label": "Job name", "field_type": "text",
         "default_value": current.get(FIELD_NAME) or (workflow_name or ""),
         "tooltip": "Name shown in the farm dashboard."},
    ]


def submit(workflow_name: str, workflow_file: str, selections: dict | None = None,
           env: dict | None = None, farmq=None, home: str | None = None) -> dict:
    """Queue the workflow. Returns the farmq job dict; raises ValueError with a user-facing message."""
    selections = selections or {}
    env = os.environ if env is None else env
    wf = studio_path(workflow_file, home)
    if wf is None:
        machine = env.get("HOSTNAME") or "<machine>"
        raise ValueError(
            f"The farm can't read '{workflow_file}'. Save the workflow into your studio workspace "
            f"({STUDIO_ROOT}/work/{machine}/griptape) and publish again.")
    pool = selections.get(FIELD_POOL) or "cpu"
    if pool not in POOLS:
        raise ValueError(f"Unknown pool '{pool}'. Pick one of: {', '.join(POOLS)}.")
    name = (selections.get(FIELD_NAME) or "").strip() or workflow_name
    root = find_farm_root(env)
    if root is None:
        raise ValueError("No farm reachable (set FARM_ROOT, or mount the studio at /mnt/studio).")
    farmq = farmq or load_farmq()
    from ob_tools.publishers import farm_results  # results come back to this machine (farm_watcher)

    meta = farm_results.job_meta(workflow_name, wf, farm_results.submitter_host(env))
    return farmq.submit_workflow(wf, pool=pool, name=name, meta=meta, root=root)


def success_message(job: dict) -> str:
    return f"Queued '{job['name']}' on the {job['pool']} pool as job {job['id']}. Watch at {WATCH_URL}"
