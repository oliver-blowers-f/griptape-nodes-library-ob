"""The Memory page: every point can be added, changed, removed and put back, and the agents read the result."""

from __future__ import annotations

import json

import pytest

from ob_tools.agents import memory as am
from ob_tools.core import memory_page as mp
from ob_tools.core.kickoff import memory as km

RULES = """---
title: Pipeline rules
type: rules
---

# Pipeline rules

- One.
- Two is longer
  and goes on.
- Three.
"""


@pytest.fixture
def page(tmp_path):
    rules = tmp_path / "memory/rules/pipeline-rules.md"
    rules.parent.mkdir(parents=True)
    rules.write_text(RULES)
    rules.chmod(0o444)
    (tmp_path / "shows/s1").mkdir(parents=True)
    (tmp_path / "shows/s1/project.json").write_text("{}")
    (tmp_path / "shows/_old").mkdir()
    (tmp_path / "shows/_old/project.json").write_text("{}")
    am.add_note(tmp_path, "artist", "role", "keep the horizon level", "replace", order_id="o1")
    done = tmp_path / "_agents/inbox/artist/done/o1.json"
    done.parent.mkdir(parents=True)
    done.write_text(json.dumps({"body": {"shot": "s1_0010"}}))
    return mp.Page(tmp_path)


def _texts(page, column, show="s1"):
    return [c["text"] for c in page.view(show)["columns"][column]]


def _id(page, column, text, show="s1"):
    return next(c["id"] for c in page.view(show)["columns"][column] if c["text"] == text)


def test_the_cards_say_what_when_and_which_shot(page):
    v = page.view()
    assert v["shows"] == ["s1"] and _texts(page, "studio") == ["One.", "Two is longer and goes on.", "Three."]
    (note,) = v["columns"]["artist"]
    assert note["text"] == "keep the horizon level" and note["shot"] == "s1_0010" and note["tag"] == "replace" and note["by"] == "artist" and note["when"]


def test_removed_and_put_back_is_the_same_file(page):
    file = page.studio / "rules/pipeline-rules.md"
    undo = page.do({"action": "remove", "column": "studio", "show": "s1", "id": _id(page, "studio", "Two is longer and goes on.")})
    assert "Two" not in file.read_text() and [b["text"] for b in undo["bin"]] == ["Two is longer and goes on."]
    assert "Two" not in page.reads("artist", "s1") and "Two" not in page.reads("supervisor", "s1")
    after = page.do({"action": "restore", "id": undo["undo"], "show": "s1"})
    assert file.read_text() == RULES and after["bin"] == [] and file.stat().st_mode & 0o777 == 0o444


def test_a_changed_note_keeps_its_date_tag_and_order(page):
    page.edit("artist", _id(page, "artist", "keep the horizon level"), "keep it level\n# and straight")
    assert (page.studio / "roles/artist/notes.md").read_text().rstrip().endswith("[replace] keep it level # and straight (order o1)")
    assert page.view()["columns"]["artist"][0]["by"] == "you"


@pytest.mark.parametrize(("column", "who"), [("studio", "artist"), ("show", "artist"), ("artist", "artist"), ("planner", "planner"),
                                             ("studio", "planner"), ("show", "planner"), ("studio", "supervisor"), ("supervisor", "supervisor")])
def test_what_a_person_adds_is_read(page, column, who):
    page.do({"action": "add", "column": column, "text": "- never  crop the mast", "show": "s1", "tag": "general", "section": "Pipeline rules"})
    assert _texts(page, column)[-1] == "never crop the mast" and "never crop the mast" in page.reads(who, "s1", "replace")


def test_a_suggestion_counts_only_once_it_is_accepted(page):
    am.add_note(page.root, "artist", "studio_inbox", "ask for a lens chart")
    assert "lens chart" not in page.reads("supervisor", "s1") + page.reads("artist", "s1")
    page.do({"action": "accept", "id": _id(page, "inbox", "ask for a lens chart"), "section": "Pipeline rules", "show": "s1"})
    assert _texts(page, "inbox") == [] and "ask for a lens chart" in page.reads("supervisor", "s1")
    assert page.view()["bin"] == []  # it is a rule now, not thrown away
    am.add_note(page.root, "artist", "studio_inbox", "ask for a lens chart")  # suggested again: no second copy
    page.do({"action": "accept", "id": _id(page, "inbox", "ask for a lens chart"), "section": "", "show": "s1"})
    assert _texts(page, "studio").count("ask for a lens chart") == 1 and _texts(page, "inbox") == page.view()["bin"] == []


def test_nothing_is_lost_when_an_agent_writes_at_the_same_time(page, monkeypatch):
    key, find = _id(page, "artist", "keep the horizon level"), page._find

    def late(*a):
        got = find(*a)
        am.add_note(page.root, "artist", "role", "a new one")
        return got

    monkeypatch.setattr(page, "_find", late)
    with pytest.raises(mp.MemoryError_, match="changed while"):
        page.remove("artist", key)
    monkeypatch.setattr(page, "_find", find)
    assert _texts(page, "artist") == ["keep the horizon level", "a new one"] and page.view()["bin"] == []


@pytest.mark.parametrize("text", ["", "  ", "x" * 601])
def test_empty_and_overlong_points_are_refused(page, text):
    with pytest.raises(mp.MemoryError_):
        page.add("studio", text)


