# Plan: self-hosted LTX-2.5 video inpaint for the cleanup workflow

Status: draft for review (2026-12-03). Option B from the LTX feasibility note: run LTX-2.5 with the
In/Outpainting IC-LoRA on a GPU we control, instead of fal.ai.

## Goal

A **Video Inpaint (LTX)** node in the v003 edit loop, in place of (or next to) FLUX Video Edit:

```
For Each Edit:  Cleanup Edit Item -> Video Inpaint (LTX) -> Cleanup Element
                  crop clip + crop mask      inpainted crop      element EXR (unchanged)
```

Cleanup Edit Item already outputs the crop clip and its crop mask, which is exactly what LTX needs.
Everything before it (notes agent, SAM 3, despeckle, crop) and after it (element, merge, Nuke script)
stays as it is.

## What the reference workflow does (LTX-2.5_ICLoRA_Inpaint_Two_Stage_Distilled)

Read from the ComfyUI-LTXVideo repo (example_workflows/2.5, nodes in `vanish_nodes.py`, `iclora.py`,
`pyramid_blending.py`):

1. **Inputs**: source video, B&W mask video (white = fill), optional prompt, optional start image.
2. **Mask**: dilated 32 px (stage-1 size) for the fill, 5 px for the blend. `LTXVDilateVideoMask` is a
   plain max-pool, spatial and optionally temporal.
3. **Green fill**: `LTXVInpaintPreprocess` paints the masked area pure `#66FF00` (always SDR, even on
   ACEScct plates: the LoRA was trained on that key).
4. **Stage 1, low res, 8 steps**: empty latent at the video's size (longer side 1024 at stage-1, x0.5,
   snapped to multiples of 64). The green-filled video is added as an **IC-LoRA video guide**
   (`LTXAddVideoICLoRAGuideAdvanced`, strength 1, no attention mask). Distilled sigmas
   `1.0 ... 0.421875, 0`, CFG 1. The guide frames are cropped off after sampling.
5. **Blend 1**: decode (tiled VAE), then a **Laplacian-pyramid blend** with the source through the mask
   (5 levels).
6. **Stage 2, x2 latent upscale, 2 steps**: re-encode the blended result, refine with sigmas
   `0.725, 0.4219, 0`. There is no IC-LoRA guide in this stage.
7. **Blend 2**: decode, then a final pyramid blend (6 levels) with the original video.
8. **Prompt**: optional. No prompt means "fill from the surroundings", which is what a removal needs.
   If one is given, it describes the scene, not the edit.
9. **Models**:
   - LTX-2.5 22B distilled transformer (bf16, about 44 GB)
   - Gemma 4 12B text encoder (about 24 GB)
   - video VAE and audio VAE
   - x2 latent upscaler
   - the LTX-2.3 in/outpainting IC-LoRA
   - Gemma 4 E2B (prompt enhancer, optional; we can skip it)

There is also an **HDR inpaint** variant for ACEScct/EXR plates
(`2.5/HDR_workflows/LTX-2.5_ICLoRA_Inpaint_HDR_Two_Stage_Distilled.json`). It is worth a look later,
since our plates are linear EXR.

## Hosting routes

| Route | What runs on the GPU | For | Against |
|---|---|---|---|
| **A. ComfyUI service** | ComfyUI headless + ComfyUI-LTXVideo + the official workflow (API format). Our node uploads the crop and mask, queues the job, polls, downloads. | Exactly the reference workflow, so quality matches Lightricks' own. Fastest to stand up (about 1 day). Upgrades are a workflow-file swap. | Adds ComfyUI to the stack (GPL-3, run as a separate service, so our code doesn't link it). One more service to keep up. |
| **B. Griptape remote engine** | A Griptape Nodes engine with Griptape's diffusers library and OB TOOLING, set in `distributed_execution.library_engines` so only the LTX node runs there. | Griptape-native: everything stays in the graph. The same mechanism would serve SAM 3.1 (CUDA) later. | diffusers' `LTX2InContextPipeline` must match ComfyUI. Still to check: the 2.3 IC-LoRA loading onto the 2.5 transformer, the guide strength and downscale, the stage-2 refine, the latent upscaler. We'd write the green fill and pyramid blend (small). About 3–5 days, with some risk. |
| C. Own FastAPI service | A diffusers script behind a small HTTP API | No ComfyUI, no Griptape engine | Same parity risk as B, plus we own the service code. No real advantage over A or B. |

**Recommendation**: do A first, as the quality baseline and the first working version. Then move to B
if we want it Griptape-native, using A's outputs as the reference to match. Griptape's team is also
working on LTX, so B may come partly for free, and is worth asking them about before we build it.

## GPU sizing (estimates, to confirm in phase 1)

- An **80 GB H100/A100** holds the bf16 transformer with the text encoder offloaded to CPU between
  stages. This is the simplest setup.
- A **48 GB L40S/A6000** needs fp8 weights, or offload, and runs slower.
- Our crops are small (most under 1024 px on the long side, 45–150 frames). Expect roughly
  **0.5–2 minutes per object** on an H100 once the models are loaded. Model load is likely 1–3 minutes,
  so keep the service warm during a batch.
- **Cost**: on-demand single-H100 clouds are about $2–4/hour. So:
  - busy: roughly $0.05–0.15 an object
  - idle: what matters is how we start and stop the box. Auto-stop after N minutes idle.
