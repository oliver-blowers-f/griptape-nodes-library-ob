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
    done = ki.ingest(wd, rows, test_frames=10)[0]
    assert done.frames == 10 and (done.first_frame, done.last_frame) == (1001, 1010)
    assert done.plate.endswith("pine_001_0010_plate.####.exr")
    pub = Path(done.plate).parent
    assert len(list(pub.iterdir())) == 10
    f = next(pub.iterdir())
    assert not os.access(f, os.W_OK) or os.geteuid() == 0
    assert stat.S_IMODE(f.stat().st_mode) == 0o444
    assert len(kw.sequence_files(done.elements[0])) == 10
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
    assert names[:4] == ["Denoise", "Lens", "Cleanup Look", "Cleanup Paint"] and names[-2:] == ["Compositing", "QC"]
    assert set(ft[-2]["upstream"]) == {"Cleanup Paint", "Key", "Sky Replace"} and ft[0]["status"] == "csq"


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
    assert list(tasks) == ["Denoise", "Lens", "Cleanup Look", "Cleanup Paint", "Compositing", "QC"]
    assert tasks["Denoise"]["sg_status_list"] == "csq" and tasks["Lens"]["sg_status_list"] == "wtg"
    assert tasks["Cleanup Look"]["sg_description"].startswith("sign: red sign | remove the red sign")
    assert tasks["Compositing"]["upstream_tasks"] == [{"type": "Task", "id": tasks["Cleanup Paint"]["id"]}]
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
    assert len(made) == 4 and km.seed_studio(studio) == []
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
    assert [t["content"] for t in sg.db["Task"]] == ["Denoise", "Lens", "Cleanup Look", "Cleanup Paint", "Compositing", "QC"]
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


def test_cleanup_runs_on_the_ltx_pair_without_a_wait():
    reply = json.dumps({"tasks": ["cleanup"], "cleanup": ["bug: small dark beetle"]})
    plan = kp.read_plan(reply, "s010", {"denoise", "lens_distortion", "cleanup", "replace_look", "replace", "comp"},
                        frame_count=145)
    tasks = kp.flow_tasks(plan)
    names = [t["name"] for t in tasks]
    assert names == ["Denoise", "Lens", "Cleanup Look", "Cleanup Paint", "Compositing", "QC"]
    look, paint, comp = tasks[2], tasks[3], tasks[4]
    assert look["upstream"] == ["Lens"] and paint["upstream"] == ["Cleanup Look"] and comp["upstream"] == ["Cleanup Paint"]
    assert look["sg_description"] == "bug: small dark beetle | remove the small dark beetle and fill in the background where it was"
    assert look["batch_task"] == "cleanup_look" and look["batch_task"] not in ["replace_look"]  # autopilot_wait default


def test_cleanup_joins_a_replacement_in_the_same_shot():
    reply = json.dumps({"tasks": ["cleanup", "replace_look", "replace"], "cleanup": ["bug: small dark beetle"],
                        "replace": ["stain: red stain on hand | make the stain faint"]})
    plan = kp.read_plan(reply, "s010", {"denoise", "lens_distortion", "cleanup", "replace_look", "replace", "comp"},
                        frame_count=145)
    tasks = kp.flow_tasks(plan)
    assert [t["name"] for t in tasks] == ["Denoise", "Lens", "Replacement Look", "Object Replacement", "Compositing", "QC"]
    assert tasks[2]["sg_description"].splitlines() == [
        "bug: small dark beetle | remove the small dark beetle and fill in the background where it was",
        "stain: red stain on hand | make the stain faint"]


def test_long_shot_cleanup_keeps_the_flux_workflow():
    reply = json.dumps({"tasks": ["cleanup"], "cleanup": ["bug: small dark beetle"]})
    plan = kp.read_plan(reply, "s010", {"denoise", "lens_distortion", "cleanup", "comp"}, frame_count=400)
    assert [t["name"] for t in kp.flow_tasks(plan)] == ["Denoise", "Lens", "Cleanup", "Compositing", "QC"]


