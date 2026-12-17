"""Phase 1 tests: permissions, work orders, memory rules and a scripted agent run (no model needed)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from attrs import define, field

from griptape.artifacts import ActionArtifact
from griptape.common import ActionCallMessageContent, Message, TextMessageContent, ToolAction
from griptape.drivers.prompt import BasePromptDriver
from griptape.tokenizers import SimpleTokenizer

from ob_tools.agents import memory, orders, roles
from ob_tools.agents.agent import build, run_order
from ob_tools.agents.guard import Refused, Scope


@define
class ScriptedDriver(BasePromptDriver):
    """Plays back tool calls like a model would: ('ToolName', 'activity', {...}) or a final string."""

    steps: list = field(factory=list, kw_only=True)
    model: str = field(default="scripted", kw_only=True)
    tokenizer: SimpleTokenizer = field(factory=lambda: SimpleTokenizer(characters_per_token=4, max_input_tokens=100000,
                                                                       max_output_tokens=1000), kw_only=True)
    use_native_tools: bool = field(default=True, kw_only=True)
    seen: list = field(factory=list, kw_only=True)

    def try_run(self, prompt_stack):
        self.seen.append(prompt_stack)
        step = self.steps.pop(0) if self.steps else "done"
        if isinstance(step, str):
            return Message(content=[TextMessageContent.from_text(step)] if hasattr(TextMessageContent, "from_text")
                           else [TextMessageContent(__import__("griptape.artifacts").artifacts.TextArtifact(step))],
                           role=Message.ASSISTANT_ROLE, usage=Message.Usage(input_tokens=0, output_tokens=0))
        tool, act, inp = step
        action = ToolAction(tag=f"t{len(self.seen)}", name=tool, path=act, input=inp)
        return Message(content=[ActionCallMessageContent(ActionArtifact(action))], role=Message.ASSISTANT_ROLE,
                       usage=Message.Usage(input_tokens=0, output_tokens=0))

    def try_stream(self, prompt_stack):
        raise NotImplementedError


@pytest.fixture
def studio(tmp_path: Path) -> Path:
    root = tmp_path / "studio"
    (root / "memory" / "rules").mkdir(parents=True)
    (root / "memory" / "rules" / "nuke-script-rules.md").write_text("---\ntitle: x\n---\n\n- EVERY step writes a Nuke script.\n")
    show = root / "shows" / "pine07"
    (show / "publish" / "sh0010").mkdir(parents=True)
    (show / "publish" / "sh0010" / "plate.txt").write_text("plate")
    (show / "work" / "sh0010" / "replace").mkdir(parents=True)
    (show / "work" / "sh0020" / "replace").mkdir(parents=True)
    (root / "_farm" / "logs").mkdir(parents=True)
    return root


def artist_order(root: Path, shot="sh0010") -> dict:
    show = root / "shows" / "pine07"
    oid = orders.send(root, "supervisor", "artist", "build_task", {
        "summary": "Make the boot black leather.", "show_dir": str(show), "shot": shot, "task": "replace",
        "work_dir": str(show / "work" / shot / "replace")})
    return orders.claim(root, "artist", "artist-test")


# --- guard -----------------------------------------------------------------------------------------

def test_guard_reads_and_creates_only_inside_roots(studio):
    s = Scope.make("artist", [studio / "shows"], [studio / "shows" / "pine07" / "work" / "sh0010"], studio / "_agents" / "audit")
    assert s.can_read(studio / "shows" / "pine07" / "publish" / "sh0010" / "plate.txt")
    assert s.can_create(studio / "shows" / "pine07" / "work" / "sh0010" / "replace" / "v001.json")
    with pytest.raises(Refused):
        s.can_read(studio / "_farm" / "logs")
    with pytest.raises(Refused):
        s.can_create(studio / "shows" / "pine07" / "publish" / "sh0010" / "new.txt")
    with pytest.raises(Refused):
        s.can_create(studio / "shows" / "pine07" / "work" / "sh0010" / ".." / "sh0020" / "x.txt")
    audit = (studio / "_agents" / "audit" / "artist.jsonl").read_text().splitlines()
    assert len(audit) == 3


def test_guard_never_overwrites(studio):
    s = Scope.make("supervisor", [studio], [studio / "shows"])
    with pytest.raises(Refused, match="never overwrite"):
        s.can_create(studio / "shows" / "pine07" / "publish" / "sh0010" / "plate.txt")


def test_guard_blocks_symlink_escape(studio, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = studio / "shows" / "pine07" / "work" / "sh0010" / "escape"
    link.symlink_to(outside)
    s = Scope.make("artist", [studio / "shows"], [studio / "shows" / "pine07" / "work" / "sh0010"])
    with pytest.raises(Refused):
        s.can_create(link / "x.txt")


def test_artist_scope_is_one_shot(studio):
    order = artist_order(studio)
    agent, session, scope = build("artist", order, studio, driver=ScriptedDriver())
    with pytest.raises(Refused):
        scope.can_create(studio / "shows" / "pine07" / "work" / "sh0020" / "replace" / "x.txt")
    assert scope.can_create(studio / "shows" / "pine07" / "work" / "sh0010" / "replace" / "x.txt")


# --- orders ----------------------------------------------------------------------------------------

def test_orders_lifecycle_and_who_may_send(studio):
    oid = orders.send(studio, "supervisor", "artist", "build_task", {"summary": "x"})
    assert orders.claim(studio, "artist", "a")["id"] == oid
    assert orders.claim(studio, "artist", "b") is None  # only one claimer
    done = orders.finish(studio, "artist", oid, "done", {"summary": "ok"})
    assert json.loads(done.read_text())["status"] == "done"
    with pytest.raises(PermissionError):
        orders.send(studio, "artist", "wrangler", "x", {})
    with pytest.raises(PermissionError):
        orders.send(studio, "wrangler", "artist", "x", {})


# --- memory ----------------------------------------------------------------------------------------

def test_memory_write_rules(studio):
    show = studio / "shows" / "pine07"
    memory.add_note(studio, "artist", "role", "LTX keyframe at frame 1 avoids jitter", "replace")
    memory.add_note(studio, "artist", "studio_inbox", "Always crop to the object", "replace")
    memory.add_note(studio, "supervisor", "show", "Client prefers subtle grain", "comp", show)
    with pytest.raises(PermissionError):
        memory.add_note(studio, "artist", "show", "x", "comp", show)
    with pytest.raises(PermissionError):
        memory.add_note(studio, "artist", "rules", "x")
    ctx = memory.read_context(studio, "supervisor", "replace", show)
    assert "EVERY step writes a Nuke script" in ctx
    assert "keyframe at frame 1" not in ctx and "keyframe at frame 1" in memory.read_context(studio, "artist", "replace", show)
    assert "subtle grain" in ctx
    assert "(proposed by artist)" in (studio / "memory" / "observations" / "inbox.md").read_text()
    assert "keyframe" not in memory.read_context(studio, "artist", "denoise")


# --- roles -----------------------------------------------------------------------------------------

def test_roles_default_to_local_qwen_and_override(studio):
    cfg = roles.load("artist", studio)
    assert cfg.model.startswith("qwen") and "11434" in cfg.host
    (studio / "_agents").mkdir(exist_ok=True)
    (studio / "_agents" / "roles.json").write_text(json.dumps({"artist": {"model": "qwen3.8:27b"}}))
    assert roles.load("artist", studio).model == "qwen3.8:27b"


def test_real_driver_is_ollama(studio):
    from ob_tools.agents.agent import make_driver

    d = make_driver(roles.load("supervisor", studio))
    assert type(d).__name__ == "OllamaPromptDriver" and d.tokenizer.max_input_tokens >= 32768


# --- scripted runs ---------------------------------------------------------------------------------

def test_artist_run_writes_reads_and_finishes(studio):
    order = artist_order(studio)
    work = order["body"]["work_dir"]
    driver = ScriptedDriver(steps=[
        ("MemoryTool", "read_memory", {"task_type": "replace"}),
        ("StudioFilesTool", "write_new_text_file", {"path": f"{work}/notes_v001.md", "content": "plan"}),
        ("StudioFilesTool", "write_new_text_file", {"path": f"{work}/notes_v001.md", "content": "again"}),
        ("StudioFilesTool", "write_new_text_file", {"path": str(studio / "shows/pine07/publish/sh0010/x.txt"), "content": "no"}),
        ("OrderTool", "finish_order", {"summary": "made notes", "outputs": [f"{work}/notes_v001.md"]}),
        "All done.",
    ])
    done = run_order("artist", order, studio, driver)
    assert done["status"] == "done", done
    assert (Path(work) / "notes_v001.md").read_text() == "plan"  # second write refused, not overwritten
    assert not (studio / "shows/pine07/publish/sh0010/x.txt").exists()
    assert len(done["result"]["refusals"]) == 2


def test_artist_give_up_reports_to_supervisor(studio):
    order = artist_order(studio)
    driver = ScriptedDriver(steps=[
        ("OrderTool", "give_up", {"reason": "budget spent", "tried": "v001 too plastic; v002 flicker",
                                  "next_idea": "paint the hero frame by hand"}),
        "Stopping.",
    ])
    done = run_order("artist", order, studio, driver)
    assert done["status"] == "gave_up"
    report = Path(done["result"]["report"])
    assert "budget spent" in report.read_text() and "flicker" in report.read_text()
    back = orders.claim(studio, "supervisor", "super")
    assert back["kind"] == "gave_up" and back["body"]["shot"] == "sh0010"


def test_agent_without_decision_counts_as_failed(studio):
    order = artist_order(studio)
    done = run_order("artist", order, studio, ScriptedDriver(steps=["I think it's fine."]))
    assert done["status"] == "failed"


def test_notes_strip_model_dates_and_carry_order(studio):
    p = memory.add_note(studio, "artist", "role", "- 2026-12-14 [replace] Tried v001, too plastic", "replace",
                        order_id="O1")
    line = p.read_text().splitlines()[-1]
    assert line.count("2026-") == 1 and line.count("[replace]") == 1
    assert line.endswith("Tried v001, too plastic (order O1)")
