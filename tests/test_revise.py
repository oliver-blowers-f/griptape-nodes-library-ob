"""The artist's answer to feedback: what it may choose, what that costs, and the farm job it makes. No model, no farm."""

from __future__ import annotations

import json
import shutil

import numpy as np
import OpenEXR
import pytest

from ob_tools.agents import agent, draft, orders, resume, revise

revise.REAL_CLIP = revise.make_clip  # the fixture replaces it
BASE = revise.SHOT_EDIT  # a real saved workflow with prompts and a still-first graph


@pytest.fixture
def show(tmp_path, monkeypatch):
    """A shot whose current version (24 frames) came from a draft, with a $2 cap and $0.50 spent."""
    s = tmp_path / "shows" / "s"
    work = s / "work" / "sh1" / "look"
    (work / "workflows").mkdir(parents=True)
    (work / "v003").mkdir()
    shutil.copyfile(BASE, work / "workflows" / "look-draft-v001.py")
    for n in range(1001, 1025):
        with OpenEXR.File({"type": OpenEXR.scanlineimage}, {"RGB": np.full((90, 160, 3), 0.2, np.float16)}) as f:
            f.write(str(work / "v003" / f"sh1_look.{n}.exr"))
    (s / "project.json").write_text(json.dumps({"shots": [{"shot": "sh1", "spend_cap_shot": 2.0}]}))
    entry = {"workflow": str(work / "workflows" / "look-draft-v001-tested-20260101T000000.py"), "inputs": {"Start Flow": {"plate": "{plate}", "clip_seconds": "1.0"}}}
    (s / "supervisor" / "chain").mkdir(parents=True)
    (s / "supervisor" / "jobs").mkdir()
    (s / "supervisor" / "chain" / "a.json").write_text(json.dumps({
        "shot": "sh1", "spec": {"shot": "sh1", "show_dir": str(s), "plate": "/p.####.exr", "brief": "A pan up", "references": [],
                                "tasks": [{"task": "look", "entry": entry}]},
        "tasks": [{"task": "look", "plate": "/p.####.exr", "output": f"{work}/v003/sh1_look.####.exr", "run_dir": "/r/01_look", "cost": {"usd": 0.5}}]}))
    monkeypatch.setattr(revise, "make_clip", lambda pattern, out, fps: out)
    monkeypatch.setattr(revise, "make_hdr_clips", lambda pattern, plan, folder, fps: [folder / f"clip_{i + 1}.mp4" for i in range(len(plan["parts"]))])
    return s


def _order(show, text="Darker island"):
    return {"id": "20260101T000000_abcdef", "kind": "revise_task", "body": {
        "show_dir": str(show), "shot": "sh1", "task": "look", "flow_task": "Look", "work_dir": str(show / "work" / "sh1" / "look"),
        "version": "sh1_look_v003", "current": str(show / "work/sh1/look/v003/sh1_look.####.exr"),
        "notes": [{"id": 2, "by": "O", "text": text, "version": "", "drawings": []}]}}


def _choose(**kw):
    return lambda text: {"understood": "Darker.", "why": "Cheapest.", **kw}


def _go(show, choice, submit, order=None):
    """The plan first, which must start nothing; then its first option, as after a "go" in Flow."""
    order = order or _order(show)
    planned = revise.revise_order(order, show.parent.parent, choice, lambda *a: pytest.fail("queued before a go"))
    assert "farmq" not in planned and len(planned["options"]) >= 1 and planned["status"] == "done"
    again = {**order, "id": "20260101T000001_abcdff", "body": {**order["body"], "choice": planned["options"][0]["choice"]}}
    return revise.revise_order(again, show.parent.parent, lambda t: pytest.fail("asked again"), submit)


EDIT = {"fix": "shot_edit", "frame": 1024, "still_prompt": "Make the {island} dark", "edit_prompt": "Darken the island", "use_reference": False}