def test_adding_shots_to_an_existing_show(tmp_path):
    a = _seq(tmp_path / "A", "clipA", 1, 2)
    b = _seq(tmp_path / "B", "clipB", 1, 2)
    c = _seq(tmp_path / "C", "sc01_sh020_bg", 1, 2)
    existing = [{"shot": "pine_001_0010", "source_plate": a}, {"shot": "pine_001_0020", "source_plate": "/old/x.####.exr"}]
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": a, "brief": "x"}, {"plate_path": b, "brief": "y"},
                                                     {"plate_path": c, "brief": "z"}]), "pine", existing=existing)
    assert [r.shot for r in rows] == ["pine_001_0010", "pine_001_0030", "pine_001_0020"]
    assert rows[0].shot_source == "existing"  # same plate = the same shot, kept
    assert rows[1].shot_source == "counter"  # counter carries on after the show's highest shot
    assert rows[2].shot_source == "new_plate"  # plate named sh020, 0020 exists with another plate


def test_new_plate_is_ingested_as_the_next_plate_version(tmp_path):
    wd = kw.Workdir.at(tmp_path / "wd")
    a = _seq(tmp_path / "A", "sh010_v1", 1, 2)
    b = _seq(tmp_path / "B", "sh010_v2", 1, 2)
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": a, "brief": "x"}]), "pine")
    ki.ingest(wd, rows, test_frames=None)
    rows2 = ks.read_shot_csv(_csv(tmp_path / "t.csv", [{"plate_path": b, "brief": "x"}]), "pine",
                             existing=wd.read_project()["shots"])
    assert rows2[0].shot == rows[0].shot and rows2[0].shot_source == "new_plate"
    ki.ingest(wd, rows2, test_frames=None)
    rec = wd.read_project()["shots"][0]
    assert "/plate/v002/" in rec["plate"] and "/plate/v001/" in rec["plate_history"][0]
    assert (wd.root / "publish" / rows[0].shot / "plate" / "v001").is_dir()  # the old plate stays


def test_show_registry_and_brief_append(tmp_path):
    reg = tmp_path / "shows.json"
    assert kw.registered_show(reg, "Pine 01") == ""
    kw.register_show(reg, "Pine 01", tmp_path / "pine01")
    assert kw.registered_show(reg, "pine_01") == str(tmp_path / "pine01")
    show = tmp_path / "mem"
    km.write_show_brief(show, "Pine", "Client hates flares.")
    km.write_show_brief(show, "Pine", "Keep the sky blue.")
    km.write_show_brief(show, "Pine", "Keep the sky blue.")
    text = (show / "rules" / "show-brief.md").read_text()
    assert "hates flares" in text and text.count("Keep the sky blue.") == 1


def test_provision_existing_shots_and_new_plate_version():
    sg = FakeSG()
    plans = {"demo_001_0010": _approved_plan("demo_001_0010"), "demo_001_0020": _approved_plan("demo_001_0020")}
    kpv.provision(sg, "Demo", "CS Studio Template", [
        {"shot": "demo_001_0010", "scene": "001", "plate": "/w/p.####.exr", "first_frame": 1001, "brief": "a"}], plans)
    sg.db["Shot"][0]["sg_head_in"] = 1005  # changed by hand in Flow
    sg.updates.clear()
    _, actions = kpv.provision(sg, "Demo", "CS Studio Template", [
        {"shot": "demo_001_0010", "scene": "001", "plate": "/w/OTHER.####.exr", "first_frame": 1001, "brief": "a"},
        {"shot": "demo_001_0020", "scene": "001", "plate": "/w/q.####.exr", "brief": "b"}], plans)
    first = sg.db["Shot"][0]
    assert first["sg_cs_plate_path"] == "/w/OTHER.####.exr"  # new plate version
    assert [s["code"] for s in sg.db["Shot"]] == ["demo_001_0010", "demo_001_0020"]
    tasks = {t["content"]: t["sg_status_list"] for t in sg.db["Task"] if t["entity"]["id"] == first["id"]}
    assert tasks["Denoise"] == "csq" and set(v for k, v in tasks.items() if k != "Denoise") == {"wtg"}
    # same plate again: nothing changes
    sg.updates.clear()
    kpv.provision(sg, "Demo", "CS Studio Template", [
        {"shot": "demo_001_0010", "scene": "001", "plate": "/w/OTHER.####.exr", "first_frame": 1001, "brief": "a"}], plans)
    assert not [u for u in sg.updates if u[0] == "Shot"] and not [u for u in sg.updates if u[0] == "Task"]


