"""Brings finished farm jobs back into this machine's Griptape Nodes engine (started by advanced_library.py).

A daemon thread polls the farm queue for this machine's finished jobs (farm_results.pending_deliveries).
For a good job whose workflow is open in the engine, it puts every node's output values back onto the
nodes, on the engine's own event loop, and tells the editor (ParameterValueUpdateEvent + NodeResolvedEvent,
the same events a local run sends), so the graph looks as if it had rendered here. Otherwise (workflow not
open, nodes gone, engine API missing) it shows a notification whose action opens the filled-in copy the
farm saved. Failed jobs get a notification with the log path. Each job is delivered once
(farm_results.DeliveryState).

Nothing here may break or slow library load: start() only starts a thread, every tick is wrapped, and all
engine access is defensive.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from ob_tools.publishers import farm, farm_results as fr

logger = logging.getLogger("griptape_nodes")

POLL_SECONDS = 5.0
RESULTS_GRACE_SECONDS = 60  # a done job's results file may show up a moment later over SMB
APPLY_TIMEOUT = 60

_started: "FarmWatcher | None" = None


# ------------------------------------------------------------------ engine side (runs on the engine loop)
def _engine():
    from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

    return GriptapeNodes()


def _open_workflow_paths(engine) -> list[tuple[Any, str]]:
    """(runtime, absolute file path) of every saved workflow open in the engine."""
    out = []
    for rt in engine.open_workflows.all_open():
        entry = engine.workflow_registry.find_by_id(rt.workflow_id)
        path = getattr(entry, "absolute_path", None) if entry is not None else None
        if path is not None:
            out.append((rt, str(path)))
    return out


async def apply_results(job_workflow: str, results: dict) -> dict:
    """Put the results onto the open workflow that is `job_workflow` (a /mnt/studio path).

    Returns {"status": "applied" | "not_open" | "no_nodes", "workflow": ..., "nodes": n, "missing": [...]}.
    """
    from griptape_nodes.exe_types.node_types import BaseNode, NodeResolutionState
    from griptape_nodes.retained_mode.events.execution_events import NodeResolvedEvent, ParameterValueUpdateEvent
    from griptape_nodes.serialization.values import decode_value

    engine = _engine()
    match = [(rt, p) for rt, p in _open_workflow_paths(engine) if fr.same_workflow(p, job_workflow)]
    if not match:
        return {"status": "not_open"}
    rt, path = match[0]

    def node(name: str):
        return rt.objects.get_as_type(name, BaseNode)

    plan, missing = fr.plan_values(results, lambda n: node(n) is not None)
    if not plan:
        return {"status": "no_nodes", "workflow": path, "missing": missing}
    applied = 0
    with engine.bind_workflow(rt):
        for name, values in plan.items():
            n = node(name)
            for pname, encoded in values.items():
                param = n.get_parameter_by_name(pname)
                if param is None:
                    continue
                value = decode_value(encoded)
                n.parameter_output_values[pname] = value
                await engine.event_manager.aput_event(rt.execution_event(ParameterValueUpdateEvent(
                    node_name=n.name, parameter_name=pname,
                    data_type=getattr(param, "output_type", None) or param.type,
                    value=n.get_display_value_for_output(pname, value))))
            n.state = NodeResolutionState.RESOLVED
            await engine.event_manager.aput_event(rt.execution_event(NodeResolvedEvent(
                node_name=n.name,
                parameter_output_values={p: n.get_display_value_for_output(p, v)
                                         for p, v in n.parameter_output_values.items()},
                node_type=type(n).__name__)))
            applied += 1
        rt.has_unsaved_changes = True
        report = getattr(engine, "report_workflow_state", None)
        if callable(report):
            try:
                report(rt)
            except Exception:  # noqa: BLE001
                pass
    return {"status": "applied", "workflow": path, "nodes": applied, "missing": missing}


async def open_copy(copy_path: str) -> str:
    """Open the farm's filled-in copy in the engine (the editor gets a WorkflowOpenedEvent)."""
    from griptape_nodes.retained_mode.events.context_events import OpenWorkflowRequest
    from griptape_nodes.retained_mode.events.workflow_events import RefreshWorkflowRegistryRequest

    engine = _engine()
    await engine.ahandle_request(RefreshWorkflowRegistryRequest())
    entry = engine.workflow_registry.find_by_path(copy_path)
    if entry is None:
        raise RuntimeError(f"{copy_path} is not in the workflow list (is it outside the workspace?)")
    result = await engine.ahandle_request(OpenWorkflowRequest(workflow_id=entry.workflow_id))
    if result.failed():
        raise RuntimeError(getattr(result, "result_details", "open failed"))
    return entry.workflow_id


async def refresh_registry() -> None:
    from griptape_nodes.retained_mode.events.workflow_events import RefreshWorkflowRegistryRequest

    await _engine().ahandle_request(RefreshWorkflowRegistryRequest())


