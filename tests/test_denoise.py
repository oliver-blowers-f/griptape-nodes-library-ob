"""Denoise tests. The real NAFNet weights (464 MB) aren't downloaded here: the network is checked
against the official architecture's parameter names, and a small blur stands in for it."""

from __future__ import annotations

import asyncio
import dataclasses
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import OpenEXR
import pytest
import torch
from torch import nn
from torch.nn import functional as F

from ob_tools.core import denoise, nafnet
from ob_tools.core import denoise_job as job

CPU = torch.device("cpu")


class BoxBlur(nn.Module):
    """Stand-in denoiser: a 5x5 box blur."""

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return F.avg_pool2d(F.pad(x, (2, 2, 2, 2), mode="replicate"), 5, stride=1)


class Identity(nn.Module):
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x


# --- Network -----------------------------------------------------------------------------------


def test_sidd_width64_matches_the_official_checkpoint_layout():
    model = nafnet.build(nafnet.SIDD_WIDTH64)
    state = model.state_dict()
    assert len(state) == 664
    # float32 parameters: the checkpoint is 464,154,961 bytes, a little over 4 bytes each.
    params = sum(v.numel() for v in state.values())
    assert params * 4 == pytest.approx(nafnet.SIDD_WIDTH64.size_bytes, rel=0.001)
    assert state["intro.weight"].shape == (64, 3, 3, 3)
    assert state["middle_blks.11.gamma"].shape == (1, 1024, 1, 1)
    assert state["ups.0.0.weight"].shape == (2048, 1024, 1, 1)


def test_network_runs_on_odd_sizes():
    model = nafnet.NAFNet(3, 8, 1, (1, 1), (1, 1)).eval()
    out = nafnet.run(model, np.random.rand(37, 51, 3).astype(np.float32), CPU, tile=512)
    assert out.shape == (37, 51, 3)


def test_tiles_blend_back_seamlessly():
    img = np.random.rand(300, 410, 3).astype(np.float32)
    out = nafnet.run(Identity(), img, CPU, tile=128, overlap=24)
    np.testing.assert_allclose(out, img, atol=1e-6)


def test_checkpoint_round_trip(tmp_path):
    spec = nafnet.ModelSpec("tiny", "tiny.pth", "", "", 0, 8, (1, 1), 1, (1, 1))
    torch.save({"params": nafnet.build(spec).state_dict()}, tmp_path / "tiny.pth")
    model = nafnet.load(spec, nafnet.ensure_weights(spec, str(tmp_path / "tiny.pth")), CPU)
    assert not model.training


def test_missing_weights_file_is_a_clear_error(tmp_path):
    with pytest.raises(nafnet.ModelError, match="not found"):
        nafnet.ensure_weights(nafnet.SIDD_WIDTH64, str(tmp_path / "nope.pth"))


# --- Frequency wrap and edges ------------------------------------------------------------------


def _ramp_image(h: int = 96, w: int = 128) -> np.ndarray:
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    base = 0.3 + 0.3 * (x / w) + 0.1 * (y / h)
    return np.repeat(base[..., None], 3, axis=2)


def test_frequency_wrap_keeps_the_source_low_frequencies():
    clean = _ramp_image()
    noise = np.random.default_rng(1).normal(0, 0.03, clean.shape).astype(np.float32)
    source = clean + noise
    shifted = clean + 0.1  # a "denoiser" that removed the noise but shifted the colour
    settings = denoise.DenoiseSettings(frequency_blur=6, edge_detail=0)
    out, _ = denoise.recombine(source, shifted, settings, CPU)
    inner = (slice(12, -12), slice(12, -12))
    assert abs(float(out[inner].mean() - clean[inner].mean())) < 0.005  # shift gone
    assert float(np.std(out[inner] - clean[inner])) < 0.5 * float(np.std(noise))  # still denoised

    no_wrap, _ = denoise.recombine(source, shifted, denoise.DenoiseSettings(frequency_blur=0, edge_detail=0), CPU)
    assert abs(float(no_wrap[inner].mean() - clean[inner].mean()) - 0.1) < 0.005


def test_edges_keep_source_detail_and_flat_areas_are_denoised():
    img = np.full((64, 64, 3), 0.2, np.float32)
    img[:, 32:] = 0.8  # a hard vertical edge
    noise = np.random.default_rng(2).normal(0, 0.02, img.shape).astype(np.float32)
    source = img + noise
    settings = denoise.DenoiseSettings(frequency_blur=6, edge_detail=1.0)
    out, mask = denoise.recombine(source, img, settings, CPU)
    assert mask[:, 31:33].min() > 0.9
    assert mask[:, :20].max() < 0.01
    np.testing.assert_allclose(out[:, 32], source[:, 32], atol=0.02)  # edge: source detail kept
    assert float(np.std(out[:, 5:20] - img[:, 5:20])) < 0.005  # flat: denoised


