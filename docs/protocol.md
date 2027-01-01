# Protocol and recovery

For a new deployment follow the [server setup](../server/README.md) or [한국어 복원 절차](rebuild.ko.md). The reference worker already incorporates the historical speech and rig fixes. Apply the standalone patches only when maintaining a compatible older deployment.

## Kimodo motion

See [Kimodo 1.2 사용법](kimodo.ko.md) for paired CLI and ComfyUI examples.

CLI 1.19 supports optional poses on `Comfy3D_kimodo`. Generation and Kimodo
transitions use the installed SOMA-RP v1.2 model. The model has no version
selector. Existing receipts keep their recorded version. For new results
read `info.engine` on generation, `info.model` on Kimodo transitions, and
`info.model_revision` and `info.model_sha256` on both paths.

| CLI | API | Meaning |
| --- | --- | --- |
| `--reference` | `reference` | Completed Kimodo, GEM-X or transition ID on this gateway. The original `motion.npz` must still be available. |
| `--reference-frame` | `reference_frame` | Native source frame indexed from zero. Use with `at`. |
| `--at` | `at` | Time in seconds on the new motion's clock. Use with `reference_frame`. |
| `--prepare` | `prepare` | Optional native source frame for the stance before the timed pose. |
| `--recover` | `recover` | Optional native source frame for the stance after the timed pose. |

The CLI omits unused parameters. The ComfyUI widgets use an empty reference
and −1 for unselected numeric controls. When only a reference is supplied,
the source must have at least three frames. First, middle (count divided by
two, rounded down) and last frames guide corresponding output poses. A timed
pose replaces those three defaults. The source pose includes world root
position and orientation. A reference guides poses and does not transfer
body shape, detailed finger motion or every movement in the source.

Both duration and target use nearest-frame rounding at 30 Hz, with exact
ties going to the even frame. Keep the target inside the resulting clip.
With preparation or recovery leave at least 9 frames on the corresponding
side. The worker samples nearby poses at offsets of 2 and 6 output frames,
converting offsets to native time and skipping unavailable or duplicate
source samples. Context stops at an explicit stance on the same side.
Stances use automatic timing. Inspect the actual mapping
in `info.guidance.keys` (`role`, `source_frame`, `frame`) and the source ID,
rate, count and verified NPZ hash under `info.guidance.source`. Use the
[API example](../workflows/3d/kimodo-pose.json) with a real ID and valid
frame numbers. Legacy nodes without the requested inputs fail before POST.

### Motion review

For new Kimodo and transition outputs `motion-data.json.low_feet` contains
left and right booleans for each frame. A run of at least four frames with
toe end at or below 2.5 cm and ankle at or below 9.5 cm counts as near the
floor. The original `foot_contacts` labels stay separate. Under
`info.motion_review.ground` the mean horizontal toe speed in cm/s uses only
the center pair of each four-frame window. `stable_pairs` counts those
pairs across both feet. Zero pairs gives a null mean. `below_floor_mm` is
the largest depth below Y=0 across both toe ends.

For guided output `info.motion_review.pose.key_mean_error_cm` follows key
order and measures mean world-space position error over 15 body joints.
A timed key also reports `target_frame`, `target_mean_error_cm` and
`similar_frames`. Similarity uses both wrists and ankles relative to the
pelvis. With `similar_method=pelvis-yaw-v2` the worker first aligns the
horizontal hip axes. At least one extremity must be 18 cm away for two
consecutive frames. A return of all four to within 10 cm of their target
offsets marks a candidate. Only the closest frame per return is listed,
at least six frames from the target. A degenerate hip direction or a missed
target sets `similar_checked=false`. Repeated poses can be intentional. These estimates
cannot certify a single strike, a collision or contact on a retargeted mesh.
The local gallery lets you step by frame and inspect pose and foot markers.

## Speech

CLI 1.14.0 adds [`Comfy3D_speech`](../workflows/3d/speech.json).
The required STRING is `text` (1–300 characters with spoken words).
Optional fields are `direction` (up to 500 characters), `language` (`ko`
or `en`), `voice` (`any`, `male`, `female`), `takes` (1–10), and `seed`
(0–2147483647). Omission gives an empty direction, Korean, any voice and
seed 42. From CLI 1.16.0 the client sends five takes without a reference
and three with either `--profile` or `--reference`. An explicit `--takes`
always wins. The raw node default is unchanged. Take index `i` starts at 1 and uses
`(seed + i - 1) % 2147483648`. The client submits once per line.

The worker builds `info.sampling.instruction` from the voice hint, language,
caller direction and studio recording instructions. With `voice=any` the first
sentence is `A single voice speaking Korean.` or `A single voice speaking English.`
The other hints use `A male voice` or `A female voice`. The same rule applies
with and without a reference. Age and regional accent are left unspecified
unless requested in `direction`. A reference can also influence both.
Check the recorded instruction and `info.workflow_version` when comparing
older takes. Updating the CLI alone does not update the worker.

