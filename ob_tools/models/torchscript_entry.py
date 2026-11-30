"""Generic wrapper for a TorchScript model file (source file named `model`).

Takes (1, 3, H, W) in the descriptor's colourspace and returns (1, C, H, W). TorchScript files
are loaded with torch.jit.load, which doesn't unpickle arbitrary Python, so no wrapper code is
needed for models published this way.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import torch

from ob_tools.core.model_runner.source import Resolved


def load(resolved: Resolved, device: torch.device, dtype: torch.dtype):
    path = resolved.files.get("model")
    if path is None:
        raise ValueError("A TorchScript descriptor needs a source file named 'model'.")
    module = torch.jit.load(str(path), map_location=device).eval().to(dtype)

    def run(image: np.ndarray, **_: Any) -> np.ndarray:
        x = torch.from_numpy(np.ascontiguousarray(image.transpose(2, 0, 1)))[None].to(device=device, dtype=dtype)
        y = module(x)
        if isinstance(y, (list, tuple)):
            y = y[-1]
        return y[0].float().cpu().numpy().transpose(1, 2, 0)

    return run
