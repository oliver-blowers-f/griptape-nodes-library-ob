"""After the picture is approved: HDR, size, lens and grain in one comp job. No farm, no model, nothing paid."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import OpenEXR
import pytest

from ob_tools.agents import comp, draft, orders, resume, revise
from ob_tools.core import finish
from ob_tools.core.recomp import read_exr, rgb

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import farm_chain as fc  # noqa: E402

W, H = 320, 180


def _write(path, image, **header):
    path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File({"type": OpenEXR.scanlineimage, **header}, {"RGB": image.astype(np.float16)}).write(str(path))


def _plate(show, shot, frames=6, grain=0.05, first=1001):
    """A plate with grain, and its denoised version."""
    ramp = np.repeat(np.linspace(0.05, 0.8, W, dtype=np.float32)[None, :, None], H, 0).repeat(3, 2)
    rng = np.random.default_rng(1)
    for n in range(first, first + frames):
        _write(show / "work" / shot / "denoise" / "v001" / f"{shot}_denoise.{n}.exr", ramp)
        _write(show / "in" / shot / f"p.{n}.exr", ramp * (1 + grain * rng.normal(size=ramp.shape)))
    return str(show / "in" / shot / "p.####.exr")


@pytest.fixture
def show(tmp_path, monkeypatch):
    s = tmp_path / "shows" / "s"
    shots = [{"shot": n, "plate": _plate(s, n, grain=g), "spend_cap_shot": 2.0} for n, g in (("q_0010", 0.0), ("q_0020", 0.0), ("q_0030", 0.06))]
    (s / "project.json").write_text(json.dumps({"shots": shots}))
    for n in range(1001, 1025):
        _write(s / "work/q_0030/gen/v001" / f"q_0030_gen.{n}.exr", np.full((90, 160, 3), 0.2, np.float32))
    monkeypatch.setattr(revise, "make_hdr_clips", lambda pattern, plan, folder, fps: [folder / f"clip_{i + 1}.mp4" for i in range(len(plan["parts"]))])
    monkeypatch.setenv("CSSTUDIO_ROOT", str(tmp_path))
    return s


def _body(show, shot="q_0030", kind="generate", **more):
    return {"show_dir": str(show), "shot": shot, "task": "comp", "work_dir": str(show / "work" / shot / "comp"), "kind": kind, "after": "Gen",
            "current": str(show / "work/q_0030/gen/v001/q_0030_gen.####.exr"), "delivery": {"width": W, "height": H}, **more}


def _run(show, sent, **body):
    return comp.comp_order({"id": "20260101T000000_abcdef", "body": _body(show, **body)}, show.parent.parent, lambda spec, path: sent.append(spec) or "j")


def test_a_generated_shot_gets_hdr_its_size_and_its_own_grain(show):
    sent = []
    got = _run(show, sent)
    task = sent[0]["tasks"][0]
    given = task["entry"]["inputs"]["Start Flow"]
    assert got["farmq"] == "j" and task["paid"] and task["estimate_usd"] > 0 and task["flow_task"] == "Compositing"
    assert given["delivery_size"] == f"{W}x{H}" and given["clip_1"] and given["grain"] == "medium" and given["stmap"] == ""
    assert "q_0030" in given["grain_plate"] and "own plate" in task["remark"] and task["entry"]["frames"] == 24


def test_grain_is_borrowed_from_the_nearest_shot_that_has_some(show):
    sent = []
    _run(show, sent, shot="q_0010")
    task = sent[0]["tasks"][0]
    assert "borrowed from q_0030" in task["remark"] and "q_0030" in task["entry"]["inputs"]["Start Flow"]["grain_plate"]
    assert comp.neighbours(["a_0010", "q_0010", "q_0020", "q_0030", "q_0040"], "q_0030") == ["q_0020", "q_0040", "q_0010"]


def test_without_any_grain_none_is_added_and_it_says_so(show):
    found = comp.find_grain(show, "q_0010", lambda p, c: "no grain")
    assert found["plate"] == "" and "none added" in found["said"]


def test_over_the_cap_the_comp_asks_with_both_sizes_and_queues_nothing(show):
    d = json.loads((show / "project.json").read_text())
    d["shots"][2]["spend_cap_shot"] = 0.1
    (show / "project.json").write_text(json.dumps(d))
    sent = []
    got = _run(show, sent)
    assert not sent and got["needs_budget"][0]["usd"] > 0 and got["comp"]["kind"] == "generate" and "cap" in got["reason"]


def test_an_edited_shot_is_free_and_goes_back_through_the_lens(show):
    lens = show / "work/q_0030/lens_distortion/v001"
    _write(lens / "q_0030_lens_redistort_stmap.exr", np.zeros((90, 160, 3), np.float32))
    sent = []
    _run(show, sent, kind="edit", undistorted=str(lens / "q_0030_lens.####.exr"), delivery={})
    task = sent[0]["tasks"][0]
    assert not task["paid"] and task["estimate_usd"] == 0 and "clip_1" not in task["entry"]["inputs"]["Start Flow"]
    assert task["entry"]["inputs"]["Start Flow"]["stmap"].endswith("_redistort_stmap.exr") and "distortion is back" in task["remark"]


def test_a_lens_of_another_size_is_not_forced_on(show):
    lens = show / "work/q_0030/lens_distortion/v001"
    _write(lens / "q_0030_lens_redistort_stmap.exr", np.zeros((50, 60, 3), np.float32))
    assert comp.lens_map(show, "q_0030", str(lens / "x.####.exr"), (160, 90)) == ("", "Lens: not put back. The picture is 160x90 and the lens was solved at 60x50.")


# ------------------------------------------------------------------ the pixels
def test_the_comp_has_the_plates_grain_at_the_delivery_size_for_any_length(show, tmp_path):
    out = str(tmp_path / "o" / "c.####.exr")
    src = show / "work/q_0030/gen/v001/q_0030_gen.####.exr"
    plate, clean = str(show / "in/q_0030/p.####.exr"), comp.denoised(show, "q_0030")
    finish.run(str(src), [], out, "medium", plate=plate, clean=clean, size=(W, H), comp=True)
    frames = [read_exr(str(tmp_path / "o" / f"c.{n}.exr"))[1] for n in (1001, 1024)]  # the plate has 6 frames, the picture 24
    for ch in frames:
        assert rgb(ch).shape == (H, W, 3)
        grain = np.dstack([ch[f"GRAIN.{c}"] for c in "RGB"])
        assert 0.5 < finish.grain_level(rgb(ch), rgb(ch) - grain) / finish.grain_level(*_pair(plate, clean)) < 2
    assert not np.allclose(frames[0]["GRAIN.R"], frames[1]["GRAIN.R"])
    # grain again on the comp replaces what is there
    finish.run(out, [], str(tmp_path / "o2" / "c.####.exr"), "none", size=(W, H), comp=True)
    assert np.allclose(rgb(read_exr(str(tmp_path / "o2/c.1001.exr"))[1]), 0.2, atol=0.002)


def _pair(plate, clean):
    return tuple(rgb(read_exr(p.replace("####", "1001"))[1]) for p in (plate, clean))


def test_a_plate_without_grain_is_refused(show):
    with pytest.raises(finish.FinishError, match="no grain"):
        finish.grain_plate(str(show / "in/q_0010/p.####.exr"), comp.denoised(show, "q_0010"))


def test_overscan_is_cut_off_for_delivery(tmp_path):
    window = {"displayWindow": ((0, 0), (95, 53)), "dataWindow": ((-2, -1), (97, 54))}
    image = np.full((56, 100, 3), 0.5, np.float32)
    image[:1] = image[-1:] = 9
    image[:, :2] = image[:, -2:] = 9
    _write(tmp_path / "s.1001.exr", image, **window)
    finish.run(str(tmp_path / "s.####.exr"), [], str(tmp_path / "o/o.####.exr"), "none", size=(96, 54), comp=True)
    h, ch, origin = read_exr(str(tmp_path / "o/o.1001.exr"))
    assert origin == (0, 0) and rgb(ch).shape == (54, 96, 3) and np.allclose(rgb(ch), 0.5)


# ------------------------------------------------------------------ from the farm's report to the comp
def _chain(show, then, **flow):
    spec = {"shot": "q_0030", "show_dir": str(show), "plate": str(show / "in/q_0030/p.####.exr"), "output_template": "x", "brief": "b",
            "tasks": [{"task": "gen", "flow_task": "Gen", "remark": "First version.", "then_comp": then}]}
    told = []
    out = str(show / "work/q_0030/gen/v001/q_0030_gen.####.exr")
    rep = fc.run_chain(spec, runner=lambda c, r, tid, *a: (0, [{"task": tid, "status": "ok", "output": out}], Path(r)), cost=lambda log: None,
                       flow_config="f.json", reporter=lambda *a, **k: told.append(k) or {"ok": True, "flow_task_id": 9, **flow})
    return rep, told, out


def _orders(show):
    return [json.loads(p.read_text()) for p in sorted(orders.inbox(show.parent.parent, "artist", "pending").glob("*.json"))]


def test_the_middle_task_stops_for_approval_and_then_the_comp_is_ordered_once(show):
    rep, told, out = _chain(show, {"kind": "generate", "delivery": {"width": W, "height": H}, "note": "PROXY: judge the picture."})
    assert rep["status"] == "waiting_approval" and told[0]["remark"] == "First version.\nPROXY: judge the picture."
    seen = {"status": "rev", "approved": False, "path": ""}
    look = lambda *a: seen  # noqa: E731
    assert "waiting for Approved" in resume.resume_once(show, look)[0] and _orders(show) == []
    seen.update(status="apr", approved=True, path=out.replace("gen/v001", "gen/v007"))
    assert "not gen" not in resume.resume_once(show, look)[0] and _orders(show) == []  # another version was approved
    seen.update(path=out, no_next=True)
    assert "no Compositing task" in resume.resume_once(show, look)[0] and _orders(show) == []
    seen.pop("no_next")
    resume.resume_once(show, look)
    resume.resume_once(show, look)
    (order,) = _orders(show)
    assert order["kind"] == "comp_task" and order["body"]["current"] == out and order["body"]["kind"] == "generate"


def test_an_artists_approved_version_goes_to_comp_instead_of_the_agents(show):
    _, _, out = _chain(show, {"kind": "generate", "delivery": {"width": W, "height": H}, "note": ""})
    theirs = show / "work/q_0030/gen/v002"
    theirs.mkdir(parents=True)
    for n in (1001, 1002):
        (theirs / f"q_0030_gen.{n}.exr").write_bytes(b"")
    seen = {"status": "apr", "approved": True, "path": str(theirs / "q_0030_gen.%04d.exr")}
    for _ in range(2):
        resume.resume_once(show, lambda *a: seen)
    (order,) = _orders(show)
    assert order["kind"] == "comp_task" and order["body"]["current"] == str(theirs / "q_0030_gen.####.exr") and order["body"]["kind"] == "generate"


def test_a_promoted_workflow_goes_on_to_comp_without_an_approval(show):
    rep, _, out = _chain(show, {"kind": "edit", "auto": True, "note": ""})
    assert rep["status"] == "to_comp"
    resume.resume_once(show, lambda *a: pytest.fail("asked Flow"))
    assert _orders(show)[0]["body"]["kind"] == "edit"


# ------------------------------------------------------------------ notes on a finished comp
def _made_comp(show):
    sent = []
    _run(show, sent)
    out = show / "work/q_0030/comp/v001"
    for n in range(1001, 1025):
        _write(out / f"q_0030_comp.{n}.exr", np.full((H, W, 3), 0.2, np.float32))
    (show / "supervisor" / "chain").mkdir(parents=True, exist_ok=True)
    (show / "supervisor/chain/c.json").write_text(json.dumps({"shot": "q_0030", "spec": sent[0], "tasks": [
        {"task": "comp", "plate": sent[0]["plate"], "output": str(out / "q_0030_comp.####.exr"), "run_dir": "/r/01", "cost": None}]}))
    return {"id": "20260101T000000_abcde1", "body": {
        "show_dir": str(show), "shot": "q_0030", "task": "comp", "flow_task": "Compositing", "work_dir": str(show / "work/q_0030/comp"), "version": "v",
        "current": str(out / "q_0030_comp.####.exr"), "notes": [{"id": 1, "by": "O", "text": "More grain", "version": "", "drawings": []}]}}


def test_more_grain_on_a_comp_is_free_and_never_buys_the_hdr_again(show):
    order, sent = _made_comp(show), []
    order["body"]["choice"] = {"fix": "finish", "hdr": False, "grain": "heavy", "understood": "u", "why": "w"}
    got = revise.revise_order(order, show.parent.parent, None, lambda spec, path: sent.append(spec) or "j")
    task = sent[0]["tasks"][0]
    assert got["cost_usd"] == 0 and not task["paid"] and sent[0]["plate"].endswith("q_0030_comp.####.exr")
    assert task["entry"]["inputs"]["Start Flow"]["grain"] == "heavy" and "clip_1" not in task["entry"]["inputs"]["Start Flow"]


def test_new_hdr_on_a_comp_starts_from_the_approved_picture(show):
    order, sent = _made_comp(show), []
    got = revise.revise_order(order, show.parent.parent, lambda t: {"fix": "finish", "hdr": True, "grain": "medium", "understood": "u", "why": "w"},
                              lambda *a: pytest.fail("queued"))
    assert got["options"][0]["usd"] > 0
    order["id"], order["body"]["choice"] = "20260101T000000_abcde2", got["options"][0]["choice"]
    revise.revise_order(order, show.parent.parent, None, lambda spec, path: sent.append(spec) or "j")
    assert sent[0]["plate"].endswith("q_0030_gen.####.exr") and sent[0]["tasks"][0]["paid"]


def test_the_finish_workflows_take_every_input_the_comp_gives():
    for path in comp.FINISH.values():
        g = draft.read(path)
        have = set(g.of_type("StartFlow").params)
        assert {"grain", "grain_plate", "grain_clean", "stmap", "delivery_size", *draft.START_VALUES} <= have
        assert len([n for n in g.nodes.values() if n.type == "LTXVideoToVideoHDR"]) == next(k for k, v in comp.FINISH.items() if v == path)