def test_a_revision_runs_straight_through_at_the_whole_price(show):
    sent = []
    got = _go(show, _choose(**EDIT), lambda spec, path: sent.append((spec, path)) or "job1")
    (spec, path) = sent[0]
    (task,) = spec["tasks"]
    assert got["status"] == "done" and got["farmq"] == "job1" and json.loads(path.read_text()) == spec
    assert "gate" not in task and "stop_at" not in task["entry"] and task["entry"]["publish"] == {"look_exr": "End Flow.output_path"}
    assert task["entry"]["workflow"].endswith("look-draft-v002.py") and task["estimate_usd"] == pytest.approx(0.234) and task["paid"]
    assert spec["plate"].endswith("v003/sh1_look.####.exr")  # the version being fixed
    assert task["entry"]["set"][revise.STILL_NODE]["prompt"] == "Make the island dark"  # no braces: they are placeholders
    assert float(task["entry"]["inputs"]["Start Flow"]["keyframe_time"]) == pytest.approx(23 / 24, abs=0.001)
    assert "Darker island" in task["remark"] and "$0.23" in got["summary"] and "approve" not in got["summary"]


def test_a_reprompt_changes_only_the_named_prompts_and_is_remembered(show):
    sent = []
    choice = _choose(fix="reprompt", prompts=[{"node": revise.STILL_NODE, "prompt": "Dark pines"}])
    _go(show, choice, lambda spec, path: sent.append(spec) or "j")
    task = sent[0]["tasks"][0]
    assert task["entry"]["workflow"].endswith("look-draft-v002.py") and task["entry"]["set"] == {revise.STILL_NODE: {"prompt": "Dark pines"}}
    assert task["revise"]["set"] == task["entry"]["set"] and sent[0]["plate"] == "/p.####.exr"


def test_over_the_cap_it_asks_and_queues_nothing(show):
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "sh1", "spend_cap_shot": 0.6}]}))
    got = revise.revise_order(_order(show), show.parent.parent, _choose(**EDIT), lambda *a: pytest.fail("queued"))
    assert got["status"] == "done" and got["options"][0]["usd"] > 0
    order = _order(show)
    order["body"]["choice"] = got["options"][0]["choice"]
    assert "farmq" not in revise.revise_order(order | {"id": "x_abcdee"}, show.parent.parent, None, lambda *a: pytest.fail("queued"))  # a go alone isn't enough


def test_without_a_cap_nothing_is_queued(show):
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "sh1"}]}))
    assert revise.revise_order(_order(show), show.parent.parent, _choose(**EDIT), lambda *a: pytest.fail("queued"))["options"]


def test_a_question_comes_back_as_a_question(show):
    got = revise.revise_order(_order(show), show.parent.parent, _choose(fix="ask", question="Which island?"), lambda *a: pytest.fail("queued"))
    assert got == {"status": "done", "options": [], "reason": "Which island?", "tried": "Darker. Cheapest.", "fix": "ask"}


def test_an_unusable_answer_is_asked_again_then_given_up(show):
    asked = []
    got = revise.revise_order(_order(show), show.parent.parent, lambda t: asked.append(t) or {"fix": "shot_edit", "understood": "", "why": ""},
                              lambda *a: pytest.fail("queued"))
    assert len(asked) == 3 and "still_prompt" in asked[1] and got["options"] == []


def test_a_studio_task_runs_again_with_new_lines_and_what_follows(show):
    p = show / "supervisor" / "chain" / "a.json"
    rep = json.loads(p.read_text())
    rep["spec"]["tasks"] = [{"task": "look", "description": "old"}, {"task": "replace", "description": "old"}, {"task": "comp", "description": ""}]
    p.write_text(json.dumps(rep))
    sent = []
    _go(show, _choose(fix="rerun", description="new"), lambda spec, path: sent.append(spec) or "j")
    assert [t["description"] for t in sent[0]["tasks"]] == ["new", "new", ""] and sent[0]["tasks"][0]["estimate_usd"] == 0.5


def test_the_agent_takes_revise_orders(show, monkeypatch):
    root = show.parent.parent
    monkeypatch.setattr(revise, "revise_order", lambda order, root: {"status": "done", "summary": "ok"})
    orders.send(root, "supervisor", "artist", "revise_task", _order(show)["body"])
    assert agent.run_order("artist", orders.claim(root, "artist"), root)["result"]["summary"] == "ok"


