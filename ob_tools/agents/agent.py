"""Build and run one agent for one work order.

    run_order("artist", order)  ->  the finished order (also moved to done/ in the inbox)

The model is a local Qwen served by Ollama (roles.RoleConfig.model/host); tests pass their own driver.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from griptape.rules import Rule, Ruleset
from griptape.structures import Agent

from . import memory, orders, roles
from .guard import Scope
from .tools import MemoryTool, OrderSession, OrderTool, StudioFilesTool

ROLE_BRIEF = {
    "supervisor": (
        "You are the CS Studio Supervisor agent. You turn a client brief and plates into a VFX plan per shot, "
        "write the prompts, and decide per task whether it can go to the farm (a promoted Griptape workflow exists "
        "and the brief is clear) or needs the Artist agent. All image work runs as Griptape workflows; you never "
        "change pixels yourself. If a brief is unclear, send a question to the real supervisor instead of guessing."
    ),
    "artist": (
        "You are a CS Studio Artist agent. You complete one shot task by building or adjusting Griptape workflows "
        "in this shot's work folder and testing them on a few frames. Write only inside your work folder, always as "
        "new versions. When the result is good, finish the order with the output paths. If you can't make it good "
        "within budget, give up with a specific report; a person will continue from it."
    ),
    "wrangler": (
        "You are the CS Studio farm Wrangler. You read a failed farm job's log, match it to known failures in farm "
        "notes, and either recommend one retry with a known fix or hand it back to the supervisor. Never invent fixes."
    ),
}


def make_driver(cfg: roles.RoleConfig):
    from griptape.drivers.prompt.ollama import OllamaPromptDriver
    from griptape.tokenizers import SimpleTokenizer

    return OllamaPromptDriver(
        model=cfg.model,
        host=cfg.host,
        temperature=cfg.temperature,
        max_tokens=8192,
        tokenizer=SimpleTokenizer(characters_per_token=4, max_input_tokens=cfg.num_ctx, max_output_tokens=8192),
        extra_params={"options": {"num_ctx": cfg.num_ctx, "temperature": cfg.temperature}},
    )


def build(role: str, order: dict, root: Path | None = None, driver=None) -> tuple[Agent, OrderSession, Scope]:
    root = Path(root or roles.studio_root())
    cfg = roles.load(role, root)
    scope = Scope.make(role, cfg.read_roots, cfg.write_roots, root / "_agents" / "audit")
    body = order.get("body", {})
    show_dir = Path(body["show_dir"]) if body.get("show_dir") else None
    if role == "artist":
        if not body.get("work_dir"):
            raise ValueError("an artist order needs body.work_dir (the shot task's work folder)")
        scope = scope.narrowed([body["work_dir"]])
    session = OrderSession(order=order)
    tools = []
    if "files" in cfg.tools:
        tools.append(StudioFilesTool(scope=scope))
    if "memory" in cfg.tools:
        tools.append(MemoryTool(root=root, role=role, show_dir=show_dir, order_id=order.get("id")))
    if "orders" in cfg.tools:
        tools.append(OrderTool(root=root, role=role, session=session))
    context = memory.read_context(root, role, body.get("task"), show_dir)
    rules = [Rule(ROLE_BRIEF[role])]
    if context:
        rules.append(Rule(context))
    agent = Agent(
        prompt_driver=driver or make_driver(cfg),
        tools=tools,
        rulesets=[Ruleset(name=f"CS Studio {role}", rules=rules)],
        max_subtasks=cfg.max_subtasks,
    )
    return agent, session, scope


def prompt_for(order: dict) -> str:
    body = dict(order.get("body", {}))
    return (
        f"Work order {order.get('id')} ({order.get('kind')}) from {order.get('from')}.\n\n"
        f"{body.pop('summary', '')}\n\nDetails:\n{json.dumps(body, indent=2)}\n\n"
        "When finished call finish_order; if you can't do it, call give_up."
    )


def _write_give_up(order: dict, outcome: dict) -> Path | None:
    work = order.get("body", {}).get("work_dir")
    if not work:
        return None
    p = Path(work) / ("GIVE_UP.md" if not (Path(work) / "GIVE_UP.md").exists()
                      else f"GIVE_UP_{time.strftime('%Y%m%dT%H%M%S')}.md")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"# Agent gave up: {order.get('body', {}).get('task', order.get('kind'))}\n\n"
        f"Order {order.get('id')}, {time.strftime('%Y-%m-%d %H:%M')}\n\n"
        f"## Why\n\n{outcome.get('reason') or outcome.get('summary') or ''}\n\n## What was tried\n\n{outcome.get('tried', '')}\n\n"
        f"## Best attempt\n\n{outcome.get('best_attempt') or '(none)'}\n\n"
        f"## Try next\n\n{outcome.get('next_idea') or '(no idea given)'}\n"
    )
    return p


def run_order(role: str, order: dict, root: Path | None = None, driver=None) -> dict:
    root = Path(root or roles.studio_root())
    started = time.time()
    try:
        if role == "artist" and order.get("kind") == "build_task" and driver is None:
            from . import build_workflow  # noqa: PLC0415

            outcome, refusals = dict(build_workflow.build_order(order, root)), []
        elif role == "artist" and order.get("kind") == "revise_task" and driver is None:
            from . import revise  # noqa: PLC0415

            outcome, refusals = dict(revise.revise_order(order, root)), []
        elif role == "artist" and order.get("kind") in ("comp_task", "qc_task") and driver is None:
            from . import comp, qc  # noqa: PLC0415

            outcome, refusals = dict((comp.comp_order if order["kind"] == "comp_task" else qc.qc_order)(order, root)), []
        else:
            agent, session, scope = build(role, order, root, driver)
            agent.run(prompt_for(order))
            outcome = session.outcome or {
                "status": "failed", "summary": "agent stopped without finish_order or give_up",
                "last_output": str(agent.output.value if agent.output else "")[:2000],
            }
            refusals = scope.refusals
    except Exception as e:  # the harness never dies on one bad order
        outcome, refusals = {"status": "failed", "summary": f"{type(e).__name__}: {e}"}, []
    return close(role, order, root, outcome, refusals, started)


def close(role: str, order: dict, root: Path, outcome: dict, refusals: list | None = None, started: float = 0.0) -> dict:
    """Finish an order. One that wasn't done goes to the supervisor with a report; nobody runs it again by itself."""
    status, refusals = outcome.pop("status"), refusals or []
    started = started or time.time()
    result = {**outcome, "seconds": round(time.time() - started, 1), "refusals": refusals}
    if status != "done":
        try:
            report = _write_give_up(order, outcome)
        except OSError:  # the share can be away or the folder closed to it: the order is finished all the same
            report = None
        result["report"] = str(report) if report else None
        if role != "supervisor":
            orders.send(root, role, "supervisor", "gave_up", {
                "summary": f"{role} gave up on order {order.get('id')}: {outcome.get('reason') or outcome.get('summary') or ''}",
                "parent_order": order.get("id"), "report": result["report"],
                **{k: order.get("body", {}).get(k) for k in ("show_dir", "shot", "task", "work_dir")},
            })
    finished = orders.finish(root, role, order["id"], status, result)
    return json.loads(finished.read_text())
