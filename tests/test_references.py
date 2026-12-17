"""The planner looks in the CSV before asking, asks in a text box, and delivers at plate size."""

from __future__ import annotations

import json

import pytest

from ob_tools.agents import supervise
from ob_tools.core.kickoff import editor as ke
from ob_tools.core.kickoff import plan as kp
from ob_tools.core.kickoff import references as kr
from ob_tools.core.kickoff.workdir import Workdir

AVAILABLE = {"denoise", "lens_distortion", "cleanup", "replace_look", "replace", "comp"}
BRIEF = ("Shot needs to be replaced with a GenAI shot. Should be a pan up shot over the water revealing the island. "
         "Use shot 20 a reference please.")
QUESTIONS = [
    "Shot 20 is named as the reference but was not supplied as a file; please provide its path/frames so the GenAI generation can use it.",
    "Confirm the GenAI shot fully replaces the plate (new pan-up move) rather than adding an object on top.",
    "Plate is 2560x1440; if any LTX-based step is used it must be resized to 1920x1080 - confirm the resize is acceptable.",
]


@pytest.fixture
def show(tmp_path):
    wd = Workdir.at(tmp_path / "shows" / "t")
    wd.create()
    shots = []
    for n, brief in ((10, BRIEF), (20, "Get rid of the buoys."), (30, "Emerald beetle.")):
        name = f"t_001_{n:04d}"
        d = wd.publish_dir(name, "plate")
        d.mkdir(parents=True)
        for f in (1001, 1002):
            (d / f"{name}_plate.{f}.exr").write_bytes(b"x")
        shots.append({"shot": name, "row": n // 10, "brief": brief, "plate": str(d / f"{name}_plate.####.exr"),
                      "first_frame": 1001, "last_frame": 1002, "frames": 2, "elements": []})
    wd.update_project(name="t", shots=shots, test_frames=10)
    return wd, shots


def _plan(shots, brief=BRIEF, questions=(), refs=None, **rec):
    shots[0].update(brief=brief, **rec)
    reply = {"summary": "s", "tasks": [], "questions": list(questions), "references": refs or [],
             "missing_workflows": [{"name": "genai_shot", "why": "new move"}]}
    return kp.read_plan(json.dumps(reply), shots[0]["shot"], AVAILABLE, frame_count=2, size=(2560, 1440),
                        rec=shots[0], shots=shots)


@pytest.mark.parametrize("text,nums", [
    ("use shot 20 as a ref", [20]), ("match SH_0020", [20]), ("like sh0020.", [20]), ("see pine_001_0020", [20]),
    ("shots 20 and 30", [20, 30]), ("as 0020", [20]), ("hold shot 10 frames", []), ("a shot of 2 buoys", []),
    ("2560x1440 at 0099", []), ("trash 20 bags", []),
])
def test_shot_mentions(text, nums):
    assert [n for _, _, n in kr.shot_mentions(text, {10, 20, 30})] == nums


def test_shot_in_csv_is_found_and_its_question_dropped(show):
    _, shots = show
    p = _plan(shots, questions=QUESTIONS, refs=[{"mention": "shot 20", "kind": "plate", "use": "look of the island"}])
    assert [(r["shot"], r["path"], r["use"]) for r in p.references] == [("t_001_0020", shots[1]["plate"], "look of the island")]
    assert p.missing_inputs == []
    assert p.questions == [QUESTIONS[1]]  # not the file, not the resize
    assert p.delivery == {"width": 2560, "height": 1440, "source": "plate", "plate": [2560, 1440]}


def test_found_even_when_the_planner_says_nothing(show):
    _, shots = show
    assert _plan(shots).references[0]["shot"] == "t_001_0020"


def test_csv_shot_without_frames_is_not_found(show):
    _, shots = show
    shots[1]["plate"] = "/nope/x.####.exr"
    p = _plan(shots)
    assert not p.references and "plate isn't on disk" in p.missing_inputs[0]["why"]


def test_same_number_in_two_scenes_prefers_own_scene(show):
    _, shots = show
    shots.append({**shots[1], "shot": "t_002_0020"})
    assert _plan(shots).references[0]["shot"] == "t_001_0020"
    assert _plan(shots, brief="use sc02 sh0020").references[0]["shot"] == "t_002_0020"


def test_elements_are_matched_and_planner_inventions_ignored(show, tmp_path):
    _, shots = show
    el = tmp_path / "cleanplate_v002.exr"
    el.write_bytes(b"x")
    refs = [{"mention": "clean plate", "kind": "element"}, {"mention": "storm sky", "kind": "element"}]
    p = _plan(shots, brief="Paint out the rig with the clean plate.", refs=refs, elements=[str(el)])
    assert [r["path"] for r in p.references] == [str(el)] and p.missing_inputs == []  # no storm sky in the brief
    p = _plan(shots, brief="Paint out the rig with the clean plate.", refs=refs[:1], elements=[])
    assert p.missing_inputs[0]["mention"] == "clean plate" and kr.unresolved(p)