def test_the_watcher_also_looks_for_feedback_and_survives_its_errors(show, monkeypatch, capsys):
    monkeypatch.setattr(resume, "feedback_once", lambda s: 1 / 0)
    resume.watch(show, every=0, passes=1)
    assert "feedback check failed" in capsys.readouterr().out


def test_the_kind_of_note_decides_the_fix_and_only_its_fields_are_asked():
    asked = []

    def ask(text, fields):
        asked.append(list(fields))
        return {"understood": "u", "kind": "one_thing", "why": "w"} if "kind" in fields else {"frame": 5, "still_prompt": "s", "fix": "ask"}

    got = revise.choose("note", ["shot_edit", "reprompt", "rebuild", "ask"], ask)
    assert got["fix"] == "shot_edit" and got["frame"] == 5 and asked[1] == list(revise.FIELDS["shot_edit"])


def test_a_fix_that_isnt_possible_is_not_offered():
    def ask(text, fields):
        assert "one_thing" not in text and "objects" in text
        return {"kind": "one_thing"}

    assert revise.wrong(revise.choose("note", ["rerun", "ask"], ask), ["rerun", "ask"], [], {}).startswith("fix must be")


def test_the_clip_holds_the_whole_picture_at_the_shots_rate_and_within_the_size_limit(tmp_path, monkeypatch):
    import subprocess

    import make_proxy as mp

    try:
        mp.find_ffmpeg()
    except mp.ProxyError:
        pytest.skip("no ffmpeg")
    rng = np.random.default_rng(1)
    for n in range(1, 25):
        with OpenEXR.File({"type": OpenEXR.scanlineimage, "dataWindow": (np.array([-8, -4], np.int32), np.array([327, 184], np.int32)),
                           "displayWindow": (np.array([0, 0], np.int32), np.array([319, 179], np.int32))},
                          {"RGB": rng.random((189, 336, 3)).astype(np.float16)}) as f:
            f.write(str(tmp_path / f"x.{n:04d}.exr"))
    size, fps = revise.shape_of(str(tmp_path / "x.####.exr"))
    assert size == (336, 189) and fps == 24.0  # none in the file
    monkeypatch.setattr(revise, "MAX_CLIP_BYTES", 900_000)
    out = revise.make_clip(str(tmp_path / "x.####.exr"), tmp_path / "clip.mp4", 25.0)
    assert out.stat().st_size <= 900_000 < (tmp_path / "master.mp4").stat().st_size
    said = subprocess.run([mp.find_ffmpeg(), "-i", str(out)], capture_output=True, text=True).stderr
    assert "336x188" in said and "25 fps" in said


def test_a_note_that_names_no_change_gets_a_question_not_a_guess():
    def ask(text, fields):
        return {"understood": "u", "says_what_to_change": False, "kind": "camera_or_timing", "why": "w"} if "kind" in fields else {"question": "What is off?"}

    got = revise.choose("note", ["shot_edit", "reprompt", "ask"], ask)
    assert got["fix"] == "ask" and got["question"] == "What is off?"


def test_a_rebuilt_workflow_also_runs_straight_through(show, monkeypatch):
    wf = show / "work/sh1/look/workflows/look-draft-v009.py"
    job = show / "supervisor/jobs/built.json"

    def build(order, root, base, choice):
        shutil.copyfile(BASE, wf)
        job.write_text(json.dumps(draft.gate_spec({**order["body"], "plate": "/p.####.exr"}, wf, draft.read(wf), paid={"GoogleImageGeneration": True})))
        return {"status": "done", "outputs": [str(wf), "n.md", str(job)]}

    monkeypatch.setattr(revise, "rebuild", build)
    sent = []
    _go(show, _choose(fix="rebuild", changes="longer"), lambda spec, path: sent.append(spec) or "j")
    (task,) = sent[0]["tasks"]
    assert "gate" not in task and "stop_at" not in task["entry"] and task["entry"]["workflow"] == str(wf) and json.loads(job.read_text()) == sent[0]


