"""Model Runner tests: descriptors, dynamic parameters, running models on EXRs, drafting."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import OpenEXR
import pytest
import yaml

from ob_tools.core import nafnet
from ob_tools.core.model_runner import descriptor as dsc
from ob_tools.core.model_runner import drafting, runtime, source
from tests.test_denoise import BoxBlur, _fake_destination, _write_plate

MODELS = dsc.library_root() / "models"


def _minimal(**over) -> dict:
    data = {
        "id": "test-model",
        "name": "Test",
        "license": "MIT",
        "source": {"kind": "none"},
        "entry": "ob_tools.models.examples:luma_key",
        "io": {"kind": "image_to_matte"},
        "params": [{"name": "low", "type": "float", "default": 0.1, "min": 0, "max": 1}],
    }
    data.update(over)
    return data


# --- Descriptors ---------------------------------------------------------------------------------


def test_shipped_descriptors_load():
    cat = dsc.scan([MODELS])
    assert {"nafnet-sidd-w64", "luma-key"} <= set(cat.models)
    assert not cat.broken
    naf = cat.models["nafnet-sidd-w64"]
    assert naf.source.files[0].sha256 == nafnet.SIDD_WIDTH64.sha256
    assert [p.name for p in naf.params][:2] == ["strength", "frequency_blur"]


def test_birefnet_draft_is_not_runnable_until_pinned():
    with pytest.raises(dsc.DescriptorError, match="pinned 40-character commit"):
        dsc.load(MODELS / "drafts" / "birefnet.yaml")
    draft = dsc.loads((MODELS / "drafts" / "birefnet.yaml").read_text(), strict=False)
    assert draft.io.kind == "image_to_matte"
    assert draft.warnings


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"entry": "os.path:join"}, "wrapper inside this library"),
        ({"extra_pip": ["requests"]}, "allowed list"),
        ({"params": [{"name": "Bad Name", "type": "float"}]}, "no spaces"),
        ({"params": [{"name": "mix", "type": "float"}]}, "reserved"),
        ({"params": [{"name": "q", "type": "choice", "choices": ["a"], "default": "b"}]}, "isn't one of"),
        ({"io": {"kind": "image_to_params"}}, "isn't supported yet"),
        ({"source": {"kind": "url", "files": [{"url": "http://x/y.pth", "sha256": "ab"}]}}, "https"),
        ({"source": {"kind": "hf", "repo": "a/b", "revision": "main"}}, "pinned"),
    ],
)
def test_bad_descriptors_are_refused(change, message):
    with pytest.raises(dsc.DescriptorError, match=message):
        dsc.parse(_minimal(**change))


def test_agent_reply_fences_are_stripped():
    text = "Here you go:\n```yaml\n" + yaml.safe_dump(_minimal()) + "```\nThanks"
    assert dsc.loads(text).id == "test-model"


def test_duplicate_ids_are_reported(tmp_path):
    for n in ("a", "b"):
        (tmp_path / f"{n}.yaml").write_text(yaml.safe_dump(_minimal()))
    cat = dsc.scan([tmp_path])
    assert list(cat.models) == ["test-model"]
    assert "already used" in cat.broken["b.yaml"]


# --- Runtime -------------------------------------------------------------------------------------


def test_tiling_matches_whole_frame_and_changes_channels():
    img = np.random.rand(200, 330, 3).astype(np.float32)
    out = runtime.tiled(lambda t: t[..., :1] * 2, img, tile=96, overlap=16)
    np.testing.assert_allclose(out[..., 0], img[..., 0] * 2, atol=1e-5)


def test_entries_outside_the_library_are_refused():
    with pytest.raises(runtime.RunError, match="isn't a wrapper"):
        runtime.import_entry("os:system")
    with pytest.raises(runtime.RunError, match="needs wrapper code"):
        runtime.import_entry("ob_tools.models.not_written_yet:load")


def test_cached_file_with_wrong_hash_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("OB_TOOLING_MODELS", str(tmp_path))
    (tmp_path / "w.pth").write_bytes(b"tampered")
    spec = dsc.FileSpec(name="weights", url="https://example.com/w.pth", sha256="0" * 64, filename="w.pth")
    with pytest.raises(source.SourceError, match="doesn't match"):
        source.ensure_file(spec)


def test_packages_not_on_the_list_are_never_installed():
    with patch.object(source, "missing_packages", return_value=["evil-pkg"]), pytest.raises(source.SourceError):
        source.ensure_packages(["evil-pkg"])


# --- Node: parameters -----------------------------------------------------------------------------


def _make_node():
    from ob_tools.nodes.model_runner import ModelRunner

    return ModelRunner("runner")


def _model_params(node) -> list[str]:
    return [p.name for p in node.parameters if p.name.startswith(dsc.PARAM_PREFIX)]


def test_picking_a_model_rebuilds_its_settings():
    node = _make_node()
    assert _model_params(node) == []
    assert node.get_parameter_by_name("mix").hide

    node.set_parameter_value("model", "luma-key")
    assert _model_params(node) == ["m_low", "m_high", "m_invert"]
    low = node.get_parameter_by_name("m_low")
    assert low.user_defined
    assert low.parent_element_name == "Model settings"
    assert node.get_parameter_value("m_low") == pytest.approx(0.2)
    assert not node.get_parameter_by_name("matte_to_alpha").hide
    assert "licence MIT" in node.get_parameter_value("model_info")

    node.set_parameter_value("model", "nafnet-sidd-w64")
    assert "m_low" not in _model_params(node)
    assert _model_params(node)[:2] == ["m_strength", "m_frequency_blur"]
    assert not node.get_parameter_by_name("mix").hide

    node.set_parameter_value("model", "none")
    assert _model_params(node) == []


def test_choice_params_get_a_dropdown():
    from griptape_nodes.traits.options import Options

    from ob_tools.nodes.model_runner import build_parameter

    spec = dsc.ParamSpec(name="mode", type="choice", default="fast", choices=("fast", "best"))
    param = build_parameter(spec)
    assert param.name == "m_mode"
    assert param.find_elements_by_type(Options)[0].choices == ["fast", "best"]


# --- Node: running ---------------------------------------------------------------------------------


def _run(node, out_dir: Path) -> dict:
    node._output_sequence.build_sequence = MagicMock(return_value=_fake_destination(out_dir))
    asyncio.run(node.aprocess())
    return node.parameter_output_values


def test_matte_model_writes_a_layer_and_keeps_the_plate(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1001, 1003))
    node = _make_node()
    node.set_parameter_value("model", "luma-key")
    node.set_parameter_value("input", str(plate))
    node.set_parameter_value("m_low", 0.0)
    node.set_parameter_value("m_high", 0.9)
    out = _run(node, tmp_path / "out")
    assert out["was_successful"], out.get("result_details")
    assert out["frames_written"] == 2
    files = sorted((tmp_path / "out" / "denoise_v001").glob("*.exr"))
    assert [f.name for f in files] == ["denoise.1001.exr", "denoise.1002.exr"]
    result = OpenEXR.File(str(files[0]), separate_channels=True)
    src = OpenEXR.File(str(plate.with_name("plate.1001.exr")), separate_channels=True)
    ch = result.channels()
    assert {"R", "G", "B", "A", "matte.R", "matte.A"} <= set(ch)
    np.testing.assert_array_equal(ch["R"].pixels, src.channels()["R"].pixels)
    matte = ch["matte.A"].pixels.astype(np.float32)
    assert 0.0 <= matte.min() < matte.max() <= 1.0
    assert result.header()["owner"] == "Vendor X"
    assert result.header()["prepbuddy/model"] == "luma-key"
    assert "low=0.0" in result.header()["prepbuddy/modelSettings"]


def test_nafnet_descriptor_matches_the_denoise_node(tmp_path):
    from ob_tools.nodes.denoise import DenoiseNAFNet

    plate = _write_plate(tmp_path / "plate", range(1001, 1002))
    stub = (patch.object(nafnet, "ensure_weights", return_value=Path("fake.pth")),
            patch.object(nafnet, "load", return_value=BoxBlur()),
            patch.object(source, "ensure_file", return_value=Path("fake.pth")))  # fmt: skip

    runner = _make_node()
    runner.set_parameter_value("model", "nafnet-sidd-w64")
    runner.set_parameter_value("input", str(plate))
    runner.set_parameter_value("m_frequency_blur", 4.0)
    denoiser = DenoiseNAFNet("denoise")
    denoiser.set_parameter_value("input", str(plate))
    denoiser.set_parameter_value("frequency_blur", 4.0)
    with stub[0], stub[1], stub[2]:
        runtime._cache.clear()
        a = _run(runner, tmp_path / "runner")
        b = _run(denoiser, tmp_path / "denoise")
    assert a["was_successful"], a.get("result_details")
    assert b["was_successful"], b.get("result_details")
    ra = OpenEXR.File(str(tmp_path / "runner/denoise_v001/denoise.1001.exr"), separate_channels=True).channels()
    rb = OpenEXR.File(str(tmp_path / "denoise/denoise_v001/denoise.1001.exr"), separate_channels=True).channels()
    for c in "RGB":
        np.testing.assert_array_equal(ra[c].pixels, rb[c].pixels)


def test_mix_zero_returns_the_source(tmp_path):
    plate = _write_plate(tmp_path / "plate", range(1001, 1002))
    node = _make_node()
    node.set_parameter_value("model", "nafnet-sidd-w64")
    node.set_parameter_value("input", str(plate))
    node.set_parameter_value("mix", 0.0)
    with (patch.object(nafnet, "load", return_value=BoxBlur()),
          patch.object(source, "ensure_file", return_value=Path("fake.pth"))):  # fmt: skip
        runtime._cache.clear()
        out = _run(node, tmp_path / "out")
    assert out["was_successful"], out.get("result_details")
    res = OpenEXR.File(str(tmp_path / "out/denoise_v001/denoise.1001.exr"), separate_channels=True).channels()
    src = OpenEXR.File(str(plate.with_name("plate.1001.exr")), separate_channels=True).channels()
    np.testing.assert_allclose(res["R"].pixels.astype(np.float32), src["R"].pixels.astype(np.float32), atol=2e-3)


def test_node_fails_cleanly_without_a_model_or_on_video(tmp_path):
    node = _make_node()
    out = _run(node, tmp_path)
    assert not out["was_successful"]
    assert "No model" in out["result_details"]
    node.set_parameter_value("model", "luma-key")
    node.set_parameter_value("input", str(tmp_path / "clip.mov"))
    out = _run(node, tmp_path)
    assert "MOV to EXR" in out["result_details"]


# --- Drafting --------------------------------------------------------------------------------------


def test_model_links_are_recognised():
    assert drafting.parse_model_ref("https://huggingface.co/ZhengPeng7/BiRefNet/tree/main") == (
        "hf",
        "ZhengPeng7/BiRefNet",
    )
    assert drafting.parse_model_ref("ZhengPeng7/BiRefNet") == ("hf", "ZhengPeng7/BiRefNet")
    assert drafting.parse_model_ref("https://github.com/javrtg/AnyCalib.git") == ("github", "javrtg/AnyCalib")


def test_prompt_carries_the_page_the_rules_and_the_wrappers():
    page = drafting.ModelPage(kind="hf", ref="a/b", facts={"license": "mit"}, readme="# Great model")
    prompt = drafting.build_prompt(page, "roto of people")
    assert "# Great model" in prompt and "roto of people" in prompt
    assert "Never write a sha256" in prompt
    assert "ob_tools.models.examples:luma_key" in prompt


def test_validate_pins_the_hf_commit_and_saves_a_draft(tmp_path):
    text = (MODELS / "drafts" / "birefnet.yaml").read_text()
    with (patch.object(drafting, "_hf_pin", return_value=("a" * 40, "mit")),
          patch.object(source, "missing_packages", return_value=[])):  # fmt: skip
        data, report = drafting.validate(text)
    assert report.ok, report.text()
    assert data["source"]["revision"] == "a" * 40
    assert any("main" in p for p in report.pinned)
    path = drafting.save_draft(data, report, tmp_path)
    assert dsc.load(path).source.revision == "a" * 40
    assert path.read_text().startswith("# DRAFT")


def test_validate_hashes_url_files_itself_and_ignores_agent_hashes(tmp_path, monkeypatch):
    monkeypatch.setenv("OB_TOOLING_MODELS", str(tmp_path))
    (tmp_path / "m.pt").write_bytes(b"weights")
    data = _minimal(
        id="ts-model",
        entry="ob_tools.models.torchscript_entry:load",
        source={"kind": "url", "files": [{"name": "model", "url": "https://example.com/m.pt", "filename": "m.pt"}]},
    )
    pinned, report = drafting.validate("```yaml\n# NEEDS WRAPPER: none really\n" + yaml.safe_dump(data) + "```")
    assert report.ok, report.text()
    assert pinned["source"]["files"][0]["sha256"] == source.sha256_of(tmp_path / "m.pt")
    assert any("NEEDS WRAPPER" in w or "agent marked" in w for w in report.warnings)


def test_validate_reports_a_missing_wrapper():
    data = _minimal(entry="ob_tools.models.brand_new_entry:load")
    _, report = drafting.validate(yaml.safe_dump(data), online=False)
    assert any("doesn't exist yet" in w for w in report.warnings)


def test_descriptor_tool_nodes_build():
    from ob_tools.nodes.descriptor_tools import DescriptorPrompt, ValidateDescriptor

    node = ValidateDescriptor("v")
    node.set_parameter_value("descriptor_text", yaml.safe_dump(_minimal()))
    node.set_parameter_value("resolve_online", False)
    node.set_parameter_value("save_draft", False)
    asyncio.run(node.aprocess())
    assert node.parameter_output_values["report"]
    assert node.parameter_output_values["was_successful"]
    assert DescriptorPrompt("p").get_parameter_by_name("prompt") is not None
