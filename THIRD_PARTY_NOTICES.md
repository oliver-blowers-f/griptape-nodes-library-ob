# Third-party notices

## NAFNet

`ob_tools/core/nafnet.py` re-implements the NAFNet network from
https://github.com/megvii-research/NAFNet. The SIDD weights it downloads are that project's.

```text
MIT License

Copyright (c) 2022 megvii-model

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## AnyCalib

`ob_tools/vendor/anycalib/` is vendored from https://github.com/javrtg/AnyCalib (commit
027a8497d893f4b2596f23d6324c05e4b81064ed), "AnyCalib: On-Manifold Learning for Model-Agnostic
Single-View Camera Calibration", Javier Tirado-Garín and Javier Civera, ICCV 2025. Its code and the
pretrained weights the Lens Undistort node downloads are released under the Apache License 2.0
(full text in `ob_tools/vendor/anycalib/LICENSE`). Changes: imports rewritten to the
`ob_tools.vendor.anycalib` package; `visualization/` and `cameras/lensfun.py` removed. It includes
DINOv2 code from Meta Platforms, Inc. (Apache-2.0).

## BiRefNet

`ob_tools/models/birefnet_entry.py` loads BiRefNet (https://github.com/ZhengPeng7/BiRefNet,
MIT licence, Copyright (c) 2024 ZhengPeng) from its Hugging Face repo at run time. No BiRefNet
code or weights are included in this library.