def test_empty_alias_column_does_not_wipe_brief(tmp_path):
    """Old batch CSVs have task_description AND notes; an empty notes column must not erase the brief."""
    plate = tmp_path / "p.0001.exr"
    plate.write_bytes(b"x")
    csv_file = tmp_path / "s.csv"
    csv_file.write_text(
        "shot,plate_path,task_description,notes\r\n"
        f"a,{plate},Cleanup: remove the buoys,\r\n"
        f"b,{plate},remove the bug,keep it subtle\r\n"
    )
    from ob_tools.core.kickoff.shots import read_rows
    rows = read_rows(csv_file)
    assert rows[0].brief == "Cleanup: remove the buoys"
    assert rows[1].brief == "remove the bug\nkeep it subtle"


def test_existing_shot_takes_a_new_brief_and_is_replanned(tmp_path):
    """A show first kicked off with no briefs: re-running with a CSV that has them must re-plan, not keep 'prep only'."""
    wd = kw.Workdir.at(tmp_path / "wd")
    a = _seq(tmp_path / "A", "sh010_v1", 1, 2)
    rows = ks.read_shot_csv(_csv(tmp_path / "s.csv", [{"plate_path": a, "brief": ""}]), "pine")
    ki.ingest(wd, rows, test_frames=None)
    shot = rows[0].shot
    wd.plan_file(shot).parent.mkdir(parents=True, exist_ok=True)
    wd.plan_file(shot).write_text('{"tasks": ["denoise", "lens_distortion"]}')
    plate = wd.read_project()["shots"][0]["plate"]

    again = ks.read_shot_csv(_csv(tmp_path / "t.csv", [{"plate_path": a, "brief": "remove the buoys"}]), "pine",
                             existing=wd.read_project()["shots"])
    assert again[0].shot_source == "existing"
    notes = ki.update_briefs(wd, again)
    rec = wd.read_project()["shots"][0]
    assert rec["brief"] == "remove the buoys" and rec["plate"] == plate  # brief taken, plate untouched
    assert not any(w.startswith("no brief") for w in rec.get("warnings", []))
    assert not wd.plan_file(shot).exists() and wd.plan_file(shot).with_name(f"{shot}.plan.v001.json").is_file()
    assert notes and "re-planned" in notes[0]

    # same brief again: nothing changes; blank brief never wipes a stored one
    assert ki.update_briefs(wd, again) == []
    blank = ks.read_shot_csv(_csv(tmp_path / "u.csv", [{"plate_path": a, "brief": ""}]), "pine",
                             existing=wd.read_project()["shots"])
    assert ki.update_briefs(wd, blank) == [] and wd.read_project()["shots"][0]["brief"] == "remove the buoys"


def test_provision_client_changes_the_brief():
    """A new brief on a shot already in Flow: new instructions on its tasks, they run again, later tasks wait."""
    sg = FakeSG()
    shots = [{"shot": "demo_001_0010", "scene": "001", "plate": "/w/p.####.exr", "brief": "remove the sign"}]
    kpv.provision(sg, "Demo", "CS Studio Template", shots, {"demo_001_0010": _approved_plan("demo_001_0010")})
    tasks = {t["content"]: t for t in sg.db["Task"]}
    for t in tasks.values():
        t["sg_status_list"] = "apr"  # the whole chain was approved
    plan = kp.read_plan(json.dumps({"tasks": ["cleanup"], "cleanup": ["sign: blue sign"]}), "demo_001_0010", AVAILABLE)
    plan.approved = True
    sg.updates.clear()
    _, actions = kpv.provision(sg, "Demo", "CS Studio Template", [{**shots[0], "brief": "remove the blue sign"}],
                               {"demo_001_0010": plan})
    assert sg.db["Shot"][0]["description"] == "remove the blue sign"
    status = {t["content"]: t["sg_status_list"] for t in sg.db["Task"]}
    changed = [n for n, t in tasks.items() if "blue sign" in (t.get("sg_description") or "")]
    assert changed and all(status[n] in ("csq", "wtg") for n in changed)
    assert status["Denoise"] == "apr" and status["Lens"] == "apr"  # untouched upstream work stays approved
    first = [n for n in changed if all(u["id"] not in {tasks[c]["id"] for c in changed}
                                       for u in tasks[n].get("upstream_tasks") or [])]
    assert all(status[n] == "csq" for n in first)
    if "Compositing" in status:
        assert status["Compositing"] == "wtg"  # waits for the new approval
    # the same brief again changes nothing
    sg.updates.clear()
    kpv.provision(sg, "Demo", "CS Studio Template", [{**shots[0], "brief": "remove the blue sign"}],
                  {"demo_001_0010": plan})
    assert not sg.updates