For [reference conditioning](../workflows/3d/speech-reference.json),
`reference` is an uploaded WAV basename. Pair it with `reference_text`
(1–300 characters of transcript). From CLI 1.18.0 and the matching worker,
keep square-bracket acting cues out of the reference transcript. Cues remain
valid in the new line. Use `--direction` for delivery. The client checks
this before connecting. For compatibility with older clients and manual
ComfyUI graphs the worker strips valid cues before conditioning and hashing.
Malformed cues and transcripts without spoken words fail before inference.
Both fields must be advertised as STRING
before uploading a voice sample. Accept RIFF WAVE integer PCM, including
extensible PCM, 1 or 2 channels, 16/24/32 bits, 16000–48000 Hz,
1–15 seconds and up to 8 MiB. The bridge uses only the configured host.
Treat the upload, prompt history, line, directions and receipt as private.
The original input and prompt history may remain on that host. The worker
cleans its temporary reference and embeddings on normal exit, failure or
cancellation. It publishes the reference hash, never the embedding.
The updated worker also records `info.reference_text_sha256`, the SHA-256
of the spoken transcript after stripping outer whitespace and encoding as
UTF-8. The receipt omits the reference transcript. Treat the digest as private.
Both client and worker check for a sustained signal after combining the
channels to mono. Silence, isolated clicks or opposite-polarity channels
can leave no usable signal. The original WAV stays unchanged.

CLI 1.15.0 adds local voice profiles without changing the workflow.
`voice create DIR --reference WAV --reference-text TEXT [--language ko|en]`
creates a new folder offline. It stores a byte-for-byte copy in `reference.wav`
and a UTF-8 `voice.json` containing `schema_version` (1), `language`,
`reference_text`, `reference_sha256` and `profile_sha256`. The last digest
covers the other four fields encoded with Python's
`json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()`.
The digests detect accidental changes. Use profiles from trusted sources.

CLI 1.16.0 adds `voice create DIR --from-takes NEUTRAL.wav STRONG.wav SOFT.wav`.
It packs three caller-selected, distinct WAVs from separate completed speech
jobs into a reusable profile offline. Each file needs its adjacent
`receipt.json` and matching size, SHA-256 and take record. The neutral job
must be unconditioned. Each expression must use that exact neutral WAV
directly in the same language. A non-stop finish or `generation_limit`
blocks creation. CLI 1.17.0 also refuses nearly silent takes and takes
flagged as too short for their words. It checks each verified WAV even
when the receipt predates the warnings. If an expression records the
transcript digest, it must match the spoken text of the neutral take.
Older receipts without that digest remain usable. Audition all three and verify that
`info.text` matches the words. The bridge removes bracketed acting cues,
preserves word boundaries, then joins the transcripts with a space. It
ignores outer whitespace when comparing the input to the worker text.
Use balanced, nonempty cues without nesting. The result must fit 300 characters.

The three 44.1 kHz mono PCM16 outputs retain every sample. The client adds
100 ms of silence at each join, checks the 1–15 second limit with those gaps
included, and returns `outside_target_duration` outside the preferred 8–13 s.
There is no automatic trimming, rerendering, gain adjustment or selection.
Keep the returned `data.sources` (role, job ID, WAV basename, seed, language,
digest and warnings), `data.seconds` and `data.warnings` with caller state.
The portable profile needs only `voice.json` and `reference.wav`.
Both supplied and saved references upload the exact bytes checked locally.

CLI 1.18.0 also writes `sources.json` locally. This optional record has
`schema_version` 1, `profile_sha256`, `method`, `origin` and a `sources` list.
A direct import records `import`, `unknown` and the reference WAV digest.
`from_takes` records `speech_receipts` with each role, job ID, take index,
WAV digest, reference use and any parent WAV digest. Keep the original
receipts for an audit. The file is private and is never sent to the worker
or trusted for loading. Missing metadata on older profiles leaves the
original source unknown. The location of a file cannot establish its origin.

`speech TEXT --profile DIR` checks the files before connecting, then uploads
the checked WAV bytes and uses the stored transcript and language. The profile
loader verifies older manifests against the original transcript, then strips
valid bracketed cues in memory. It leaves both original files untouched. The profile
path stays on the client. Manual reference flags and conflicting languages
fail locally. To audit the input compare the receipt's `info.reference_sha256`
with the hash returned by `voice create`. This does not measure the similarity
of the generated voice to the reference.

`info.takes` lists all outputs in seed order. A take includes its 1-based
`index`, `seed`, `wav`, `ogg`, duration `seconds`, `generation_seconds`,
`finish_reason`, normalized absolute `peak`, estimated `lead_in_seconds`
and `tail_seconds`, and `warnings`. Each filename must resolve to a verified
entry under `files`. Outputs are 44.1 kHz mono WAV (16-bit PCM) and Ogg
Vorbis. Flags `long_lead_in` and `long_tail` indicate at least one second
of low levels near an edge. `peak_at_full_scale`, `near_silent`,
`generation_limit` and `check_ending` call for review. These checks do not
verify the words, detect all background noise or trim the take.
The worker flags `short_for_text` for an implausibly short span between
active 20 ms blocks. It ignores cues. For `H` Hangul syllables and `L` Latin
letters, the check applies when `3H + L >= 18` and flags a span shorter
than `H/20 + L/50` seconds. When at least three active blocks occur within
100 ms, the span uses the first and last such groups to ignore isolated
edge noise. Otherwise it uses all active blocks. These rates are heuristics.
Internal pauses count toward the span, and short
interjections have no fixed minimum duration. The gallery supports HEAD
and single byte ranges on verified audio files for seeking.

