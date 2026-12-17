"""QC: what is measured on a comp, and how the result reaches Flow."""

from __future__ import annotations

import json

import numpy as np
import OpenEXR
import pytest

from ob_tools.agents import budget, orders, qc as agent_qc
from ob_tools.core import qc

W, H = 320, 180
RNG = np.random.default_rng(3)


def _frame(path, image, grain=None, tag=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    channels = {c: image[..., k].astype(np.float16) for k, c in enumerate("RGB")}
    if grain is not None:
        channels |= {f"GRAIN.{c}": grain[..., k].astype(np.float16) for k, c in enumerate("RGB")}
    header = {"type": OpenEXR.scanlineimage, "compression": OpenEXR.ZIP_COMPRESSION, **({"chromaticities": qc.ACESCG} if tag else {})}
    OpenEXR.File(header, channels).write(str(path))


def _scene(i):
    x = np.linspace(0.05, 0.6, W, dtype=np.float32)
    return np.repeat(np.roll(x, 2 * i)[None, :, None], H, 0).repeat(3, 2)


def _comp(tmp_path, n=10, level=0.05, **frames):
    """A clean comp; `frames` = {"f1003": function(image)} to spoil one."""
    for i in range(n):
        g = _scene(i) * level * RNG.normal(size=(H, W, 3))
        image = _scene(i) + g
        if change := frames.get(f"f{1001 + i}"):
            image = change(image)
        if image is not None:
            _frame(tmp_path / "c" / f"c.{1001 + i}.exr", image, g)
    return str(tmp_path / "c" / "c.####.exr")


def _plates(tmp_path, level=0.05):
    for i in range(3):
        _frame(tmp_path / "p" / f"p.{1001 + i}.exr", _scene(i) * (1 + level * RNG.normal(size=(H, W, 3))))
        _frame(tmp_path / "d" / f"d.{1001 + i}.exr", _scene(i))
    return {"plate": str(tmp_path / "p/p.####.exr"), "clean": str(tmp_path / "d/d.####.exr")}


def _failed(rows):
    return {r["name"]: r["frames"] for r in rows if r["ok"] is False}


def test_a_good_comp_passes_everything(tmp_path):
    nk = tmp_path / "c" / "c.nk"
    path = _comp(tmp_path)
    nk.write_text(f"Read {{\n inputs 0\n file {path}\n first 1001\n}}\nWrite {{\n file /nowhere/out.####.exr\n}}\n")
    rows = qc.check(path, length=10, size=(W, H), scripts=[nk], **_plates(tmp_path))
    assert _failed(rows) == {} and len([r for r in rows if r["ok"]]) == len(rows), rows


@pytest.mark.parametrize(("spoil", "name", "frame"), [
    ({"f1004": lambda x: None}, "Frames", 1004),
    ({"f1004": lambda x: x * 0}, "Black or empty frames", 1004),
    ({"f1005": lambda x: np.where(x > 0.5, np.nan, x)}, "Broken pixels", 1005),
    ({"f1006": lambda x: np.minimum(x, 0.3)}, "Highlights", 1006),
    ({"f1006": lambda x: x * 1.6}, "Flicker and jumps", 1006),
    ({"f1003": lambda x: x[:90]}, "Resolution", 1003)])
def test_each_fault_is_found_on_its_frame(tmp_path, spoil, name, frame):
    if name == "Resolution":
        path = _comp(tmp_path)
        _frame(tmp_path / "c/c.1003.exr", _scene(2)[:90])
    else:
        path = _comp(tmp_path, **spoil)
    failed = _failed(qc.check(path, size=(W, H)))
    assert frame in failed[name]


def test_an_unreadable_frame_length_grain_tag_and_script(tmp_path):
    path = _comp(tmp_path, level=0.005)
    (tmp_path / "c/c.1002.exr").write_bytes(b"")
    _frame(tmp_path / "c/c.1003.exr", _scene(2), tag=False)
    nk = tmp_path / "c.nk"
    nk.write_text('Read {\n file "/gone/a.####.exr"\n}\n')
    failed = _failed(qc.check(path, length=24, scripts=[nk], **_plates(tmp_path)))
    assert {"Readable", "Frames", "Grain", "Colourspace", "Nuke script"} <= set(failed) and failed["Readable"] == [1002]


def test_a_fade_is_not_flicker():
    assert qc.jumps([0.5 * 0.7**i for i in range(10)]) == [] and qc.jumps([0.5] * 4 + [0.9] + [0.5] * 4) == [4, 5]


# ------------------------------------------------------------------ the agent and Flow
class Flow:
    """A shot whose Compositing is approved."""

    def __init__(self, path):
        self.comp = {"id": 5, "content": "Compositing", "entity": {"type": "Shot", "id": 1, "name": "sh1"}, "sg_status_list": "apr", "project": {"id": 2}}
        self.task = {"id": 6, "content": "QC", "entity": {"type": "Shot", "id": 1, "name": "sh1"}, "sg_status_list": "wtg", "project": {"id": 2}}
        self.version = {"id": 8, "code": "sh1_comp_v001", "sg_path_to_frames": path, "sg_status_list": "rev"}
        self.notes, self.uploads, self.replies = [], [], []

    def find(self, entity, filters, fields=None, order=None):
        if entity == "Task":
            return [t for t in (self.comp, self.task) if filters[0][0] != "id" or filters[0][2] == t["id"]]
        return {"Version": [self.version], "Reply": self.replies}.get(entity, [])

    def update(self, entity, id_, data):
        if data.get("sg_status_list") == "hld":
            raise RuntimeError("no such status")
        next(t for t in (self.comp, self.task) if t["id"] == id_).update(data)

    def create(self, entity, data):
        self.notes.append((entity, data))
        return {"id": 100 + len(self.notes)}

    def upload(self, entity, id_, path, field_name=""):
        self.uploads.append((id_, path))


@pytest.fixture
def show(tmp_path):
    s = tmp_path / "shows" / "s"
    (s / "supervisor" / "chain").mkdir(parents=True)
    (s / "flow_config.json").write_text(json.dumps({"projects": ["P"]}))
    (s / "project.json").write_text(json.dumps({"shots": [{"shot": "sh1", "plate": "/p.####.exr", "brief": "b"}]}))
    return s


def _finish(root, **result):
    (path,) = orders.inbox(root, "artist", "pending").glob("*.json")
    order = json.loads(path.read_text())
    path.unlink()
    done = orders.inbox(root, "artist", "done")
    done.mkdir(parents=True, exist_ok=True)
    (done / path.name).write_text(json.dumps({**order, "status": "done", "result": result}))
    return order


def _q(passed, *checks, pictures=()):
    return {"passed": passed, "checks": [{"name": n, "ok": ok, "said": "x", "frames": []} for n, ok in checks], "faults": [], "eyes": "", "pictures": list(pictures)}


def test_qc_starts_only_after_approval_and_once_per_version(show, tmp_path):
    sg = Flow("/w/v001/a.####.exr")
    sg.comp["sg_status_list"] = "rev"
    assert agent_qc.poll(show, tmp_path, sg) == []
    sg.comp["sg_status_list"] = "apr"
    agent_qc.poll(show, tmp_path, sg)
    agent_qc.poll(show, tmp_path, sg)
    order = _finish(tmp_path, qc=_q(True, ("Frames", True)))
    assert order["kind"] == "qc_task" and order["body"]["current"] == "/w/v001/a.####.exr" and sg.task["sg_status_list"] == "ip"
    agent_qc.poll(show, tmp_path, sg)
    agent_qc.poll(show, tmp_path, sg)
    assert len(sg.notes) == 1 and "QC passed" in sg.notes[0][1]["content"] and sg.task["sg_status_list"] == "rev" and sg.comp["sg_status_list"] == "apr"


def test_a_failed_qc_proposes_and_waits_for_a_go(show, tmp_path):
    sg = Flow("/w/v001/a.####.exr")
    agent_qc.poll(show, tmp_path, sg)
    _finish(tmp_path, qc=_q(False, ("Grain", False), pictures=["/t/a.jpg"]))
    agent_qc.poll(show, tmp_path, sg)
    on = [d["tasks"][0]["id"] for _, d in sg.notes]
    assert on == [6, 5] and sg.uploads == [(101, "/t/a.jpg")] and "Nothing has started" in sg.notes[1][1]["content"]
    assert sg.comp["sg_status_list"] == "apr" and sg.task["sg_status_list"] == "rev"  # this site has no On Hold
    parked = json.loads((show / "supervisor/budget.json").read_text())["parked"]
    (job,) = parked.values()
    assert job["needs_go"] and job["options"][0]["usd"] == 0 and not list(orders.inbox(tmp_path, "artist", "pending").glob("*"))
    said = budget._talk(show, tmp_path, sg, job, lambda: None)  # nobody answered
    assert said == ""
    sg.replies = [{"id": 900, "content": "go", "user": {"type": "HumanUser"}}]
    budget._talk(show, tmp_path, sg, job, lambda: None)
    (order,) = [json.loads(p.read_text()) for p in orders.inbox(tmp_path, "artist", "pending").glob("*.json")]
    assert order["kind"] == "revise_task" and order["body"]["choice"]["hdr"] is False


def test_other_faults_only_get_a_plan_on_a_go(show, tmp_path):
    sg = Flow("/w/v001/a.####.exr")
    agent_qc.poll(show, tmp_path, sg)
    _finish(tmp_path, qc=_q(False, ("Frames", False)))
    agent_qc.poll(show, tmp_path, sg)
    (job,) = json.loads((show / "supervisor/budget.json").read_text())["parked"].values()
    sg.replies = [{"id": 900, "content": "go", "user": {"type": "HumanUser"}}]
    budget._talk(show, tmp_path, sg, job, lambda: None)
    (order,) = [json.loads(p.read_text()) for p in orders.inbox(tmp_path, "artist", "pending").glob("*.json")]
    assert "choice" not in order["body"] and order["body"]["talk"]


def test_what_the_model_sees_never_fails_a_shot(show, tmp_path):
    path = _comp(tmp_path)
    order = {"id": "20260101T000000_abcdef", "body": {"work_dir": str(show / "work/sh1/qc"), "current": path, "length": 10, "brief": "b"}}
    got = agent_qc.qc_order(order, tmp_path, ask=lambda q, fields: {"faults": [{"frame": 1001, "fault": "melted tree"}, {"frame": 7, "fault": "made up"}]})
    q = got["qc"]
    assert q["passed"] and [f["fault"] for f in q["faults"]] == ["melted tree"] and len(q["pictures"]) == 1
    assert "Worth a look" in agent_qc.report(q, "v") and "melted tree" in agent_qc.report(q, "v")
    broken = agent_qc.qc_order({**order, "id": "x_abcde2"}, tmp_path, ask=lambda q, fields: 1 / 0)
    assert broken["qc"]["passed"] and "didn't run" in broken["qc"]["eyes"]