def test_a_rebuilt_workflow_with_an_unknown_price_asks_instead_of_running(show, monkeypatch):
    wf = show / "work/sh1/look/workflows/look-draft-v009.py"
    job = show / "supervisor/jobs/built.json"

    def build(order, root, base, choice):
        shutil.copyfile(BASE, wf)
        g = draft.read(wf)
        g.nodes["HDR"] = draft.Node("HDR", "LTXVideoToVideoHDR")
        job.write_text(json.dumps(draft.gate_spec({**order["body"], "plate": "/p.####.exr"}, wf, g, paid={"LTXVideoToVideoHDR": True})))
        return {"status": "done", "outputs": [str(wf), "n.md", str(job)]}

    monkeypatch.setattr(revise, "rebuild", build)
    got = revise.revise_order(_order(show), show.parent.parent, _choose(fix="rebuild", changes="HDR"), lambda *a: pytest.fail("queued"))
    assert got["options"] == [] and got["ask_price"]["spec"]["tasks"] and "HDR" in got["reason"] and "price" in got["reason"]


def test_talk_reaches_the_agent(show):
    order, seen = _order(show), []
    order["body"]["talk"] = [{"plan": "Change frame 1024", "answer": "No, frame 1010"}]
    revise.revise_order(order, show.parent.parent, lambda t: seen.append(t) or _choose(**EDIT)(t), lambda *a: pytest.fail("queued"))
    assert "No, frame 1010" in seen[0] and "Change frame 1024" in seen[0]


def test_hdr_on_the_proxy_is_answered_not_run(show):
    got = revise.revise_order(_order(show, "Add HDR"), show.parent.parent, _choose(fix="finish", hdr=True, grain="none"), lambda *a: pytest.fail("queued"))
    assert got["options"] == [] and "Compositing" in got["reason"]


def test_a_new_version_keeps_the_comp_and_the_length(show):
    p = show / "supervisor" / "chain" / "a.json"
    rep = json.loads(p.read_text())
    rep["spec"]["tasks"][0].update(then_comp={"kind": "generate", "note": "PROXY"})
    rep["spec"]["tasks"][0]["entry"]["frames"] = 24
    p.write_text(json.dumps(rep))
    sent = []
    _go(show, _choose(**EDIT), lambda spec, path: sent.append(spec) or "j")
    assert sent[0]["tasks"][0]["then_comp"]["note"] == "PROXY" and sent[0]["tasks"][0]["entry"]["frames"] == 24


def test_overscan_goes_to_hdr_at_exactly_the_delivery_size():
    plan = revise.hdr_plan(list(range(1001, 1202)), (2590, 1458), 25.0)
    assert plan["size"] == (2560, 1440) and plan["parts"] == [(0, 105), (96, 201)] and plan["seconds"] == [4.2, 4.2]


def test_hdr_over_the_cap_offers_the_smaller_size_too():
    got = revise.options_for({"fix": "finish", "hdr": True, "grain": "light"}, "HDR", 3.36, list(range(1001, 1202)), (2590, 1458), 25.0)
    assert [(o["label"].split(",")[0], o["choice"]["hdr_size"]) for o in got] == [("HDR at 1440p", "1440p"), ("HDR at 1080p", "1080p")]
    assert got[0]["usd"] == 3.36 and got[1]["usd"] == pytest.approx(1.61, abs=0.02)


def test_a_note_can_ask_for_another_length_and_camera_move(show):
    """test03_001_0010: 10 frames of a static sea, where the brief is a pan up of 6 seconds."""
    node = revise.draft.Node
    g = revise.draft.Graph()
    for n in (node("Pan", revise.CLIP, "lib", values={"duration": 6, "camera_motion": "static"}), node("EXR", "MovToEXR", "lib", values={"color_mode": "colorspace"})):
        g.nodes[n.name] = n
    got = revise.settings(g, {"camera": "jib_up"}, 144, 24.0)
    assert got == {"Pan": {"camera_motion": "jib_up"}, "EXR": revise.PEOPLE_SEE}
    assert revise.settings(g, {"camera": "keep"}, 180, 24.0)["Pan"] == {"duration": 8}
    body = _order(show, "Extend the shot to 6 seconds")["body"]
    assert revise.new_length(body, {"seconds": 6}, 24.0) == 144 and revise.new_length(body, {"seconds": 5}, 24.0) == 0
    sent = []
    choice = _choose(fix="reprompt", prompts=[{"node": revise.STILL_NODE, "prompt": "Dark pines"}], seconds=6, camera="keep")
    _go(show, choice, lambda spec, path: sent.append(spec) or "j", _order(show, "Extend the shot to 6 seconds"))
    assert sent[0]["tasks"][0]["entry"]["frames"] == 144 and "144 frames long" in sent[0]["tasks"][0]["remark"]