def test_strength_zero_returns_the_source():
    source = np.random.rand(40, 40, 3).astype(np.float32)
    out, _ = denoise.recombine(source, source * 0.5, denoise.DenoiseSettings(strength=0.0), CPU)
    np.testing.assert_allclose(out, source, atol=1e-6)


def test_values_outside_0_1_pass_through():
    source = np.full((32, 32, 3), 1.4, np.float32)  # e.g. a bright highlight in ACEScct
    source[:, :16] = -0.05
    out, _ = denoise.denoise(Identity(), source, denoise.DenoiseSettings(frequency_blur=0), CPU)
    np.testing.assert_allclose(out, source, atol=1e-6)


class Burst(nn.Module):
    """Stand-in for NAFNet blowing up: identity, plus a burst of wild colour in one 6x6 patch."""

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        y = x.clone()
        y[:, 0, 10:16, 10:16] += 0.6
        y[:, 1, 10:16, 10:16] -= 0.5
        return y


class Record(nn.Module):
    """Identity that remembers what it was given."""

    seen: torch.Tensor | None = None

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        Record.seen = x.clone()
        return x


def test_guard_removes_bursts_of_wild_colour():
    rng = np.random.default_rng(1)
    source = (0.3 + rng.normal(0, 0.01, (32, 32, 3))).astype(np.float32)
    settings = denoise.DenoiseSettings(frequency_blur=0, edge_detail=0)
    wild, _ = denoise.denoise(Burst(), source, dataclasses.replace(settings, guard=False), CPU)
    assert np.abs(wild - source).max() > 0.4
    out, _ = denoise.denoise(Burst(), source, settings, CPU)
    assert np.abs(out - source).max() < 0.08  # within the local range (+ margin)


def test_network_sees_the_working_range_spread_over_0_1():
    source = np.linspace(0.0729, 0.669, 32 * 32 * 3, dtype=np.float32).reshape(32, 32, 3)  # ACEScct of linear 0-4
    settings = denoise.DenoiseSettings(frequency_blur=0, network_low=0.0729, network_high=0.669)
    out, _ = denoise.denoise(Record(), source, settings, CPU)
    seen = Record.seen[0].numpy()
    assert seen.min() == pytest.approx(0.0, abs=1e-4) and seen.max() == pytest.approx(1.0, abs=1e-4)
    np.testing.assert_allclose(out, source, atol=1e-5)  # mapped back


def test_network_range_for_acescct_and_fallbacks():
    import PyOpenColorIO as ocio

    from ob_tools.core import colour

    config = ocio.Config.CreateFromFile(colour.config_source())
    lo, hi = job.network_range(job.processor(config, "ACEScg", "ACEScct", {}))
    assert lo == pytest.approx(0.0729, abs=1e-3) and hi == pytest.approx(0.669, abs=2e-3)
    assert job.network_range(None) == (0.0, 1.0)


# --- Node --------------------------------------------------------------------------------------


def _fake_destination(out_dir: Path) -> MagicMock:
    dest = MagicMock()

    def _entry(n: int) -> MagicMock:
        entry = MagicMock()
        entry.resolve.return_value = str(out_dir / "denoise_v001" / f"denoise.{n:04d}.exr")
        return entry

    dest.entry.side_effect = _entry
    return dest


def _run(node, out_dir: Path, ffmpeg_bins=None) -> None:
    node._output_sequence.build_sequence = MagicMock(return_value=_fake_destination(out_dir))
    with (
        patch.object(nafnet, "ensure_weights", return_value=Path("fake.pth")),
        patch.object(nafnet, "load", return_value=BoxBlur()),
        patch("ob_tools.nodes.denoise._ffmpeg", return_value=ffmpeg_bins),
    ):
        asyncio.run(node.aprocess())


def _make_node():
    from ob_tools.nodes.denoise import DenoiseNAFNet

    return DenoiseNAFNet("denoise")


def _write_plate(directory: Path, frames: range) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(3)
    for n in frames:
        base = _ramp_image(90, 160) * 0.5  # scene-linear-ish values
        rgb = (base + rng.normal(0, 0.01, base.shape)).astype(np.float16)
        header = {
            "compression": OpenEXR.PIZ_COMPRESSION,
            "type": OpenEXR.scanlineimage,
            "colorspace": "ACEScg",
            "owner": "Vendor X",
        }
        channels = {
            "R": rgb[..., 0],
            "G": rgb[..., 1],
            "B": rgb[..., 2],
            "A": np.ones((90, 160), np.float16),
            "matte.R": np.full((90, 160), 0.25, np.float16),
        }
        OpenEXR.File(header, channels).write(str(directory / f"plate.{n:04d}.exr"))
    return directory / "plate.####.exr"


