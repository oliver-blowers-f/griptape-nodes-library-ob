"""Farm results coming back to the machine that sent the job: pure logic, no engine and no heavy imports.

Flow of one job:

1. Submit (publish target or csstudio-send-to-farm): the job's meta records who sent it
   (``submitter_host``), the workflow as the farm sees it (``workflow_file``), its name and a
   ``submit_id``.
2. Farm (batch/gtn_run_workflow.py): after a good run it writes a results file, every node's output
   values encoded with the engine's own value codec, and saves a copy of the workflow with those values
   filled in, ``<stem>_farm_<jobid>.py`` next to the original in the submitter's workspace.
3. Submitter (ob_tools/farm_watcher.py, started by the advanced library): polls the farm for its own
   finished jobs; if the job's workflow is open in the engine it puts the values back onto the nodes,
   otherwise it shows a notification that can open the saved copy. Delivered jobs are remembered in a
   small local state file so each job is delivered once.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from ob_tools.publishers import farm

RESULTS_VERSION = 1
MAX_AGE_HOURS = 24  # older finished jobs are never delivered (e.g. after a long time away)


# ------------------------------------------------------------------ submit side
def submitter_host(env: dict | None = None, platform: str | None = None) -> str:
    """This machine's name in the studio: $CSSTUDIO_HOST, 'mac' on macOS, else the short hostname."""
    env = os.environ if env is None else env
    if env.get("CSSTUDIO_HOST"):
        return env["CSSTUDIO_HOST"]
    if (platform or sys.platform) == "darwin":
        return "mac"
    return (env.get("HOSTNAME") or socket.gethostname()).split(".")[0]


def new_submit_id() -> str:
    return uuid.uuid4().hex[:12]


def job_meta(workflow_name: str, workflow_file: str, host: str, submit_id: str | None = None,
             submitted_from: str = "griptape-publish") -> dict:
    """Meta stored on the farmq job. ``workflow_file`` is the farm's (/mnt/studio) path."""
    return {"submitted_from": submitted_from, "workflow_name": workflow_name, "workflow_file": workflow_file,
            "submitter_host": host, "submit_id": submit_id or new_submit_id()}


def host_workspace(host: str) -> str:
    return f"{farm.STUDIO_ROOT}/work/{host}/griptape"


def saved_copy_path(workflow_file: str, job_id: str, host: str | None) -> str:
    """Where the farm saves the filled-in copy: next to the original when it lives in the submitter's
    work area (so workflow-relative outputs resolve the same), else in the submitter's workspace."""
    wf = Path(workflow_file)
    name = f"{wf.stem}_farm_{job_id}.py"
    if host:
        area = f"{farm.STUDIO_ROOT}/work/{host}/"
        if str(wf).startswith(area):
            return str(wf.with_name(name))
        return f"{host_workspace(host)}/{name}"
    return str(wf.with_name(name))


def results_path(farm_root: str | os.PathLike, job_id: str) -> str:
    return str(Path(farm_root) / "results" / f"{job_id}.json")


# ------------------------------------------------------------------ farm side (values)
def is_control_type(type_name: Any) -> bool:
    return "control" in str(type_name or "").lower()


def serialise_nodes(nodes: Iterable[dict], encode: Callable[[Any], tuple[bool, Any]],
                    display: Callable[[Any], Any]) -> dict:
    """Output values of every node, JSON-safe.

    ``nodes``: dicts with name, type, state, outputs {param: (value, type_name)}.
    ``encode(value) -> (ok, encoded | reason)``: the engine's codec (tagged plain data, decodes back).
    ``display(value)``: short JSON-safe form for people (paths etc.).
    Control parameters are left out; values with no plain-data form are kept as a note, not dropped
    silently.
    """
    out: dict[str, dict] = {}
    for n in nodes:
        params: dict[str, dict] = {}
        for pname, (value, type_name) in (n.get("outputs") or {}).items():
            if is_control_type(type_name) or value is None:
                continue
            ok, data = encode(value)
            entry: dict[str, Any] = {"type": str(type_name or "")}
            try:
                entry["display"] = display(value)
            except Exception as e:  # noqa: BLE001
                entry["display"] = f"<unprintable: {type(e).__name__}>"
            if ok:
                entry["value"] = data
            else:
                entry["skipped"] = str(data)
            params[pname] = entry
        out[n["name"]] = {"type": n.get("type"), "state": n.get("state"), "outputs": params}
    return out


def results_doc(job_id: str | None, meta: dict | None, workflow: str, nodes: dict,
                saved_copy: str | None = None, copy_error: str | None = None) -> dict:
    meta = meta or {}
    doc = {"version": RESULTS_VERSION, "job_id": job_id, "workflow": workflow,
           "workflow_name": meta.get("workflow_name"), "submitter_host": meta.get("submitter_host"),
           "submit_id": meta.get("submit_id"), "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "saved_copy": saved_copy, "nodes": nodes}
    if copy_error:
        doc["saved_copy_error"] = copy_error
    return doc


def write_json(path: str | os.PathLike, data: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str))
    os.replace(tmp, p)