def test_the_new_length_follows_the_clips_own_frame_rate():
    """A 6 second clip at 24 fps has 145 frames, so asking for 150 (25 fps) would fail after it was paid for."""
    g = revise.draft.Graph()
    g.nodes["Pan"] = revise.draft.Node("Pan", revise.CLIP, "lib", values={"duration": 6, "fps": 24})
    assert revise.clip_rate(g, 25.0) == 24.0 and revise.clip_rate(None, 25.0) == 25.0


def test_the_same_prompts_again_are_no_plan():
    old = {"Still": "A sea"}
    again = {"fix": "reprompt", "prompts": [{"node": "Still", "prompt": "A sea "}]}
    assert "same as before" in revise.wrong({**again, "camera": "jib_up", "seconds": 6}, ["reprompt"], [1001], old)
    assert revise.wrong({**again, "camera": "keep", "seconds": 6}, ["reprompt"], [1001], old) == ""  # only another length
    assert revise.wrong({"fix": "reprompt", "prompts": [{"node": "Still", "prompt": "Water only"}]}, ["reprompt"], [1001], old) == ""


def test_a_plan_for_an_artists_version_says_what_it_leaves_out(show):
    order = _order(show, "Darker")
    order["body"].update(made_from=order["body"]["current"], version="sh1_look_v009")
    got = revise.revise_order(order, show.parent.parent, ask=_choose(fix="reprompt", prompts=[{"node": revise.STILL_NODE, "prompt": "Dark pines"}]))
    assert "not in it" in got["summary"] and "sh1_look_v009" in got["summary"]


def test_an_endless_answer_is_cut_off_and_asked_again(monkeypatch):
    """test03_001_0040: the local model wrote 25,000 tokens into one field, and the plan never came."""
    sent, answers = [], ['{"understood": "darker darker darker', '{"understood": "Darker."}']

    class Reply:
        def __init__(self, text):
            self.text = text

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"message": {"content": self.text}}).encode()

    def urlopen(req, timeout):
        sent.append(json.loads(req.data)["options"])
        return Reply(answers[min(len(sent), 2) - 1])

    monkeypatch.setattr(revise.urllib.request, "urlopen", urlopen)
    cfg = type("C", (), {"host": "http://x", "model": "m", "num_ctx": 100, "temperature": 0.2})()
    assert revise._qwen(cfg, "q", [], {"understood": {"type": "string"}}) == {"understood": "Darker."}
    assert sent[0]["num_predict"] == revise.LONGEST and sent[1]["temperature"] > sent[0]["temperature"]
    answers[1] = answers[0]
    with pytest.raises(ValueError, match="local model"):
        revise._qwen(cfg, "q", [], {"understood": {"type": "string"}})


def _from_a_plate(show, frames=10, kind="edit"):
    """The look was made from a cleaned-up picture of `frames` frames, by a workflow without prompts (test03_001_0040)."""
    before = show / "work/sh1/cleanup/v001"
    before.mkdir(parents=True)
    for n in range(1001, 1001 + frames):
        with OpenEXR.File({"type": OpenEXR.scanlineimage}, {"RGB": np.full((90, 160, 3), 0.4, np.float16)}) as f:
            f.write(str(before / f"c.{n}.exr"))
    path = show / "supervisor/chain/a.json"
    rep = json.loads(path.read_text())
    rep["tasks"][0]["plate"] = str(before / "c.####.exr")
    rep["spec"]["tasks"][0]["then_comp"] = {"kind": kind}
    rep["spec"]["tasks"][0]["entry"]["frames"] = frames
    path.write_text(json.dumps(rep))
    return str(before / "c.####.exr")


