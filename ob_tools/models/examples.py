"""Small built-in models that need no download, for trying the Model Runner node."""

from __future__ import annotations

from typing import Any

import numpy as np
import torch

from ob_tools.core.model_runner.source import Resolved

_LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)


def luma_key(resolved: Resolved, device: torch.device, dtype: torch.dtype):  # noqa: ARG001
    """A soft luminance key: 0 below `low`, 1 above `high`, smooth in between."""

    def run(image: np.ndarray, low: float = 0.2, high: float = 0.6, invert: bool = False, **_: Any) -> np.ndarray:
        luma = image @ _LUMA
        t = np.clip((luma - low) / max(high - low, 1e-6), 0.0, 1.0)
        matte = t * t * (3 - 2 * t)
        return 1.0 - matte if invert else matte

    return run
