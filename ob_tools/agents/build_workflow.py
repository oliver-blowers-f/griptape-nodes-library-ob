"""The Artist agent's workflow builder: Griptape's own sidebar agent, headless, on the studio's local Qwen.

    build_order(order, root)   order -> {"status": "done"|"gave_up", ...}; agent.run_order calls it for build_task orders

It starts a separate engine process (this file, run as a script) with its own config folder and no API keys, opens
an empty workflow and gives the sidebar agent the order, the cs-studio-workflow-builder skill and the studio's own
workflows as examples. The saved draft is checked (draft.check); what is wrong goes back to the agent, up to ROUNDS
times. Result, in the shot's work folder:

    workflows/<task>-draft-v###.py   the draft (open it in Griptape to look at it)
    workflows/<task>-draft-v###.md   its graph, paid nodes, estimated cost and the agent's notes
    build/<time>/                    the engine's own files and the whole conversation

and <show>/supervisor/jobs/<shot>_<draft>.json, the job for the whole shot. Nothing can be billed while building: the engine
has no key, and every request to run a node is refused. The finished job is queued when every paid node has a price and the total
fits the spend caps; if not, the result says what it needs and budget.py asks for it in Flow. Needs no desktop app and no Griptape licence session.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

from ob_tools.agents import draft, memory, roles  # noqa: E402

ROUNDS = 5  # the first build, then repairs or fresh starts after an error
TOOL_RETRIES = 6  # the engine allows one wrong call in a row, which is too few for a local model
TIMEOUT = 2400
SKILL = REPO / ".agents" / "skills" / "cs-studio-workflow-builder"
EXAMPLES = ("cleanup-workflow-v003.py", "replace-look-workflow-v001.py", "replace-workflow-v001.py", "comp-workflow-v001.py")
LIBRARIES = ("griptape-nodes-library-standard", "griptape-nodes-library-openexr", "griptape-nodes-library-opencolorio")
# On top of what Griptape itself asks about (running nodes, closing workflows): files and other workflows.
ASK_FIRST = ("SaveWorkflowRequest", "RegisterSandboxNodeFromSourceRequest", "OpenWorkflowRequest", "SetWorkflowContextRequest")


# ------------------------------------------------------------------ paused switch
def _settings(root: Path) -> Path:
    return Path(root) / "_agents" / "artist.json"


def paused(root: Path) -> bool:
    """The Artist agent takes orders by itself only when _agents/artist.json says {"paused": false}."""
    try:
        return json.loads(_settings(root).read_text()).get("paused") is not False
    except (OSError, ValueError, AttributeError):
        return True


def set_paused(root: Path, value: bool) -> None:
    path = _settings(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"paused": value, "when": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=2))


# ------------------------------------------------------------------ what the agent is told
def plate_length(pattern: str) -> str:
    """"The plate has 10 frames (1001-1010)." from what is on disk, or "" if it can't be seen."""
    path = Path(pattern or "/nowhere")
    stem, hashes = path.name.split("#", 1)[0], path.name.count("#")
    frames = sorted(int(m[1]) for p in path.parent.glob(f"{stem}*{path.suffix}") if (m := re.search(r"(\d+)\.\w+$", p.name))) if hashes else []
    return f"The plate has {len(frames)} frames ({frames[0]}-{frames[-1]})." if frames else ""


def length_rule(body: dict[str, Any]) -> str:
    plate = plate_length(body.get("plate") or "")
    return f"{plate} The finished shot needs {body['frames']} frames.".strip() if body.get("frames") else plate


def before_rule(body: dict[str, Any]) -> str:
    """What was done to the picture before it gets here."""
    done = [t for t in body.get("plan_tasks") or [] if t not in ("denoise", "lens_distortion")]
    return (f"Start Flow.plate is the picture after {', '.join(draft.flow_name(t) for t in done)}: that work is finished, so keep it and don't "
            "do it again.\n" if done else "Start Flow.plate is the approved result of the task before this one: keep what it did.\n"
            if body.get("follows") else "")