def test_brief_size_wins_and_vague_size_asks(show):
    _, shots = show
    p = _plan(shots, brief="Remove sign. Deliver at 1920x1080.")
    assert (p.delivery["width"], p.delivery["source"]) == (1920, "brief") and "plate size" in p.warnings[-1]
    p = _plan(shots, brief="Remove sign. Deliver in 4K.")
    assert p.delivery["width"] == 2560 and "4K" in p.questions[-1]


def test_prompt_lists_shots_and_delivery(show):
    _, shots = show
    text = kp.instructions("t_001_0010", BRIEF, [1001], 2560, 1440, 2, [], shots=kr.shot_list(shots, {"t_001_0020": (2560, 1440)}))
    assert "t_001_0020: CSV row 2" in text and "DELIVERY: 2560x1440, the plate's own size" in text
    assert "1920x1080 after resizing" not in text


def _answer(wd, text):
    value = ke.plans_value(wd)
    value["plans"][0]["inputs"][0]["answer"] = text
    notes = ke.apply_plans_value(wd, value)
    return kp.load_plan(wd.plan_file("t_001_0010")), notes


def test_text_box_path_shot_note_and_wrong_path(show, tmp_path):
    wd, shots = show
    p = _plan(shots, brief="Use shot 99 as a reference.", questions=["Shot 99 was not supplied, please provide it."])
    assert p.questions == [] and "no shot 99" in p.missing_inputs[0]["why"]
    kp.save_plan(p, wd.plan_file("t_001_0010"))
    wd.update_project(shots=shots)

    p, notes = _answer(wd, "/nope/ref.mov")
    assert p.missing_inputs[0]["status"] == "not_found" and kr.unresolved(p) and "still missing" in notes[-1]
    p, _ = _answer(wd, "shot 30")
    assert p.references[0]["shot"] == "t_001_0030" and not kr.unresolved(p)
    p, _ = _answer(wd, "Client will send it Friday")
    assert p.missing_inputs[0]["status"] == "note" and p.references == []
    src = tmp_path / "outside" / "ref.mov"
    src.parent.mkdir()
    src.write_bytes(b"m")
    p, _ = _answer(wd, f"'{src}'")
    got = p.references[0]["path"]
    assert got == str(wd.publish_dir("t_001_0010", "elements") / "ref.mov") and src.read_bytes() == b"m"
    # running the canvas again changes nothing and copies nothing
    before = wd.plan_file("t_001_0010").read_text()
    assert ke.apply_plans_value(wd, ke.plans_value(wd)) == []
    assert wd.plan_file("t_001_0010").read_text() == before
    assert not wd.publish_dir("t_001_0010", "elements", 2).exists()


def test_old_plan_is_completed_in_review_keeping_the_approval(show):
    wd, shots = show
    old = kp.Plan(shot="t_001_0010", tasks=["denoise", "lens_distortion"], questions=list(QUESTIONS))
    d = old.to_dict()
    for k in ("references", "missing_inputs", "delivery"):
        d.pop(k)
    wd.plan_file("t_001_0010").write_text(json.dumps(d))
    card = {"shot": "t_001_0010", "stamp": ke.stamp(old), "approved": True, "tasks": old.tasks}  # card from the old version
    ke.apply_plans_value(wd, {"plans": [card]}, size_of=lambda _p: (2560, 1440))
    p = kp.load_plan(wd.plan_file("t_001_0010"))
    assert p.approved and p.references[0]["shot"] == "t_001_0020" and p.questions == [QUESTIONS[1]]
    assert ke.plans_value(wd)["plans"][0]["delivery"] == "2560x1440 (same as the plate)"


def test_shot_added_to_the_csv_later_is_picked_up(show):
    wd, shots = show
    kp.save_plan(_plan(shots[:1]), wd.plan_file("t_001_0010"))
    assert kr.unresolved(kp.load_plan(wd.plan_file("t_001_0010")))
    ke.apply_plans_value(wd, {})
    p = kp.load_plan(wd.plan_file("t_001_0010"))
    assert p.references and not p.missing_inputs


def test_artist_order_and_farm_job_carry_inputs_and_delivery(show, tmp_path):
    wd, shots = show
    p = _plan(shots, brief=BRIEF + " Also match shot 99.")
    p.approved = True
    kp.save_plan(p, wd.plan_file("t_001_0010"))
    farm = kp.Plan(shot="t_001_0020", tasks=["denoise", "lens_distortion"], approved=True, delivery=p.delivery)
    kp.save_plan(farm, wd.plan_file("t_001_0020"))
    res = supervise.supervise(wd.root, tmp_path)
    order = next(json.loads(f.read_text()) for f in (tmp_path / "_agents").rglob("*.json") if "build_task" in f.read_text())["body"]
    assert order["references"][0]["shot"] == "t_001_0020" and order["delivery"]["width"] == 2560
    assert order["still_missing"][0]["mention"] == "shot 99" and kr.DELIVERY_RULE in order["summary"]
    assert any("approved without 'shot 99'" in x for x in res["routes"][0]["reasons"])
    assert json.loads((wd.root / "supervisor" / "jobs" / "t_001_0020.json").read_text())["delivery"]["height"] == 1440