BEFORE = {"fix": "from_before", "frame": 1005, "still_prompt": "Make it deep night, with a small fire", "edit_prompt": "Change the day to deep night", "use_reference": False}


def test_a_lost_camera_move_is_fixed_from_the_picture_before(show):
    before, sent = _from_a_plate(show), []
    _go(show, _choose(**BEFORE), lambda spec, path: sent.append(spec) or "j", _order(show, "The camera move doesn't match the cleanup version"))
    (task,) = sent[0]["tasks"]
    start = task["entry"]["inputs"]["Start Flow"]
    assert sent[0]["plate"] == before and task["entry"]["frames"] == 10 and task["entry"]["set"]["Write shot"]["max_frames"] == 10
    assert start["keyframe_time"] == "0.167" and start["clip_seconds"] == "1.000"  # 10 frames, held to the 24 the model gets
    assert task["estimate_usd"] == pytest.approx(0.234) and task["then_comp"] == {"kind": "edit"}


def test_the_picture_before_is_only_offered_where_the_shot_is_an_edit(show):
    _from_a_plate(show, kind="generate")
    base = revise.base_of(show, "sh1", _order(show)["body"]["current"])
    assert "from_before" not in revise.possible(base, list(range(1001, 1025)), (160, 90))
    _order_path = show / "supervisor/chain/a.json"
    _order_path.write_text(_order_path.read_text().replace('"generate"', '"edit"'))
    base = revise.base_of(show, "sh1", _order(show)["body"]["current"])
    assert "from_before" in revise.possible(base, list(range(1001, 1025)), (160, 90))


def test_a_workflow_without_prompts_is_not_offered_new_prompts(show):
    """v003 of test03_001_0040 came from a saved video: the agent kept naming prompts that weren't there."""
    asked = []
    _from_a_plate(show)
    g = draft.read(show / "work/sh1/look/workflows/look-draft-v001.py")
    assert "reprompt" in revise.possible(revise.base_of(show, "sh1", _order(show)["body"]["current"]), [1001], (160, 90), revise.prompt_nodes(g, {}))
    assert "reprompt" not in revise.possible(revise.base_of(show, "sh1", _order(show)["body"]["current"]), [1001], (160, 90), {})
    revise.choose("q", ["from_before", "ask"], lambda q, f: asked.append(q) or {"says_what_to_change": True, "kind": "lost_the_plate", "understood": "x", "why": "y"})
    assert "lost_the_plate" in asked[0] and "camera_or_timing" not in asked[0]


def test_a_short_clip_is_held_to_what_the_model_takes(tmp_path, monkeypatch):
    from PIL import Image

    wrote = []
    monkeypatch.setattr(revise, "_view", lambda p, *a, **k: iter([(1001, Image.new("RGB", (160, 90))), (1002, Image.new("RGB", (160, 90), "red"))]))

    class P:
        class stdin:  # noqa: N801
            write = staticmethod(wrote.append)
            close = staticmethod(lambda: None)

        def __init__(self, *a, **k): ...

        def wait(self):
            return 0

    monkeypatch.setattr(revise.subprocess, "Popen", P)
    monkeypatch.setattr(revise, "squeeze", lambda f, m, out: out)
    revise.REAL_CLIP("x.####.exr", tmp_path / "c.mp4", 24.0)
    assert len(wrote) == revise.SHORTEST and wrote[-1] == wrote[1] != wrote[0]