def after_rule(body: dict[str, Any]) -> str:
    """What Compositing adds later, so that the workflow leaves it out."""
    kind = (body.get("then_comp") or {}).get("kind")
    if not kind:
        return ""
    return ("Leave out HDR, film grain and any paid upscaling: Compositing adds them once this picture is approved.\n" if kind == "generate" else
            "Leave out film grain and lens distortion: Compositing puts both back once this picture is approved.\n")


def plain(notes: str, longest: int = 900) -> str:
    """The end of the agent's notes, which is its summary, short enough for a note in Flow."""
    notes = notes.strip()
    return notes if len(notes) <= longest else "... " + notes[-longest:].split(" ", 1)[-1]


def price_question(unpriced: list[str]) -> str:
    return (f"I have no price for {', '.join(unpriced)}, so I can't check the cost and didn't start it. What does one run of that cost (for example $0.50)? "
            "Or tell me to use another model.")


def prompt(body: dict[str, Any]) -> str:
    refs = "\n".join(f"- {r.get('mention')}: {r.get('use') or 'reference'} (its path arrives in Start Flow.reference)"
                     for r in body.get("references") or [])
    answers = "\n".join(f"- {a['question']} -> {a['answer']}" for a in body.get("answers") or [])
    size = body.get("delivery") or {}
    return f"""Build one Griptape workflow in the open, empty workflow. Read the skill cs-studio-workflow-builder first and
follow its contract. The studio's own workflows are examples, and the only files you need to read:
{chr(10).join(f"- {SKILL.name}/references/{Path(n).stem}.md" for n in EXAMPLES)}
Other paths, such as /config, don't exist for your file tools. Look nodes up with the engine's own requests.

Work order for shot {body.get('shot')}, task '{body.get('task')}':
{body.get('summary', '')}

References:
{refs or '- none'}
Answers from the supervisor:
{answers or '- none'}
Delivery size: {size.get('width', 'the plate width')} x {size.get('height', 'the plate height')}.
{before_rule(body)}{length_rule(body)} Video is billed by the second: pick the shortest length the model offers that covers it. Extra frames
at the end are cut off by the studio afterwards, so never speed the picture up or squeeze it to fit.
{after_rule(body)}The planner's idea of the steps (a suggestion, the node names are not real): {json.dumps((body.get('workflow_spec') or {}).get('nodes') or [])}

The contract, checked by a script afterwards:
- Start Flow (StartFlow) has text parameters plate, output_file, shot, task_description{', reference' if refs else ''}. Add each with a
  tooltip and a default value of one space or some text; they are outputs of Start Flow. EXR sequences are #### patterns, with one # for
  each digit of the frame number: often more than four, so never look for exactly four.
- End Flow (EndFlow) has text parameters test_frame and output_path; they are inputs of End Flow.
- test_frame is one finished EXR frame at the delivery size, made WITHOUT any video generation: usually the still that the
  video is then generated from.
- output_path is the finished shot as an EXR #### pattern, built from that same still.
- Start Flow.output_file goes to every node that writes those EXRs.
- A MovToEXR that writes a generated picture or video has color_mode "inverse display/view", display "sRGB - Display" and view
  "ACES 2.0 - SDR 100 nits (Rec.709)", so the EXRs look like what the model made.
- Connect exec_out to exec_in from Start Flow through every working node to End Flow.
- Write real, specific prompts and settings into the generation nodes; choose the model, size and length on purpose.
- No loose nodes and no display-only nodes.
- Never hand in something that only looks like the brief, such as one frozen frame for a static shot: what moves in the plate
  keeps moving. If no node can do the step, say which one is missing.

Do not run anything and do not save: the studio saves and checks the workflow when you stop. If a step can't be done with
the nodes that exist, build what you can and say exactly what is missing. Finish with a short plain summary: the steps, why
you chose each paid node, and what you are unsure about."""


def again(body_prompt: str, why: str) -> str:
    return (f"An earlier attempt at this stopped with an error ({why[:300]}). The open workflow may already hold part of it: "
            f"look at what is there first, then finish it.\n\n{body_prompt}")