BEETLE_Q = "Confirm only the beetle is changed; the maroon resin stain on the bark stays as shot."


def _replied(wd, replies, **card):
    value = ke.plans_value(wd)
    for q in value["plans"][0]["qa"]:
        q["answer"] = replies.get(q["question"], q["answer"])
    value["plans"][0].update(card)
    notes = ke.apply_plans_value(wd, value)
    return kp.load_plan(wd.plan_file("t_001_0010")), notes


def test_answers_are_saved_changed_and_taken_back(show):
    wd, shots = show
    kp.save_plan(_plan(shots, questions=[BEETLE_Q, "Which side is the key light on?"]), wd.plan_file("t_001_0010"))
    assert [q["answer"] for q in ke.plans_value(wd)["plans"][0]["qa"]] == ["", ""]
    p, notes = _replied(wd, {BEETLE_Q: "Yes, only the beetle"}, approved=True)
    assert p.approved and "1 answer(s) saved" in notes[-1]  # the unanswered one doesn't block approval
    assert p.answers[0]["answer"] == "Yes, only the beetle" and p.answers[0]["when"]
    assert wd.read_project()["shots"][0]["answers"] == p.answers
    assert "key light" in kp.review_table([p]) and "resin" not in kp.review_table([p])
    before = wd.plan_file("t_001_0010").read_text()
    assert ke.apply_plans_value(wd, ke.plans_value(wd)) == [] and wd.plan_file("t_001_0010").read_text() == before
    p, _ = _replied(wd, {BEETLE_Q: "No, clean the stain too"})
    assert len(p.answers) == 1 and p.answers[0]["answer"].startswith("No")
    p, _ = _replied(wd, {BEETLE_Q: ""})
    assert p.answers == [] and BEETLE_Q in p.questions and wd.read_project()["shots"][0]["answers"] == []


def test_replan_gets_the_answers_and_does_not_ask_again(show):
    _, shots = show
    shots[0]["answers"] = [{"question": BEETLE_Q, "answer": "Yes", "when": "x"}]
    text = kp.instructions("t_001_0010", "b", [1], 10, 10, 1, [], answers=shots[0]["answers"])
    assert f"Q: {BEETLE_Q}\n  A: Yes" in text
    reworded = "Confirm that only the beetle is changed and the maroon resin stain on the bark stays as shot?"
    p = _plan(shots, questions=[reworded, "Which side is the key light on?"])
    assert p.questions == ["Which side is the key light on?"] and p.answers[0]["answer"] == "Yes"
    assert [q["answer"] for q in ke.question_boxes(p)] == ["Yes", ""]


def test_answering_4k_sets_the_delivery_size(show):
    wd, shots = show
    p = _plan(shots, brief="Remove sign. Deliver in 4K.")
    kp.save_plan(p, wd.plan_file("t_001_0010"))
    wd.update_project(shots=shots)
    p, _ = _replied(wd, {p.questions[-1]: "3840x2160"})
    assert (p.delivery["width"], p.delivery["height"]) == (3840, 2160)


def test_answers_go_with_jobs_but_never_into_object_lines(show, tmp_path):
    wd, shots = show
    ans = [{"question": BEETLE_Q, "answer": "Yes", "when": "x"}]
    p = _plan(shots, questions=[BEETLE_Q])
    p.approved, p.answers = True, ans
    kp.save_plan(p, wd.plan_file("t_001_0010"))
    farm = kp.Plan(shot="t_001_0020", tasks=["denoise", "lens_distortion", "cleanup", "comp"], cleanup=["buoy: orange buoy"],
                   approved=True, questions=[BEETLE_Q], answers=ans)
    kp.save_plan(farm, wd.plan_file("t_001_0020"))
    res = supervise.supervise(wd.root, tmp_path)
    assert all(r["questions"] == [] for r in res["routes"])  # answered: not sent to the supervisor again
    order = next(json.loads(f.read_text()) for f in (tmp_path / "_agents").rglob("*.json") if "build_task" in f.read_text())["body"]
    assert order["answers"][0]["answer"] == "Yes" and "follow 'answers'" in order["summary"]
    spec = json.loads((wd.root / "supervisor" / "jobs" / "t_001_0020.json").read_text())
    assert spec["answers"][0]["question"] == BEETLE_Q
    assert not any("beetle" in t["description"] for t in spec["tasks"])