- **The Mac (M5 Max, 64 GB)**: not realistic. 44 GB of bf16 transformer, plus the text encoder, plus
  activations, on MPS (which Griptape's diffusers library lists as limited) would be very slow, if it
  fits at all.

## Phases

### 0. Decisions and access (owner: Oliver)
- Where the GPU runs. See question 1 below.
- The LTX licence. See question 2.
- Accept the gated terms for `Lightricks/LTX-2.5` and `Lightricks/LTX-2.3-22b-IC-LoRA-In-Outpainting`
  on the Hugging Face account whose HF_TOKEN we use.
- Budget for the GPU time in phase 1 (roughly 4–8 GPU-hours).

### 1. Baseline spike, route A (about 1 day)
- Stand up one GPU box: ComfyUI + ComfyUI-LTXVideo + the weights, and load the official 2.5 inpaint
  workflow.
- Export test inputs from our existing work folders. Edit Item's crop clip and `<object>_crop_mask.mp4`
  for:
  - PINE_0020 (buoys, ropes)
  - PINE_0030 (bug)
  - PINE_0040 (camera track)
- Run them with no prompt, and with a short scene prompt. Record time per object, GPU memory, quality.
- **Go/no-go**: put the results side by side with the FLUX elements we already have. If LTX isn't
  clearly better, stop here.

### 2. Service hardening, route A (about 1 day)
- Export the workflow in API format, and parametrise the inputs:
  - video, mask
  - prompt
  - dilation (32/5)
  - seed
  - frame count (8n+1)
  - size (multiples of 64)
  - audio off
- Run ComfyUI as a service with auth in front (a token on a reverse proxy, or a private network), plus
  auto-stop when idle. Scripted setup, so the box can be rebuilt.

### 3. Griptape node + workflow v004 (1–2 days)
- New node, **Video Inpaint (LTX)**, in OB TOOLING:
  - **Inputs**: video, mask_video, prompt (optional), seed.
  - **Settings**: fill dilation, blend dilation, steps preset, endpoint.
  - **Before sending**: pads the clip to 8n+1 frames and the size to multiples of 64.
  - **Remote run**: uploads, queues, polls with progress logs, downloads, trims back, outputs `video`.
  - **Debugging**: writes the green-filled guide clip to the object folder for checking.
  - **Secrets**: the endpoint and token come from Griptape secrets, never printed.
- **Cleanup Crop**: snap crop boxes to multiples of 64 when the edit model is LTX. Today it uses 32.
- **Notes agent**: add an optional "scene" line per object, for example "calm grey sea with white
  foam". Removals usually work best with no prompt, so the default is none.
- **Workflow v004**: v003 with the LTX node in the edit loop. FLUX stays available as v003.
- **Cost reporting**: the CS Cost logging can't read GPU time from Griptape Cloud. Log GPU-seconds per
  object instead, and price them with an hourly rate in the config.
- **Tests**: padding, trimming, the green fill, and a fake endpoint for the node.

### 4. Test and compare (about 1 day)
- Run v004 on 0020, 0030 and 0040 through the batch harness.
- Make a side-by-side sheet against FLUX: quality, flicker, time and cost per object.
- Update FLOW_GUIDE, and choose which workflow `tasks.json` points at.

### 5. Later (optional)
- Route B, Griptape-native, through the diffusers library on a remote engine, matched against route A's
  outputs.
- The HDR inpaint variant for linear plates.
- Chunking for long shots (beyond about 257 frames), with overlapping chunks.
- SAM 3.1 (CUDA) on the same GPU box.

## Risks
- **Licence**: LTX-2.x is free for commercial use only below about $10M annual revenue (affiliates
  counted together). Above that, it needs a paid licence from Lightricks. Production use at our
  organisation very likely needs one. Check whether R&D evaluation is covered before phase 1.
- **Parity, route B only**: diffusers may not match ComfyUI's guide handling exactly.
- **Green leaks at mask edges**: the reference notes it. The fixes are dilation, seed and the blend,
  and our Cleanup Element matte already handles edges.
- **Idle GPU cost**, if auto-stop isn't set up.

## Questions for Oliver
1. Where may we run a GPU: the organisation's AWS/GCP/Azure, an on-prem GPU workstation or render
   farm, or a third-party GPU cloud (RunPod, Lambda, Modal)? If fal was blocked, the third-party
   clouds may be too.
2. Who can confirm the LTX licence position (legal or procurement)? Is internal R&D evaluation OK
   while we ask?
3. Is ComfyUI acceptable as a backend service (route A), or must it be Griptape-native (route B) from
   the start?
4. Typical plate sizes and shot lengths? These decide GPU size and whether we need chunking.
5. Should LTX replace FLUX, or should both stay available, chosen per task?

## Sources
- [ComfyUI LTX-2.5 inpaint workflow](https://github.com/Lightricks/ComfyUI-LTXVideo/blob/master/example_workflows/2.5/LTX-2.5_ICLoRA_Inpaint_Two_Stage_Distilled.json)
- [LTX in/outpainting guide](https://docs.ltx.io/open-source-model/feature-guides/editing-effects/in-outpainting)
- [griptape-nodes-library-diffusers](https://github.com/griptape-ai/griptape-nodes-library-diffusers) (LTX-2.5 distilled, `LTX2InContextPipeline`, diffusers 0.42, CUDA/MPS)
- [LTX licence FAQ](https://ltx.io/model/license), [LTX-2.5 on Hugging Face](https://huggingface.co/Lightricks/LTX-2.5)
