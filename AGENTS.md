# Using comfy-bridge from an agent

For **installation or migration**, start with the [rebuild runbook](docs/rebuild.ko.md#agent) or [English setup](server/README.md). Identify whether the GPU host is staying. A client move only needs Git, Python, SSH trust, CLI configuration and the caller's private data. For a new GPU host, stage [the reference runtime](server/runtime/) outside Git. Use [pinned sources](server/sources.json) and [the model manifest](server/models.json). Never copy a previous machine's hardware policy, publish private installation data, replace an existing server in place or silently pick a GPU. Verify model hashes and a real fetched result separately from passive health.

Call `comfy-bridge` on PATH from the project that owns the input files. Both client platforms expose the same commands. Each response is one JSON object by default. Use `--help` only for human-readable help.

1. Inspect `comfy-bridge capabilities --json` for task names, positional inputs, flags, defaults and bounds. This catalog is local.
2. Use `comfy-bridge doctor --json` to check the configured gateway. A sleeping backend is healthy. Do not start a tunnel yourself or change GPU settings.
3. Prefer `--submit-only` for long work. Store `data.id` with the caller's task state. To correlate a request across a crash, generate a unique 32-character lowercase hexadecimal ID in advance and pass it with `--request-id`.
4. Use `comfy-bridge status ID` to inspect `data.status`. A successful query can report a failed job. Prefer `status ID --wait 60` over repeatedly starting the CLI. `comfy-bridge fetch ID --out DIR` waits and downloads on the same connection. A second client can fetch by ID even without a local journal.
5. Read `data.folder` and `data.files` after a successful fetch. Keep `receipt.json`. Pass the verified mesh, rig or motion files to the caller's Blender workflow. Review geometry, rigging, coordinate conventions and animation before treating an asset as final.
6. A task failure with `data.submitted: false` stopped before this invocation posted a prompt. A value of `true` means the task was accepted, so recover with the same ID. Never treat an absent flag as `false`. On `JOB_EXISTS` or `SUBMISSION_UNKNOWN`, query the ID before taking further action. If a response is lost, check `comfy-bridge recent` on the submitting client. Never automatically submit a second job after an uncertain response. See [recovery](docs/protocol.md).

Uploads use paths on the calling machine. Results are saved on the machine that runs fetch. Use absolute paths when working directories may change. Store run state privately outside the checkout. Do not forward private config or SSH diagnostics to another model.

## Choosing a task

- For a single image use `trellis FRONT` for TRELLIS.2 or `multiview FRONT --engine pixal3d` for Pixal3D. Supply the original image and inspect `conditioned-front.png` in the results.
- **Video to motion** — use `gemx clip.mp4` (GEM-X) for one person. The default camera is `static` and postprocessing is on. Submit one job. No second pose estimator is required. Read `info.fps`, `info.frames` and `info.coordinates` from the receipt. Use `motion.npz` for motion data and `motion-preview.json` for inspection when available. Retarget to the character rig in the caller's workflow.
- **Motion generation** — use `kimodo "ACTION"` for text alone. For rough staging add `--reference MOTION_ID` to guide the first, middle and last poses. For a specific pose use `--reference MOTION_ID --reference-frame 49 --at 1.9`. Inspect the source first and replace 49 with the desired native frame (from 0). For a single action add `--prepare 0` if the source starts in the correct stance. Optionally use `--recover FRAME` for a return. The worker chooses nearby poses automatically. Check `info.guidance`, `info.motion_review` and the gallery. Identify gameplay events separately.
- **Motion transitions** — use `transition FROM_ID TO_ID --engine motionbricks` for automatic duration, or `--engine kimodo` for an explicit duration or prompt. Both Kimodo paths use SOMA-RP v1.2. Read `transition-report.json` and respect the BVH-to-metre conversion of 0.01. See the [Kimodo guide](docs/kimodo.ko.md) for the equivalent 02 and 09 widgets.
- Use `rig model.glb` for automatic SkinTokens skeleton and weights. Use `rig --mode weights` to preserve an existing skeleton.
- Submit a multi-object character as one GLB with the objects still separate. On updated workers check `info.rig_objects` in the receipt. Automatic rigging requires matching `input`, `output` and `skinned` counts. Older workers may omit the counts.
- **Automatic parts** — use `segment item.glb` or `segment MESH_ID` directly on a static mesh. Omit `views`, `--view` and `--parts`. Verify `info.engine=cpu_shape` in the receipt. The worker groups existing triangles by shape. Display either `generated.glb` or the individual GLBs to avoid overlapping copies. Read `info.parts` for filenames and names such as `part_01`. Names follow face count and carry no semantic meaning. A one-part result is valid. Use `rig`, `views` or `segment` with `SEGMENT_ID --part NAME` to process one exported part.
- Only use GeoSAM2 when point prompts are supplied. Run `views`, then `segment VIEWS_ID --parts points.json --view 0 --split`. Keep the GLB path out of this command.
- Keep selection, semantic review and Blender edits in the caller. Use the optional local `gallery` command when a human wants to compare fetched results. It stays in the foreground and has no GPU job controls.

## Local dialogue

Use `speech` for a local Korean or English line. Discover `data.tasks.speech`
with `capabilities --json`. A single job makes all requested takes. Use one
speaker and one short utterance. Keep scene descriptions in `--direction`.
Short cues such as `[deadpan]` or `[whispers]` can precede the words.

```sh
comfy-bridge speech "뒤로 물러나! 다리가 무너진다!" --direction "멀리 있는 동료를 향해 다급하게 외친다." --submit-only
comfy-bridge fetch JOB_ID --out ./voices
comfy-bridge speech "Keep moving!" --language en --takes 1 --seed 70 --submit-only
comfy-bridge speech "손을 잡아!" --reference ./voices/JOB_ID/take-02.wav --reference-text "뒤로 물러나! 다리가 무너진다!" --submit-only
```

- Defaults are ZONOS3-Small Q4, `ko`, `any`, seed 42 and five takes without
  a reference. Both `--reference` and `--profile` default to three takes.
  Set `--takes 1` to `--takes 10` to override. Submit once per line.
- The updated worker adds no age or regional accent. Put those requests
  in `--direction`. Leave `--voice` at `any` to avoid a gender hint when
  reusing a voice. Inspect `info.sampling.instruction` for the actual prompt.
- Use an existing profile or permitted WAV with its exact spoken transcript.
  Remove `[acting cues]` from `--reference-text`. Use cues in the new line or
  describe delivery in `--direction`. To save a supplied recording, optionally run
  `comfy-bridge voice create ./voices/aria --reference clip.wav --reference-text "여기서 기다려."`.
  Use `--language en` at creation for English. A one-off line needs no profile.
- For a new recurring character, describe the voice in `--direction` on an
  ordinary line. Choose a neutral take. Generate one strong and one gentle
  line separately using the same neutral WAV and words for both. Choose one
  take per line. Keep each WAV next to its fetched `receipt.json`. Check the
  words, the speaker and any warnings by ear before saving.
- Run `comfy-bridge voice create ./voices/aria --from-takes NEUTRAL.wav STRONG.wav SOFT.wav`
  in that order. Aim for 8–13 s total including two 100 ms gaps. Retain the
  returned `sources`, hashes and warnings in caller state. The command works
  offline and never chooses takes, cuts audio or replaces an existing folder.
- Keep the profile directory private and map the character ID to it in caller
  state. Use `comfy-bridge speech "다시 만났네." --profile ./voices/aria --direction "작게 속삭인다." --submit-only`.
  Reuse the original profile across all lines. Avoid chaining generated takes.
  Never silently omit a missing profile. Copy the folder to preserve local
  `sources.json` provenance when present. Direct imports have unknown origin.
  Keep the original receipts. Only `voice.json` and `reference.wav` are needed
  for reuse. The selected recording stays constant but the delivery and
  perceived voice can drift. Check representative quiet and loud scenes.
- For a one-off reference use both manual reference flags without `--profile`.
  Verify `info.reference_used` and compare `info.reference_sha256` with the
  approved WAV hash. A matching hash confirms which recording was used.
- Use `data.info.takes` after fetch or `info.takes` in the receipt. Resolve
  each `wav` and `ogg` under `data.folder`. Read the warnings. Listen before
  choosing a take. Check the exact words, delivery, noise and end of line.
  Return all alternatives when the caller cannot audition them.
- Speech uses the local worker. There is no automatic reroll or ranking.
  Spell out quantities as spoken. Close each acting cue before the next.
  Use the exact neutral words without cues as the reference transcript.
  Review `short_for_text` for missing speech and `near_silent` for weak
  audio. Neither can be packed with `--from-takes`. A quiet but complete
  interjection can be shorter than one second.
  If CUDA and hybrid sound different, compare `info.execution` and retain
  the accepted WAV. Do not switch the user's GPU selection.
  [Reference formats, timing and retention](docs/protocol.md#speech).

## Multiple views

Since CLI 1.8.0, `multiview` defaults to TRELLIS.2 (2–4 images).
Pass the front image first and at least one other direction. Front and back
alone are enough. For one TRELLIS.2 image use `trellis FRONT`. Select
Pixal3D explicitly with `--engine pixal3d` (1–4 images). The bridge never
switches mesh engines on failure.

```sh
comfy-bridge multiview front.png --back back.png --submit-only
comfy-bridge multiview front.png --left left.png --back back.png --right right.png --submit-only
comfy-bridge multiview front.png --back back.png --engine pixal3d --submit-only
```

Both engines use front 0°, `--left` 90° (subject’s left, facing screen left),
`--back` 180° and `--right` 270° (subject’s right, facing screen right).
Named flags can appear in any order. Omit missing directions. For 2–4 views
use one PNG, JPEG or WebP per direction (32–4096 px per side).
Align views and match subject, pose, scale and framing. Never submit a grid
or repeat a view.

Keep each view's original aspect ratio and let the worker add margins.
For 2–4 views the updated worker for 1.9.0 centers each rectangle on a square
matching its longer side without stretching or cropping. Both engines extend
transparent backgrounds with transparent pixels. An odd extra pixel goes on
the right or bottom. Square views and single-image jobs keep their existing
processing. See [`info.view_padding`](docs/protocol.md#view-padding) for
per-direction margins in the receipt.

- TRELLIS.2 uses alpha or CPU BiRefNet per view before adding transparent margins. Adding your own transparent border to an opaque image can cause TRELLIS.2 to skip background removal. Choose 512 or 1024 for `--resolution` and omit `--fov`.
- For 2–4 Pixal3D views, use transparent cutouts or a black background. The worker skips background removal and alignment. It rejects opaque rectangles with nonblack backgrounds. Padding alone leaves the original background in place.
- For one Pixal3D image, opaque rectangles are fine. The worker centers a cutout using alpha or BiRefNet. Pixal3D always uses 1024. Match the horizontal camera `--fov` (1–170°, default 20°).

All supplied views guide geometry. MV-Adapter uses the front image as
its sole texture reference. UltraTex uses the same padded framing for
its references, with the front image alone by default.
To require UltraTex and use the same two images for its material, run

```sh
comfy-bridge multiview front.png --back back.png --texture ultratex --texture-refs all --submit-only
```

## Mesh quality

For single-image TRELLIS.2, choose a preset based on the asset.

- Ordinary props can use the default `high` (30,000 target triangles, 1K atlas).
- For facial features or fine painted details on gear, try `--quality high --atlas 2048`
  (30,000 target triangles, 2K atlas). If the silhouette looks right, raise
  the atlas size first. A rerun can change the mesh, so check the shape again.
- When the shape also needs more detail, try `--quality max` (50,000 target triangles, 2K atlas).

```sh
comfy-bridge trellis character.png --quality high --atlas 2048 --submit-only
```

For `trellis` and `multiview`, `--quality preview|low|medium|high|max|source`
selects 6,000, 6,000, 15,000, 30,000, 50,000 or 300,000 triangles.
Omitting the flag selects `high`. Single-view TRELLIS.2 uses a 512 geometry
grid on `preview` and 1024 on `low`. Look up `constraints.quality_defaults` for `trellis` or
`constraints.by_engine[engine].quality_defaults` for `multiview` in the
offline catalog. See the [preset table](README.md#choose-mesh-quality).
Explicit `--faces`, `--resolution` and single-view TRELLIS.2 `--atlas`
override their own settings in any order. The prompt keeps the preset name.
Pass only intentional overrides.
Filling in every flag from catalog defaults can override the chosen preset.
`multiview` has no `--atlas` flag. At `--resolution 1024` both engines
already use a 2K atlas with `high`. Choose `max` for a larger triangle target.
Pixal3D requires resolution 1024 even for one image.
Use `--faces N` alone to change the triangle count while keeping the other
`high` defaults. Use `--max-size-mb N` only for a final GLB size limit in
decimal MB. The worker can shrink the requested atlas and reduce geometry to fit. Inspect
`info.size_budget` when present. Read `info.mesh.triangles` and the `model.glb`
file's `bytes` from the receipt before reporting the final result.
Keep `info.options.quality`, `info.workflow_version` and `info.warnings`
when present. Avoid inferring a preset from a numeric target.

## Texture selection

For `trellis` and `multiview` omit `--texture` to use `auto`. The updated
worker uses **MV-Adapter 1024** unless configured for `native`. If MV-Adapter
fails, auto can return the native material with a warning. Auto never runs
UltraTex. Check `info.texture.applied`, `info.texture.fallback_reason` and
`info.warnings` before describing the result. Use `--texture mv-adapter`
(alias `mvadapter`) to require success or `--texture native` to skip
retexturing. For `auto` and `mv-adapter`, CLI 1.13.0 checks for
MV-Adapter support, the requested `texture_blend` choice and a
`BOOLEAN` input named `texture_seam_correction`
before uploading, even when correction is disabled. On `NODE_INCOMPATIBLE`
update the worker before retrying. Never retry with UltraTex without an
explicit request.

MV-Adapter generates six 1024 px views from the front reference using
reference scale 1.0, seed 1, 50 steps and CFG 3. The CLI's `--seed` applies
to geometry. CPU projection replaces the base color and keeps the native
metallic and roughness data. The final atlas follows the mesh settings.

Omit `--texture-blend` to use `front`. It gives the generated front view
more weight where the cameras overlap. Inspect the top and underside
for lost details. Use `--texture-blend legacy` to reproduce the previous
projection. Both blends use six views and keep seam correction on by default.

Seam correction adjusts surface colors on the CPU
where views meet. It preserves geometry, UVs, metallic and roughness but
can soften fine contrast or shift colors locally. To skip that step on
either blend, pass `--no-texture-seam-correction`. The positive flag is
`--texture-seam-correction`. Use blend and seam flags only with `auto` or
`mv-adapter`. Omit them with `native` and `ultratex`.

When `info.texture.applied` is `mv-adapter`, read `info.texture.inference`
for `per_view`, `cameras`, `blend`, `projection`, `seam_correction`, `seam_method`
(`surface-gradient-v1` or `null`) and `seam_s` (seconds spent on correction).
Check `info.mesh.texture_sizes` for the delivered maps. Keep the receipt
even if the GLB also records the correction in `asset.extras.comfy_bridge`.

### Explicit UltraTex only

Use `--texture ultratex` to require UltraTex. Omit all three flags below
for every other mode, even if an example or catalog lists default values.

| Setting | Default | When to change it |
| --- | --- | --- |
| `--texture-refs` | `front` | Use `all` to reference every supplied direction. With one image both modes use the front. |
| `--texture-views` | `6` | Try `10` for experimental extra color coverage. The bridge adds four internal camera views for albedo. Metallic and roughness use six. Upload the same images. |
| `--texture-tilt` | `auto` | Let mesh visibility guide the top and bottom cameras. Use `0` to keep them vertical or a whole number from 1 to 60 to pin the tilt in degrees. |

Since CLI 1.7.0, omit the tilt flag for automatic selection. A legacy worker
without a tilt input keeps its previous angle (usually 0°). Pass
`--texture-tilt auto` explicitly to require support for automatic selection.
To reproduce the previous vertical cameras, run

```sh
comfy-bridge trellis front.png --texture ultratex --texture-tilt 0 --submit-only
```

Read the requested settings in `info.texture.options`. For a successful UltraTex pass inspect
`info.texture.inference` for `views` (actual reference names), `cameras`,
`tilt` (selected degrees) and `tilt_search` (automatic candidates when present).
With `oblique-coverage-v3`, check `tilt_search.reason` and `selected`.
A nonzero preliminary angle can fail the final resolution check. A return
to 0° is a successful selection and does not warrant an automatic retry.
Reuse `replay_texture_args` with the same input files and geometry options to pin the
chosen angle. Check `reference_slots` for silhouette overlap when using extra views.
Inspect both base color and the lit material at the shoulders, wrists and face.
The visibility scores cannot detect incorrect color, double features or seams.
Use the smallest change that addresses the issue and review the result before
requesting another expensive pass.
Older workers may omit texture provenance. Never infer it from the requested mode or GLB.
Keep experimental results separate and review the relevant model and
weight licenses before releasing assets.

## Maintaining the client

Run `python -m unittest discover -s tests -v` with Python 3.11 or newer. Keep the task catalog and API examples consistent. Preserve the single-object JSON interface, explicit transport selection, no-wake reads, no automatic POST replay and verified no-clobber downloads. Only run live tests against an authorized gateway. Publish no host settings, user-specific paths, tokens, model weights, logs or receipts. The installed CLI runs a committed snapshot. Reinstall with `python tools/install.py` after updating the checkout.
