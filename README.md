# OB TOOLING: MOV to EXR Sequence, EXR Shuffle and Denoise (NAFNet)

Oliver Blowers' Griptape Nodes library for VFX prep. Nodes, all under **OB TOOLING** in the node picker:

| Node | What it does |
| --- | --- |
| **MOV to EXR Sequence** | Converts a MOV (or any video or image sequence ffmpeg reads) into an OCIO colour-managed EXR sequence, optionally matched to a reference plate. |
| **EXR Shuffle** | Routes channels between two EXR inputs, like Nuke's Shuffle2, with a wiring panel on the node. |
| **Denoise (NAFNet)** | Denoises an EXR sequence or video with NAFNet, with a frequency wrap and edge protection. |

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
run, and the NAFNet weights on the first denoise.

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