`info.session_seconds` includes model startup and generation for the whole
batch. Per-take generation times exclude shared startup. Use `finished -
started` for worker time including encoding, and `finished - submitted`
when including the gateway queue. Measure the CLI separately for connection,
wake-up, uploads and downloads. `info.execution` is `cuda` (at least 48 GiB
free VRAM) or `hybrid` (at least 28 GiB free, 20 expert layers on CPU).
Both require 64 GiB available system RAM in this deployment. The pool prefers
an idle card that fits the full model. It excludes concurrent bridge jobs on
that card during synthesis. An idle card below 28 GiB free is ineligible.
Speech can queue behind a single busy lane on a capable card. When no safe
lane is available, the gateway rechecks for up to 24 seconds before returning
a capacity error. It keeps the same request ID and does not replay the POST.
The worker rechecks memory before synthesis. Same-seed output can vary across execution modes.

Manual graphs without an explicit request ID still run on the main ComfyUI
worker. A conflicting job waits up to 180 seconds for the physical GPU lock,
checking for cancellation and rechecking policy after waiting. Speech holds
that lock exclusively. Other bridge jobs use a shared lock.

After an ambiguous upstream HTTP 5xx response, the gateway retains the
reserved ID for lookup. A pending job older than five seconds that is absent
from two complete queue snapshots can become `failed` while other jobs run.
Requests being forwarded are protected. Startup and unrecognized queue data
defer this decision. A dead worker's unfinished reservations are failed
individually. If the main worker dies, new work waits for recovery while
healthy siblings finish. A failed initial status write releases the empty
job directory for recovery. No request is automatically submitted again.

The [worker patch](speech.patch) is for an existing compatible Linux gateway.
Deploy `speech_quality.py` alongside `speech_worker.py` and restart the
gateway while idle to load the scheduler changes. Run `python check_speech.py`
and `python check_queue.py` in the gateway environment. Keep the shared checks in
the patch identical to `comfy_bridge/speech_quality.py`.
Review it against the deployed version before use. The worker expects FFmpeg
with libvorbis, CUDA, and an audio.cpp build with the ZONOS3-Small family,
request sequences and CPU expert offload. Put `audiocpp_cli`, its CUDA runtime
libraries under `lib/`, `model_specs/zonos3_small.json`, `revision.txt`
and `weights.sha256` under `vendor/zonos3-small/`. The manifest records the
four installed files in the configured weights root under `zonos3-small/`,
namely `backbone-q4_0.gguf`, `refcomp.gguf`, `wave-encoder.gguf` and
`zac.gguf`. Verify these at installation. No model or runtime is bundled.

## Multiview inputs

Since CLI 1.8.0, `multiview` resolves an omitted `--engine` to `trellis`.
The CLI always sends the resolved engine in the prompt. Explicit `trellis`
and `pixal3d` choices are preserved, including in saved graphs. A failed
mesh job never triggers an automatic switch to another engine.

For a direct [`Comfy3D_multiview` graph](../workflows/3d/multiview.json),
provide uploaded file names in the following fields. Field order is
irrelevant. Omit unused directions or give them the empty string `""`.

| Node input | CLI equivalent | Meaning |
| --- | --- | --- |
| `front` | First positional image | Required, 0° |
| `left` | `--left` | Subject’s left, 90° (+X camera for +Z forward, Y up) |
| `back` | `--back` | Back, 180° |
| `right` | `--right` | Subject’s right, 270° |