def test_rebrief_queues_after_a_finished_autopilot_step_and_ignores_reordering():
    sg = FakeSG()
    shots = [{"shot": "demo_001_0010", "scene": "001", "plate": "/w/p.####.exr", "brief": "remove the sign"}]
    kpv.provision(sg, "Demo", "CS Studio Template", shots, {"demo_001_0010": _approved_plan("demo_001_0010")})
    for t in sg.db["Task"]:
        t["sg_status_list"] = "rev"  # autopilot: finished steps sit at Pending Review
    two = kp.read_plan(json.dumps({"tasks": ["cleanup"], "cleanup": ["sign: red sign", "pole: grey pole"]}),
                       "demo_001_0010", AVAILABLE)
    two.approved = True
    kpv.provision(sg, "Demo", "CS Studio Template", [{**shots[0], "brief": "remove the sign and pole"}],
                  {"demo_001_0010": two})
    status = {t["content"]: t["sg_status_list"] for t in sg.db["Task"]}
    assert status["Cleanup Look"] == "csq" and status["Lens"] == "rev"
    for t in sg.db["Task"]:
        t["sg_status_list"] = "rev"
    swapped = kp.read_plan(json.dumps({"tasks": ["cleanup"], "cleanup": ["pole: grey pole", "sign: red sign"]}),
                           "demo_001_0010", AVAILABLE)
    swapped.approved = True
    sg.updates.clear()
    kpv.provision(sg, "Demo", "CS Studio Template", [{**shots[0], "brief": "paint out the sign and the pole"}],
                  {"demo_001_0010": swapped})
    assert not [u for u in sg.updates if u[0] == "Task"]  # same objects, other order: nothing re-runs


def test_an_empty_project_cap_in_flow_is_filled_once():
    class Site(FakeSG):
        def schema_field_read(self, entity):
            return {"sg_cs_project_cap": 1} if entity == "Project" else super().schema_field_read(entity)

    sg = Site()
    sg.db["Project"].append({"type": "Project", "id": 6, "name": "s"})
    kpv.Provisioner(sg).project("s", cap=40)
    assert sg.db["Project"][-1]["sg_cs_project_cap"] == 40
    kpv.Provisioner(sg).project("s", cap=90)
    assert sg.db["Project"][-1]["sg_cs_project_cap"] == 40


def _whole(**m):
    return kp.Plan(shot="s", tasks=["denoise", "lens_distortion"], missing_workflows=[m], delivery={"width": 2560, "height": 1440})


def test_a_generated_shot_skips_the_lens_and_says_it_is_a_proxy():
    tasks = kp.flow_tasks(_whole(name="genai_full_shot", why="new camera move"))  # plans from before "kind" existed too
    assert [(t["name"], t["upstream"]) for t in tasks] == [
        ("Denoise", []), ("Genai Full Shot", ["Denoise"]), ("Compositing", ["Genai Full Shot"]), ("QC", ["Compositing"])]
    assert "PROXY" in tasks[1]["sg_description"] and "2560x1440" in tasks[1]["sg_description"]
    assert kp.run_tasks(_whole(name="genai_full_shot")) == ["denoise"]


def test_an_edited_shot_keeps_the_lens_and_gets_a_comp():
    tasks = kp.flow_tasks(_whole(name="stabilize_static", why="remove the zoom", kind="edit"))
    assert [t["name"] for t in tasks] == ["Denoise", "Lens", "Stabilize Static", "Compositing", "QC"]
    assert tasks[2]["upstream"] == ["Lens"] and "lens distortion" in tasks[2]["sg_description"] and "PROXY" not in tasks[2]["sg_description"]


@pytest.mark.parametrize(("m", "want"), [
    ({"name": "genai_full_shot", "kind": "edit"}, "generate"), ({"name": "shot_extension", "kind": "edit"}, "edit"),
    ({"name": "retime"}, "edit"), ({"name": "new_shot", "why": "Generate a new clip with a video model"}, "generate"),
    ({"name": "pan_up", "kind": "generate"}, "generate")])
def test_kind_of_a_new_task(m, want):
    assert kp.kind_of(m) == want


def test_a_shot_with_a_cleanup_and_a_new_task_is_finished_as_one_picture():
    plan = kp.Plan(shot="s", tasks=["denoise", "lens_distortion", "cleanup", "comp"], cleanup=["a: b c"], missing_workflows=[{"name": "sky_replace"}])
    assert kp.full_picture(plan)["kind"] == "edit" and "lens_distortion" in kp.run_tasks(plan)
