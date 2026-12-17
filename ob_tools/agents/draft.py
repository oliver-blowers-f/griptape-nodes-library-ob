"""Workflow drafts built by the Artist agent: read the saved graph, check it, price it, make its farm job.

A draft is a normal saved Griptape workflow in <show>/work/<shot>/<task>/workflows/<task>-draft-v###.py.
The contract that makes a one-frame test possible:

  Start Flow  plate, output_file, shot, task_description (optional: reference)
  End Flow    test_frame    one EXR made WITHOUT any video generation (the still the shot is built on)
              output_path   the finished shot as an EXR #### pattern

The test run only resolves what feeds test_frame, then saves a copy of the workflow with those nodes locked.
Once that frame is approved in Flow the full shot runs from the locked copy, so the approved still itself is
used and isn't paid for again. Reading a workflow here never runs it (the file is parsed, not imported).
"""

from __future__ import annotations

import ast
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "batch"))
import cloud_cost  # noqa: E402 - the one list of cloud prices

START_NEEDS = ("plate", "output_file", "shot", "task_description")
END_NEEDS = ("output_path", "test_frame")
START_VALUES = {"plate": "{plate}", "output_file": "{output}", "shot": "{shot}", "task_description": "{task_description}"}
TEST_FRAME = "End Flow.test_frame"
INVERSE = "inverse display/view"  # ob_tools.core.colour.MODE_INVERSE_VIEW
CONTROL = ("exec_in", "exec_out", "failed", "failure", "succeeded")
LAYOUT = ("Group", "Note")

# USD list prices by node type. A paid node that isn't here is reported as "price not known", never as free.
PRICES: dict[str, dict[str, Any]] = {
    "GoogleImageGeneration": {"usd": 0.134, "per": "image", "note": "Nano Banana Pro at 1K/2K"},
    "LTXVideoShotEdit": {"usd": 0.10, "per": "second of video"},
}


def price(n: "Node") -> float | None:
    """USD for one run of a paid node at list price, or None when we can't say."""
    v = n.values
    try:
        if n.type == "LTXImageToVideoGeneration":
            return cloud_cost.ltx_price(v["model"], v["duration"], v["resolution"])
        p = PRICES[n.type]
        return p["usd"] if p["per"] == "image" else p["usd"] * float(v["duration"])
    except (KeyError, TypeError, ValueError):
        return None


@dataclass
class Node:
    name: str
    type: str
    library: str = ""
    params: list[str] = field(default_factory=list)  # added by hand (Start/End Flow)
    values: dict[str, Any] = field(default_factory=dict)


@dataclass
class Graph:
    nodes: dict[str, Node] = field(default_factory=dict)
    links: list[tuple[str, str, str, str]] = field(default_factory=list)  # source, parameter, target, parameter

    def of_type(self, type_: str) -> Node | None:
        return next((n for n in self.nodes.values() if n.type == type_), None)

    def source(self, node: str, param: str) -> tuple[str, str] | None:
        return next(((a, p) for a, p, b, q in self.links if b == node and q == param), None)

    def upstream(self, node: str) -> set[str]:
        """`node` and everything whose data it needs."""
        seen, todo = set(), [node]
        while todo:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            todo += [a for a, p, b, q in self.links if b == n and p not in CONTROL and q not in CONTROL]
        return seen

    def test_nodes(self) -> set[str]:
        end = self.of_type("EndFlow")
        src = self.source(end.name, "test_frame") if end else None
        return self.upstream(src[0]) if src else set()


def read(path: Path) -> Graph:
    """The graph in a saved workflow file."""
    g = Graph()
    names: dict[str, str] = {}  # node0_name -> "Start Flow"
    table: dict[str, Any] = {}

    def lit(v: ast.AST) -> Any:
        if isinstance(v, ast.Call) and getattr(v.func, "id", "") == "decode_value" and v.args:
            v = v.args[0]
        if isinstance(v, ast.Subscript) and isinstance(v.value, ast.Name) and isinstance(v.slice, ast.Constant):
            return table.get(v.slice.value)
        if isinstance(v, ast.Name):
            return names.get(v.id, v.id)
        try:
            return ast.literal_eval(v)
        except ValueError:
            return None

    def request(tree: ast.AST) -> tuple[str, dict[str, Any]] | None:
        for c in ast.walk(tree):
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id.endswith("Request"):
                return c.func.id, {k.arg: lit(k.value) for k in c.keywords if k.arg}
        return None

    def visit(body: list[ast.stmt], current: str) -> None:
        for s in body:
            if isinstance(s, ast.With):
                here = current
                for item in s.items:
                    c = item.context_expr
                    if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "node" and c.args:
                        here = lit(c.args[0])
                visit(s.body, here)
                continue
            if isinstance(s, ast.Assign) and isinstance(s.value, ast.Dict) and getattr(s.targets[0], "id", "").endswith("values_dict"):
                for k, v in zip(s.value.keys, s.value.values):
                    table[ast.literal_eval(k)] = lit(v)
                continue
            got = request(s)
            if not got:
                continue
            kind, a = got
            if kind == "CreateNodeRequest":
                name = a.get("node_name") or a.get("node_type")
                g.nodes[name] = Node(name, a.get("node_type") or "", a.get("specific_library_name") or "")
                if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name):
                    names[s.targets[0].id] = name
            elif kind == "AddParameterToNodeRequest" and current in g.nodes and not a.get("parent_container_name"):
                g.nodes[current].params.append(a.get("parameter_name"))
            elif kind == "SetParameterValueRequest" and not a.get("is_output"):
                n = g.nodes.get(a.get("node_name") or current)
                if n:
                    n.values[a.get("parameter_name")] = a.get("value")
            elif kind == "CreateConnectionRequest":
                g.links.append((a.get("source_node_name"), a.get("source_parameter_name"),
                                a.get("target_node_name"), a.get("target_parameter_name")))

    for d in ast.parse(Path(path).read_text()).body:
        if isinstance(d, (ast.AsyncFunctionDef, ast.FunctionDef)) and d.name == "build_workflow":
            visit(d.body, "")
    return g


