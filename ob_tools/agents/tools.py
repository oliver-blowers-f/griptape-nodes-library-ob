"""Griptape tools given to agents. No tool here can delete, rename or overwrite anything.

StudioFilesTool  list, read and create files inside the role's scope (ob_tools.agents.guard)
MemoryTool       read studio/role/show memory, add notes (ob_tools.agents.memory)
OrderTool        hand work to another role, finish the current order, or give up (artist)
"""

from __future__ import annotations

from pathlib import Path

import schema
from attrs import define, field

from griptape.artifacts import ErrorArtifact, TextArtifact
from griptape.tools import BaseTool
from griptape.utils.decorators import activity

from . import memory, orders
from .guard import Refused, Scope

MAX_READ = 60_000


@define
class OrderSession:
    """What the agent decided about its current order; the harness reads it after the run."""

    order: dict
    outcome: dict | None = None
    sent: list = field(factory=list)


@define(kw_only=True)
class StudioFilesTool(BaseTool):
    scope: Scope = field()

    @activity(config={
        "description": "List a folder on the studio volume (absolute path). Shows names, 'dir/' for folders, sizes.",
        "schema": schema.Schema({schema.Literal("path", description="Absolute folder path"): str}),
    })
    def list_folder(self, path: str):
        try:
            p = self.scope.can_read(path)
            if not p.is_dir():
                return ErrorArtifact(f"not a folder: {p}")
            rows = []
            for c in sorted(p.iterdir())[:500]:
                rows.append(f"{c.name}/" if c.is_dir() else f"{c.name}  {c.stat().st_size} B")
            return TextArtifact("\n".join(rows) or "(empty)")
        except Refused as e:
            return ErrorArtifact(str(e))

    @activity(config={
        "description": "Read a text file (json, csv, md, nk, py, log) on the studio volume.",
        "schema": schema.Schema({schema.Literal("path", description="Absolute file path"): str}),
    })
    def read_text_file(self, path: str):
        try:
            p = self.scope.can_read(path)
            if not p.is_file():
                return ErrorArtifact(f"not a file: {p}")
            text = p.read_text(errors="replace")
            if len(text) > MAX_READ:
                text = text[:MAX_READ] + f"\n... cut at {MAX_READ} characters"
            return TextArtifact(text)
        except Refused as e:
            return ErrorArtifact(str(e))

    @activity(config={
        "description": "Create a NEW text file. Existing files are never overwritten: write the next version instead "
                       "(e.g. plan_v002.json).",
        "schema": schema.Schema({
            schema.Literal("path", description="Absolute path of the new file"): str,
            schema.Literal("content", description="Full text of the file"): str,
        }),
    })
    def write_new_text_file(self, path: str, content: str):
        try:
            p = self.scope.can_create(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "x") as f:  # 'x' fails if it appeared meanwhile
                f.write(content)
            return TextArtifact(f"written {p}")
        except (Refused, FileExistsError) as e:
            return ErrorArtifact(str(e))


@define(kw_only=True)
class MemoryTool(BaseTool):
    root: Path = field()
    role: str = field()
    show_dir: Path | None = field(default=None)
    order_id: str | None = field(default=None)

    @activity(config={
        "description": "Read studio rules, show rules and notes from every role, optionally only notes for one task type.",
        "schema": schema.Schema({schema.Optional(schema.Literal(
            "task_type", description="e.g. denoise, lens, replace, cleanup, comp")): str}),
    })
    def read_memory(self, task_type: str | None = None):
        return TextArtifact(memory.read_context(self.root, self.role, task_type, self.show_dir) or "(no memory yet)")

    @activity(config={
        "description": "Add one short lesson to memory. Only write what your tool results in this order confirmed; "
                       "never claim an action you did not take. No date or tag in the text (added for you). layer "
                       "'role' = your role's notebook (what worked, what failed and why); 'studio_inbox' = propose a "
                       "studio rule for Oliver to approve; 'show' = a note about this show (supervisor only).",
        "schema": schema.Schema({
            schema.Literal("layer"): schema.Or("role", "studio_inbox", "show"),
            schema.Literal("text", description="One line, under 600 characters"): str,
            schema.Optional(schema.Literal("task_type", description="Tag, e.g. replace")): str,
        }),
    })
    def add_note(self, layer: str, text: str, task_type: str = "general"):
        try:
            p = memory.add_note(self.root, self.role, layer, text, task_type, self.show_dir, self.order_id)
            return TextArtifact(f"noted in {p}")
        except (PermissionError, ValueError) as e:
            return ErrorArtifact(str(e))


@define(kw_only=True)
class OrderTool(BaseTool):
    root: Path = field()
    role: str = field()
    session: OrderSession = field()

    @activity(config={
        "description": "Hand work to another role as a work order. Supervisor: to 'artist' (a shot task to build "
                       "in Griptape) or 'wrangler'. Artist and wrangler: only back to 'supervisor'.",
        "schema": schema.Schema({
            schema.Literal("to_role"): schema.Or("supervisor", "artist", "wrangler"),
            schema.Literal("kind", description="e.g. build_task, question, report"): str,
            schema.Literal("summary", description="One paragraph a person could act on"): str,
            schema.Optional(schema.Literal("details", description="Paths, shot, task, prompts")): dict,
        }),
    })
    def send_work_order(self, to_role: str, kind: str, summary: str, details: dict | None = None):
        try:
            body = {"summary": summary, **(details or {}), "parent_order": self.session.order.get("id")}
            oid = orders.send(self.root, self.role, to_role, kind, body)
            self.session.sent.append(oid)
            return TextArtifact(f"sent order {oid} to {to_role}")
        except PermissionError as e:
            return ErrorArtifact(str(e))

    @activity(config={
        "description": "Finish the current order successfully. Call once, at the end.",
        "schema": schema.Schema({
            schema.Literal("summary", description="What was done"): str,
            schema.Optional(schema.Literal("outputs", description="Paths of files made")): list,
        }),
    })
    def finish_order(self, summary: str, outputs: list | None = None):
        self.session.outcome = {"status": "done", "summary": summary, "outputs": outputs or []}
        return TextArtifact("order marked done; stop now")

    @activity(config={
        "description": "Give up on the current order when the budget is spent or it can't be done with the tools you "
                       "have. A person will take over from your report, so be specific.",
        "schema": schema.Schema({
            schema.Literal("reason"): str,
            schema.Literal("tried", description="What you tried, in order, and why each fell short"): str,
            schema.Optional(schema.Literal("best_attempt", description="Path of the best attempt")): str,
            schema.Optional(schema.Literal("next_idea", description="What a person should try next")): str,
        }),
    })
    def give_up(self, reason: str, tried: str, best_attempt: str = "", next_idea: str = ""):
        self.session.outcome = {"status": "gave_up", "reason": reason, "tried": tried,
                                "best_attempt": best_attempt, "next_idea": next_idea}
        return TextArtifact("order marked as given up; stop now")
