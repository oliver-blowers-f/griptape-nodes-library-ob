"""Nuke scripts name their files relative to the script's own folder, so one script opens on the Mac and on Linux."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import stage  # noqa: E402

from ob_tools.core import nukescript as nks  # noqa: E402
from ob_tools.core.kickoff import workdir as kwd  # noqa: E402

LINUX, MAC = "/mnt/studio", "/Users/someone/CSStudio/share"
WORK = "shows/s/work/a_0010"


def files(text: str) -> dict[str, str]:
    """Node name -> its file knob."""
    out = {}
    for body in re.findall(r"^\w+ \{\n(.*?)^\}", text, re.M | re.S):
        f, n = re.search(r'^ file "?([^"\n]+)"?$', body, re.M), re.search(r"^ name (\S+)$", body, re.M)
        if f and n:
            out[n[1]] = f[1]
    return out


def script(root: str) -> str:
    s = nks.Script(1001, 1010, 64, 32)
    p = nks.read(s, "Plate", f"{root}/shows/s/publish/a_0010/plate/v001/a.####.exr", x=0, y=0)
    nks.read(s, "Map", f"{root}/{WORK}/lens/v001/redistort.exr", x=0, y=0, raw=True)
    nks.read(s, "Own", f"{root}/{WORK}/comp/v002/c.####.exr", x=0, y=0)
    nks.write(s, "Out", p, f"{root}/{WORK}/comp/v003/c.####.exr", x=0, y=0)
    return s.text("t")


WANT = {"Plate": "shows/s/publish/a_0010/plate/v001/a.####.exr", "Map": f"{WORK}/lens/v001/redistort.exr",
        "Own": f"{WORK}/comp/v002/c.####.exr", "Out": f"{WORK}/comp/v003/c.####.exr"}


@pytest.fixture(autouse=True)
def mac(monkeypatch):
    monkeypatch.setenv("FARM_PATH_MAP", f"{LINUX}={MAC};/opt/ob-tools=/repo")


@pytest.mark.parametrize("made_on", [LINUX, MAC])
def test_every_file_is_relative_and_right_on_both_machines(made_on):
    text, left = nks.portable(script(made_on), f"{made_on}/{WORK}/comp/v002/c.nk")
    assert left == [] and LINUX not in text and MAC not in text
    assert r'project_directory "\[python \{nuke.script_directory()\}]"' in text
    got = files(text)
    assert got["Out"] == "../v003/c.####.exr" and got["Own"] == "c.####.exr" and got["Plate"].startswith("../../../../publish/")
    for root in (LINUX, MAC):  # what Nuke makes of them: the script's folder, then the path
        assert {k: os.path.normpath(f"{root}/{WORK}/comp/v002/{v}") for k, v in got.items()} == {k: f"{root}/{v}" for k, v in WANT.items()}


def test_a_path_from_the_other_machine_still_becomes_relative():
    text, left = nks.portable(script(LINUX), f"{MAC}/{WORK}/comp/v002/c.nk")
    assert left == [] and files(text)["Map"] == "../../lens/v001/redistort.exr"


def test_a_file_outside_the_studio_stays_absolute_with_a_warning_in_the_script():
    text = script(MAC).replace(f"{MAC}/{WORK}/lens", "/Volumes/usb/lens")
    text, left = nks.portable(text, f"{MAC}/{WORK}/comp/v002/c.nk")
    assert left == ["/Volumes/usb/lens/v001/redistort.exr"] and files(text)["Map"] == left[0]
    assert text.count("name ABSOLUTE_PATHS") == 1 and "Map" in nks.wiring(text)
    again, left = nks.portable(text, f"{MAC}/{WORK}/comp/v002/c.nk")
    assert again == text and len(left) == 1
    fixed, left = nks.portable(text.replace("/Volumes/usb/lens", f"{MAC}/{WORK}/lens"), f"{MAC}/{WORK}/comp/v002/c.nk")
    assert left == [] and "ABSOLUTE_PATHS" not in fixed


def test_expressions_and_other_knobs_are_left_alone():
    text = 'Read {\n file_type exr\n file "\\[value root.name].exr"\n}\nRead {\n file ""\n}\n'
    assert nks.portable(text, f"{MAC}/{WORK}/c.nk") == (text, [])


def test_the_published_copy_points_at_the_same_files(tmp_path, monkeypatch):
    monkeypatch.setenv("FARM_PATH_MAP", f"{LINUX}={tmp_path}")
    work, pub = tmp_path / WORK / "comp/v002", tmp_path / "shows/s/publish/a_0010/comp/v002"
    work.mkdir(parents=True)
    nks.save(work / "c.nk", script(str(tmp_path)))
    kwd.publish_version(work, pub)
    got = files((pub / "c.nk").read_text())
    try:
        assert {k: os.path.normpath(pub / v) for k, v in got.items()} == {k: str(tmp_path / v) for k, v in WANT.items()}
        assert not any(v.startswith("/") for v in got.values()) and not os.access(pub / "c.nk", os.W_OK) or os.geteuid() == 0
    finally:
        kwd.make_writable(pub)


def test_a_script_made_in_the_local_folder_is_right_on_the_share(tmp_path, monkeypatch):
    share, local = tmp_path / "share", tmp_path / "stage/run/out/v002"
    monkeypatch.setenv("FARM_PATH_MAP", f"{LINUX}={share}")
    local.mkdir(parents=True)
    s = nks.Script(1, 2, 8, 8)
    p = nks.read(s, "Plate", str(share / WANT["Plate"]), x=0, y=0)
    nks.read(s, "Own", str(local / "c.####.exr"), x=0, y=0)
    nks.write(s, "Out", p, nks.next_version(str(local / "c.####.exr")), x=0, y=0)
    nks.save(local / "c.nk", s.text("t"))
    final = share / WORK / "comp/v002"
    stage.deliver(local, final, wait=0)
    text = (final / "c.nk").read_text()
    got = files(text)
    assert got == {"Plate": "../../../../publish/a_0010/plate/v001/a.####.exr", "Own": "c.####.exr", "Out": "../v003/c.####.exr"}
    assert "stage" not in text and "ABSOLUTE_PATHS" not in text