def describe(g: Graph, values: bool = True, longest: int = 300) -> str:
    """The graph as short text: an example for the agent, and the draft's summary for people."""
    lines = ["Nodes:"]
    for n in g.nodes.values():
        line = f"- {n.name} ({n.type}, {n.library})"
        if n.params:
            line += f" parameters added: {', '.join(n.params)}"
        kept = {k: v for k, v in n.values.items() if v not in (None, "", [], {}) and len(str(v)) < longest
                and not str(v).startswith(("/", "~")) and k not in ("was_successful", "result_details")}
        if values and kept:
            line += f" values: {json.dumps(kept, default=str)[:max(700, longest)]}"
        lines.append(line)
    lines.append("Connections:")
    slot = re.compile(r"_ParameterListUniqueParamID_\w+")
    lines += [f"- {a}.{slot.sub('[]', str(p))} -> {b}.{slot.sub('[]', str(q))}" for a, p, b, q in g.links]
    return "\n".join(lines)


def is_video(type_: str) -> bool:
    return "video" in type_.lower()


def check(g: Graph, paid: dict[str, bool]) -> list[str]:
    """What is wrong with a draft, in words the agent can act on. [] = it can go to a one-frame test."""
    out = []
    start, end = g.of_type("StartFlow"), g.of_type("EndFlow")
    if not start or not end:
        return ["The workflow needs one Start Flow node (StartFlow) and one End Flow node (EndFlow)."]
    for p in START_NEEDS:
        if p not in start.params:
            out.append(f"Start Flow has no text parameter '{p}'.")
    for p in END_NEEDS:
        if p not in end.params:
            out.append(f"End Flow has no text parameter '{p}'.")
        elif not g.source(end.name, p):
            out.append(f"Nothing is connected to End Flow.{p}.")
    if not any(a == start.name and p == "output_file" for a, p, _, _ in g.links) and "output_file" in start.params:
        out.append("Start Flow.output_file isn't connected to the node that writes the EXRs.")
    for n in sorted(g.test_nodes()):
        if paid.get(g.nodes[n].type) and is_video(g.nodes[n].type):
            out.append(f"End Flow.test_frame needs '{n}', a paid video generation. test_frame must come from the still, "
                       "before any video is made.")
    for p in END_NEEDS:
        src = g.source(end.name, p)
        if src and g.nodes[src[0]].type == "MovToEXR" and not g.source(src[0], "reference_exr"):
            out.append(f"'{src[0]}' makes End Flow.{p} but its reference_exr isn't connected. Connect Start Flow.plate to it, "
                       "so the frames get the plate's size and frame numbers.")
    for n in g.nodes.values():
        if n.type == "MovToEXR" and not g.source(n.name, "video") and not n.values.get("video"):
            out.append(f"'{n.name}' has no video. Connect the video output of the node that makes its picture to its 'video' input.")
    for n in g.nodes.values():
        if n.type == "MovToEXR" and n.values.get("color_mode") != INVERSE and any(paid.get(g.nodes[u].type) for u in g.upstream(n.name) if u in g.nodes):
            out.append(f"'{n.name}' writes a generated picture: set its color_mode to '{INVERSE}', display 'sRGB - Display' and view "
                       "'ACES 2.0 - SDR 100 nits (Rec.709)', or the EXRs look darker than the picture the model made.")
    feeds = {a for a, p, _, q in g.links if p not in CONTROL and q not in CONTROL}
    for n in g.nodes.values():
        if paid.get(n.type) and n.name not in feeds:
            out.append(f"'{n.name}' costs money but nothing uses what it makes. Connect its result (the data, not only exec_out) "
                       "to the next node, or delete it.")
    used = {x for a, _, b, _ in g.links for x in (a, b)}
    for n in g.nodes.values():
        if n.type == "ErrorProxyNode":
            out.append(f"'{n.name}' failed to load (ErrorProxyNode). Delete it and use a node type that exists.")
        elif n.name not in used and n.type not in LAYOUT:
            out.append(f"'{n.name}' isn't connected to anything. Connect it or delete it.")
    return out


