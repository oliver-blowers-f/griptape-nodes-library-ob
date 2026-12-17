"""Run one saved Griptape Nodes workflow headless, with inputs and node overrides from a JSON job file.

This runs inside the Griptape Nodes engine's Python (run_batch.py finds it and launches this script
once per shot and task). It does what a saved workflow's own `__main__` does, plus two things a batch
needs:

* it can set any node's parameter after the workflow is built (`set`), e.g. the Denoise node's
  output path per shot, without editing or re-saving the workflow;
* it clears the End Flow values the workflow was saved with, so a failed run can't hand back the
  previous run's output paths.

Job file (written by run_batch.py):

    {
      "workflow": "/abs/path/workflow.py",
      "project": null,                         # optional griptape-nodes-project.yml
      "inputs": {"Start Flow": {"input": {"$sequence": "/plates/sh010.####.exr", "first": 1001}}},
      "set":    {"Denoise (NAFNet)": {"output_file": "/shots/sh010/prep/denoise/v001/sh010_denoise.####.exr"}},
      "result": "/abs/path/result.json"
    }

With "stop_at": "End Flow.test_frame" only the nodes that End Flow parameter needs are run, and
"save_locked": "/path.py" then saves the workflow with those nodes locked, so running that copy keeps their
results (an agent draft's one-frame test, ob_tools/agents/draft.py).

A value written as {"$sequence": path, "first": n, "last": n} becomes a Griptape `Sequence` of the
frames on disk (for Start Flow inputs typed Sequence). {"$frame_index": path, "first": n} and
{"$frame_count": path, "first": n, "last": n} become ints (see frame_range_values). Anything else is
passed through as is.

Usage: <griptape python> gtn_run_workflow.py job.json
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import Any

_FRAME_TOKEN = re.compile(r"(#+|%0(\d+)d|@+)")
_DIGITS_BEFORE_EXT = re.compile(r"(\d+)(\.[A-Za-z0-9]+)$")


def use_system_certificates() -> bool:
    """Trust the macOS Keychain for TLS, as the desktop app does (truststore.inject_into_ssl in its
    start_app). Behind a TLS-inspecting proxy, downloads such as Griptape Cloud's hosted results
    (FLUX Video Edit) otherwise fail with CERTIFICATE_VERIFY_FAILED. Returns whether it was applied."""
    if os.environ.get("GTN_BATCH_NO_TRUSTSTORE"):
        return False
    try:
        import truststore
    except ImportError:
        return False
    truststore.inject_into_ssl()
    return True


# --------------------------------------------------------------------------- sequences (no engine)


def split_pattern(path: str) -> tuple[str, str, str, int] | None:
    """'/d/plate.####.exr' -> ('/d', 'plate.', '.exr', 4). Also takes %04d, @@@@ and a single frame."""
    directory, name = os.path.split(path)
    m = _FRAME_TOKEN.search(name)
    if m:
        token = m.group(1)
        padding = int(m.group(2)) if m.group(2) else len(token)
        return directory, name[: m.start()], name[m.end() :], padding
    m = _DIGITS_BEFORE_EXT.search(name)
    if m:  # a single frame such as plate.1001.exr stands for its whole sequence
        return directory, name[: m.start(1)], m.group(2), len(m.group(1))
    return None


def sequence_dict(path: str, first: int | None = None, last: int | None = None) -> dict[str, Any]:
    """The frames of `path` on disk as the fields of a Griptape `Sequence` (a movie is one entry)."""
    parts = split_pattern(path)
    if parts is None:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Plate not found: {path}")
        directory, name = os.path.split(path)
        return {
            "entries": [{"number": 0, "padded_number": "0", "path": path}],
            "first": 0, "last": 0, "discovered_first": 0, "discovered_last": 0,
            "padding": 0, "pattern": name, "directory": directory,
            "policy": "skip", "present_numbers": [0],
        }  # fmt: skip
    directory, prefix, suffix, padding = parts
    frame_re = re.compile(re.escape(prefix) + r"(-?\d+)" + re.escape(suffix) + r"$")
    found: dict[int, str] = {}
    try:
        names = os.listdir(directory or ".")
    except FileNotFoundError as e:
        raise FileNotFoundError(f"Plate folder not found: {directory}") from e
    for name in names:
        m = frame_re.match(name)
        if m and len(m.group(1).lstrip("-")) >= padding:
            found[int(m.group(1))] = os.path.join(directory, name)
    if not found:
        raise FileNotFoundError(f"No frames on disk for {path}")
    discovered_first, discovered_last = min(found), max(found)
    numbers = sorted(n for n in found if (first is None or n >= first) and (last is None or n <= last))
    if not numbers:
        raise FileNotFoundError(
            f"No frames of {path} in {first}-{last} (on disk: {discovered_first}-{discovered_last})"
        )
    return {
        "entries": [{"number": n, "padded_number": str(n).zfill(padding), "path": found[n]} for n in numbers],
        "first": numbers[0],
        "last": numbers[-1],
        "discovered_first": discovered_first,
        "discovered_last": discovered_last,
        "padding": padding,
        "pattern": prefix + "#" * padding + suffix,
        "directory": directory,
        "policy": "skip",
        "present_numbers": numbers,
    }


def to_jsonable(value: Any) -> Any:
    """Make End Flow outputs JSON-safe; Sequences and file artifacts keep a `path` the runner can use."""
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [to_jsonable(v) for v in value]
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    pattern, directory = getattr(value, "pattern", None), getattr(value, "directory", None)
    if isinstance(pattern, str) and pattern:
        out = {"path": os.path.join(str(directory or ""), pattern), "type": type(value).__name__}
        for attr in ("first", "last"):
            if isinstance(getattr(value, attr, None), int):
                out[attr] = getattr(value, attr)
        entries = getattr(value, "entries", None)
        if isinstance(entries, list):
            out["frames"] = len(entries)
        return out
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return to_jsonable(dump(mode="json"))
        except Exception:  # noqa: BLE001
            pass
    for attr in ("location", "path", "value"):
        inner = getattr(value, attr, None)
        if isinstance(inner, str | os.PathLike):
            return {"path": os.fspath(inner), "type": type(value).__name__}
    return repr(value)


# --------------------------------------------------------------------------- engine side


def frame_range_values(value: dict[str, Any]) -> int | None:
    """{"$frame_index": plate, "first": n} -> position of frame n among the plate's frames on disk (0 if no n);
    {"$frame_count": plate, "first": n, "last": m} -> number of frames in n-m (0, meaning all, if no range).

    For nodes such as Denoise (NAFNet) that rescan the plate on disk and take a start index and a frame
    count rather than the Sequence's own entries."""
    first, last = value.get("first"), value.get("last")
    if "$frame_index" in value:
        if first is None:
            return 0
        seq = sequence_dict(value["$frame_index"])
        return sorted(e["number"] for e in seq["entries"]).index(
            sequence_dict(value["$frame_index"], first, None)["first"]
        )
    if "$frame_count" in value:
        if first is None and last is None:
            return 0
        return len(sequence_dict(value["$frame_count"], first, last)["entries"])
    return None


