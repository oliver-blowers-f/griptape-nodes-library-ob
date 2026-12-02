# OB TOOLING: MOV to EXR Sequence, EXR Shuffle, Denoise (NAFNet), Lens Undistort (AnyCalib), Model Runner and Cleanup

Oliver Blowers' Griptape Nodes library for VFX prep. Nodes, all under **OB TOOLING** in the node picker:

| Node | What it does |
| --- | --- |
| **MOV to EXR Sequence** | Converts a MOV (or any video or image sequence ffmpeg reads) into an OCIO colour-managed EXR sequence, optionally matched to a reference plate. |
| **EXR Shuffle** | Routes channels between two EXR inputs, like Nuke's Shuffle2, with a wiring panel on the node. |
| **Denoise (NAFNet)** | Denoises an EXR sequence or video with NAFNet, with a frequency wrap and edge protection. |
| **Lens Undistort (AnyCalib)** | Estimates a plate's lens distortion from the footage itself, writes the undistorted plate with overscan, undistort/redistort STMaps, the lens as JSON and a Nuke script. |
| **Model Runner** | Runs a PyTorch model described in `models/*.yaml` on an EXR sequence; picking a model rebuilds its settings. |
| **Descriptor Prompt** / **Validate Model Descriptor** | Draft a new model descriptor with a Griptape Agent, then check it, pin its hashes and save it for review. |

Saved workflows that use them go in [`workflows/`](workflows/).

## Install

From GitHub: in Griptape Nodes, open **Manage → Library Management → Add Library** and paste

```text
https://github.com/oliver-blowers-f/griptape-nodes-library-ob
```

From a local clone: add the clone's `griptape-nodes-library.json` under **Settings → Libraries →
Libraries To Register**, then restart Griptape Nodes.

Griptape installs the pip dependencies (`numpy`, `OpenEXR`, `opencolorio`, `static-ffmpeg`,
`torch`) into the library's own environment. ffmpeg is downloaded by `static-ffmpeg` on first
run, the NAFNet weights on the first denoise and the AnyCalib weights on the first lens estimate.

## MOV to EXR Sequence

### What it does

```text
(video path / Load Video) → [MOV to EXR Sequence] → output_path → Read EXR
```

1. ffprobe reads the size, frame rate, frame count, timecode, alpha and colour tags.
2. ffmpeg decodes every frame to 16-bit RGB(A). The YUV matrix and range come from the file's
   tags. Untagged HD video is decoded as BT.709, not ffmpeg's BT.601 default.
3. OpenColorIO converts each frame from the input colourspace to the output colourspace
   (ACEScg by default).
4. Each frame is written as a scanline EXR, in parallel, into a versioned project folder such as
   `{outputs}/plate_v001/plate.1001.exr`.

### Colour

The OCIO config is taken from, in order: a connected **Load OCIO Config** node, `$OCIO`, or the
ACES studio config built into OpenColorIO (`ocio://studio-config-latest`, ACES 2.0). So it works
in ACES with nothing set up.

| `color_mode`           | Use it for                                                                                                           |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `colorspace` (default) | `input_colorspace` → `output_colorspace`. Camera log MOVs (pick e.g. `ARRI LogC4`), or Rec.709/sRGB video.           |
| `inverse display/view` | MOVs rendered through a view transform, e.g. an ACES 2.0 SDR Rec.709 editorial export. Undoes the view to get ACEScg. |
| `none (raw values)`    | Writes the decoded 0–1 code values untouched.                                                                        |

`input_colorspace = auto (from file tags)` reads the file's transfer tag: BT.709 →
`Gamma 2.4 Encoded Rec.709`, sRGB → `sRGB Encoded Rec.709 (sRGB)`, PQ and HLG → the Rec.2100
displays, and untagged → `Gamma 2.4 Encoded Rec.709`. Camera log files are rarely tagged, so pick
their colourspace by hand.