# ------------------------------------------------------------------ submitter side
def local_path(studio_path: str | None, home: str | None = None) -> str | None:
    """A /mnt/studio path as this machine reads it (the Mac reads the share at ~/CSStudio/share)."""
    if not studio_path:
        return studio_path
    if Path(farm.STUDIO_ROOT).is_dir() or not studio_path.startswith(farm.STUDIO_ROOT + "/"):
        return studio_path
    share = os.path.normpath(farm.MAC_SHARE.replace("~", home or os.path.expanduser("~"), 1))
    return share + studio_path[len(farm.STUDIO_ROOT):]


def same_workflow(open_file: str | None, job_workflow: str | None, home: str | None = None) -> bool:
    """Whether a workflow open in the engine (its local path) is the job's workflow (farm path)."""
    if not open_file or not job_workflow:
        return False
    a = farm.studio_path(open_file, home)
    return a is not None and os.path.normpath(a) == os.path.normpath(job_workflow)


def _ended_ts(job: dict) -> float | None:
    for key in ("ended", "created"):
        v = job.get(key)
        if v:
            try:
                return datetime.fromisoformat(v).timestamp()
            except ValueError:
                continue
    return None


def pending_deliveries(farm_root: str | os.PathLike, host: str, delivered: dict,
                       now: float | None = None, max_age_hours: float = MAX_AGE_HOURS) -> list[tuple[str, dict]]:
    """This host's finished jobs (done/failed) not delivered yet, oldest first, as (state, job)."""
    now = time.time() if now is None else now
    found = []
    for state in ("done", "failed"):
        d = Path(farm_root) / "queue" / state
        try:
            files = sorted(d.glob("*.json"))
        except OSError:
            continue
        for p in files:
            if p.name.startswith("."):
                continue
            try:
                job = json.loads(p.read_text())
            except (OSError, ValueError):
                continue
            meta = job.get("meta") or {}
            sid = meta.get("submit_id")
            if meta.get("submitter_host") != host or not sid or sid in delivered:
                continue
            ts = _ended_ts(job)
            if ts is not None and now - ts > max_age_hours * 3600:
                continue
            found.append((state, job))
    found.sort(key=lambda sj: sj[1].get("ended") or sj[1].get("created") or "")
    return found


class DeliveryState:
    """submit_id -> {status, job_id, at}, in a small JSON file on this machine."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.data: dict[str, dict] = {}
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def __contains__(self, sid: str) -> bool:
        return sid in self.data

    def mark(self, sid: str, job_id: str, status: str) -> None:
        self.data[sid] = {"job_id": job_id, "status": status, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        # keep the file small: the newest 500 deliveries
        if len(self.data) > 500:
            for k in sorted(self.data, key=lambda k: self.data[k].get("at", ""))[: len(self.data) - 500]:
                del self.data[k]
        write_json(self.path, self.data)


def default_state_path(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    base = env.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "ob_tools", "farm_delivered.json")


def plan_values(results: dict, node_exists: Callable[[str], bool]) -> tuple[dict, list[str]]:
    """{node: {param: encoded}} for the nodes that still exist, and the names of the missing ones."""
    apply: dict[str, dict] = {}
    missing: list[str] = []
    for name, info in (results.get("nodes") or {}).items():
        values = {p: e["value"] for p, e in (info.get("outputs") or {}).items() if "value" in e}
        if not values:
            continue
        if node_exists(name):
            apply[name] = values
        else:
            missing.append(name)
    return apply, missing


# ------------------------------------------------------------------ notifications
def notify_argv(title: str, body: str, action_label: str | None, platform: str | None = None,
                which: Callable[[str], str | None] | None = None) -> list[str] | None:
    """The command that shows a notification; with ``action_label`` it waits and prints 'open' (or
    exits 0 on macOS/zenity) when the person picks the action. None when nothing can show one."""
    import shutil

    which = which or shutil.which
    platform = platform or sys.platform
    if platform == "darwin":
        def q(s: str) -> str:
            return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
        if action_label:
            script = (f"display dialog {q(body)} with title {q(title)} buttons {{\"Later\", {q(action_label)}}} "
                      f"default button {q(action_label)} giving up after 600")
            return ["osascript", "-e", script, "-e", "button returned of result"]
        return ["osascript", "-e", f"display notification {q(body)} with title {q(title)}"]
    if which("notify-send"):
        argv = ["notify-send", "-a", "Griptape Nodes", "-i", "griptape-nodes-desktop", title, body]
        if action_label:
            argv[1:1] = ["-A", f"open={action_label}", "-w"]
        return argv
    if which("zenity"):
        if action_label:
            return ["zenity", "--question", "--title", title, "--text", body, "--ok-label", action_label,
                    "--cancel-label", "Later"]
        return ["zenity", "--notification", "--text", f"{title}: {body}"]
    return None


def action_chosen(argv: list[str], returncode: int, stdout: str, action_label: str) -> bool:
    if not argv:
        return False
    if argv[0] == "notify-send":
        return stdout.strip() == "open"
    if argv[0] == "osascript":
        return stdout.strip() == action_label
    if argv[0] == "zenity":
        return returncode == 0
    return False