The updated node defaults to `engine="trellis"`, `seed=42` and `fov=20`.
TRELLIS.2 needs at least one nonempty direction besides `front`.
For a front-only TRELLIS.2 prompt use `Comfy3D_trellis`. Pixal3D accepts
`front` alone. Only Pixal3D uses `fov` (horizontal field of view in degrees,
1–170). See the [image requirements and examples](../README.md#prepare-multiple-views).

All supplied views guide geometry. MV-Adapter uses `front` for color guidance.
With `texture="ultratex"`, `texture_refs` defaults to `"front"`. Set it to
`"all"` to include the other supplied views as references. The `texture_views`
field controls UltraTex's internal projections independently.

### View padding

The updated worker for 1.9.0 accepts rectangular images in 2–4 view jobs.
For each rectangle it sets both canvas dimensions to `max(width, height)`
and centers the image without cropping or stretching. An odd extra pixel
goes to the right or bottom. Square inputs and single-image jobs retain
their existing processing. Keep subjects aligned at the same scale across
the separate image files. Padding cannot correct differences in framing.

- Both engines extend a transparent background with transparent pixels. The worker treats a minimum alpha below 250 out of 255 as existing transparency.
- TRELLIS.2 uses the supplied alpha or runs CPU BiRefNet on opaque inputs **before** adding transparent margins. A transparent border added by the caller can bypass BiRefNet.
- Pixal3D accepts transparent or black backgrounds for rectangles. It rejects opaque rectangles with nonblack backgrounds. Remove the background or export on black first. Square inputs retain their previous background handling.
- UltraTex uses the same padded framing for each selected reference.

The worker measures sizes after EXIF orientation. For an opaque Pixal3D
rectangle it samples a 1–8 px rim. At least 95% of those pixels must have
all RGB channels at or below 12 out of 255. This tolerates slight compression
noise. A tightly framed subject that touches the edges can fail this check.
Use a transparent PNG if the background is ambiguous.

In `receipt.json`, `info.view_padding` contains entries only for padded
directions. Sizes are `[width, height]`, and `padding` lists pixel counts in
`[left, top, right, bottom]` order. The `fill` value is `"transparent"` or
`"black"`. For example, a padded front view and a square back view produce
this `info.view_padding` value.

```json
{
  "front": {
    "original_size": [769, 1024],
    "padded_size": [1024, 1024],
    "padding": [127, 0, 128, 0],
    "fill": "transparent"
  }
}
```

## Triangle targets

Starting with CLI 1.4.0, both mesh commands default to `high`. The CLI sends
the [quality preset](../README.md#choose-mesh-quality) name and its resolved
values. Each explicit setting overrides only its own preset value, in any
flag order. Check old scripts before upgrading because the targets changed.
Use `--quality source --resolution 1536` for the former single-image `max`.

| Flags for `trellis` | Resolved mesh settings in `Comfy3D_trellis` |
| --- | --- |
| None | `"quality": "high", "faces": 30000, "resolution": 1024, "atlas": 1024` |
| `--quality high --atlas 2048` | `"quality": "high", "faces": 30000, "resolution": 1024, "atlas": 2048` |
| `--quality preview` | `"quality": "preview", "faces": 6000, "resolution": 512, "atlas": 1024` |
| `--faces 6000` | `"quality": "high", "faces": 6000, "resolution": 1024, "atlas": 1024` |
| `--quality medium --atlas 2048` | `"quality": "medium", "faces": 15000, "resolution": 1024, "atlas": 2048` |
| `--quality max --resolution 512` | `"quality": "max", "faces": 50000, "resolution": 512, "atlas": 2048` |
| `--quality source --faces 50000` | `"quality": "source", "faces": 50000, "resolution": 1024, "atlas": 4096` |

In `capabilities`, read `tasks.trellis.constraints.quality_defaults` or
`tasks.multiview.constraints.by_engine[engine].quality_defaults` by preset
name. Both tasks still expose `inputs.quality.target_faces` for triangle
targets. `Comfy3D_multiview` receives the resolved `resolution` and derives
the atlas on the worker. See `atlas_by_resolution` under the selected engine.
Pixal3D always uses 1024 with a 2048 atlas. Multi-view TRELLIS.2 uses 512
with a 1024 atlas or 1024 with a 2048 atlas.

Compatible workers advertise `faces` as an `INT` in their node input schema
and accept targets from 1000 through 300000. Presets also require a
`quality` string or a choice list containing the requested name. Before
upload the CLI checks the advertised range and any requested preset. It
reports `NODE_INCOMPATIBLE` on unsupported workers. If the worker exposes
zero for an automatic resolution or atlas, the CLI still sends the resolved
numeric setting for each supported field.
Older workers may advertise both fields but reject a count that differs
from the preset. Update the worker before using such combinations.
The CLI never retries a rejected prompt by silently dropping the preset.

The worker applies the triangle target before UV mapping. Single-image
TRELLIS.2 uses a build supporting native `--faces`. A change of build can
affect the result even with the same seed.

For workers exposing `info.face_budget`, `target` is the requested or default
triangle count, `actual` is the measured count after cleanup, and `explicit`
records whether the client supplied a target. `info.mesh.triangles` also
reports the measured count on older workers. Workers that retain the
preset record its name in `info.options.quality`. A custom count by itself
does not identify a preset. When present, `info.workflow_version` is a
version string and `info.warnings` is a list of strings. Fetch keeps
the full worker receipt, including these fields.

## Texture selection

Both `Comfy3D_trellis` and `Comfy3D_multiview` expose `texture` with the
choices `auto` (default), `mv-adapter`, `ultratex` and `native`. The CLI
accepts `mvadapter` as an alias and sends `mv-adapter`. The [mesh settings
above](#triangle-targets) and final GLB size limit apply in all modes.

In `auto` mode the worker reads `<worker-root>/.private/texture-default`.
The optional file accepts `mv-adapter` (also the default if missing) or
`native`. Remove any legacy `ultratex` setting when upgrading. If the
MV-Adapter pass fails, auto can retain the native material with a warning.
Explicit `mv-adapter` and `ultratex` require success. Explicit `native`
skips retexturing. Only explicit `ultratex` runs UltraTex.

CLI 1.13.0 checks the advertised inputs before uploading. For
`auto` and `mv-adapter` a list or `COMBO` options array must explicitly
include both the requested mode and `mv-adapter`. These modes also require
the selected `texture_blend` in a list or `COMBO` options array and a
`BOOLEAN` input named `texture_seam_correction`, even for an explicit
opt-out. An untyped legacy `STRING` cannot establish which method auto will
run. The CLI still accepts `STRING` for explicit `native` or `ultratex`.
An incompatible worker fails preflight with `NODE_INCOMPATIBLE` and
`data.submitted: false`. The client never retries a prompt automatically.

Use `info.texture.requested` and `info.texture.applied` in the receipt to
distinguish the request from the delivered material. Applied values include
`mv-adapter`, `ultratex` and `native`. Check `info.texture.fallback_reason`
and `info.warnings` when present. The worker can also record `seconds`,
`atlas` and `final_atlas` in `info.texture`. Successful texture passes
mark `asset.extras.comfy_bridge.texture` in the GLB with `"MV-Adapter"` or
`"UltraTex"`. Keep the receipt as later exports can discard this metadata.
Missing fields on a legacy receipt leave the texture method unconfirmed.

### MV-Adapter

MV-Adapter uses the front reference and mesh geometry to synthesize
six 1024 × 1024 views. The CPU projection step writes the base color to
the original UVs and retains the source metallic and roughness data.
For a completed pass `info.texture.inference` records `views=["front"]`,
`cameras=6`, `per_view=1024`, `reference_conditioning_scale=1.0`, `seed=1`,
`steps=50`, `cfg=3`, `metallic_roughness="native"` and the bake size in
`atlas`. The texture seed is independent of the CLI's mesh seed. The
rendered view size stays at 1024 when the atlas changes. See
`info.mesh.texture_sizes` for the delivered maps after size enforcement.

For `auto` and `mv-adapter` the CLI sends `texture_blend` as a string.
Omission or `--texture-blend front` selects `front`. It gives more weight
to the front camera, reduces contributions near depth edges and discounts
top and bottom views when they conflict with confident horizontal views.
Use `--texture-blend legacy` to select the previous projection.
Both blends use six generated views and support independent seam correction.
For `native` or `ultratex` the CLI omits `texture_blend` and rejects
an explicit blend before connecting. The worker ignores the blend widget
for those materials.

For `auto` and `mv-adapter` the CLI sends `texture_seam_correction` as a
JSON boolean. Omission or `--texture-seam-correction` sends `true`.
`--no-texture-seam-correction` sends `false`. With explicit `native` or
`ultratex` the CLI omits the input and rejects either flag before connecting
with `INVALID_INPUT` and `data.submitted: false`. When `auto` delivers
`native`, the MV-Adapter correction does not apply.

The default CPU correction reduces color discontinuities between views
along the mesh surface. It changes only base color and preserves geometry,
UVs, metallic and roughness. Fine contrast may soften and local colors may
shift. To confirm the result, check `info.texture.applied` first. For
`mv-adapter`, read these fields in `info.texture.inference`.

| Field | Meaning |
| --- | --- |
| `blend` | `"front"` (default) or `"legacy"`. |
| `projection` | `"cpu-front-v1"` for front priority or `"cpu-depth-angle"` for legacy. |
| `seam_correction` | Boolean indicating whether the correction ran. |
| `seam_method` | `"surface-gradient-v1"` when enabled, `null` when disabled. |
| `seam_s` | Time spent on seam correction in seconds. |

The GLB also records `blend`, `projection`, `seam_correction` and
`seam_method` under `asset.extras.comfy_bridge`. Missing fields in older
outputs leave the respective settings unconfirmed.

### UltraTex

The CLI accepts the following three flags only with `--texture ultratex`.
Incompatible controls fail locally with `INVALID_INPUT`. When other modes
are selected, the CLI sends `front`, `6` and `0` as inactive values if
advertised by the node.

| Field | Node input | Default | Meaning |
| --- | --- | --- | --- |
| `texture_refs` | `STRING` or choice of `front`, `all` | `front` | Primary reference alone or every supplied reference. The front is always included. |
| `texture_views` | `INT` accepting 6 and 10 | `6` | Internal projection count. In the bridge's experimental 6+4 mode the extra four cameras contribute to albedo only. |
| `texture_tilt` | `INT` from −1 to 60 | `-1` (`auto`) | Since CLI 1.7.0, omission and explicit `auto` both send `-1` on supported nodes. Use `0` to keep the top and bottom cameras vertical or 1–60 to pin whole degrees from vertical. |

The CLI sends each supported setting. If a legacy node lacks `texture_refs`
or `texture_views`, the CLI can omit that field only at its default value. If
`texture_tilt` is missing, the CLI accepts an omitted tilt or explicit `0`
and leaves the worker's previous behavior in place (usually 0°). Explicit
`auto` and nonzero angles require node support. Automatic tilt requires a
declared minimum of −1 or lower. A malformed schema or unsupported override
stops the request before upload with `NODE_INCOMPATIBLE` and
`data.submitted: false`.

On newer workers `info.texture.options` contains `texture_refs`, `texture_views`
and `texture_tilt`. Check `info.texture.inference.views` for the names of the
reference images actually used and `info.texture.inference.cameras` for the
internal projections. The selected tilt in degrees is `info.texture.inference.tilt`.
For automatic tilt, inspect `info.texture.inference.tilt_search` for candidate
metrics. No additional source uploads are required for a projection change.

For workers using `oblique-coverage-v3`, `tilt_search` compares the base six
cameras at 0°, 15°, 30° and 45° before diffusion. Eight fixed oblique renders
measure visible coverage. `near_zero` and `weak` are fractions below 0.001 and
0.15 respectively. The second includes the first. The loss weights these
fractions 75% and 25%. Compared with the vertical baseline, a candidate must
improve loss by more than 0.001 and keep increases in weak pixels within
the reported 95th-percentile and worst-tile limits. Inspect `eligible`,
`regression_p95`, `regression_max` and `reason` before manually overriding it.
These thresholds are experimental. Scores estimate geometric visibility only.

The first pass uses a 512 px atlas and 768 px views. A nonuniform test
pattern prevents background rejection from treating the entire silhouette
as background. If `preliminary` is nonzero, `confirmation` compares that
angle with vertical at the requested atlas size and 1024 px per view. It
requires the same loss improvement, no increase in either weak or near-zero
fractions and increases of at most 8 percentage points at the 95th percentile
and 40 points in the worst tile. Neither check runs diffusion.

| `tilt_search.reason` | Result |
| --- | --- |
| `no_safe_gain` | Keep 0°. The coarse scan found no qualifying improvement, so `confirmation` is null. |
| `final_resolution_veto` | Keep 0°. Inspect `confirmation.baseline` and `confirmation.candidate` for the failed check. |
| `confirmed_gain` | Use the confirmed angle in `selected`. |

Within `info.texture.inference`, `projection` describes coverage for albedo
and metallic/roughness at bake resolution. Actual bakes can suppress
background-colored pixels at depth edges, so map measurements can differ
from each other and from the estimates in `tilt_search`. `reference_hashes` names the
conditioned images. `reference_slots` maps subject directions to the renderer's
camera slots, including silhouette IoU for extra images. The native slot named
`right` sees the subject's left from +X. Supply the subject's left to the CLI's
`--left` and let the worker map it. `replay_texture_args` is an argument array
for use with the original inputs, mesh settings and seed. In 10-view mode
`diagonal` records the additional albedo pass. No extra references are used in
that pass. Its conditioning image is a diagonal render of the first bake.

## Final GLB size limit

Both mesh commands accept `--max-size-mb`. When omitted, the CLI leaves
`max_size_mb` out of the prompt. When set, the CLI requires a finite number
of decimal MB equivalent to at least one byte and checks the worker's
`FLOAT` input and range before upload. Unsupported workers return
`NODE_INCOMPATIBLE`. The ceiling for `model.glb` in bytes is
`floor(max_size_mb * 1000000)`. It excludes other files in the job.

The worker first tries lossless optimization, then texture re-encoding
or downscaling, then topology-checked geometry reduction if needed.
The size limit can therefore reduce the final atlas or triangle count
below the requested settings. If the limit is unreachable, the worker
fails the job with `SIZE_LIMIT_UNREACHABLE` and `info.size_budget.met`
set to false.

Read `info.size_budget` for `max_size_mb`, `max_bytes`, `original_bytes`,
`final_bytes`, `original_triangles`, `final_triangles`, `original_atlas`,
`final_atlas`, `steps` and `met`. Use `info.mesh.triangles`,
`info.mesh.texture_sizes` and the GLB entry's `files[].bytes` for the
delivered artifact.

## Reproducing a mesh job

Keep `info.workflow_version` alongside the engine, options and source
hashes. This identifies the worker implementation independently of the
client revision. Record `info.options.quality`, `info.face_budget.target`,
`info.options.resolution` and the worker's `info.surface_processing.uv_size`
when present. Overrides and older clients can change the values associated
with a preset. Read the actual texture sizes from `info.mesh.texture_sizes`.

Workers with CPU foreground preparation return a `conditioned-front.png`
for single-image Pixal3D and TRELLIS.2. The Pixal3D input is a cropped RGB
image. TRELLIS.2 receives an RGBA cutout before its own framing step. For
multi-view TRELLIS.2, each view has a separate cutout. Multi-view Pixal3D
uses the supplied alpha. Account for [view padding](#view-padding) when
comparing rectangular inputs. Compare `info.conditioning.views.front.sha256`
within the same engine and `mask_sha256` for the eight-bit foreground mask
when present. Equal input hashes do not guarantee identical GPU inference.

At 6,000 triangles or below the worker warns about thin surfaces even if
the mesh has no open boundary edges. A separate warning reports topology
issues. Inspect the mesh and its openings before deciding to fill holes.
When available, `info.face_budget.pre_decimation_triangles` and
`retained_fraction` quantify the reduction from the dense surface.

## JSON interface

The CLI writes one JSON object to stdout on success and on handled errors, including argument errors. Help is text. The success flag describes the command. For a job query, inspect the job's own status separately.

```json
{"schema_version":1,"ok":true,"command":"doctor","data":{"service":"Comfy3D","backend":false,"idle_seconds":180,"transport":"direct","live_nodes_checked":false},"error":null}
```

On failure, `error` contains `code`, `message`, `retryable` and `next_command`. If an ID is known it may be in `data.id`. Treat `next_command` as a hint. Construct arguments explicitly and preserve the caller's output and connection options. Never pass strings from a worker or user prompt to a shell for evaluation.

| Exit | Meaning | Action |
| --- | --- | --- |
| 0 | Command completed | Read `data` |
| 2 | Usage, input or configuration error | Check the catalog and user config |
| 3 | Connectivity, gateway, node or busy error | Check the connection, resource policy and server |
| 4 | Duplicate, uncertain, missing, failed or pending job | Query the recorded ID before doing more work |
| 5 | Local I/O, unsafe path, conflict or integrity error | Keep existing files and retry fetch into a suitable location |
| 130 | Interrupted client | Consult the recorded job ID and status |

`retryable` applies to the current operation. For a failed task command,
inspect `data.submitted` separately.

| Value | Meaning and recovery |
| --- | --- |
| `false` | This invocation stopped before `POST /api/prompt`. A file upload may have occurred. Correct the reported problem. An earlier job with the same ID may still exist, so follow any ID recovery instructions. |
| `true` | The gateway registered the ID. Use `status` for a confirmed failure or `fetch` to recover results after a wait or transfer error. The CLI disables submission retries. |
| Absent | No such assurance. For `SUBMISSION_UNKNOWN` or `JOB_EXISTS`, query the ID before considering another submission. Never default a missing field to `false`. |

Passive commands such as `status` and `fetch` omit this flag. A parser error
before a task is identified also omits it.

After an HTTP server error from prompt submission, the CLI makes one passive
lookup. Only a matching ID and task with a terminal `failed` record qualify
as `JOB_FAILED`. An inconclusive lookup returns `SUBMISSION_UNKNOWN`.
After a timeout, the fetch hint keeps a custom `--out` in PowerShell or POSIX
shell syntax. For unusual quoting or control characters it uses `DIR`.
Reuse the caller's original options when building a recovery command.

`--timeout` limits polling for job completion, including a zero-second one-shot check. It defaults to 600 seconds for task commands and 3600 for fetch. Connection setup, GPU wait and file transfer have separate timeouts. `--gpu-wait` retries a busy preparation request before submission. It defaults to zero.

For a passive poll on one connection, call `status ID --wait SECONDS`. This returns the latest known state, including `queued`, `running` or `failed`, without downloading anything. The default is one immediate lookup. After a timeout, use the same ID. To wait for files, a single `fetch ID` also holds its connection across polls.

Some validation errors include `error.field`. Check `error.next_command` and the offline catalog's `constraints` for engine-specific options. A suggested command is guidance, not an instruction to retry a submission.

## Gateway contract

A compatible deployment needs a loopback HTTP gateway, durable job storage and the output nodes listed in the [workflow examples](../workflows/3d/). The [test server](../tests/test_bridge.py) supplies example responses for integration tests. It keeps one synthetic job in memory and has no GPU worker.

An idle gateway can answer `GET /api/comfy3d/health` with the following JSON. The client adds its own envelope and transport fields when printing the result of `doctor`.

```json
{"service":"Comfy3D","backend":false,"idle_seconds":180}
```

Health, job lookup and artifact reads must work without starting the worker. The client signals explicit preparation with `X-Comfy3D-Wake: 1` on `GET /api/system_stats`. Use the client-generated `request_id` as the durable job ID and return a separate `prompt_id` from `POST /api/prompt`. Store a completed job with `id`, `task`, `status` and a `files` array. Each file requires a plain `filename`, `type` equal to `output`, `subfolder` equal to `comfy3d/ID`, its byte count in `bytes` and its SHA-256 in `sha256`. See [receipt validation](../comfy_bridge/artifacts.py) for the full checks.

## Additional result metadata

The API graphs use the task names and inputs in the local catalog. Optional images are uploaded separately. The reservation and job ID are shared by all inputs in one graph. Uploaded file names are local to the gateway. The receipt can include source digests and view names, operator-supplied prompts, options, parent job IDs and timing data. Keep these files private.

- Multiview calls use the named view inputs. A matching worker returns a GLB, preview images and a mesh report. Edge counts are per mesh node after exact position welding. Inspect textures as well as topology and silhouette.
- `segment SOURCE` sends `file`, `part`, `split=true` and `request_id` to `Comfy3D_segment`. It requires a worker advertising the file and part inputs. Expect `info.engine=cpu_shape`, numbered parts in descending triangle count and one positive integer per source triangle in `face-labels.npy`. A one-part result carries a warning. The grouped GLB already contains all the geometry, so render it alone.
- `segment VIEWS_ID --parts points.json` selects GeoSAM2. This uses the original `context_id`, `view`, `parts`, `split` and `request_id` fields. Individual exports require `--split` in this mode.
- For either method, map each exported name to `info.parts[name].filename` and its face count. Pass that name and the segmentation job ID to a later `views`, `rig` or automatic `segment` command. A name is never interpreted as a path. SkinTokens defaults to automatic skeleton generation. Weights-only rigging needs a compatible skinned mesh or a previous rig result.
- `gemx VIDEO` submits one `Comfy3D_gemx` node. With no overrides the inputs are the uploaded `file`, `camera="static"`, `postprocess=true` and `request_id`. Keep `motion.npz`, `motion-info.json`, `motion.pt` and the optional `motion-preview.json`. Check `info.coordinates`, `info.layout`, `info.postprocessed` and `info.retargeted` before handing off the motion. Retargeting to a character is a separate operation.
- Motion tasks keep `info.frames` and `info.fps`. Use native frame indices when cutting either source. The transition report records the two inclusive boundary indices and the generated interior at 30 Hz. It also provides source digests, the applied transform, velocity changes at both seams and a rotation interpolation baseline. These metrics help review a take. They cannot establish foot contact or physical plausibility.
- The result gallery is a separate foreground CLI mode. `gallery --setup` or `gallery --archive PATH` verifies and installs the renderer. `gallery --root DIR` returns one JSON object with `data.url` and then serves the local directory until interrupted. Gallery access never wakes a worker. The optional `.gallery/ID.json` can specify a title, caption, numeric order, comparison ID in `compare`, and an initial camera azimuth in radians in `angle`. A cover can be supplied as `.gallery/ID.webp`. These display hints are separate from the verified receipt.

## Submission lifecycle

1. Validate inputs before network access. Verify the gateway response at `GET /api/comfy3d/health`. Its identifying fields are `service`, `backend` and `idle_seconds`. This API currently lacks a server build identifier.
2. For a user-supplied request ID, check for a previous job or local attempt first. Check any input job dependencies before waking the worker.
3. Prepare with `GET /api/system_stats` and the explicit wake header. Verify the specific node via `GET /api/object_info/Comfy3D_TASK`. Upload any local file as a multipart part named `image` to `POST /api/upload/image`, using a random file name.
4. Record the request ID locally before `POST /api/prompt`. The graph contains exactly one supported node with its `request_id`. The CLI reports both this bridge job ID and the ComfyUI prompt ID. Use the bridge ID for all recovery. The gateway reserves IDs before forwarding prompts and rejects duplicates.
5. Read `GET /api/comfy3d/jobs/ID` for queued, running, completed or failed state. The gateway serves stored jobs and `GET /api/view` artifacts even with ComfyUI asleep. Results must match the requested job, output subfolder, declared size and SHA-256.
6. Write verified files using a temporary file and an atomic no-replace rename on Windows or a hard link on Linux. An existing matching file is reused. A different file is preserved. The completed download is marked by a local `receipt.json`. Partial verified files are reusable after interruption.

## Recovery

- `comfy-bridge recent --limit 10` lists local attempts by time. The journal records ID, task and time only. A local record proves an attempt was prepared and does not guarantee acceptance.
- With `JOB_EXISTS` or `SUBMISSION_UNKNOWN`, query the ID. After a lost response, an immediate 404 may be temporary. Verify the gateway and repeat the lookup. If absence is confirmed, the caller can explicitly repeat the original task using the same `--request-id`. The CLI checks the gateway again. A conflicting task in the local journal blocks reuse. The server is the final authority on ID reservations.
- Polling retries transient connection or availability failures up to three times, with 1, 2 and 4 second delays. Reconnecting uses a fresh health check. Prompt submission is never automatically replayed.
- With `WAIT_TIMEOUT`, wait or fetch the same ID again. Closing a terminal does not cancel a submitted server job.
- With `OUTPUT_CONFLICT`, keep the old directory and choose a different output parent. With `INTEGRITY_MISMATCH`, fetch again and check server storage if it persists.
- The journal lives below `%LOCALAPPDATA%\comfy-bridge\journal` or `$XDG_STATE_HOME/comfy-bridge/journal` (default `~/.local/state/comfy-bridge/journal`). It is local to the submitter. A second connected machine only needs the job ID to fetch.
- Job IDs grant access within the trusted gateway boundary. Keep receipts private. Treat downloaded files as untrusted inputs and avoid executing serialized model data.

## Release checklist

- Run the offline test suite on both target systems. Check the Git index, the full outgoing history, author metadata and remote visibility. Exclude credentials, machine identifiers, models and generated data.
- Install the same commit in both environments. Confirm identical revisions and archive hashes from unrelated working directories.
- Confirm that a passive check does not start an idle worker. Run live submissions only when the selected GPU is available. Compare local artifact hashes on each host against the same receipts.
- After a rollout, confirm the idle policy releases the worker. A rollback consists of reinstalling a trusted earlier commit and checking `version`. Site config and results remain separate.