# ------------------------------------------------------------------ watcher thread
class FarmWatcher:
    def __init__(self, farm_root: str | os.PathLike, host: str, loop: asyncio.AbstractEventLoop | None,
                 state_path: str | None = None, poll: float = POLL_SECONDS):
        self.root = Path(farm_root)
        self.host = host
        self._loop = loop
        self.state = fr.DeliveryState(state_path or fr.default_state_path())
        self.poll = poll
        self.thread: threading.Thread | None = None

    # -- loop access
    def loop(self) -> asyncio.AbstractEventLoop | None:
        try:
            em_loop = getattr(_engine().event_manager, "_event_loop", None)
        except Exception:  # noqa: BLE001
            em_loop = None
        for lp in (em_loop, self._loop):
            if lp is not None and lp.is_running() and not lp.is_closed():
                return lp
        return None

    def run_on_engine(self, coro, timeout: float = APPLY_TIMEOUT):
        lp = self.loop()
        if lp is None:
            coro.close()
            raise RuntimeError("engine event loop not running")
        return asyncio.run_coroutine_threadsafe(coro, lp).result(timeout)

    # -- thread
    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="ob-farm-watcher", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        logger.info("OB TOOLING: farm watcher on for host '%s' (%s)", self.host, self.root)
        while True:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - keep watching
                logger.warning("OB TOOLING farm watcher: %s", e)
            time.sleep(self.poll)

    def tick(self) -> None:
        if not (self.root / "queue").is_dir():
            return
        for state, job in fr.pending_deliveries(self.root, self.host, self.state.data):
            self.deliver(state, job)

    # -- one job
    def deliver(self, state: str, job: dict) -> str | None:
        meta = job.get("meta") or {}
        sid, jid = meta["submit_id"], job["id"]
        name = job.get("name") or meta.get("workflow_name") or jid
        if state == "failed":
            log = self.root / "logs" / f"{jid}.log"
            self.notify(f"Farm job failed: {name}", f"{job.get('error') or 'See the log'}\nLog: {log}")
            self.state.mark(sid, jid, "failed-notified")
            return "failed-notified"

        results = None
        for cand in (fr.local_path(job.get("farm_results")), fr.results_path(self.root, jid)):
            try:
                results = json.loads(Path(cand).read_text())
                break
            except (OSError, ValueError, TypeError):
                continue
        copy = fr.local_path(job.get("saved_copy") or (results or {}).get("saved_copy"))
        if results is None and not copy:
            ended = fr._ended_ts(job) or 0
            if time.time() - ended < RESULTS_GRACE_SECONDS:
                return None  # try again on the next tick
            self.notify(f"Farm job done: {name}", "No results file came back (older farm runner?).")
            self.state.mark(sid, jid, "no-results")
            return "no-results"

        outcome = {"status": "not_open"}
        if results is not None:
            try:
                outcome = self.run_on_engine(apply_results(meta.get("workflow_file") or "", results))
            except Exception as e:  # noqa: BLE001
                logger.warning("OB TOOLING farm watcher: couldn't fill the open graph for %s: %s", jid, e)
                outcome = {"status": "error", "error": str(e)}
        try:
            self.run_on_engine(refresh_registry(), timeout=20)  # list the saved copy
        except Exception:  # noqa: BLE001
            pass

        if outcome.get("status") == "applied":
            missing = outcome.get("missing") or []
            body = f"Results loaded into your open graph ({outcome.get('nodes')} nodes)."
            if missing:
                body += f" Not found in the graph: {', '.join(missing)}."
            logger.info("OB TOOLING: farm job %s results applied to %s", jid, outcome.get("workflow"))
            self.notify(f"Farm job done: {name}", body, copy if missing else None)
            self.state.mark(sid, jid, "applied")
            return "applied"

        why = {"not_open": "The workflow isn't open", "no_nodes": "The graph's nodes have changed"}.get(
            outcome.get("status"), "Couldn't fill the open graph")
        body = f"{why}. Open the saved copy with the results?" if copy else f"{why}, and no saved copy was made."
        self.notify(f"Farm job done: {name}", body, copy)
        self.state.mark(sid, jid, "notified")
        return "notified"

    # -- notifications (never block the watcher: run in their own thread)
    def notify(self, title: str, body: str, copy: str | None = None) -> None:
        threading.Thread(target=self._notify, args=(title, body, copy), daemon=True).start()

    def _notify(self, title: str, body: str, copy: str | None) -> None:
        label = "Open saved copy" if copy else None
        argv = fr.notify_argv(title, body, label)
        if argv is None:
            logger.info("OB TOOLING farm: %s - %s", title, body)
            return
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=3600)
        except Exception as e:  # noqa: BLE001
            logger.info("OB TOOLING farm: %s - %s (notification failed: %s)", title, body, e)
            return
        if copy and fr.action_chosen(argv, p.returncode, p.stdout, label):
            try:
                self.run_on_engine(open_copy(copy), timeout=120)
                logger.info("OB TOOLING farm: opened %s", copy)
            except Exception as e:  # noqa: BLE001
                logger.warning("OB TOOLING farm: couldn't open %s in Griptape (%s); opening its folder", copy, e)
                opener = "open" if os.uname().sysname == "Darwin" else "xdg-open"
                subprocess.Popen([opener, str(Path(copy).parent)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start(loop: asyncio.AbstractEventLoop | None = None, env: dict | None = None) -> FarmWatcher | None:
    """Start the watcher once per process, only when a farm is reachable. Never raises."""
    global _started
    try:
        if _started is not None:
            return _started
        env = os.environ if env is None else env
        if env.get("OB_FARM_WATCHER", "1") == "0":
            return None
        root = farm.find_farm_root(env)
        if root is None:
            return None
        _started = FarmWatcher(root, fr.submitter_host(env), loop)
        _started.start()
        return _started
    except Exception as e:  # noqa: BLE001
        logger.warning("OB TOOLING: farm watcher not started: %s", e)
        return None