def estimate(g: Graph, paid: dict[str, bool], test: bool = False) -> dict[str, Any]:
    """List-price estimate for the one-frame test (test=True) or for the full shot after it."""
    locked = g.test_nodes()
    items, unknown, usd = [], [], 0.0
    for n in g.nodes.values():
        if not paid.get(n.type) or (n.name in locked) != test:
            continue
        cost = price(n)
        if cost is None:
            unknown.append(n.name)
        else:
            usd += cost
        items.append({"node": n.name, "type": n.type, "usd": cost, "model": n.values.get("model")})
    return {"usd": round(usd, 4), "items": items, "unknown": unknown}


def next_draft(work_dir: Path, task: str) -> Path:
    n = 1
    while (p := Path(work_dir) / "workflows" / f"{task}-draft-v{n:03d}.py").exists():
        n += 1
    return p


def flow_name(task: str) -> str:
    return task.replace("_", " ").title()  # as ob_tools.core.kickoff.plan.flow_tasks names the placeholder


def straight_through(spec: dict[str, Any], price: tuple[float, float]) -> dict[str, Any]:
    """A draft's job without a stop at its test frame: the whole workflow in one run, at the whole price. No shot waits for an
    approval frame any more (Oliver, 2026-12-16); gate_spec still gives both halves and their prices."""
    *before, test = spec["tasks"]
    full = test["full"]
    entry = {**full["entry"], "workflow": test["entry"]["workflow"], **({"set": test["entry"]["set"]} if test["entry"].get("set") else {})}
    unpriced = [*test.get("unpriced", []), *full.get("unpriced", [])]
    return {**spec, "tasks": [*before, {**{k: v for k, v in full.items() if k != "unpriced"}, "entry": entry, "estimate_usd": round(sum(price), 4),
                                        **({"unpriced": unpriced} if unpriced else {})}]}


def gate_spec(body: dict[str, Any], workflow: Path, g: Graph, stamp: str = "", brief: str = "",
              paid: dict[str, bool] | None = None) -> dict[str, Any]:
    """The farm job for a draft: the plan's own steps, then the draft's test frame, then (once that is approved
    in Flow) the full range. batch/farm_chain.py runs it. Making it starts nothing."""
    stamp = stamp or time.strftime("%Y%m%dT%H%M%S")
    show, shot, task = Path(body["show_dir"]), body["shot"], body["task"]
    start = g.of_type("StartFlow")
    inputs = {p: v for p, v in START_VALUES.items() if p in start.params}
    refs = [r["path"] for r in body.get("references") or [] if r.get("path")]
    if "reference" in start.params:
        inputs["reference"] = refs[0] if refs else ""
    entry = {"label": f"{flow_name(task)} (agent draft)", "workflow": str(workflow),
             "inputs": {start.name: inputs}, "after": ["denoise", "lens_distortion"]}
    stem = Path(workflow).stem
    locked = Path(workflow).with_name(f"{stem}-tested-{stamp}.py")
    test = {**entry, "publish": {f"{task}_test_frame": TEST_FRAME}, "stop_at": TEST_FRAME, "save_locked": str(locked)}
    full = {**entry, "workflow": str(locked), "publish": {f"{task}_exr": "End Flow.output_path"}}
    common = {"task": task, "description": brief, "paid": True, "flow_task": flow_name(task)}
    steps = {s["task"]: s for s in body.get("plan_steps") or []}  # with the object lines the plan gives each step
    one, rest = estimate(g, paid or {}, test=True), estimate(g, paid or {})

    def money(e: dict[str, Any]) -> dict[str, Any]:  # a step with a node we have no price for must not start
        return {"estimate_usd": e["usd"], **({"unpriced": e["unknown"]} if e["unknown"] else {})}

    return {
        "shot": shot, "show_dir": str(show), "plate": body.get("plate"), "colourspace": "auto",
        "first_frame": "", "last_frame": "", "pool": "gpu",  # the Mac: the one machine that can report to Flow
        "output_template": f"{show}/work/{{shot}}/{{task}}/v###/{{shot}}_{{task}}.####.exr",
        "brief": brief, "references": body.get("references") or [],
        "flow": str(show / "flow_config.json") if (show / "flow_config.json").is_file() else "",
        "tasks": [*(steps.get(t) or {"task": t, "description": ""} for t in body.get("plan_tasks") or []),
                  {**common, "gate": "single_frame", **money(one), "entry": test,
                   "remark": f"Single-frame test of a workflow draft built by the Artist agent ({Path(workflow).name}). "
                             "Approve this task to run the full shot.",
                   "full": {**common, "entry": full, **money(rest)}}],
    }
