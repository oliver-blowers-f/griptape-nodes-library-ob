"""BiRefNet (Zheng et al., 2024, MIT licence) foreground matte through Hugging Face transformers.

The network code ships in the Hugging Face repo, so the descriptor pins the repo to a commit and
sets trust_remote_code. Frames are resized to `resolution` (BiRefNet is trained at 1024),
normalised like ImageNet, and the matte is resized back to the frame size.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import torch
from torch.nn import functional as F

from ob_tools.core.model_runner.source import Resolved

_MEAN = torch.tensor([0.485, 0.456, 0.406]).view(1, 3, 1, 1)
_STD = torch.tensor([0.229, 0.224, 0.225]).view(1, 3, 1, 1)


def load(resolved: Resolved, device: torch.device, dtype: torch.dtype):
    from transformers import AutoModelForImageSegmentation

    if resolved.snapshot is None:
        raise ValueError("BiRefNet needs a Hugging Face source.")
    trust = resolved.descriptor.source.trust_remote_code
    model = AutoModelForImageSegmentation.from_pretrained(str(resolved.snapshot), trust_remote_code=trust)
    model = model.eval().to(device=device, dtype=dtype)
    mean, std = _MEAN.to(device, dtype), _STD.to(device, dtype)

    def run(image: np.ndarray, resolution: int = 1024, **_: Any) -> np.ndarray:
        h, w = image.shape[:2]
        size = max(256, int(resolution) // 32 * 32)
        x = torch.from_numpy(np.ascontiguousarray(image.transpose(2, 0, 1)))[None].to(device=device, dtype=dtype)
        x = F.interpolate(x, size=(size, size), mode="bilinear", align_corners=False)
        preds = model((x - mean) / std)
        pred = preds[-1] if isinstance(preds, (list, tuple)) else preds
        pred = F.interpolate(pred.float().sigmoid(), size=(h, w), mode="bilinear", align_corners=False)
        return pred[0, 0].cpu().numpy()

    return run