def test_a_version_from_a_saved_video_goes_back_to_the_workflow_that_made_the_video(show):
    """test03_001_0010 v004: v003's video written again without its black border, by a workflow without prompts."""
    work = show / "work/sh1/look"
    bare = (work / "workflows/look-draft-v001.py").with_name("look-from-saved-video-v001.py")
    bare.write_text("# no prompts here")
    rep = json.loads((show / "supervisor/chain/a.json").read_text())
    rep["tasks"][0]["status"] = "ok"
    rep["spec"]["tasks"][0]["entry"]["frames"] = 144
    (show / "supervisor/chain/a.json").write_text(json.dumps(rep))
    rep["spec"]["tasks"][0]["entry"].update(workflow=str(bare), set={"MOV to EXR (shot)": {"video": "x.mp4"}})
    rep["tasks"][0].update(output=f"{work}/v004/sh1_look.####.exr", cost=None)
    (show / "supervisor/chain/b.json").write_text(json.dumps(rep))
    real = draft.read
    draft_read = lambda p: draft.Graph() if "from-saved-video" in str(p) else real(p)  # noqa: E731
    with pytest.MonkeyPatch.context() as m:
        m.setattr(revise.draft, "read", draft_read)
        base = revise.base_of(show, "sh1", f"{work}/v004/sh1_look.####.exr")
    assert base["draft"].name == "look-draft-v001.py" and base["task"]["entry"]["frames"] == 144 and base["cost"] == 0.5


OLD = "buoy_left: left float | remove it\nbuoy_right: right float | remove it"


def _cleanup(show, again=False):
    """A cleanup whose paint carries what the look made; `again`: the version came from an earlier rerun of the paint alone."""
    out = lambda t, v="v001": str(show / f"work/sh1/{t}/{v}/{t}.####.exr")  # noqa: E731
    tasks = [{"task": t, "description": OLD if t.startswith("cleanup") else ""} for t in ("denoise", "lens_distortion", "cleanup_look", "cleanup_paint", "comp")]
    chain = show / "supervisor/chain"
    (chain / "a.json").unlink()
    (chain / "b.json").write_text(json.dumps({"shot": "sh1", "spec": {"shot": "sh1", "show_dir": str(show), "plate": "/p.####.exr", "tasks": tasks}, "tasks": [
        {"task": t["task"], "status": "ok", "plate": "", "output": out(t["task"]), "cost": {"usd": c}} for t, c in zip(tasks, (0, 0, 0.268, 0.0834, 0), strict=True)]}))
    if again:
        done = [[t, out(t)] for t in ("denoise", "lens_distortion", "cleanup_look")]
        (chain / "c.json").write_text(json.dumps({"shot": "sh1", "spec": {"shot": "sh1", "show_dir": str(show), "plate": out("cleanup_look"), "done": done, "tasks": tasks[3:]},
                                                  "tasks": [{"task": "cleanup_paint", "status": "ok", "plate": out("cleanup_look"), "output": out("cleanup_paint", "v002"), "cost": {"usd": 0.0834}}]}))
    current = out("cleanup_paint", "v002" if again else "v001")
    folder = (show / "work/sh1/cleanup_paint") / ("v002" if again else "v001")
    folder.mkdir(parents=True)
    shutil.copyfile(show / "work/sh1/look/v003/sh1_look.1001.exr", folder / "cleanup_paint.1001.exr")
    order = _order(show, "Remove the ropes too")
    order["body"].update(task="cleanup_paint", work_dir=str(show / "work/sh1/cleanup_paint"), current=current)
    return order, out


@pytest.mark.parametrize("again", [False, True])
def test_new_objects_start_from_the_look_that_makes_their_masks(show, again):
    """test03_001_0020 v002: two ropes were added to the paint alone, which has no mask for them, so nothing changed."""
    order, out = _cleanup(show, again)
    new = OLD + "\nrope_left: left rope | remove it\nrope_right: right rope | remove it"
    sent = []
    _go(show, _choose(fix="rerun", description=new), lambda spec, path: sent.append(spec) or "j", order)
    (spec,) = sent
    assert [t["task"] for t in spec["tasks"]] == ["cleanup_look", "cleanup_paint", "comp"] and spec["plate"] == out("lens_distortion")
    assert [d[0] for d in spec["done"]] == ["denoise", "lens_distortion"] and all(t["description"] == new for t in spec["tasks"][:2]) and spec["tasks"][2]["description"] == ""
    assert [t.get("estimate_usd") for t in spec["tasks"]] == [pytest.approx(0.536), pytest.approx(0.1668), None]  # four objects instead of two