def repair(problems: list[str]) -> str:
    return ("The check found these problems in the open workflow. Fix each one in the graph now, then stop:\n"
            + "\n".join(f"- {p}" for p in problems))


def decide(calls: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Answer the engine's approval questions: nothing runs, and no file is touched, while building."""
    return [(c["tool_call_id"], "deny") for c in calls]


# ------------------------------------------------------------------ the engine process
def engine_env(build: Path, env: dict[str, str] | None = None) -> dict[str, str]:
    """This machine's environment without any credential, and with the engine's own config and data folders."""
    env = dict(os.environ if env is None else env)
    env = {k: v for k, v in env.items() if not any(w in k.upper() for w in ("KEY", "TOKEN", "SECRET", "PASSWORD"))}
    env.update(GT_CLOUD_API_KEY="", XDG_CONFIG_HOME=str(build / "conf"), XDG_DATA_HOME=str(build / "data"), OB_FARM_WATCHER="0")
    return env


def library_files(root: Path) -> list[str]:
    import socket  # noqa: PLC0415

    found = []
    folders = [Path(os.environ.get("GTN_WORKSPACE") or "/nowhere"), root / "work" / socket.gethostname() / "griptape",
               root / "_farm" / "griptape"]
    for name in LIBRARIES:
        for f in folders:
            hit = next((p for n in ("griptape_nodes_library.json", "griptape-nodes-library.json")
                        if (p := f / "libraries" / name / n).is_file()), None)
            if hit:
                found.append(str(hit))
                break
    return [*found, str(REPO / "griptape-nodes-library.json")]


def prepare(build: Path, root: Path) -> None:
    """The engine's config, and a workspace holding the skill with the studio's workflows as readable examples."""
    conf = build / "conf" / "griptape_nodes"
    conf.mkdir(parents=True)
    (build / "data").mkdir()
    skill = build / "ws" / ".agents" / "skills" / SKILL.name
    skill.parent.mkdir(parents=True)
    shutil.copytree(SKILL, skill)
    (skill / "references").mkdir(exist_ok=True)
    for name in EXAMPLES:
        src = REPO / "workflows" / name
        if src.is_file():
            (skill / "references" / f"{src.stem}.md").write_text(f"# {src.stem}\n\n{draft.describe(draft.read(src))}\n")
    (conf / "griptape_nodes_config.json").write_text(json.dumps({
        "workspace_directory": str(build / "ws"), "storage_backend": "local",
        "app_events": {"on_app_initialization_complete": {"libraries_to_download": [], "libraries_to_register": library_files(root)}},
    }, indent=1))


def run_engine(job: dict[str, Any]) -> dict[str, Any]:
    build = Path(job["build"])
    job_path, result = build / "job.json", build / "result.json"
    job_path.write_text(json.dumps(job, indent=2))
    with (build / "engine.log").open("w") as log:
        try:
            subprocess.run([sys.executable, str(Path(__file__).resolve()), str(job_path)], cwd=str(build / "ws"), env=engine_env(build),
                           stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            return {"ok": False, "problems": [f"the agent didn't finish in {TIMEOUT // 60} minutes"]}
    if not result.is_file():
        return {"ok": False, "problems": [f"the engine stopped early, see {build / 'engine.log'}"]}
    return json.loads(result.read_text())


async def _engine(job: dict[str, Any]) -> dict[str, Any]:
    import functools  # noqa: PLC0415
    import inspect  # noqa: PLC0415

    from griptape_nodes.agents.pydantic_ai import mcp_servers, skills
    from griptape_nodes.bootstrap.workflow_executors.local_workflow_executor import LocalWorkflowExecutor
    from griptape_nodes.node_library.library_registry import LibraryRegistry
    from griptape_nodes.retained_mode.events import agent_events as A
    from griptape_nodes.retained_mode.events.context_events import OpenWorkflowRequest
    from griptape_nodes.retained_mode.events.flow_events import AutoLayoutFlowRequest
    from griptape_nodes.retained_mode.events.workflow_events import SaveWorkflowRequest
    from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

    mcp_servers.DEFAULT_TOOL_MAX_RETRIES = TOOL_RETRIES
    skills.FileSystem = functools.partial(skills.FileSystem, max_retries=TOOL_RETRIES)
    mcp_servers.GTN_APPROVAL_REQUIRED_REQUESTS |= set(ASK_FIRST)
    rec: dict[str, Any] = {"ok": False, "problems": ["nothing was built"], "rounds": [], "refused": [], "paid": {}, "notes": ""}

    def is_paid(graph: draft.Graph) -> dict[str, bool]:
        """Node types whose code calls a paid service. One that can't be read counts as paid."""
        out = {}
        for n in graph.nodes.values():
            try:
                cls = LibraryRegistry.get_library(n.library).get_node_class(n.type)
                code = inspect.getsource(sys.modules[cls.__module__])
                out[n.type] = any(c.__name__ == "GriptapeProxyNode" for c in cls.__mro__) or bool(
                    re.search(r"GT_CLOUD_API_KEY|GriptapeCloud\w*Driver|cloud\.griptape", code))
            except Exception:  # noqa: BLE001
                out[n.type] = True
        return out

    async with LocalWorkflowExecutor():
        made = await GriptapeNodes.ahandle_request(A.CreateAgentProviderRequest(provider=A.CreateProviderPayload(
            name="studio-qwen", type="ollama", model=job["model"], base_url=job["ollama"])))
        if made.failed():
            return {**rec, "problems": [f"Qwen couldn't be set up: {made.result_details}"]}
        await GriptapeNodes.ahandle_request(OpenWorkflowRequest(create_flow=True))
        wf = GriptapeNodes.get_instance().open_workflows.all_open()[0]
        thread, text = None, job["prompt"]
        for _ in range(ROUNDS):
            r = await wf.ahandle_request(A.RunAgentRequest(input=text, url_artifacts=[], thread_id=thread, provider_name="studio-qwen"))
            while not r.failed() and r.output.get("pending_approvals"):
                calls = r.output["pending_approvals"]
                rec["refused"] += [c["tool_name"] for c in calls]
                r = await wf.ahandle_request(A.ResolveToolApprovalsRequest(thread_id=r.thread_id, decisions=[
                    A.ToolApprovalDecision(i, d) for i, d in decide(calls)]))
            if r.failed():
                rec["problems"] = [f"the sidebar agent failed: {r.result_details}"]
                rec["rounds"].append({"problems": rec["problems"], "notes": ""})
                thread, text = None, again(job["prompt"], str(r.result_details))
                continue
            thread, rec["notes"] = r.thread_id, r.output.get("text", "")
            await wf.ahandle_request(AutoLayoutFlowRequest())
            saved = await wf.ahandle_request(SaveWorkflowRequest(file_name="draft"))
            if saved.failed():
                rec["problems"] = [f"the workflow couldn't be saved: {saved.result_details}"]
            else:
                graph = draft.read(Path(saved.file_path))
                rec["paid"] = is_paid(graph)
                rec["problems"] = draft.check(graph, rec["paid"])
                Path(job["save_to"]).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(saved.file_path, job["save_to"])
            rec["rounds"].append({"problems": rec["problems"], "notes": rec["notes"]})
            rec["ok"] = not rec["problems"]
            if rec["ok"]:
                break
            text = repair(rec["problems"])
    return rec


# ------------------------------------------------------------------ one order
def _cost_lines(title: str, est: dict[str, Any]) -> list[str]:
    lines = [f"**{title}:** about ${est['usd']:.2f}" + (f", plus {', '.join(est['unknown'])} (price not known)" if est["unknown"] else "")]
    return lines + [f"- {i['node']} ({i['type']}{', ' + str(i['model']) if i['model'] else ''}): "
                    + (f"${i['usd']:.2f}" if i["usd"] is not None else "price not known") for i in est["items"]]


def report(body: dict[str, Any], wf: Path, g: draft.Graph, got: dict[str, Any], spec: Path | None) -> str:
    still, video = draft.estimate(g, got["paid"], test=True), draft.estimate(g, got["paid"])
    lines = [f"# {wf.stem} for {body['shot']}", "", "Built by the Artist agent.", "", *_cost_lines("Still", still), "", *_cost_lines("The rest of the shot", video), ""]
    if got["problems"]:
        lines += ["## Still wrong", "", *(f"- {p}" for p in got["problems"]), ""]
    if spec:
        lines += [f"Job for the whole shot: {spec}", ""]
    return "\n".join([*lines, "## Graph", "", draft.describe(g, longest=4000), "", "## The agent's notes", "", got.get("notes") or "(none)", ""])


def build_order(order: dict[str, Any], root: Path, engine: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
                submit: Callable | None = None, queue: bool = True) -> dict[str, Any]:
    """Build the draft and queue the whole shot. With `queue` off (a revision's plan) the job is only prepared."""
    body, root = order["body"], Path(root)
    cfg = roles.load("artist", root)
    work = Path(body["work_dir"])
    wf = draft.next_draft(work, body["task"])
    build = work / "build" / f"{time.strftime('%Y%m%dT%H%M%S')}_{order['id'][-6:]}"
    if body.get("promoted"):
        return promoted_order(order, root, wf, submit, queue)
    if engine is None:
        prepare(build, root)
        engine = run_engine
    got = engine({"build": str(build), "save_to": str(wf), "prompt": memory.for_prompt(root, body) + prompt(body), "model": cfg.model, "ollama": f"{cfg.host}/v1"})
    if not wf.is_file():
        return {"status": "gave_up", "reason": "; ".join(got.get("problems") or ["no draft was saved"]), "tried": got.get("notes") or "",
                "best_attempt": "", "next_idea": f"See {build}"}
    g = draft.read(wf)
    note = wf.with_suffix(".md")
    if not got["ok"]:
        note.write_text(report(body, wf, g, got, None))
        return {"status": "gave_up", "reason": "the draft still has problems: " + "; ".join(got["problems"]), "tried": got.get("notes") or "",
                "best_attempt": str(wf), "next_idea": f"Open the draft in Griptape, or see {note}"}
    return _finish(body, wf, g, got["paid"], {}, f"First version, made with a new workflow the Artist agent built ({wf.name}).", submit, queue,
                   lambda spec_path: note.write_text(report(body, wf, g, got, spec_path)), [str(wf), str(note)], got.get("notes") or "")


def promoted_order(order: dict[str, Any], root: Path, wf: Path, submit: Callable | None = None, queue: bool = True,
                   ask: Callable | None = None) -> dict[str, Any]:
    """A promoted workflow on this shot: the graph stays, only its prompts are written again."""
    from . import promote, revise  # noqa: PLC0415 - they use this module

    body, ready = order["body"], order["body"]["promoted"]
    wf.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ready["workflow"], wf)
    g = draft.read(wf)
    if ask is None:
        folder = wf.parent.parent / "build" / f"{time.strftime('%Y%m%dT%H%M%S')}_{order['id'][-6:]}"
        folder.mkdir(parents=True, exist_ok=True)
        numbers = revise.frame_numbers(body["plate"]) if body.get("plate") else []
        seen = []
        for number, img in revise._view(body["plate"], {numbers[0], numbers[-1]}) if numbers else ():  # noqa: SLF001
            img.thumbnail((1280, 1280))
            img.save(folder / f"plate_{number}.jpg", quality=90)
            seen.append(folder / f"plate_{number}.jpg")
        cfg = roles.load("artist", root)
        ask = lambda text, fields: revise._qwen(cfg, memory.for_prompt(root, body) + text, seen, fields)  # noqa: E731, SLF001
    set_ = promote.write_prompts(body, g, ready.get("set") or {}, ask)
    paid = {n.type: draft.price(n) is not None for n in g.nodes.values()}
    if not any(paid.values()) and ready.get("estimate_usd"):
        raise ValueError("the promoted workflow's paid steps have no price any more")
    return _finish(body, wf, g, paid, set_, f"Made with the studio's promoted workflow '{ready['name']}' (from {ready.get('from')}) and new prompts for this shot.",
                   submit, queue, lambda _: None, [str(wf), ""])


def _finish(body: dict[str, Any], wf: Path, g: draft.Graph, paid: dict[str, bool], set_: dict[str, Any], remark: str, submit: Callable | None,  # noqa: PLR0913
            queue: bool, write_note: Callable[[Path], Any], outputs: list[str], notes: str = "") -> dict[str, Any]:
    """The job for the whole shot: queued when it has a price and fits, otherwise the result says what it waits for."""
    spec = draft.gate_spec(body, wf, g, brief=body.get("summary") or "", paid=paid)
    one, rest = (draft.estimate(g, paid, test=t)["usd"] for t in (True, False))
    jobs = Path(body["show_dir"]) / "supervisor" / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    spec_path = jobs / f"{body['shot']}_{wf.stem}.json"
    out = {"status": "done", "outputs": [*outputs, str(spec_path)], "cost_usd": round(one + rest, 2)}
    if not queue:
        spec_path.write_text(json.dumps(spec, indent=2))
        write_note(spec_path)
        return {**out, "summary": f"Draft {wf.name} built and checked, not run."}
    spec = draft.straight_through(spec, (one, rest))
    task = spec["tasks"][-1]
    task["remark"] = remark
    if set_:
        task["entry"]["set"] = set_
        task["revise"] = {"fix": "reprompt", "set": set_}
    own_code = [n.name for n in g.nodes.values() if "python" in n.type.lower()]
    if not body.get("promoted") and not task.get("unpriced") and not one + rest:
        task["paid"] = False  # nothing in it costs money, so it needs no budget
    if body.get("then_comp"):
        task["then_comp"] = body["then_comp"]
    if body.get("frames"):
        task["entry"]["frames"] = int(body["frames"])
    spec_path.write_text(json.dumps(spec, indent=2))
    write_note(spec_path)
    from . import revise  # noqa: PLC0415 - revise uses this module

    if unpriced := task.get("unpriced"):
        return {**out, "ask_price": {"spec": spec, "usd": round(one + rest, 2)}, "reason": f"The workflow for {body['shot']} is built. {price_question(unpriced)}"}
    if own_code or body.get("ask_first"):  # a person reads it first: code nobody checked, or a shot that was sent back
        code = f" It runs code the agent wrote itself ({', '.join(own_code)}); read that in the draft first." if own_code else ""
        return {**out, "ask_go": {"spec": spec, "usd": round(one + rest, 2)},
                "reason": f"The new workflow for {body['shot']} is built and checked, not run ({wf.name}).{code}\n\n{plain(notes)}".strip()}
    if why := revise.over_budget(Path(body["show_dir"]), body["shot"], body["task"], one + rest):
        return {**out, "needs_budget": [{"label": f"Make {draft.flow_name(body['task'])}", "usd": round(one + rest, 2)}], "spec": spec,
                "reason": f"The workflow for {body['shot']} is built and checked, but {why}."}
    return {**out, "summary": f"Draft {wf.name} built, checked and queued for the whole shot: about ${one + rest:.2f}.",
            "farmq": (submit or revise._submit)(spec, spec_path)}  # noqa: SLF001


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--submit":
        from ob_tools.agents.supervise import farmq_command  # noqa: PLC0415

        path = Path(argv[1])
        spec = json.loads(path.read_text())
        return subprocess.run(farmq_command(path, spec, name=path.stem)).returncode
    if len(argv) != 1:
        print(__doc__)
        return 2
    import asyncio  # noqa: PLC0415

    job = json.loads(Path(argv[0]).read_text())
    try:
        rec = asyncio.run(_engine(job))
    except Exception as e:  # noqa: BLE001
        import traceback  # noqa: PLC0415

        traceback.print_exc()
        rec = {"ok": False, "problems": [f"{type(e).__name__}: {e}"], "paid": {}, "refused": [], "notes": ""}
    Path(job["build"], "result.json").write_text(json.dumps(rec, indent=2, default=str))
    sys.stdout.flush()
    os._exit(0)  # the engine leaves threads behind


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
