"""NAFNet SIDD denoise as a Model Runner wrapper: the same maths as the Denoise (NAFNet) node
(NAFNet, then frequency wrap, edge protection and strength), so results match it exactly."""

from __future__ import annotations

from typing import Any

import numpy as np
import torch

from ob_tools.core import colour, denoise, nafnet
from ob_tools.core import denoise_job as job
from ob_tools.core.model_runner.source import Resolved


def load(resolved: Resolved, device: torch.device, dtype: torch.dtype):  # noqa: ARG001
    spec = nafnet.SIDD_WIDTH64
    model = nafnet.load(spec, resolved.files["weights"], device)
    # The descriptor's colourspace is ACEScct: NAFNet sees scene-linear 0-4 spread over 0-1, worked
    # out the same way as in the Denoise node so the two match exactly (see denoise.denoise).
    config = colour.load_config(colour.config_source())
    low, high = job.network_range(job.processor(config, "ACEScg", "ACEScct", {}))

    def run(image: np.ndarray, **params: Any) -> np.ndarray:
        defaults = denoise.DenoiseSettings()
        settings = denoise.DenoiseSettings(
            frequency_blur=max(0.0, float(params.get("frequency_blur", defaults.frequency_blur))),
            edge_detail=min(1.0, max(0.0, float(params.get("edge_detail", defaults.edge_detail)))),
            edge_threshold=max(0.0, float(params.get("edge_threshold", defaults.edge_threshold))),
            edge_softness=max(1e-3, float(params.get("edge_softness", defaults.edge_softness))),
            strength=min(1.0, max(0.0, float(params.get("strength", defaults.strength)))),
            tile=max(128, int(params.get("tile", defaults.tile) or 512)),
            tile_overlap=max(0, int(params.get("tile_overlap", defaults.tile_overlap))),
            network_low=low,
            network_high=high,
        )
        result, _ = denoise.denoise(model, image, settings, device)
        return result

    return run
