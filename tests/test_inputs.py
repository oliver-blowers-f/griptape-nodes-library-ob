"""Inputs that arrive as Griptape Sequences (e.g. from Start Flow) or image sequences instead of paths."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import OpenEXR
from griptape_nodes.common.sequences.models import MissingItemPolicy, Sequence, SequenceEntry

from ob_tools.core import video
from ob_tools.core.paths import coerce_path

from .test_node import _make_node, _run


def _sequence(directory: Path, numbers: range, name: str = "Griptape2__input_") -> Sequence:
    return Sequence(
        entries=[
            SequenceEntry(number=n, padded_number=f"{n:04d}", path=str(directory / f"{name}{n:04d}.png"))
            for n in numbers
        ],
        first=numbers[0],
        last=numbers[-1],
        discovered_first=numbers[0],
        discovered_last=numbers[-1],
        padding=4,
        pattern=f"{name}####.png",
        directory=str(directory),
        policy=MissingItemPolicy.SKIP,
        present_numbers=set(numbers),
    )


def test_coerce_path_handles_every_shape(tmp_path):
    seq = _sequence(tmp_path, range(1786, 1789))
    expected = str(tmp_path / "Griptape2__input_####.png")
    assert coerce_path(seq) == expected
    assert coerce_path(seq.model_dump()) == expected
    assert coerce_path(str(seq)) == expected  # the text a string input receives
    assert coerce_path(["/x/plate.1001.exr", "/x/plate.1002.exr"]) == "/x/plate.####.exr"
    assert coerce_path("/x/plate.####.exr") == "/x/plate.####.exr"
    assert coerce_path(None) == ""


def _png_sequence(ffmpeg: str, directory: Path, first: int, count: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x808080:s=64x36:r=24",
         "-frames:v", str(count), "-start_number", str(first), str(directory / "Griptape2__input_%04d.png")],
        check=True,
    )  # fmt: skip


def test_probe_reads_a_png_sequence(ffmpeg_bins, tmp_path):
    _png_sequence(ffmpeg_bins[0], tmp_path, 1786, 5)
    info = video.probe(ffmpeg_bins[1], str(tmp_path / "Griptape2__input_####.png"))
    assert (info.width, info.height, info.frame_count, info.first_frame) == (64, 36, 5, 1786)


def test_mov_to_exr_takes_a_start_flow_sequence(ffmpeg_bins, tmp_path):
    _png_sequence(ffmpeg_bins[0], tmp_path / "in", 1786, 4)
    node = _make_node()
    node.set_parameter_value("video", str(_sequence(tmp_path / "in", range(1786, 1790))))
    _run(node, tmp_path / "out", ffmpeg_bins)
    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    files = sorted((tmp_path / "out" / "plate_v001").glob("*.exr"))
    assert [f.name for f in files] == [f"plate.{n}.exr" for n in range(1786, 1790)]
    r = OpenEXR.File(str(files[0]), separate_channels=True).channels()["R"].pixels.astype(np.float32)
    assert 0.18 < float(r.mean()) < 0.24  # sRGB mid grey in ACEScg
    assert "assumed sRGB" in out["result_details"]


def test_frame_path_and_pattern_destination(tmp_path):
    import pytest

    from ob_tools.core.paths import PatternDestination, frame_path

    assert frame_path("/o/sh.####.exr", 7) == "/o/sh.0007.exr"
    assert frame_path("/o/sh.%05d.exr", 1001) == "/o/sh.01001.exr"
    assert frame_path("/o/sh_@@@.exr", 12) == "/o/sh_012.exr"
    dest = PatternDestination(str(tmp_path / "a" / "b" / "x.####.exr"))
    assert dest.entry(1001).resolve() == str(tmp_path / "a" / "b" / "x.1001.exr")
    assert (tmp_path / "a" / "b").is_dir()
    with pytest.raises(ValueError):
        PatternDestination("rel/x.####.exr")
    with pytest.raises(ValueError):
        PatternDestination(str(tmp_path / "x.exr"))


def test_sequence_as_json_text():
    import json

    seq = {
        "entries": [{"number": 1786, "padded_number": "1786", "path": "/a/_source/00_HD_0020_1786.exr"}],
        "first": 1786,
        "padding": 4,
        "pattern": "00_HD_0020_####.exr",
        "directory": "/a/_source",
    }
    assert coerce_path(json.dumps(seq)) == "/a/_source/00_HD_0020_####.exr"
    assert coerce_path(json.dumps([{"path": "/a/x.1001.exr"}, {"path": "/a/x.1002.exr"}])) == "/a/x.####.exr"
    assert coerce_path("{not json") == "{not json"