Each EXR's header records `colorspace`, `chromaticities` (AP1 for ACEScg), `framesPerSecond`,
`timeCode` (from the MOV's timecode, per frame), and `prepbuddy/*` attributes naming the source
file, the transform and the config.

### Reference EXR

Set `reference_exr` to the shot's plate, as a frame (`/shots/sh010/plate.1009.exr`) or a pattern
(`/shots/sh010/plate.####.exr`). The node finds the lowest frame on disk and takes from it:

- the first frame number (overrides `first_frame_number`),
- the timecode, counting up per written frame (overrides the MOV's timecode),
- the frame rate written to the header,
- compression and pixel type (overrides the EXR group),
- the output colourspace, when its `colorspace` attribute names a space in the OCIO config,
- every other header attribute (owner, comments, camera metadata, custom keys), copied onto
  each frame, plus `prepbuddy/reference` naming the file,
- the resolution: frames are reformatted to the reference's data window, and its data and display
  windows are copied, so the output lines up pixel for pixel with the plate (for EXR Shuffle or a
  Nuke Merge).

`reformat` works like Nuke's Reformat resize type: `width` (default) scales to the plate's width
and centre-crops or pads the height, `height` does the same the other way, `fit` puts the whole
image inside with padding (transparent when there is alpha), `fill` fills and crops, `distort`
stretches both axes, and `off` keeps the video's size. Resizing happens on the decoded video
values, before the OCIO transform, with `resize_filter` (lanczos by default). The result details
note the reformat, any aspect ratio difference over 1%, and a different frame rate or frame count.

### Parameters

| Group       | Name                                   | Default                                    | Notes                                                       |
| ----------- | -------------------------------------- | ------------------------------------------ | ----------------------------------------------------------- |
| Input       | `video`                                | —                                          | A video artifact or a file path.                            |
| Frame range | `reference_exr`                        | —                                          | Optional plate frame or `####` pattern; see above.          |
|             | `reformat`                             | `width`                                    | How to match the reference's resolution; `off` to skip.     |
|             | `start_frame`                          | `0`                                        | First source frame, counted from 0.                         |
|             | `max_frames`                           | `0`                                        | 0 converts to the end.                                      |
|             | `first_frame_number`                   | `1001`                                     | Number of the first EXR.                                    |
| Colour      | `ocio_config`                          | —                                          | Optional `OCIOConfigArtifact`.                              |
|             | `color_mode`                           | `colorspace`                               | See above.                                                  |
|             | `input_colorspace`                     | `auto (from file tags)`                    | Hidden in inverse and raw modes.                            |
|             | `display` / `view`                     | `Rec.1886 Rec.709 - Display` / `ACES 2.0 - SDR 100 nits (Rec.709)` | Shown in inverse mode only.         |
|             | `output_colorspace`                    | `ACEScg`                                   |                                                             |
| EXR         | `pixel_type`                           | `HALF`                                     | `FLOAT` doubles file size.                                  |
|             | `compression`                          | `ZIP`                                      | ZIP, ZIPS, PIZ lossless; DWAA, DWAB lossy.                  |
|             | `keep_alpha`                           | `true`                                     | Writes premultiplied RGBA when the MOV has alpha.           |
| Advanced    | `yuv_matrix`, `yuv_range`, `threads`   | `auto`, `auto`, `4`                        | Overrides for mis-tagged files.                             |
|             | `resize_filter`                        | `lanczos`                                  | Used by `reformat`.                                         |
| Output      | `output_sequence`                      | `plate.exr`                                | File name; the project's file sequence template versions it. |

Outputs: `output_path` (the sequence as a `####` path string, for End Flow or Read EXR), `first_frame_path`,
`frames_written` (live progress), `frame_rate`, plus the usual success/result details.

## EXR Shuffle

Routes channels between EXR files or sequences, like Nuke's Shuffle2.

```text
A (plate.####.exr) ─┐
                    ├─ [EXR Shuffle] → output_path
B (matte.####.exr) ─┘
```

- `input_a` / `input_b`: a file or `####` sequence path. Every channel of A passes through
  (`keep_a_channels`). B's frames are matched to A's by frame number, and a single B file is
  used for every frame.
- `output_layer`: `rgba` writes R, G, B, A. Any other name, such as `matte`, writes `matte.R` …
  `matte.A` alongside A's channels.
- **Shuffle editor**: a Nuke Shuffle2-style panel on the node. It has two input blocks (In A/B
  plus a layer) and the output layer with red/green/blue/alpha dots and 0/1 buttons. Drag (or
  click, then click) from an input dot to an output dot to wire it. Click a wired output dot to
  clear it. It edits the same parameters as the collapsed **Channels** group, so the two always
  agree, and you can still connect those parameters from other nodes.
- `red` / `green` / `blue` / `alpha` (in **Channels**): each one is `A:<channel>`, `B:<channel>`, `0`, `1`, or
  `(unchanged)`. The dropdowns fill in with the real channel names once A and B are set.
- `pixel_type` and `compression` default to `same as A`. A's header metadata (windows,
  timecode, colourspace, custom keys) is kept.

Examples: red to alpha is `alpha = A:R`. Plate RGB plus a matte's alpha is `red/green/blue =
A:R/A:G/A:B` and `alpha = B:R`.

The output is a versioned project sequence (`shuffle_v001/shuffle.####.exr`), and its path
comes out on `output_path`. Only the first part of a multi-part EXR is read.

## Denoise (NAFNet)

Denoises an EXR sequence or a video.

```text
plate.####.exr or shot.mov → [Denoise (NAFNet)] → output_path (denoise_v001/denoise.####.exr)
```

How each frame is processed:

1. **Into a working space.** NAFNet was trained on display-referred photos, so linear EXRs are converted
   to ACEScct first (`denoise_colorspace`). Video is denoised in its own encoded values. Anything
   outside 0–1 (bright highlights) skips NAFNet and passes through unchanged.
2. **NAFNet** (SIDD real-noise weights, width64) denoises the frame in overlapping, blended tiles.
3. **Frequency wrap.** The frame is split with a Gaussian blur of `frequency_blur` pixels (default 6).
   Everything below that comes from the source, so colour, soft gradients and low-frequency detail
   can't shift. Only the detail above it comes from NAFNet. 0 turns the wrap off.
4. **Edge protection.** Sobel edges are found on NAFNet's (clean) result. Where they are strong, the
   source's own fine detail is blended back in by `edge_detail` (0.5 by default), so edges and
   high-contrast texture don't go soft. `edge_threshold` and `edge_softness` set what counts as an edge.
   Turn on `write_edge_mask` to see the mask as `denoise_edges.Y`.
5. **Strength** mixes the result with the source.

EXR input keeps its frame numbers, every other channel (alpha, mattes, layers), its header and its
colourspace. Video input is converted to `output_colorspace` (ACEScg) like MOV to EXR. With
`write_grain`, the removed noise is written as `grain.R/G/B`, where plate = result + grain, for
regraining cleanup patches later.

The weights (464 MB, MIT licence) download once to `~/.cache/ob_tooling/models` on first run, or set
`weights_path` to a local `NAFNet-SIDD-width64.pth`. The device is auto-picked: CUDA, then Apple
Metal, then CPU. Set `max_frames` to 1 to tune settings on a single frame first. Lower `tile_size`
if you run out of memory.

## Lens Undistort (AnyCalib)

Estimates a plate's lens distortion from the footage itself (no grid needed) and removes it.

```text
denoise.####.exr → [Lens Undistort (AnyCalib)] → output_path (lens_undistort_v001/lens_undistort.####.exr)
                                                 undistort_stmap, redistort_stmap, lens_json, nuke_script
```

How it works:

1. **Estimate.** `sample_frames` frames (5 by default), spread over the shot, are shown to
   [AnyCalib](https://github.com/javrtg/AnyCalib) (ICCV 2025) through the ACES SDR view, since it was
   trained on ordinary photos. It predicts a ray for every pixel and fits a Brown-Conrady radial
   lens (`camera_model`, default `simple_radial:1` = one focal length and k1; more terms were much less steady in tests). The median of the
   frames' estimates is used for the whole shot, so zooms that change mid-shot aren't handled.
   `centred_lens` (on) keeps the lens centre at the middle of the frame, which is steadier; turn it
   off for cropped or off-centre plates.
2. **Undistort.** Every channel of every frame is resampled (bicubic) with the same map. The
   undistorted plate keeps the plate's focal length and format, so it lines up with the original;
   anything pushed outside the frame is kept as **overscan** (the EXR data window grows past the
   display window, which Nuke shows as the bounding box). Turn `overscan` off to crop to format.
3. **STMaps.** `*_undistort_stmap.exr` (plate → undistorted) and `*_redistort_stmap.exr`
   (undistorted → back to the plate's lens), 32-bit float, Nuke convention: s and t from 0 to 1
   across the plate's format, t = 0 at the bottom, in the red and green channels. Use them with an
   STMap node (`uv` = rgb) and read them with **raw** on. Half float isn't precise enough for STMaps.
4. **Lens JSON and Nuke script.** `*_lens.json` holds the lens, per-frame estimates and an OpenCV
   camera matrix and `distCoeffs` (`cv2.undistort` compatible). `*_lens.nk` (also the `nuke_script`
   output) has the plate going through two undistort → redistort chains: one with the STMaps, one
   with native LensDistortion nodes (Undistort and Redistort). Nuke's model differs slightly from
   AnyCalib's, so its k0/k1 are a least-squares fit (the fit error is on the script's sticky note),
   and a Merge (difference) compares the two undistorts so you can see they agree. The STMaps are
   the exact version. It also has a Read of the undistorted EXRs Griptape wrote.

To reuse a lens for other shots with the same lens and format, set `lens_file` to an earlier
`*_lens.json`; nothing is estimated then. Set `write_undistorted` off to only write the maps.

The AnyCalib weights (1.3 GB each, Apache-2.0) download once to `~/.cache/ob_tooling/models`
(`anycalib_dist`, the default, or `anycalib_gen`), or set
`weights_path`. One estimate takes a second or two per frame on a laptop CPU.

**How accurate is it?** Tested on 960x540 photos warped with a known lens (no real plates yet):

- Strong barrel (k1 = -0.18, about 60 px at the corners): mean error 1 to 2 px with the defaults,
  so a good start.
- Mild or no distortion (most cinema lenses): unreliable. It reported 17 to 70 px of corner
  distortion on images that had none, sometimes the wrong way round, worst on close-ups with no
  straight lines.

So check every result (straight lines should come out straight; `lens_summary` and the per-frame
`k1 range` in the status show how sure it was), and use lens grids or Nuke's LensDistortion where
the distortion is subtle or must be exact.

## Model Runner

Runs any model that has a descriptor in `models/` on an EXR sequence. Pick a model in the
`model` dropdown and the node rebuilds its **Model settings** group from the descriptor. Saved
workflows keep those settings, their sliders and any wires into them. Picking a different model
removes the old settings and the wires into them.

- **image_to_image** models (denoise, restore) replace RGB. `mix` blends back to the source.
- **image_to_matte** models (roto) write the matte as `<layer>.A` (layer `matte` by default).
  `matte_to_alpha` also writes it into the main A channel.
- Every other channel and the header are kept, frame numbers stay the same, and the model and its
  settings are written to the header (`prepbuddy/model`, `prepbuddy/modelSettings`).
- Frames are converted from `input_colorspace` (auto reads the EXR's `colorspace` attribute) into
  the colourspace the descriptor asks for, and back for image models.
- `device` auto picks CUDA, then Apple Metal (MPS), then CPU. Layers MPS can't run fall back to
  the CPU (`PYTORCH_ENABLE_MPS_FALLBACK=1`), and GPU memory is freed after each run.
- Video isn't read directly: run MOV to EXR Sequence first.

Models shipped in `models/`:

| id | What | Download |
| --- | --- | --- |
| `luma-key` | Soft luminance key. Built in, for checking the node works | none |
| `nafnet-sidd-w64` | NAFNet denoise, identical to the Denoise (NAFNet) node | 464 MB, shared with Denoise |

`models/drafts/birefnet.yaml` (BiRefNet foreground matte, MIT) is a draft: run it through Validate
Model Descriptor to pin its commit, then move it up to `models/`. On first run it installs
`transformers`, `timm`, `kornia` and `einops` into the library's venv and downloads about 900 MB.

### Descriptors

One YAML file per model. The format is documented at the top of
`ob_tools/core/model_runner/descriptor.py`; `models/nafnet-sidd-w64.yaml` is a full example.
Safety rules the loader enforces:

- Only descriptors in `models/` (or folders in `$OB_TOOLING_DESCRIPTORS`) are offered. Drafts aren't.
- `entry` must be a wrapper inside this library (`ob_tools.models.*`), so the code that runs is code you reviewed.
- Weight files need a sha256; Hugging Face sources need a 40-character commit. `trust_remote_code` is only allowed with a pinned commit.
- `extra_pip` packages must be on the allowed list in `descriptor.py`.
- Weights download once to `~/.cache/ob_tooling/models` (or `$OB_TOOLING_MODELS`) and are re-checked against their hash.

A wrapper is a module in `ob_tools/models/` with `load(resolved, device, dtype)` returning
`fn(image, **params)`: `image` is (H, W, 3) float32 in the descriptor's colourspace and the result is
(H, W, 3) or a (H, W) matte. See `nafnet_entry.py`, `birefnet_entry.py` and the generic
`torchscript_entry.py`, which runs any TorchScript file without new code.

### Drafting descriptors with an Agent

    Descriptor Prompt  ->  Agent (prompt)  ->  Validate Model Descriptor (descriptor_text)

1. **Descriptor Prompt**: give it a Hugging Face or GitHub link and what you want the model for. It
   reads the model card and file list and builds a prompt with the descriptor format, the wrappers
   that exist and the rules.
2. **Agent** (Griptape's own node): drafts the YAML. It is told never to write hashes or commits.
3. **Validate Model Descriptor**: checks the draft, looks up the real Hugging Face commit and
   downloads url files to hash them itself, flags a missing wrapper, a licence mismatch or a reused
   id, and saves the result to `models/drafts/<id>.yaml`.
4. You review the draft, move it up to `models/` and commit it. Until then the Model Runner won't offer it.

When the agent marks `# NEEDS WRAPPER`, the model needs a small wrapper in `ob_tools/models/` first.

## Cleanup (remove one or more objects)

Five nodes, used together in `workflows/cleanup-workflow-v001.py`:

```
Start Flow ─► Cleanup Prep ─► For Each Object ───────────────────────────────────────────────► Cleanup Merge ─► End Flow
                               │ Cleanup Object ─► Video Mask via G-DINO + SAM2 ─► Cleanup Crop
                               │                 ─► FLUX Video Edit ─► Cleanup Element
```

- **Cleanup Prep** reads `task_description`: one object per line or `;`, optionally named
  (`boom_mic: boom microphone; tracking markers on the wall`). The name becomes the object's EXR layer;
  unnamed objects get one from their prompt. It writes a display-referred proxy MP4 of the plate
  (ACES 2.0 SDR view, 1280 wide by default) and a work folder `_work_<name>/` next to the output.
- **Cleanup Object** unpacks one For Each item: prompt and proxy for the mask node, name and job.
- **Video Mask via G-DINO + SAM2** (Advanced Media library) masks the object across the shot. It runs on
  Apple Silicon. Griptape's SAM3 library needs an NVIDIA GPU, so it isn't used on the Mac; any node that
  outputs a black/white mask video (or a list of them) can replace it.
- **Cleanup Crop** joins the masks, finds a padded box around the object for the whole shot (sizes in
  multiples of 32, at most `max_edit_size`), and writes that part of the plate as an MP4 with an edit
  instruction. Clips longer than `max_seconds` (FLUX Video Edit: 15 s) are played faster to fit.
- **FLUX Video Edit** (standard library) removes the object. It has no mask input, so the next node keeps
  its result only inside the matte.
- **Cleanup Element** brings the edit back to the plate's colourspace, keeps it inside the grown and
  softened matte (`grow`, `softness`), matches its colour to the plate in a ring around the matte, and
  writes an unpremultiplied RGBA element sequence: RGB is the whole clean patch, A the matte, so an
  artist can re-matte it in Nuke. G-DINO often masks more than asked (both buoys for
  "left buoy"), so when the mask has separate parts, only the parts the edit changed by at least
  `min_change` are kept; the rest would otherwise paste the untouched object back over other cleanups.
- **Cleanup Merge** writes the layered EXR, one file per frame: `rgba` = every element merged over the
  plate, `PLATE`, and `<name>.R/G/B/A` per object (unpremultiplied; alpha is the object's matte), plus a `.nk` with a Premult and Merge per
  object (disable it to drop that object). `drop` rebuilds the comp without the objects named.

**When an object fails** (nothing found, or the edit model errors) the loop skips it, Merge leaves it out
and lists it in `missing`. Run the workflow again on the same output and only the missing objects are
redone; finished ones are kept unless their prompt changed (or `redo_all` is on).

Layers are written in the space of the plate they were made on (usually the undistorted plate). Give Cleanup
Prep the `redistort_stmap` from Lens Undistort and the Nuke script also puts the comp back through the lens.

## Inputs from Start Flow and Nuke

Every path input (MOV to EXR's `video` and `reference_exr`, EXR Shuffle's A and B, Denoise's input)
also accepts a Griptape image sequence, such as the one Start Flow passes on when a Nuke gizmo sends
its input, or a list of frames. Non-EXR image sequences (PNG, JPEG, TIFF, DPX) are read with ffmpeg,
keep their frame numbers, and are assumed sRGB when untagged.

The gizmo renders its media inputs to 8/16-bit PNG, which clips and display-encodes scene-linear
plates. To keep the EXRs untouched, give the Start Flow a **string** input for the plate path
instead of an image input, and set that knob on the gizmo to the Read's file, e.g.
`[value Read1.file]`. The gizmo expands the TCL before sending it.

## Development

```bash
uv sync --group dev
uv run pytest
```

`ob_tools/core/` has no Griptape imports, so the probe, decode, colour and EXR code
can also be reused from a CLI or the Prep Buddy batch runner later.
