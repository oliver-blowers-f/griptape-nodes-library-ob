"""EXR Shuffle: core routing and the node end to end."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import OpenEXR
import pytest

from ob_tools.core import shuffle

H, W = 6, 8


def _write_seq(directory: Path, stem: str, frames, channels: dict[str, float], **header) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for n in frames:
        data = {name: np.full((H, W), value + n / 10000, dtype=np.float16) for name, value in channels.items()}
        hdr = {"compression": OpenEXR.PIZ_COMPRESSION, "type": OpenEXR.scanlineimage, **header}
        OpenEXR.File(hdr, data).write(str(directory / f"{stem}.{n:04d}.exr"))
    return directory / f"{stem}.####.exr"


def _read(path: Path) -> dict[str, np.ndarray]:
    return {k: v.pixels for k, v in OpenEXR.File(str(path), separate_channels=True).channels().items()}


def test_red_to_alpha_keeps_everything_else(tmp_path):
    a = _write_seq(tmp_path / "a", "plate", [1001], {"R": 0.2, "G": 0.4, "B": 0.6, "depth.Z": 5.0}, owner="Vendor X")
    spec = shuffle.ShuffleSpec(alpha="A:R")
    out = shuffle.shuffle_frame(a.with_name("plate.1001.exr"), None, tmp_path / "o.exr", spec)
    ch = _read(out)
    assert set(ch) == {"R", "G", "B", "A", "depth.Z"}
    assert np.allclose(ch["A"], ch["R"])
    f = OpenEXR.File(str(out))
    assert f.header()["owner"] == "Vendor X"
    assert f.header()["compression"] == OpenEXR.PIZ_COMPRESSION


def test_combine_a_rgb_with_b_matte_and_constants(tmp_path):
    a = _write_seq(tmp_path / "a", "plate", [1001], {"R": 0.2, "G": 0.4, "B": 0.6})
    b = _write_seq(tmp_path / "b", "matte", [1001], {"R": 0.9})
    spec = shuffle.ShuffleSpec(layer="matte", red="B:R", green="0", blue="1", alpha="B:R", pixel_type="FLOAT")
    out = shuffle.shuffle_frame(a.with_name("plate.1001.exr"), b.with_name("matte.1001.exr"), tmp_path / "o.exr", spec)
    ch = _read(out)
    assert {"R", "G", "B", "matte.R", "matte.G", "matte.B", "matte.A"} <= set(ch)
    assert ch["matte.R"].dtype == np.float32
    assert ch["matte.R"][0, 0] == pytest.approx(0.9 + 0.1001, abs=1e-3)
    assert ch["matte.G"].max() == 0 and ch["matte.B"].min() == 1


def test_missing_channel_names_whats_there(tmp_path):
    a = _write_seq(tmp_path / "a", "plate", [1], {"R": 0.1})
    with pytest.raises(shuffle.ShuffleError, match="It has: R"):
        shuffle.shuffle_frame(a.with_name("plate.0001.exr"), None, tmp_path / "o.exr", shuffle.ShuffleSpec(red="A:Q"))


def test_pairing_by_frame_number_and_single_b(tmp_path):
    a = _write_seq(tmp_path / "a", "plate", range(1001, 1004), {"R": 0})
    b = _write_seq(tmp_path / "b", "matte", range(1001, 1003), {"R": 0})
    with pytest.raises(shuffle.ShuffleError, match="1003"):
        shuffle.pair_frames(str(a), str(b))
    single = _write_seq(tmp_path / "c", "still", [1], {"R": 0}).with_name("still.0001.exr")
    pairs = shuffle.pair_frames(str(a), str(single))
    assert [p.number for p in pairs] == [1001, 1002, 1003] and all(p.b == single for p in pairs)


def test_bad_choice_text():
    with pytest.raises(shuffle.ShuffleError):
        shuffle.ShuffleSpec(red="banana").validate()


# --------------------------------------------------------------------- node


def _node():
    from ob_tools.nodes.exr_shuffle import EXRShuffle

    return EXRShuffle("shuffle")


def _run(node, out_dir: Path) -> None:
    dest = MagicMock()
    dest.entry.side_effect = lambda n: MagicMock(resolve=MagicMock(return_value=str(out_dir / f"shuffle.{n:04d}.exr")))
    node._output_sequence.build_sequence = MagicMock(return_value=dest)
    asyncio.run(node.aprocess())


def test_node_fills_dropdowns_from_files(tmp_path):
    a = _write_seq(tmp_path / "a", "plate", [1001], {"R": 0, "G": 0, "B": 0, "depth.Z": 0})
    b = _write_seq(tmp_path / "b", "matte", [1001], {"mask.A": 0})
    node = _node()
    node.set_parameter_value("input_a", str(a))
    node.set_parameter_value("input_b", str(b))
    choices = node.get_parameter_by_name("out_alpha").find_elements_by_type(shuffle_options())[0].choices
    assert "A:depth.Z" in choices and "B:mask.A" in choices
    assert node.get_parameter_value("out_red") == "A:R"
    layers = node.get_parameter_by_name("output_layer").find_elements_by_type(shuffle_options())[0].choices
    assert "depth" in layers and "mask" in layers


def shuffle_options():
    from griptape_nodes.traits.options import Options

    return Options


def test_node_shuffles_a_sequence(tmp_path):
    a = _write_seq(tmp_path / "a", "plate", range(1001, 1005), {"R": 0.2, "G": 0.4, "B": 0.6})
    b = _write_seq(tmp_path / "b", "matte", range(1001, 1005), {"R": 0.9})
    node = _node()
    node.set_parameter_value("input_a", str(a))
    node.set_parameter_value("input_b", str(b))
    node.set_parameter_value("out_alpha", "B:R")
    _run(node, tmp_path / "out")
    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    assert out["output_path"] == str(tmp_path / "out" / "shuffle.####.exr")
    assert out["frames_written"] == 4
    ch = _read(tmp_path / "out" / "shuffle.1003.exr")
    assert ch["A"][0, 0] == pytest.approx(0.9 + 0.1003, abs=2e-3)
    assert ch["R"][0, 0] == pytest.approx(0.2 + 0.1003, abs=2e-3)


def test_node_needs_b_when_routed_from_b(tmp_path):
    a = _write_seq(tmp_path / "a", "plate", [1001], {"R": 0.2})
    node = _node()
    node.set_parameter_value("input_a", str(a))
    node.set_parameter_value("out_alpha", "B:R")
    _run(node, tmp_path / "out")
    assert node.parameter_output_values["was_successful"] is False
    assert "B is empty" in node.parameter_output_values["result_details"]