def _decode(value: Any) -> Any:
    if isinstance(value, dict) and ("$frame_index" in value or "$frame_count" in value):
        return frame_range_values(value)
    if isinstance(value, dict) and "$sequence" in value:
        from griptape_nodes.common.sequences.models import Sequence

        return Sequence(**sequence_dict(value["$sequence"], value.get("first"), value.get("last")))
    return value


class _ErrorLog(logging.Handler):
    """The node errors logged during the run, for failures whose End Flow carries no details."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage().strip()
        except Exception:  # noqa: BLE001 - never let logging break the run
            return
        if msg and msg not in self.messages:
            self.messages.append(msg)


def _details(details: Any, errors: _ErrorLog, keep: int = 3) -> str:
    """End Flow's result_details, or the run's first node errors when it has none."""
    text = str(details or "").strip()
    if text and "No details supplied" not in text:
        return text
    if errors.messages:
        return " | ".join(m[:600] for m in errors.messages[:keep])
    return text or "failed"


async def _run(job: dict[str, Any]) -> dict[str, Any]:
    from griptape_nodes.bootstrap.workflow_executors.local_workflow_executor import LocalWorkflowExecutor
    from griptape_nodes.exe_types.node_types import EndNode
    from griptape_nodes.retained_mode.events.parameter_events import SetParameterValueRequest
    from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

    workflow_path = str(Path(job["workflow"]).resolve())
    spec = importlib.util.spec_from_file_location("gtn_batch_workflow", workflow_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Can't import workflow {workflow_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "build_workflow"):
        raise RuntimeError(f"{workflow_path} has no build_workflow(); save it again from Griptape Nodes.")

    project = job.get("project")
    executor = LocalWorkflowExecutor(
        project_file_path=Path(project) if project else None,
        skip_library_loading=True,
        workflows_to_register=[workflow_path],
    )
    flow_input = {node: {p: _decode(v) for p, v in params.items()} for node, params in job.get("inputs", {}).items()}

    async with executor:
        GriptapeNodes.ContextManager().push_workflow(file_path=workflow_path)
        await module.build_workflow()

        for node_name, params in job.get("set", {}).items():
            for param, value in params.items():
                result = await GriptapeNodes.ahandle_request(
                    SetParameterValueRequest(parameter_name=param, node_name=node_name, value=_decode(value))
                )
                if result.failed():
                    raise RuntimeError(
                        f"Couldn't set {node_name}.{param} = {value!r}: {getattr(result, 'result_details', result)}"
                    )

        # Forget the outputs the workflow was saved with (they point at the last interactive run).
        flow = GriptapeNodes.ContextManager().get_current_flow()
        for node in flow.nodes.values():
            if isinstance(node, EndNode):
                for param in list(node.parameter_output_values):
                    if param not in ("exec_in",):
                        node.parameter_output_values.pop(param, None)
                for param in list(node.parameter_values):
                    if param not in ("exec_in",):
                        node.parameter_values.pop(param, None)

        if job.get("stop_at"):
            return await _run_to(executor, flow, flow_input, job["stop_at"], job.get("save_locked"))
        for params in flow_input.values():
            # LTX Shot Edit and HDR are billed by these: batch/cloud_cost.py reads the lines, one per clip
            for seconds in str(params.get("clip_seconds") or "").replace(",", " ").split():
                logging.getLogger("gtn_batch").info("clip_seconds=%s", seconds)
            if str(params.get("clip_size") or "").strip():
                logging.getLogger("gtn_batch").info("clip_size=%s", params["clip_size"])
        try:
            await executor.arun(flow_input=flow_input)
        finally:
            job["_salvaged"] = await salvage(_all_nodes(), Path(workflow_path).parent / "salvaged")
        if job.get("farm"):
            # Farm job: keep every node's outputs and a filled-in copy for the machine that sent it.
            try:
                job["_farm_return"] = await _farm_return(job, workflow_path)
            except Exception as e:  # noqa: BLE001 - the run itself succeeded; report, don't fail it
                logging.getLogger("gtn_batch").exception("farm results not written")
                job["_farm_return"] = {"farm_results_error": f"{type(e).__name__}: {e}"}
        return executor.output or {}


async def salvage(nodes: list[Any], folder: Path) -> list[str]:
    """Download again what was generated (and paid for) by nodes that failed after it. Reading a finished generation is
    free. Returns the saved files; whatever goes wrong here is only logged."""
    log, saved = logging.getLogger("gtn_batch"), []
    for node in nodes:
        out = dict(getattr(node, "parameter_output_values", {}) or {})
        gen = out.get("generation_id") or (getattr(node, "parameter_values", {}) or {}).get("generation_id")
        if out.get("was_successful") is not False or not gen or not hasattr(node, "_hosted_artifacts"):
            continue
        try:
            for a in await node._hosted_artifacts(str(gen)):  # noqa: SLF001 - the library has no public call for it
                ext = {"archive": ".zip", "video": ".mp4", "image": ".png", "audio": ".wav"}.get(str(a.kind), ".bin")
                headers, follow = node._artifact_request(a)  # noqa: SLF001
                target = folder / f"{gen}_{a.index}{ext}"
                folder.mkdir(parents=True, exist_ok=True)
                await node._download_into_place(a.url, target, headers=headers, follow_redirects=follow)  # noqa: SLF001
                if target.stat().st_size:
                    saved.append(str(target))
                    log.info("Salvaged %s (%d bytes) of generation %s", target, target.stat().st_size, gen)
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't download generation %s again: %s", gen, type(e).__name__)
    return saved


async def _run_to(executor: Any, flow: Any, flow_input: dict, stop_at: str, save_locked: str | None) -> dict[str, Any]:
    """Run only what `stop_at` ("<End Flow node>.<parameter>") needs, then save a copy with those nodes locked."""
    from griptape_nodes.exe_types.node_types import StartNode
    from griptape_nodes.retained_mode.events.connection_events import ListConnectionsForNodeRequest
    from griptape_nodes.retained_mode.events.execution_events import ResolveNodeRequest
    from griptape_nodes.retained_mode.events.node_events import SetLockNodeStateRequest
    from griptape_nodes.retained_mode.events.workflow_events import SaveWorkflowRequest
    from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

    async def ask(request: Any) -> Any:
        result = await GriptapeNodes.ahandle_request(request)
        if result.failed():
            raise RuntimeError(f"{type(request).__name__}: {getattr(result, 'result_details', result)}")
        return result

    end, _, param = stop_at.rpartition(".")
    incoming = {c.target_parameter_name: c for c in (await ask(ListConnectionsForNodeRequest(node_name=end))).incoming_connections}
    if param not in incoming:
        raise RuntimeError(f"Nothing is connected to {stop_at}.")
    source, source_param = incoming[param].source_node_name, incoming[param].source_parameter_name
    await executor._set_input_for_flow(flow.name, flow_input)  # noqa: SLF001 - what arun does first
    await ask(ResolveNodeRequest(node_name=source))
    by_name = {n.name: n for n in _all_nodes()}

    needed, todo = set(), [source]
    while todo:
        name = todo.pop()
        if name in needed or isinstance(by_name.get(name), StartNode):
            continue
        needed.add(name)
        for c in (await ask(ListConnectionsForNodeRequest(node_name=name))).incoming_connections:
            kind = by_name[c.source_node_name].get_parameter_by_name(c.source_parameter_name)
            if kind is None or kind.output_type != "parametercontroltype":
                todo.append(c.source_node_name)
    for name in sorted(needed):
        if by_name[name].parameter_output_values.get("was_successful") is False:
            details = by_name[name].parameter_output_values.get("result_details")
            return {end: {"was_successful": False, "result_details": f"{name}: {details}"}}
    value = by_name[source].parameter_output_values.get(source_param)
    if not value:
        return {end: {"was_successful": False, "result_details": f"{source} made no {source_param}"}}
    if save_locked:
        for name in sorted(needed):
            await ask(SetLockNodeStateRequest(node_name=name, lock=True))
        target = Path(save_locked)
        written = Path((await ask(SaveWorkflowRequest(file_name=target.stem))).file_path)
        if written.resolve() != target.resolve():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(written), target)
    return {end: {param: value, "was_successful": True}}


def _all_nodes() -> list[Any]:
    from griptape_nodes.exe_types.node_types import BaseNode
    from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

    engine = GriptapeNodes()
    runtime = engine.current_workflow_or_none() if hasattr(engine, "current_workflow_or_none") else None
    if runtime is not None:
        return list(runtime.objects.get_filtered_subset(type=BaseNode).values())
    return list(GriptapeNodes.ObjectManager().get_filtered_subset(type=BaseNode).values())


def _node_outputs(node: Any) -> dict[str, Any]:
    outputs = {}
    for pname, value in dict(getattr(node, "parameter_output_values", {}) or {}).items():
        param = node.get_parameter_by_name(pname)
        type_name = (getattr(param, "output_type", None) or getattr(param, "type", None)) if param else None
        outputs[pname] = (value, type_name)
    return outputs


async def _farm_return(job: dict[str, Any], workflow_path: str) -> dict[str, Any]:
    """Write <farm>/results/<job>.json (every node's output values, encoded with the engine's codec) and
    save <stem>_farm_<job>.py, the workflow with those values, where its submitter will find it."""
    repo = str(Path(__file__).resolve().parents[1])
    if repo not in sys.path:
        sys.path.insert(0, repo)
    from ob_tools.publishers import farm_results as fr
    from griptape_nodes.retained_mode.events.workflow_events import SaveWorkflowRequest
    from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
    from griptape_nodes.serialization.values import Unencodable, try_encode

    log = logging.getLogger("gtn_batch")
    farm = job["farm"]
    meta = farm.get("meta") or {}
    job_id = farm.get("job_id") or "job"

    def encode(value: Any) -> tuple[bool, Any]:
        r = try_encode(value)
        return (False, r.reason) if isinstance(r, Unencodable) else (True, r)

    nodes = [{"name": n.name, "type": type(n).__name__, "state": getattr(getattr(n, "state", None), "name", None),
              "outputs": _node_outputs(n)} for n in _all_nodes()]
    nodes_doc = fr.serialise_nodes(nodes, encode, to_jsonable)

    pairs = [tuple(p) for p in farm.get("path_map") or []]  # studio path -> this worker's (Mac GPU worker)

    def here(path: str) -> str:
        for a, b in pairs:
            if path == a or path.startswith(a + "/"):
                return b + path[len(a):]
        return path

    saved_copy, copy_error = None, None
    target_studio = fr.saved_copy_path(meta.get("workflow_file") or job["workflow"], job_id, meta.get("submitter_host"))
    target = here(target_studio)
    try:
        name = meta.get("workflow_name") or Path(workflow_path).stem
        result = await GriptapeNodes.ahandle_request(
            SaveWorkflowRequest(file_name=Path(target).stem, display_name=f"{name} (farm {job_id})")
        )
        if result.failed():
            raise RuntimeError(getattr(result, "result_details", "save failed"))
        written = Path(result.file_path)
        if written.resolve() != Path(target).resolve():
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(written), target)
        saved_copy = target_studio
        log.info("Saved the workflow with its results as %s", target)
    except Exception as e:  # noqa: BLE001
        copy_error = f"{type(e).__name__}: {e}"
        log.warning("Couldn't save the filled-in workflow copy: %s", copy_error)

    path = fr.results_path(farm.get("root") or "/mnt/studio/_farm", job_id)
    fr.write_json(path, fr.results_doc(job_id, meta, job["workflow"], nodes_doc, saved_copy, copy_error))
    log.info("Wrote farm results %s (%d nodes)", path, len(nodes_doc))
    out = {"farm_results": path, "saved_copy": saved_copy}
    if copy_error:
        out["saved_copy_error"] = copy_error
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    job = json.loads(Path(argv[1]).read_text())
    # A batch/farm run is not a desktop: OB TOOLING must not start its farm-results watcher here.
    os.environ["OB_FARM_WATCHER"] = "0"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if use_system_certificates():
        logging.getLogger("gtn_batch").info("TLS: using the macOS system certificate store (truststore)")
    errors = _ErrorLog()
    logging.getLogger().addHandler(errors)
    started = time.time()
    record: dict[str, Any] = {"ok": False, "workflow": job.get("workflow"), "started": started}
    try:
        output = asyncio.run(_run(job))
        record["output"] = to_jsonable(output)
        failed = [
            f"{node}: {_details(values.get('result_details'), errors)}"
            for node, values in output.items()
            if isinstance(values, dict) and values.get("was_successful") is False
        ]
        record["ok"] = not failed
        if failed:
            record["error"] = "; ".join(str(f) for f in failed)
        record.update({k: v for k, v in (job.get("_farm_return") or {}).items() if v})
    except BaseException as e:  # noqa: BLE001 - report every failure to the runner
        record["error"] = f"{type(e).__name__}: {e}"
        record["traceback"] = traceback.format_exc()
        traceback.print_exc()
    if job.get("_salvaged") and not record["ok"]:
        record["salvaged"] = job["_salvaged"]
        record["error"] = f"{record.get('error')} | The paid results were downloaded again and are safe: {', '.join(job['_salvaged'])}"
    record["seconds"] = round(time.time() - started, 1)
    result_path = job.get("result")
    if result_path:
        Path(result_path).write_text(json.dumps(record, indent=2, default=str))
    print("GTN_BATCH_RESULT " + json.dumps({"ok": record["ok"], "error": record.get("error")}))
    sys.stdout.flush()
    # The engine can leave worker threads behind; don't let them keep the process alive.
    os._exit(0 if record["ok"] else 1)


if __name__ == "__main__":
    main(sys.argv)