def test_node_writes_to_output_file_when_set(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1009, 1012))
    target = tmp_path / "shot" / "prep" / "denoise" / "v003" / "sh010_denoise.####.exr"
    stale = target.parent / "sh010_denoise.1009.exr"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")
    node = _make_node()
    node.set_parameter_value("input", str(plate))
    node.set_parameter_value("output_file", str(target))
    node.set_parameter_value("start_frame", 1)
    node.set_parameter_value("max_frames", 2)
    build = MagicMock()
    node._output_sequence.build_sequence = build
    with (
        patch.object(nafnet, "ensure_weights", return_value=Path("fake.pth")),
        patch.object(nafnet, "load", return_value=BoxBlur()),
    ):
        asyncio.run(node.aprocess())

    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    build.assert_not_called()  # the project's versioned folder isn't used
    assert out["output_path"] == str(target)
    assert sorted(f.name for f in target.parent.glob("*.exr")) == [
        "sh010_denoise.1009.exr",  # untouched: outside the frame range
        "sh010_denoise.1010.exr",
        "sh010_denoise.1011.exr",
    ]
    assert stale.read_bytes() == b"old"


def test_node_rejects_relative_output_file(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1, 2))
    node = _make_node()
    node.set_parameter_value("input", str(plate))
    node.set_parameter_value("output_file", "relative/out.####.exr")
    _run(node, tmp_path / "out")
    out = node.parameter_output_values
    assert not out["was_successful"]
    assert "absolute" in out["result_details"]


def test_node_denoises_an_exr_sequence(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1009, 1012))
    node = _make_node()
    node.set_parameter_value("input", str(plate))
    node.set_parameter_value("write_grain", True)
    node.set_parameter_value("write_edge_mask", True)
    _run(node, tmp_path / "out")

    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    assert out["output_path"].endswith("denoise_v001/denoise.####.exr")
    files = sorted((tmp_path / "out" / "denoise_v001").glob("*.exr"))
    assert [f.name for f in files] == [f"denoise.{n}.exr" for n in range(1009, 1012)]
    result = OpenEXR.File(str(files[0]), separate_channels=True)
    src = OpenEXR.File(str(plate.with_name("plate.1009.exr")), separate_channels=True)
    ch = result.channels()
    assert {"R", "G", "B", "A", "matte.R", "grain.R", "grain.G", "grain.B", job.EDGE_CHANNEL} <= set(ch)
    assert ch["R"].pixels.dtype == np.float16
    np.testing.assert_array_equal(ch["matte.R"].pixels, src.channels()["matte.R"].pixels)
    header = result.header()
    assert header["owner"] == "Vendor X"
    assert header["compression"] == OpenEXR.PIZ_COMPRESSION
    assert "prepbuddy/denoise" in header
    # Noise is reduced, and plate = result + grain.
    src_r = src.channels()["R"].pixels.astype(np.float32)
    res_r = ch["R"].pixels.astype(np.float32)
    clean = (_ramp_image(90, 160) * 0.5)[..., 0]
    inner = (slice(15, -15), slice(15, -15))
    assert np.std((res_r - clean)[inner]) < 0.6 * np.std((src_r - clean)[inner])
    np.testing.assert_allclose(res_r + ch["grain.R"].pixels.astype(np.float32), src_r, atol=2e-3)
    assert "denoised in 'ACEScct'" in out["result_details"]


def test_node_denoises_a_video(grey_709_mov, ffmpeg_bins, tmp_path):
    node = _make_node()
    node.set_parameter_value("input", str(grey_709_mov))
    node.set_parameter_value("max_frames", 2)
    _run(node, tmp_path / "out", ffmpeg_bins)
    out = node.parameter_output_values
    assert out["was_successful"], out.get("result_details")
    files = sorted((tmp_path / "out" / "denoise_v001").glob("*.exr"))
    assert [f.name for f in files] == ["denoise.1001.exr", "denoise.1002.exr"]
    exr_file = OpenEXR.File(str(files[0]), separate_channels=True)
    r = exr_file.channels()["R"].pixels.astype(np.float32)
    # Mid grey Rec.709 video in ACEScg, as MOV to EXR gives (about 0.2).
    assert 0.15 < float(r.mean()) < 0.25
    assert exr_file.header()["colorspace"] == "ACEScg"


def test_node_fails_cleanly_without_input(tmp_path):
    node = _make_node()
    _run(node, tmp_path / "out")
    assert node.parameter_output_values["was_successful"] is False
    assert "No input" in node.parameter_output_values["result_details"]
