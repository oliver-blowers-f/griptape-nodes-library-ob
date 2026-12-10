"""Kickoff core: CSV reading, shot names, element folders, publish copies, plans."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from ob_tools.core.kickoff import ingest as ki
from ob_tools.core.kickoff import plan as kp
from ob_tools.core.kickoff import shots as ks
from ob_tools.core.kickoff import workdir as kw


def _seq(folder: Path, name: str, first: int, count: int, pad: int = 4) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    for f in range(first, first + count):
        (folder / f"{name}.{f:0{pad}d}.exr").write_bytes(b"x" * (f % 7 + 1))
    return str(folder / f"{name}.{'#' * pad}.exr")


def _csv(path: Path, rows: list[dict[str, str]]) -> Path:
    cols = list(rows[0])
    path.write_text(",".join(cols) + "\n" + "\n".join(",".join(f'"{r.get(c, "")}"' for c in cols) for r in rows) + "\n")
    return path


# --------------------------------------------------------------------------- shot names

@pytest.mark.parametrize("path,code,expect", [
    ("/p/scenes/001/sh_0010/plate/v001/pine_001_0010_plate_exr_v001.######.exr", "pine", ("001", "0010")),
    ("/p/scenes/001/sh_0010/plate/v001/pine_001_0010_plate_exr_v001.######.exr", "other", ("", "0010")),
    ("/in/sc02_sh050_plate.####.exr", "x", ("002", "0050")),
    ("/in/SH120/plate.####.exr", "x", ("", "0120")),
    ("/in/A001C003_220101_R1AB.####.exr", "x", None),
    ("/in/take_12/plate_v003.####.exr", "x", None),
])
def test_code_from_name(path, code, expect):
    assert ks.code_from_name(path, code) == expect


def test_scene_from_name():
    assert ks.scene_from_name("/p/scenes/002/x/plate.####.exr") == "002"
    assert ks.scene_from_name("/in/sc3_bg.####.exr") == "003"
    assert ks.scene_from_name("/in/plate.####.exr") == ""


def test_names_counter_and_from_files(tmp_path):
    a = _seq(tmp_path / "in" / "A", "clipA", 1001, 3)
    b = _seq(tmp_path / "in" / "B", "sc01_sh020_bg", 1001, 3)
    c = _seq(tmp_path / "in" / "C", "clipC", 1001, 3)
    csv = _csv(tmp_path / "s.csv", [
        {"plate_path": a, "brief": "remove the sign"},
        {"plate_path": b, "brief": "remove the bin"},
        {"plate_path": c, "brief": ""},
    ])
    rows = ks.read_shot_csv(csv, "Demo Show")
    assert [r.shot for r in rows] == ["demoshow_001_0030", "demoshow_001_0020", "demoshow_001_0040"]
    assert [r.shot_source for r in rows] == ["counter", "name", "counter"]
    assert any("no brief" in w for w in rows[2].warnings)


def test_counter_starts_at_10(tmp_path):
    a = _seq(tmp_path / "A", "clipA", 1, 2)
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": a, "brief": "x"}]), "pine")
    assert rows[0].shot == "pine_001_0010"


def test_csv_errors(tmp_path):
    with pytest.raises(ks.ShotCsvError, match="needs column"):
        ks.read_rows(_csv(tmp_path / "a.csv", [{"plate": "x"}]))
    with pytest.raises(ks.ShotCsvError, match="plate not found"):
        ks.read_shot_csv(_csv(tmp_path / "b.csv", [{"plate_path": "/nope/a.####.exr", "brief": "x"}]), "p")
    a = _seq(tmp_path / "A", "sh010", 1, 2)
    b = _seq(tmp_path / "B", "sh010", 1, 2)
    with pytest.raises(ks.ShotCsvError, match="same shot name"):
        ks.read_shot_csv(_csv(tmp_path / "c.csv", [{"plate_path": a, "brief": "x"}, {"plate_path": b, "brief": "y"}]), "p")


def test_column_aliases(tmp_path):
    a = _seq(tmp_path / "A", "clip", 1, 2)
    rows = ks.read_rows(_csv(tmp_path / "s.csv", [{"Plate": a, "Description": "hi", "Colorspace": "ACEScg", "First": "1"}]))
    assert rows[0].brief == "hi" and rows[0].colourspace == "ACEScg" and rows[0].first_frame == 1


# --------------------------------------------------------------------------- elements

def test_elements_found_by_shot_subfolder(tmp_path):
    plate = _seq(tmp_path / "job" / "plates" / "sh050", "sh050_plate", 1001, 2)
    el = tmp_path / "job" / "elements" / "sh050"
    _seq(el, "sky", 1001, 2)
    (el / "ref.jpg").write_bytes(b"j")
    (tmp_path / "job" / "elements" / "sh060").mkdir(parents=True)
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": plate, "brief": "new sky"}]), "job")
    assert rows[0].elements_dir == str(el)
    assert sorted(Path(e).name for e in rows[0].elements) == ["ref.jpg", "sky.####.exr"]


def test_elements_not_borrowed_from_other_shot(tmp_path):
    plate = _seq(tmp_path / "job" / "plates" / "clipA", "clipA", 1, 2)
    (tmp_path / "job" / "elements" / "sh060").mkdir(parents=True)
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": plate, "brief": "x"}]), "job")
    assert rows[0].elements_dir == "" and rows[0].elements == []


def test_elements_from_csv_folder(tmp_path):
    plate = _seq(tmp_path / "A", "clip", 1, 2)
    el = tmp_path / "els"
    el.mkdir()
    (el / "logo.png").write_bytes(b"p")
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": plate, "brief": "x", "elements": str(el)}]), "p")
    assert rows[0].elements == [str(el / "logo.png")]


# --------------------------------------------------------------------------- working directory

def test_ingest_copies_test_frames_read_only(tmp_path):
    plate = _seq(tmp_path / "in", "clipA", 1001, 40)
    el = tmp_path / "els"
    _seq(el, "sky", 1, 40)
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": plate, "brief": "x", "elements": str(el)}]), "pine")
    wd = kw.Workdir.at(tmp_path / "proj")
    done = ki.ingest(wd, rows, test_frames=10)[0]  # raised to the minimum the video model takes
    assert done.frames == 24 and (done.first_frame, done.last_frame) == (1001, 1024)
    assert done.plate.endswith("pine_001_0010_plate.####.exr")
    pub = Path(done.plate).parent
    assert len(list(pub.iterdir())) == 24
    f = next(pub.iterdir())
    assert not os.access(f, os.W_OK) or os.geteuid() == 0
    assert stat.S_IMODE(f.stat().st_mode) == 0o444
    assert len(kw.sequence_files(done.elements[0])) == 24
    proj = json.loads(wd.project_file.read_text())
    assert proj["shots"][0]["shot"] == "pine_001_0010" and proj["test_frames"] == 10
    # re-run copies nothing new and keeps it read-only
    again = ki.ingest(wd, rows, test_frames=10)[0]
    assert again.plate == done.plate


def test_ingest_respects_first_frame_and_full_range(tmp_path):
    plate = _seq(tmp_path / "in", "clipA", 1001, 50)
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": plate, "brief": "x", "first_frame": "1010"}]), "p")
    wd = kw.Workdir.at(tmp_path / "proj")
    d = ki.ingest(wd, rows, test_frames=30)[0]
    assert (d.first_frame, d.last_frame) == (1010, 1039)
    d2 = ki.ingest(kw.Workdir.at(tmp_path / "proj2"), rows, test_frames=0)[0]
    assert d2.frames == 41


def test_publish_version_locks_copy(tmp_path):
    wd = kw.Workdir.at(tmp_path)
    work = wd.work_dir("s", "cleanup", 2)
    work.mkdir(parents=True)
    (work / "a.0001.exr").write_bytes(b"1")
    pub = kw.publish_version(work, wd.publish_dir("s", "cleanup", 2))
    assert (pub / "a.0001.exr").read_bytes() == b"1"
    assert stat.S_IMODE(pub.stat().st_mode) == 0o555
    assert wd.next_version(pub.parent) == 3
    kw.make_writable(pub)


# --------------------------------------------------------------------------- plans

AVAILABLE = {"denoise", "lens_distortion", "cleanup", "replace_look", "replace", "comp"}


def test_read_plan_fills_always_tasks_and_order():
    reply = json.dumps({"shot": "s", "summary": "remove buoys", "tasks": ["cleanup"],
                        "cleanup": ["buoy_left: left orange buoy", "rope: right rope"], "confidence": "high"})
    p = kp.read_plan("```json\n" + reply + "\n```", "s", AVAILABLE)
    assert p.tasks == ["denoise", "lens_distortion", "cleanup", "comp"]
    assert p.cleanup == ["buoy_left: left orange buoy", "rope: right rope"]


def test_read_plan_pairs_replace_and_refuses_long_shots():
    reply = json.dumps({"tasks": ["replace"], "replace": ["boot: brown boot | black leather boot"]})
    p = kp.read_plan(reply, "s", AVAILABLE, frame_count=100)
    assert p.tasks == ["denoise", "lens_distortion", "replace_look", "replace", "comp"]
    long = kp.read_plan(reply, "s", AVAILABLE, frame_count=300)
    assert "replace" not in long.tasks and long.questions and long.warnings


def test_read_plan_missing_workflows_and_moderation():
    reply = json.dumps({"tasks": ["key", "cleanup"], "cleanup": ["print: bloody handprint"],
                        "missing_workflows": [{"name": "sky_replace", "why": "new sky"}], "confidence": "high",
                        "questions": ["which sky?"]})
    p = kp.read_plan(reply, "s", AVAILABLE)
    assert p.cleanup == ["print: red stain handprint"]
    assert {m["name"] for m in p.missing_workflows} == {"sky_replace", "key"}
    assert p.confidence == "medium"
    ft = kp.flow_tasks(p)
    names = [t["name"] for t in ft]
    assert names[:4] == ["Denoise", "Lens", "Cleanup", "Compositing"]
    assert ft[3]["upstream"] == ["Cleanup"] and ft[0]["status"] == "csq"
    assert {"Key", "Sky Replace"} <= set(names)


def test_read_plan_errors():
    with pytest.raises(kp.PlanError, match="no JSON"):
        kp.read_plan("I think we should remove it", "s", AVAILABLE)
    with pytest.raises(kp.PlanError, match="change"):
        kp.read_plan(json.dumps({"replace": ["boot: brown boot"]}), "s", AVAILABLE)


def test_instructions_and_review_table(tmp_path):
    text = kp.instructions("s", "remove sign", [1, 5, 10], 1920, 1080, 10, ["/x/sky.exr"], memory="no blood")
    assert "remove sign" in text and "sky.exr" in text and "no blood" in text and '"shot": "s"' in text
    p = kp.Plan(shot="s", tasks=["denoise", "lens_distortion", "comp"])
    kp.save_plan(p, tmp_path / "s.plan.json")
    assert kp.load_plan(tmp_path / "s.plan.json").tasks == p.tasks
    assert "| s | Denoise, Lens, Compositing |" in kp.review_table([p])


# --------------------------------------------------------------------------- Flow provisioning

from ob_tools.core.kickoff import provision as kpv  # noqa: E402


class FakeSG:
    def __init__(self) -> None:
        self.db: dict[str, list[dict]] = {"Project": [{"type": "Project", "id": 5, "name": "CS Studio Template"}],
                                          "Step": [{"id": 1, "code": "Denoise", "short_name": "DN"},
                                                   {"id": 2, "code": "Lens", "short_name": "LN"},
                                                   {"id": 3, "code": "Cleanup", "short_name": "CL"},
                                                   {"id": 4, "code": "Comp", "short_name": "CMP"}],
                                          "Sequence": [], "Shot": [], "Task": []}
        self.next = 100
        self.updates: list[tuple] = []

    def schema_field_read(self, entity):
        return {"Shot": {"sg_cs_plate_path": 1, "sg_head_in": 1, "sg_tail_out": 1, "sg_cs_colourspace": 1},
                "Task": {"sg_description": 1}}.get(entity, {})

    def _match(self, rec, filters):
        for f, op, v in filters:
            val = rec.get(f)
            if isinstance(v, dict):
                if not isinstance(val, dict) or val.get("id") != v["id"]:
                    return False
            elif val != v:
                return False
        return True

    def find(self, entity, filters, fields):
        return [r for r in self.db[entity] if self._match(r, filters)]

    def find_one(self, entity, filters, fields):
        hits = self.find(entity, filters, fields)
        return hits[0] if hits else None

    def create(self, entity, data):
        self.next += 1
        rec = {"type": entity, "id": self.next, **data}
        self.db[entity].append(rec)
        return rec

    def update(self, entity, eid, data):
        self.updates.append((entity, eid, data))
        for r in self.db[entity]:
            if r["id"] == eid:
                r.update(data)


def _approved_plan(shot):
    p = kp.read_plan(json.dumps({"tasks": ["cleanup"], "cleanup": ["sign: red sign"]}), shot, AVAILABLE)
    p.approved = True
    return p


def test_provision_builds_project_from_template_and_reruns_cleanly():
    sg = FakeSG()
    shots = [{"shot": "demo_001_0010", "scene": "001", "plate": "/w/publish/p.####.exr", "first_frame": 1001,
              "last_frame": 1010, "colourspace": "auto", "brief": "remove the sign"},
             {"shot": "demo_001_0020", "scene": "001", "plate": "/w/publish/q.####.exr", "brief": "x"}]
    plans = {"demo_001_0010": _approved_plan("demo_001_0010")}
    dry_project, dry = kpv.provision(sg, "Demo", "CS Studio Template", shots, plans, dry_run=True)
    assert len(sg.db["Project"]) == 1 and any("create Project Demo (from CS Studio Template)" in a for a in dry)
    project, actions = kpv.provision(sg, "Demo", "CS Studio Template", shots, plans)
    made = sg.db["Project"][-1]
    assert made["name"] == "Demo" and made["layout_project"] == {"type": "Project", "id": 5}
    assert [s["code"] for s in sg.db["Shot"]] == ["demo_001_0010"]  # 0020 has no approved plan
    shot = sg.db["Shot"][0]
    assert shot["sg_cs_plate_path"] == "/w/publish/p.####.exr" and shot["sg_head_in"] == 1001
    tasks = {t["content"]: t for t in sg.db["Task"]}
    assert list(tasks) == ["Denoise", "Lens", "Cleanup", "Compositing"]
    assert tasks["Denoise"]["sg_status_list"] == "csq" and tasks["Lens"]["sg_status_list"] == "wtg"
    assert tasks["Cleanup"]["sg_description"] == "sign: red sign"
    assert tasks["Compositing"]["upstream_tasks"] == [{"type": "Task", "id": tasks["Cleanup"]["id"]}]
    assert "step" not in tasks["Compositing"] or tasks["Compositing"]["step"]["id"] == 4
    before = (len(sg.db["Task"]), len(sg.db["Shot"]), len(sg.db["Project"]))
    _, again = kpv.provision(sg, "Demo", "CS Studio Template", shots, plans)
    assert (len(sg.db["Task"]), len(sg.db["Shot"]), len(sg.db["Project"])) == before
    assert any("found Project Demo" in a for a in again)


def test_provision_missing_template_fails():
    with pytest.raises(kpv.ProvisionError, match="template"):
        kpv.provision(FakeSG(), "Demo", "Nope", [], {})


# --------------------------------------------------------------------------- memory

from ob_tools.core.kickoff import memory as km  # noqa: E402


def test_memory_layers(tmp_path):
    studio, show = tmp_path / "studio", tmp_path / "show"
    made = km.seed_studio(studio)
    assert len(made) == 3 and km.seed_studio(studio) == []
    assert stat.S_IMODE((studio / "rules" / "prompt-rules.md").stat().st_mode) == 0o444
    km.write_show_brief(show, "Demo", "Client hates lens flares.")
    km.observe(show, "demo_001_0010", "cleanup: 'red sign' matched first try")
    text = km.read_memory(studio, show)
    assert text.index("STUDIO RULES") < text.index("SHOW RULES") < text.index("RECENT OBSERVATIONS")
    assert "sleeper" in text and "Nuke script" in text and "lens flares" in text and "matched first try" in text
    assert "---" not in text.split("RECENT")[0].split("STUDIO RULES:")[1][:5]
    assert km.read_memory(None, tmp_path / "nothing") == ""


# --------------------------------------------------------------------------- kickoff_flow (bridge side)

import importlib.util as _ilu  # noqa: E402


def _kflow():
    path = Path(__file__).resolve().parents[1] / "batch" / "kickoff_flow.py"
    spec = _ilu.spec_from_file_location("kickoff_flow", path)
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _kickoff_wd(tmp_path):
    from ob_tools.core.kickoff.workdir import Workdir

    wd = Workdir.at(tmp_path / "wd")
    wd.create()
    wd.update_project(name="Demo", template="CS Studio Template", spend_cap_project=25.0, shots=[
        {"shot": "demo_001_0010", "scene": "001", "plate": str(wd.publish_dir("demo_001_0010", "plate")
                                                              / "demo_001_0010_plate.####.exr"),
         "first_frame": 1001, "last_frame": 1010, "brief": "remove the sign"}])
    base = tmp_path / "flow_config.json"
    base.write_text(json.dumps({"site": "https://x.shotgrid.autodesk.com", "script_name": "s", "projects": ["Pine"],
                                "tasks_file": "tasks.json", "autopilot": False}))
    return wd, base


def test_kickoff_flow_bridge_config(tmp_path):
    kf = _kflow()
    wd, base = _kickoff_wd(tmp_path)
    cfg = json.loads(kf.bridge_config(wd, base).read_text())
    assert cfg["projects"] == ["Demo"] and cfg["autopilot"] is True and cfg["publish_outputs"] is True
    assert cfg["work_dir"] == str(wd.runs) and cfg["spend_cap_project"] == 25.0
    assert cfg["output_template"].startswith("../../../../work/{shot}/{task}/v###/")
    assert Path(cfg["tasks_file"]).is_absolute()
    # the output template, applied to the published plate, lands in WD/work/<shot>/...
    import os
    plate = wd.read_project()["shots"][0]["plate"]
    out = os.path.normpath(os.path.join(os.path.dirname(plate), cfg["output_template"]))
    assert out == str(wd.root / "work" / "{shot}" / "{task}" / "v###" / "{shot}_{task}.####.exr")
    # the bridge accepts it
    import flow_bridge as fb
    assert fb.load_flow_config(wd.root / "flow_config.json").autopilot is True


def test_kickoff_flow_provision_needs_approval_then_builds(tmp_path, capsys):
    kf = _kflow()
    wd, base = _kickoff_wd(tmp_path)
    plan = _approved_plan("demo_001_0010")
    plan.approved = False
    kp.save_plan(plan, wd.plan_file("demo_001_0010"))
    sg = FakeSG()
    assert kf.main(["--config", str(base), "provision", "--workdir", str(wd.root)], sg=sg) == 1
    assert "no approved plans" in capsys.readouterr().out
    plan.approved = True
    kp.save_plan(plan, wd.plan_file("demo_001_0010"))
    assert kf.main(["--config", str(base), "provision", "--workdir", str(wd.root)], sg=sg) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["ok"] and reply["project"]["name"] == "Demo"
    assert [t["content"] for t in sg.db["Task"]] == ["Denoise", "Lens", "Cleanup", "Compositing"]
    assert wd.read_project()["flow_project_id"] == reply["project"]["id"]
    assert (wd.root / "flow_config.json").is_file()


def test_kickoff_flow_progress(tmp_path, capsys):
    kf = _kflow()
    wd, base = _kickoff_wd(tmp_path)
    wd.update_project(flow_project_id=7)
    sg = FakeSG()
    sg.db["Task"] = [{"type": "Task", "id": 1, "project": {"type": "Project", "id": 7}, "content": "Denoise",
                      "sg_status_list": "rev", "entity": {"name": "demo_001_0010"}, "sg_cs_cost": 0},
                     {"type": "Task", "id": 2, "project": {"type": "Project", "id": 7}, "content": "Cleanup",
                      "sg_status_list": "csr", "entity": {"name": "demo_001_0010"}, "sg_cs_cost": 0.5}]
    assert kf.main(["--config", str(base), "progress", "--workdir", str(wd.root)], sg=sg) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["tasks_done"] == 1 and reply["tasks"] == 2 and reply["cost_usd"] == 0.5
    assert reply["bridge_running"] is False


def test_kickoff_flow_stop_without_bridge(tmp_path, capsys):
    kf = _kflow()
    wd, base = _kickoff_wd(tmp_path)
    assert kf.main(["--config", str(base), "stop", "--workdir", str(wd.root)]) == 0
    assert json.loads(capsys.readouterr().out)["stopped"] is None


# --------------------------------------------------------------------------- widget data (editor.py)

from ob_tools.core.kickoff import editor as ke  # noqa: E402


def test_csv_editor_round_trip_and_preview(tmp_path):
    plate = _seq(tmp_path / "plates" / "sh_0020", "p", 1001, 3)
    rows = [{"plate_path": plate, "brief": "remove the sign"},
            {"plate_path": str(tmp_path / "missing.####.exr"), "brief": ""}]
    path = ke.save_csv_rows(str(tmp_path / "shots.csv"), rows)
    assert path.read_text().splitlines()[0] == "plate_path,brief"
    back = ke.load_csv_rows(str(path))
    assert back[0]["plate_path"] == plate and back[0]["first_frame"] == ""
    prev = ke.preview_rows(back, "Demo")
    assert prev[0]["shot"] == "demo_001_0020" and prev[0]["ok"] and prev[0]["source"] == "name"
    assert not prev[1]["ok"] and "plate not found" in prev[1]["problems"]
    assert any("no brief" in p for p in prev[1]["problems"])
    assert ke.load_csv_rows(str(tmp_path / "nope.csv")) == []


def test_plans_widget_value_apply_and_stale_cards(tmp_path):
    from ob_tools.core.kickoff.workdir import Workdir

    wd = Workdir.at(tmp_path / "wd")
    wd.create()
    wd.update_project(name="Demo", shots=[{"shot": "demo_001_0010", "brief": "remove sign", "frames": 10,
                                           "first_frame": 1001, "last_frame": 1010}])
    plan = kp.read_plan(json.dumps({"tasks": ["cleanup"], "cleanup": ["sign: red sign"],
                                    "replace": ["boot: brown boot | black boot"]}), "demo_001_0010", AVAILABLE)
    kp.save_plan(plan, wd.plan_file("demo_001_0010"))
    value = ke.plans_value(wd)
    card = value["plans"][0]
    assert card["tasks"][0] == "denoise" and card["brief"] == "remove sign" and not card["approved"]
    # edit: drop replacement, change the cleanup line, approve
    card.update(tasks=[t for t in card["tasks"] if t not in ("replace", "replace_look")], replace=[],
                cleanup=["sign: red sign", "pole: metal pole"], approved=True)
    notes = ke.apply_plans_value(wd, value)
    saved = kp.load_plan(wd.plan_file("demo_001_0010"))
    assert saved.approved and saved.cleanup == ["sign: red sign", "pole: metal pole"]
    assert "replace" not in saved.tasks and "replace_look" not in saved.tasks and saved.tasks[-1] == "comp"
    assert notes == ["demo_001_0010: edited in review"]
    # a card made from an older plan is ignored (replanned shot keeps its new plan)
    old = {"plans": [{**card, "stamp": "stale", "approved": False, "cleanup": []}]}
    notes = ke.apply_plans_value(wd, old)
    assert kp.load_plan(wd.plan_file("demo_001_0010")).approved and "card ignored" in notes[0]
    # approve-all and hold
    ke.apply_plans_value(wd, {}, approve_all=True, hold={"demo_001_0010"})
    assert not kp.load_plan(wd.plan_file("demo_001_0010")).approved


def test_prep_only_plan_has_no_comp():
    p = kp.read_plan(json.dumps({"summary": "prep only", "tasks": []}), "s", AVAILABLE)
    assert p.tasks == ["denoise", "lens_distortion"]
    assert [t["name"] for t in kp.flow_tasks(p)] == ["Denoise", "Lens"]