def test_another_website_can_neither_read_nor_change_it(page):
    ok = {"Host": "localhost:8080", "X-CSStudio": "memory", "Content-Type": "application/json", "Origin": "http://localhost:8080"}
    body = json.dumps({"action": "add", "column": "studio", "text": "x"}).encode()
    assert mp.answer(page, "/memory", {}, {"Host": "evil.example:8080"})[0] == 403
    for bad in ({"Origin": "https://evil.example"}, {"X-CSStudio": ""}, {"Content-Type": "text/plain"}, {"Host": "evil.example"}):
        assert mp.answer(page, "/memory", {}, {**ok, **bad}, body)[0] == 403
    assert mp.answer(page, "/memory", {}, ok, b"{")[0] == 409
    assert mp.answer(page, "/memory", {}, ok, body)[0] == 200
    assert mp.answer(page, "/memory/data", {"show": "../../etc"}, ok)[0] == 200


def test_kickoff_uses_the_shared_rules_on_a_studio_machine(page, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CSSTUDIO_MEMORY", raising=False)
    old = tmp_path / "home/CSStudio/memory"
    monkeypatch.delenv("STUDIO_ROOT", raising=False)
    assert km.studio_root() == old
    monkeypatch.setenv("STUDIO_ROOT", str(page.root))
    assert km.studio_root(str(old)) == km.studio_root() == page.studio and km.studio_root("/elsewhere") != page.studio


def test_the_artists_prompts_start_with_the_memory(page):
    text = am.for_prompt(page.root, {"task": "replace", "show_dir": str(page.root / "shows/s1")})
    assert "One." in text and "horizon" in text and "the work below wins" in text
    assert "horizon" not in am.for_prompt(page.root, {"task": "roto"})


def _add(page, text, **more):
    page.do({"action": "add", "column": "studio", "text": text, "show": "s1", "section": "Pipeline rules", **more})


def test_each_agent_reads_only_its_own_points(page):
    _add(page, "name the object", who=["planner"])
    _add(page, "label every node", who=["artist"], tags="grade, comp")
    for who, names, labels in (("planner", True, False), ("supervisor", False, False), ("artist", False, True)):
        text = page.reads(who, "s1", "" if who == "planner" else "night_grade")
        assert ("name the object" in text, "label every node" in text) == (names, labels) and "Three." in text and "{" not in text
    assert "label every node" not in page.reads("artist", "s1", "roto")
    am.add_note(page.root, "artist", "role", "mine alone")
    assert "mine alone" in page.reads("artist", "s1") and "mine alone" not in page.reads("planner", "s1") + page.reads("supervisor", "s1")


def test_a_points_readers_are_shown_changed_and_kept(page):
    _add(page, "name the object", who=["planner"], tags="cleanup")
    card = next(c for c in page.view()["columns"]["studio"] if c["text"] == "name the object")
    assert card["who"] == ["planner"] and card["tags"] == ["cleanup"] and card["by"] == "you"
    page.do({"action": "edit", "column": "studio", "id": card["id"], "text": "name it {artist}"})  # only the text: the readers stay
    card = next(c for c in page.view()["columns"]["studio"] if c["text"] == "name it")
    assert card["who"] == ["planner"]
    with pytest.raises(mp.MemoryError_, match="at least one"):
        page.edit("studio", card["id"], "name it", who=[])
    page.edit("studio", card["id"], "name it", who=["planner", "supervisor", "artist"], tags="")
    assert (page.studio / "rules/pipeline-rules.md").read_text().endswith("- name it\n")


def test_braces_that_are_no_label_stay_in_the_text(page):
    for text in ("use {shot} names", "ends in {shot}", "ends in {planner, wizard}"):
        assert km.label(text) == (text, (), ())


def test_suggested_readers_count_only_once_accepted(page):
    page.suggest_readers({"One.": ["planner"], "Two is longer and goes on.": ["artist"], "gone": ["artist"]})
    assert "One." in page.reads("artist", "s1")
    page.do({"action": "readers", "id": _id(page, "studio", "One.")})
    assert "One." not in page.reads("artist", "s1") and "One." in page.reads("planner", "s1") and "Two is" in page.reads("planner", "s1")
    after = page.do({"action": "readers"})
    assert "Two is" not in page.reads("planner", "s1") and not [c for c in after["columns"]["studio"] if "suggest" in c]
    page.suggest_readers({"Three.": ["artist"]})
    page.do({"action": "readers_no"})
    assert "Three." in page.reads("planner", "s1")


def test_a_note_is_shared_by_a_person(page):
    after = page.do({"action": "accept", "column": "artist", "id": _id(page, "artist", "keep the horizon level"), "section": "Pipeline rules", "show": "s1"})
    assert after["columns"]["artist"] == [] and after["bin"] == [] and "keep the horizon level" in page.reads("planner", "s1")


def test_notes_fill_what_the_rules_leave_this_task_first_then_the_newest(page):
    for n in range(30):
        am.add_note(page.root, "artist", "role", f"general{n} " + "word " * 90)
    am.add_note(page.root, "artist", "role", "old but about this " + "word " * 90, "replace")
    for n in range(30, 38):
        am.add_note(page.root, "artist", "role", f"general{n} " + "word " * 90)
    text = page.reads("artist", "s1", "replace")
    assert len(text.split()) <= km.WORDS + 20 and "old but about this" in text and "general37" in text and "general5 " not in text and "Three." in text


def test_headings_without_points_are_left_out():
    text = "# Rules\n\n## Nuke\n\n- a {artist}\n\n## Order\n\n- b\n  more {planner}\n- c"
    assert km.only_for(text, "planner") == "# Rules\n\n## Order\n\n- b\n  more\n- c"
    assert km.only_for("# Rules\n\n- a {artist}", "planner") == ""
