# comfy-bridge

Run 3D, motion and dialogue jobs from a terminal or an agent. Both hosts use the same commands. A workstation uses a short-lived OpenSSH tunnel. The machine running the gateway connects to its own loopback interface. The only client runtime dependencies are Python 3.11+ and, for SSH mode, the system OpenSSH client.

**Start here** · [New GPU server or workstation migration (한국어)](docs/rebuild.ko.md) · [Server setup (English)](server/README.md) · [Kimodo 1.2 사용법](docs/kimodo.ko.md)

**Live jobs require the Comfy3D gateway and nine custom output nodes.** A stock ComfyUI port fails the identity check. The [server directory](server/) supplies the gateway, workers, browser integration, user service template, pinned source and model manifests, and separate setup commands. The CLI installer only installs the client. Supply your own GPU selection, model access and local storage.

| What changed? | Where to start |
| --- | --- |
| New laptop, same GPU server | [Install the CLI](#install-from-a-git-checkout), configure SSH and run `doctor`. Leave the server running. |
| New Ubuntu GPU host | [Stage the reference server](server/README.md), install dependencies, verify weights, then connect the CLI. |
| Moving saved jobs and character voices | [Migration checklist](docs/rebuild.ko.md#move-data). Preserve IDs, receipts and the private data they reference. |
| Need a quick inventory | Run `python server/models.py plan` offline. For a local install, run `python server/models.py verify all --root PATH`. |

**새 PC에서 시작할 때**는 [한국어 구축·이전 설명서](docs/rebuild.ko.md)를 먼저 읽는다. 기존 GPU 서버를 계속 쓰는 경우와 새 서버까지 설치하는 경우를 구분했다. [AI에게 그대로 전달할 작업 지시](docs/rebuild.ko.md#agent)도 포함한다.

Use this project if you want an agent to submit a job on one computer, recover it by ID from another and verify every downloaded file. For an existing ComfyUI deployment, start with the [gateway contract](docs/protocol.md#gateway-contract) and [API graphs](workflows/3d/). The [loopback test server](tests/test_bridge.py) shows how to exercise the client without a live worker.

## Workflow at a glance

[Try it without a GPU](#try-it-without-a-gpu) · [Install the CLI](#install-from-a-git-checkout)

Pick a branch for the input you have. Each generation runs one job. A script or
agent can pass a completed job ID to the next command without downloading
and uploading the intermediate files.

```text
Input
├─ Images → textured GLB
│  ├─ One front image     → trellis                     → TRELLIS.2
│  ├─ Front + 1–3 views   → multiview                   → TRELLIS.2
│  ├─ 1–4 views, Pixal3D  → multiview --engine pixal3d  → Pixal3D
│  └─ Each route includes
│     ├─ Prepare views → generate mesh → simplify → unwrap UVs
│     ├─ Apply material → MV-Adapter 1024 by default
│     └─ Optimize for a file size limit if --max-size-mb is set
├─ Mesh → rig or parts
│  ├─ Add skeleton and weights → rig                   → SkinTokens
│  ├─ Keep existing skeleton   → rig --mode weights    → SkinTokens
│  ├─ Split automatically      → segment → CPU shape grouping → part GLBs
│  └─ Select parts with points → views → pick points on one of 12 images
│                               → segment VIEWS_ID --parts … → GeoSAM2
│                                 Add --split for individual part GLBs
├─ Spoken line → speech → local ZONOS3-Small Q4
│  ├─ New voice → describe it in --direction → audition 5 takes
│  ├─ Keep it → use one neutral take for strong and soft lines → save all three
│  ├─ Supplied WAV + transcript or saved profile → scene direction → 3 takes
│  └─ Override with --takes 1–10 → WAV + Ogg per seed → caller chooses
└─ Motion → joint data
   ├─ Video of one person → gemx   → GEM-X
   ├─ Text + optional poses → kimodo → Kimodo 1.2
   └─ Two motion job IDs  → transition (choose an engine)
      ├─ --engine motionbricks → automatic transition length
      └─ --engine kimodo       → configurable length and optional prompt
```

**Mesh defaults.** `high` targets 30,000 triangles. The final texture atlas
is 1K for `trellis` and 2K for `multiview` at the default resolution.
`--texture auto` normally runs MV-Adapter with front priority and seam
correction. If that pass fails, the worker keeps the original material and
records a warning. Choose `--texture native` to skip it or `--texture ultratex`
to request UltraTex.

**Where jobs run.** The CLI connects to the Comfy3D gateway over SSH from a
workstation or directly on the gateway host. The gateway schedules a ComfyUI
worker. By default, the CLI waits, verifies the downloaded files and saves
them alongside `receipt.json` in `OUT/ID/`. With `--submit-only`, you get
the ID immediately. Use `fetch ID` on either host to wait and download.
You can check progress with `status ID`.

**Where the bridge stops.** For example, `trellis → rig` gives you a skinned
GLB, while `gemx` gives you motion from a video. Your animation workflow
applies the motion to that rig, checks contact and makes edits in Blender.

[Views](#prepare-multiple-views) · [Mesh quality](#choose-mesh-quality) ·
[Textures](#choose-the-texture-pass) · [Rigging](#rig-a-mesh) ·
[Parts](#split-a-mesh-into-parts) · [Motion](#choose-motion-inputs) ·
[Dialogue](#generate-local-dialogue) · [Local gallery](#compare-results-locally)

<details>
<summary>한국어로 전체 흐름 보기</summary>

입력에 맞는 작업을 골라 실행해. 모델 생성 후 리깅이나 파츠 분리가 필요하면
완료된 작업 ID를 다음 명령에 넘겨. 각 작업은 독립적으로 실행할 수 있어.

```text
요청
├─ 이미지로 3D 모델 만들기
│  ├─ 정면 1장       → trellis                       → TRELLIS.2
│  ├─ 정면 포함 2~4장 → multiview                    → TRELLIS.2
│  ├─ Pixal3D 1~4장  → multiview --engine pixal3d    → Pixal3D
│  └─ 공통 처리
│     ├─ 이미지 전처리 → 메시 생성 → 면수 축소 → UV 펼치기
│     ├─ 재질 적용
│     │  ├─ 기본 → MV-Adapter 1024 · 정면 우선 · 경계 보정
│     │  ├─ native → 원본 재질 유지
│     │  └─ ultratex → UltraTex 사용
│     └─ 용량 제한을 지정했다면 최적화 → 재질을 입힌 GLB
├─ 모델 파일이나 작업 ID로 추가 처리
│  ├─ 자동 리깅 → rig → SkinTokens → 뼈대와 가중치가 있는 GLB
│  ├─ 뼈대 유지 → rig --mode weights → 가중치만 다시 계산
│  ├─ 자동 분리 → segment → CPU에서 형태별로 분리 → 전체 및 개별 GLB
│  └─ 위치 지정 → views → 12장 중 한 장에 점 지정
│                → segment VIEWS_ID --parts … → GeoSAM2로 분리
│                  개별 GLB가 필요하면 --split 추가
├─ 대사 한 줄 → speech → 로컬 ZONOS3-Small Q4
│  ├─ 새 목소리 → --direction으로 음색 설명 → 후보 5개 중 선택
│  ├─ 계속 쓸 캐릭터 → 평소 녹음 하나로 강한 연기와 잔잔한 연기를 각각 생성
│  │                   → 고른 세 녹음을 voice create DIR --from-takes로 한 번에 저장
│  ├─ 제공한 WAV와 대본 또는 저장한 프로필 → 장면별 연기 지시 → 대사 후보 3개
│  └─ --takes로 1~10개 지정 가능 → 시드별 WAV와 OGG 반환 → 호출한 쪽에서 선택
└─ 모션 데이터 만들기
   ├─ 한 사람이 나오는 영상 → gemx → GEM-X로 동작 추출
   ├─ 동작 설명 + 선택한 참조 자세 → kimodo → Kimodo 1.2로 동작 생성
   └─ 모션 작업 ID 두 개 → transition → 연결 엔진 직접 선택
      ├─ MotionBricks → 연결 시간 자동 결정
      └─ Kimodo → 연결 시간과 동작 설명 지정 가능
```

기본 품질은 `high`로 목표 3만 면이야. 기본 해상도에서 최종 텍스처는
`trellis`가 1K, `multiview`가 2K야. 기본 재질 처리가 실패하면 원본 재질을
유지하고 `receipt.json`에 경고를 남겨.

작업 PC에서는 SSH로, 서버에서는 직접 게이트웨이에 연결해. 게이트웨이가
워커를 배정하면 CLI는 작업이 끝날 때까지 기다렸다가 결과를 검증하고
실행한 컴퓨터의 `OUT/ID/`에 저장해. `--submit-only`로 ID만 먼저 받았다면
어느 쪽에서든 `status ID`로 진행 상황을 확인하고 `fetch ID`로 결과를 받을 수 있어.

대사는 `comfy-bridge speech "뒤로 물러나! 다리가 무너진다!" --direction "달려오는 동료에게 숨 가쁘게 외친다." --out ./voices`처럼 요청해.
업데이트된 워커는 나이나 지역 억양을 미리 지정하지 않아. 필요하면 `--direction`에
“부산 사투리로 손님을 반기는 할머니”처럼 적어. 다만 ZONOS3-Small Q4_0에서
참고 음성 없이 만든 네 목소리로 시험했을 때, 사투리 어미를 읽어도 부산 억양은
자연스럽게 나오지 않았어. 억양이 중요하면 그 인물이 해당 사투리로 말하는 녹음을
참고 음성으로 쓰고 새 대사도 직접 들어 봐. 순수 로컬로 작업할 때는 참고 음성의
원본도 어디서 만들었는지 확인해. `--voice`는 기본값인 `any`로 두고 장면에 필요한 연기만 지시해.

참고 음성이 없으면 `--direction`에 음역과 말투를 적고
`gallery --root ./voices`에서 후보를 들어봐. 깨끗하고 대사가 온전한 후보를 고른 뒤
[캐릭터별로 저장](#reuse-a-character-voice)해. 이미 쓸 수 있는 녹음이 있으면 바로 저장해도 돼.
다음 대사부터는 같은 프로필과 장면별 연기 지시를 사용해. 항상 같은 녹음을 참고하지만
감정에 따라 음색이 달라질 수 있으니 평소 말투와 외침을 모두 비교해 봐.
숫자는 ‘두 그릇’처럼 읽을 말로 써 줘. `short_for_text`는 대사에 비해 발화가 너무
짧다는 뜻이야. `near_silent`는 무음이거나 음량이 매우 작은 경우야. 두 경고가
있는 녹음도 받아서 들을 수 있어. 세 녹음을 합쳐 저장할 때는 해당 후보를 바꿔 줘.
스테레오 참조는 두 채널을 합쳐도 목소리가 들려야 해.

`gallery`로 결과를 비교할 수 있어. 추출한 동작을 캐릭터에 입히고
손 위치나 관통을 다듬는 과정은 Blender 등에서 따로 진행해.

</details>

## Try it without a GPU

From the checkout, use Python 3.11 or later (`python3` on Linux).

```sh
python -m comfy_bridge capabilities --json
python -m unittest discover -s tests -v
```

The first command prints the eight local task schemas. The tests exercise submission, recovery, file verification and gallery access on synthetic data. These commands need no SSH configuration, model files or running ComfyUI instance.

## Install from a Git checkout

Use a trusted checkout and a stable system Python. Run the installer again after updating the checkout. It uses Git to package the committed client into a standalone Python zip application. Windows uses the native console launcher in standard CPython's bundled `ensurepip` wheel. No package download, activated environment, GUI or background tunnel is needed.

```sh
# Linux
python3 tools/install.py
# Windows
python tools/install.py
```

Put the user's `~/.local/bin` on PATH in every shell that will call the tool, including non-interactive SSH sessions. Windows uses `%USERPROFILE%\.local\bin`. Check `comfy-bridge version` from another directory to see the installed commit. Run `python -m comfy_bridge` from the checkout for development.

## Connect

Run `comfy-bridge config` for the user config path. Copy [config.example.toml](config.example.toml) there. The gateway host uses `transport = "direct"`. A workstation uses the following settings with its own trusted OpenSSH host alias.

```toml
[connection]
transport = "ssh"
host = "my-gpu-alias"
port = 8188
```

The file lives under `%APPDATA%\comfy-bridge\config.toml` on Windows or `$XDG_CONFIG_HOME/comfy-bridge/config.toml` on Linux, defaulting to `~/.config/comfy-bridge/config.toml`. Config is never auto-loaded from the working directory. Pass an absolute `--config` path or `COMFY_BRIDGE_CONFIG` to select a different file. Flags take priority over `COMFY_BRIDGE_TRANSPORT`, `COMFY_BRIDGE_HOST`, `COMFY_BRIDGE_PORT`, then TOML. A transport must be selected. The port is always the gateway's loopback port and defaults to 8188.

Keep keys and host trust in OpenSSH. Use a dedicated alias without extra forwards. Host key verification and non-interactive authentication must already work. No transport fallback occurs. The loopback gateway and the account behind the SSH alias are trusted. The health check identifies the API contract and does not authenticate a local process.

## Use from either host

```sh
comfy-bridge capabilities --json
comfy-bridge doctor
comfy-bridge trellis input.png --submit-only
comfy-bridge multiview front.png --back back.png --submit-only
comfy-bridge status JOB_ID
comfy-bridge status JOB_ID --wait 60
comfy-bridge fetch JOB_ID --out ./assets
comfy-bridge kimodo "A person walks forward at a relaxed pace." --seconds 2 --out ./assets
comfy-bridge gemx walk.mp4 --submit-only
comfy-bridge speech "Stay behind me!" --language en --submit-only
comfy-bridge rig mesh.glb --submit-only
comfy-bridge segment item.glb --submit-only
```

Use the actual 32-character lowercase ID in place of `JOB_ID` or `VIEWS_ID`. Every input is read on the calling computer. Fetch writes into `OUT/ID/` on that computer. Completed trellis, multiview or segment IDs can replace GLB paths for `rig`, `views` and automatic `segment`. The same ID works on both clients connected to the same gateway. Windows uses a no-replace rename for downloads. On Linux use a filesystem with hard-link support, such as ext4.

| Command | Model or step | Result |
| --- | --- | --- |
| `trellis` | TRELLIS.2 from PNG, JPEG or WebP | Textured GLB |
| [`multiview`](#prepare-multiple-views) | TRELLIS.2 by default (2–4 views) or explicit Pixal3D (1–4 views) | Textured GLB, metrics, inputs |
| [`speech`](#generate-local-dialogue) | **ZONOS3-Small Q4** for one speaker | 1–10 WAV and Ogg pairs, per-take timings and seeds |
| [`gemx`](#choose-motion-inputs) | **GEM-X** for motion extraction from a single-person video | NPZ, JSON and PT |
| `kimodo` | Kimodo 1.2 from text with optional motion guidance | BVH, NPZ and JSON |
| `transition` | MotionBricks or Kimodo between two clips | BVH, NPZ, joint preview and transition report |
| [`rig`](#rig-a-mesh) | **SkinTokens** from a mesh | Skinned GLB |
| [`segment`](#split-a-mesh-into-parts) | **CPU shape splitting** by default from a static GLB or mesh job ID | Grouped GLB and individual parts |
| `views` | Optional GeoSAM2 preparation | Twelve 1024 × 1024 views |
| `segment --parts` | GeoSAM2 with a views ID and point prompts | Segmented GLB and masks, individual parts with `--split` |

Choose the command that matches the input. These jobs are independent.
For automatic splitting, run `segment` directly. Only [point-guided splitting](#optional-point-guided-splitting)
needs `views` and a points file.

The command catalog is offline. Only task submission wakes a sleeping backend. The gateway owns GPU selection, locking and idle shutdown. Change hardware using the existing server administration tools when idle. The bridge never chooses another GPU on a busy response.

When a task fails, `data.submitted: false` means this invocation stopped
before posting the prompt. A value of `true` means the gateway accepted the
task. Recover it by ID. An absent flag can mean the answer was lost.
Always check the ID on `SUBMISSION_UNKNOWN` or `JOB_EXISTS` before resubmitting.

Read the [agent instructions](AGENTS.md) and [protocol and recovery guide](docs/protocol.md) before integrating a skill. The [API graph examples](workflows/3d/) document the eight worker nodes. The separate native TRELLIS graph is a manual ComfyUI API example with its own model requirements and no bridge job receipt. Replace its placeholder input with an uploaded image name.

## Prepare multiple views

Since CLI 1.8.0, **`multiview` defaults to TRELLIS.2**. Front and back alone
are enough. With one image, use `comfy-bridge trellis front.png --submit-only`.
Use `--engine trellis` to pin the default or `--engine pixal3d` to choose
Pixal3D. The bridge never switches mesh engines on failure.

```sh
# TRELLIS.2 with two or four views
comfy-bridge multiview front.png --back back.png --submit-only
comfy-bridge multiview front.png --left left.png --back back.png --right right.png --submit-only

# Pixal3D with the same front and back views
comfy-bridge multiview front.png --back back.png --engine pixal3d --fov 20 --submit-only
```

Both engines use the same direction names. Pass the front image first, then
any combination of the named flags in any order. Omit missing directions.

| CLI input | Camera azimuth | What the image shows |
| --- | ---: | --- |
| `front.png` (required) | 0° | Front, facing the camera |
| `--left left.png` | 90° | Subject’s left side, character facing screen left |
| `--back back.png` | 180° | Back, facing away from the camera |
| `--right right.png` | 270° | Subject’s right side, character facing screen right |

Use a **separate PNG, JPEG or WebP** per direction, 32–4096 px on each side.
Align the subject across views and match the pose, scale and framing. Avoid
grids and duplicate images.

With the updated worker for 1.9.0, **rectangular views work automatically**.
Keep each view's original aspect ratio. Both engines add transparent
margins to transparent images. Adding a transparent border to an opaque
image yourself can cause TRELLIS.2 to skip background removal.
For 2–4 images, the worker centers each rectangle on a square as wide and tall
as that image’s longer side, without stretching or cropping. An odd extra
pixel goes on the right or bottom. For example, a 769 × 1024 image gains
127 px on the left and 128 px on the right. Square views and single-image
jobs keep their existing processing. Check [`info.view_padding`](docs/protocol.md#view-padding)
in the receipt for the exact margins.

| Engine | `--resolution` | Preparing two or more views |
| --- | --- | --- |
| TRELLIS.2 (default) | 512 or 1024 | The worker uses each image’s alpha or removes an opaque background with CPU BiRefNet before adding transparent margins. |
| `--engine pixal3d` | 1024 | Use aligned cutouts or a black background. The worker composites alpha over black and rejects opaque rectangles with nonblack backgrounds. Padding alone leaves the background in place. Set `--fov` to the camera’s horizontal field of view in degrees (1–170, default 20). |

For **one image with Pixal3D**, use `comfy-bridge multiview art.png --engine pixal3d --submit-only`.
Its single-image checkpoint accepts opaque rectangles (32–4096 px on each side) with any background.
The worker uses alpha or BiRefNet and centers the foreground with a 1.1 crop
factor. Inspect `conditioned-front.png` for lost detail.

All supplied views guide geometry. MV-Adapter uses the front image for
color guidance. To use every direction as a material reference, choose
[`--texture ultratex --texture-refs all`](#configure-ultratex). UltraTex
uses the same padded framing. For direct ComfyUI calls see the
[multiview node inputs](docs/protocol.md#multiview-inputs).

## Choose the texture pass

With CLI 1.13.0 and the updated worker, `trellis` and `multiview` default
to **MV-Adapter 1024 with front priority and seam correction** through `--texture auto`,
including single-image Pixal3D. UltraTex runs only when explicitly selected.

| Option | Result |
| --- | --- |
| **`--texture auto`** | Use MV-Adapter unless the worker operator selected `native`. If MV-Adapter fails, keep the native material and report a warning. |
| `--texture mv-adapter` | Require MV-Adapter. The job fails if it cannot be applied. Also accepts `mvadapter`. |
| `--texture ultratex` | Require UltraTex. The job fails if it cannot be applied. |
| `--texture native` | Keep the material from the selected mesh engine and skip retexturing. |

```sh
comfy-bridge trellis front.png --out ./experiments
comfy-bridge trellis front.png --texture mv-adapter --atlas 2048 --out ./experiments
comfy-bridge trellis front.png --texture-blend legacy --out ./experiments
comfy-bridge trellis front.png --no-texture-seam-correction --out ./experiments
comfy-bridge trellis front.png --texture native --out ./experiments
comfy-bridge multiview front.png --engine pixal3d --texture ultratex --out ./experiments
```

### How MV-Adapter uses 1024

MV-Adapter generates six 1024 × 1024 views from the front reference and
the mesh. The worker uses reference scale 1.0, seed 1, 50 steps and CFG 3.
The CLI's `--seed` controls the mesh. CPU projection bakes the new base
color onto the existing UVs and keeps the mesh engine’s metallic and
roughness data. The [quality preset](#choose-mesh-quality) still determines
the final atlas. For example, single-image TRELLIS.2 `high` uses a 1K
atlas, and `high --atlas 2048` uses a 2K atlas with the same 1024 px views.

### Choose a blend and control color seams

The default `--texture-blend front` gives the generated front view extra
weight where cameras overlap. It downweights unreliable samples near
depth edges and reduces conflicting colors from the top and bottom
views. Check details on those surfaces, especially when the front
camera sees them at a shallow angle. Use `--texture-blend legacy`
to restore the projection used in 1.12.0. Both use all six views.

By default the CPU adjusts base color along the mesh surface to reduce
visible bands where the six views meet. This can soften fine patterns or
shift colors locally. The correction leaves geometry, UVs, metallic and
roughness unchanged. Use `--no-texture-seam-correction` to skip this
step independently of the chosen blend. The blend and seam flags work
only with `auto` or `mv-adapter`. Omit them for `native` and `ultratex`.

Check `info.texture.applied` in `receipt.json` first. If the result is
`mv-adapter`, read `blend`, `projection`, `seam_correction`, `seam_method` and
`seam_s` under `info.texture.inference` for the blend, correction status, method and time in
seconds. If auto kept the native material after a failure, inspect
`info.texture.fallback_reason` and `info.warnings`.

Before uploading, the CLI checks that the worker advertises `mv-adapter`,
the requested `texture_blend` choice and a `BOOLEAN` input named
`texture_seam_correction` for both `auto` and `mv-adapter`.
These checks apply even when correction is turned off.
See [protocol and compatibility](docs/protocol.md#texture-selection).
The default does not guarantee commercial rights. Check licenses for the
models, weights and reference assets used in your project.

### Configure UltraTex

Since CLI 1.7.0, UltraTex defaults to **automatic tilt**. It still uses the
front image and six internal cameras by default. These settings leave the
geometry inputs and mesh preset intact.

| Option | Effect |
| --- | --- |
| `--texture-refs front` or `all` | Use the front image or reuse every supplied direction for texture guidance. With just one input both settings use the front. |
| `--texture-views 6` or `10` | Select the number of internal cameras. The bridge's experimental 10-view mode adds four views to the six-view albedo pass. Metallic and roughness still use the base six. No extra uploads are needed. |
| `--texture-tilt auto` or `0` through `60` | Omit the flag or use `auto` to choose the angle by mesh visibility without an extra diffusion pass. Use `0` for the previous vertical cameras or 1–60 to fix the tilt in whole degrees from vertical. |

With front and back images, the first command uses both as UltraTex references
and keeps the usual six cameras. The second uses four references, ten color
projections and automatic tilt. The third pins the tilt to 0° with a single
image and six cameras.

```sh
comfy-bridge multiview front.png --back back.png --texture ultratex --texture-refs all --submit-only
comfy-bridge multiview front.png --left left.png --back back.png --right right.png --texture ultratex --texture-refs all --texture-views 10 --texture-tilt auto --submit-only
comfy-bridge trellis front.png --texture ultratex --texture-tilt 0 --submit-only
```

Use these three flags only with `--texture ultratex`. Other modes reject
them before connecting to the worker, even when set to their defaults.
On legacy workers without a tilt input, omitting the flag keeps the worker's
previous setting (usually 0°). Explicit `auto` requires tilt search support.

Inspect `info.texture.options` for the requested UltraTex settings.
For a successful UltraTex pass, `info.texture.inference` records the reference
names in `views`, the projections in `cameras`, the selected angle in `tilt`
and automatic search results in `tilt_search` when available.
Automatic tilt is experimental. It checks 0°, 15°, 30° and 45° on the same
six cameras. Workers using `oblique-coverage-v3` recheck a proposed change
against 0° at the requested texture resolution. If that check fails they
keep 0° and record the decision in `tilt_search.reason`. The search
cannot evaluate color fidelity or eliminate seams. Inspect both unlit color
and lit material before adopting a setting. The receipt's `replay_texture_args`
pins the selected options for the same inputs.

## Choose mesh quality

Since CLI 1.4.0, both mesh commands use **`high` by default**, including when
only `--faces` is supplied. This changes the defaults and the preset values
from 1.3.0. Each explicit flag overrides only its own setting. The pairs
below show **geometry resolution / texture atlas size**.

| Preset | Target triangles | TRELLIS.2 single | TRELLIS.2 multiple | Pixal3D, any view count |
| --- | ---: | ---: | ---: | ---: |
| `preview` | 6,000 | 512 / 1024 | 512 / 1024 | 1024 / 2048 |
| `low` | 6,000 | 1024 / 1024 | 1024 / 2048 | 1024 / 2048 |
| `medium` | 15,000 | 1024 / 1024 | 1024 / 2048 | 1024 / 2048 |
| **`high`** | **30,000** | **1024 / 1024** | **1024 / 2048** | **1024 / 2048** |
| `max` | 50,000 | 1024 / 2048 | 1024 / 2048 | 1024 / 2048 |
| `source` | 300,000 | 1024 / 4096 | 1024 / 2048 | 1024 / 2048 |

For **single-image TRELLIS.2**, start with the default `high` for ordinary
props (30,000 target triangles, 1K atlas). For facial features or intricate painted
details on equipment, try a 2K atlas first if the silhouette looks right.
This keeps the same triangle target and may sharpen small features.
Each run generates a new mesh, so check the shape again after a rerun.
Choose `max` (50,000 target triangles, 2K atlas) when the shape also needs
more detail. A file size limit (`--max-size-mb`) can shrink the final atlas.

```sh
comfy-bridge trellis prop.png --out ./assets
comfy-bridge trellis character.png --quality high --atlas 2048 --out ./assets
comfy-bridge trellis armor.png --quality max --out ./assets
```

You can also override individual settings.

```sh
comfy-bridge trellis front.png --faces 39000 --out ./assets
comfy-bridge trellis front.png --quality source --resolution 1536 --out ./assets
comfy-bridge trellis front.png --quality max --atlas 1024 --max-size-mb 2.5 --out ./assets
comfy-bridge multiview front.png --engine pixal3d --quality low --out ./assets
comfy-bridge multiview front.png --back back.png --quality medium --max-size-mb 3 --out ./assets
```

The `--faces 39000` example keeps the `high` preset's 1024 resolution and 1024 atlas
while asking for 39,000 triangles. Single-image `trellis` accepts
`--resolution` 512, 1024 or 1536 and `--atlas` 512, 1024, 2048 or 4096.
The atlas sets the size of the baked texture. The engine chooses the internal
material inference resolution separately. On `multiview`, the worker derives
the atlas from the resolution. This command has no `--atlas` flag.
At `--resolution 1024` both engines already use a 2K atlas. Pixal3D requires 1024.

`--faces` accepts integers from 1,000 through 300,000. The target controls
simplification before UV unwrapping. Cleanup can change the final count.
Check `receipt.json` for the preset in `info.options.quality`, the requested
target in `info.face_budget.target` and the actual count in `info.mesh.triangles`.
Check `info.workflow_version` and `info.warnings` when comparing runs.

Use `--max-size-mb` to set a final `model.glb` size limit for either mesh
command. One decimal MB equals 1,000,000 bytes. The value must be finite and
at least 0.000001 MB. Omitting the flag leaves file size unconstrained.
The worker tries lossless optimization first, then texture compression and
resizing, then geometry reduction with topology checks. A successful result
may have fewer triangles or smaller textures than requested. Inspect
`info.size_budget`, `info.mesh` and the size of `model.glb` in `files`.
An unreachable limit fails the job. See the
[worker protocol and migration notes](docs/protocol.md#triangle-targets).

## Generate local dialogue

`speech` takes one line for one speaker. A single request reuses one model load
for all takes. The gateway synthesizes on the configured host using
ZONOS3-Small Q4_0. There is no cloud fallback or automatic selection.

```sh
comfy-bridge speech "뒤로 물러나! 다리가 무너진다!" --out ./voices
comfy-bridge speech "[deadpan] 또 막다른 길이네." --direction "친구를 살짝 놀리다가 끝에서 힘을 뺀다." --voice female --takes 3 --seed 17 --out ./voices
comfy-bridge speech "Stay down!" --language en --voice male --takes 1 --out ./voices
comfy-bridge speech "먼저 가. 금방 따라갈게." --reference actor.wav --reference-text "여기서 기다려." --submit-only
```

- Defaults are Korean (`ko`), `--voice any` and seed 42. Expect five takes
  without a reference and three with `--reference` or `--profile`.
  Set `--takes` to any value from 1 to 10. Specify `--language en` for English.
  A seed alone cannot preserve a speaker across lines or execution modes.
- The updated worker leaves age and accent open. Request them in `--direction`
  when needed. With a reference, leave `--voice` at `any` for no gender hint.
  Check `info.sampling.instruction` in the receipt and listen for the intended accent.
- In a Busan Korean trial with ZONOS3-Small Q4_0, four voices created without
  a reference could read dialect endings but did not reliably reproduce the
  regional intonation. When the accent matters, use a permitted recording of
  the speaker using that dialect and audition a new line. For fully local
  work, check where the original reference was created as well.
- Use 1–300 characters including short inline cues, plus up to 500 characters
  for `--direction`. Spell out numbers and abbreviations as spoken. For long
  dialogue, split at natural pauses and check the end of each line.
- When you have permission to reuse a voice, provide a clean 1–15 second
  WAV and its exact spoken transcript together. Remove `[acting cues]` from
  `--reference-text`. Cues are still allowed in the new line. The reference is uploaded
  to the configured gateway. See [formats and retention](docs/protocol.md#speech).
- After fetch, read `receipt.json → info.takes` and use the listed filenames.
  Each take includes a 44.1 kHz mono PCM WAV for editing and an Ogg Vorbis
  copy for playback. Listen for extra noises, pronunciation and timing.
  Warnings indicate technical issues only. The bridge keeps the audio intact.
- With enough free VRAM the worker runs on CUDA. On smaller cards it can
  keep part of the model in system RAM. `info.execution` records the choice.
  Both paths respect the operator's existing GPU selection.

### Reuse a character voice

**Already have a voice?** Pass `--profile DIR` or a permitted WAV and its
spoken words directly to `speech`. To save the WAV unchanged for later, use
`comfy-bridge voice create ./voices/aria --reference actor.wav --reference-text "여기서 기다려."`.
For one-off lines, just run `speech` and keep the take you like.

**New recurring character** — follow these steps once. The paths below are
examples. Substitute the actual job folders and take numbers as you listen.

1. Generate an ordinary line and choose a clean, complete neutral reading.
2. Use that same WAV and transcript for two separate jobs, one strong and
   one gentle. Pick a take from each. Verify the spoken words, speaker and
   endings. Keep each WAV next to its original `receipt.json`.
3. Save the three selections together in neutral, strong, soft order. Aim for
   8–13 seconds total including the two 100 ms gaps. The command derives the
   language and words from the receipts and checks both reference hashes.
4. Reuse this one profile for each scene. Vary `--direction` and listen for
   voice drift, especially in shouts and whispers.

```sh
comfy-bridge speech "배는 해가 지면 떠나요. 그때까지 여기서 잠깐 기다려 주세요." --voice female --direction "따뜻한 중저음으로 승객에게 편안하게 안내한다." --out ./takes
comfy-bridge speech "멈춰요! 저쪽으로 가면 안 돼요!" --reference ./takes/NEUTRAL_ID/take-02.wav --reference-text "배는 해가 지면 떠나요. 그때까지 여기서 잠깐 기다려 주세요." --direction "급하게 외친다." --out ./takes
comfy-bridge speech "새벽에는 이 강이 참 고요했어요." --reference ./takes/NEUTRAL_ID/take-02.wav --reference-text "배는 해가 지면 떠나요. 그때까지 여기서 잠깐 기다려 주세요." --direction "나직하게 회상한다." --out ./takes
comfy-bridge voice create ./voices/yunseul --from-takes ./takes/NEUTRAL_ID/take-02.wav ./takes/STRONG_ID/take-01.wav ./takes/SOFT_ID/take-03.wav
comfy-bridge speech "줄을 잡아요. 제가 배를 조금 더 가까이 댈게요." --profile ./voices/yunseul --direction "승객을 안심시키듯 또렷하게 말한다." --out ./takes
```

Creating the folder is offline and refuses to overwrite an existing path.
Use the neutral words without acting cues as the reference transcript.
The client rechecks older WAVs for near silence and implausibly short
speech. If `--from-takes` identifies a problem, audition another take
for that role. All original candidates remain available in the gallery.
Keep the profile private. New profiles include a local `sources.json`
with job IDs and take numbers for `--from-takes`. Directly imported recordings
are marked as having unknown origin. Keep the original receipts. Older profiles
work without this file. A previous transcript with valid acting cues is checked
against its original digest and cleaned in memory for reuse.
Copy the complete folder to another client to keep this history.
`speech` checks `voice.json` and `reference.wav` and sends the
reference and transcript to the configured gateway. It inherits the profile
language. For English, set `--language en` on the original jobs or when
saving a supplied WAV.
Use either a profile or the two manual reference flags. A broken profile
stops the request before submission. See [speech details](docs/protocol.md#speech).

## Compare results locally

The optional gallery is a read-only Korean-language web viewer. It opens one folder of fetched results on the computer running the command. It never connects to the gateway or asks for a GPU.

```sh
comfy-bridge gallery --setup
comfy-bridge fetch JOB_ID --out ./assets
comfy-bridge gallery --root ./assets
```

Open the loopback URL in the JSON response. Use `--listen-port 0` to request a free port. The server stays in the foreground until Ctrl+C. The one-time setup fetches Three.js 0.180.0 from npm and verifies its pinned SHA-512. You can use `gallery --archive PATH_TO_TGZ` for an offline installation. The renderer, scripts, and model files stay local during viewing.

- Use the task filters to find a run. Select two models to rotate and zoom them together. Compare motion at the same elapsed time, or jump to the first clip, the generated middle and the last clip. Playback uses SOMA joint data from the job.
- For a speech job, select a seed to play the take and see its duration, synthesis time, warnings and matching downloads. The initial button is the first take in the batch.
- A run shows input thumbnails when supplied, its model, time, counts, example command, and original downloads. Mesh jobs show the requested and applied materials and any fallback reason recorded by the worker. Example paths are placeholders. The receipt records the actual options. Refresh after fetching additional jobs into the same folder.
- Each immediate child directory needs a completed `receipt.json` and all files listed in it. Incomplete jobs are skipped. Only listed artifacts, their receipts, and optional gallery annotations are routed. Each artifact is verified against its receipt again on read.
- Keep the folder private. The viewer accepts requests on IPv4 loopback only. Other programs on that computer can access the visible results. It has no upload, execution, or deletion endpoint.

## Choose motion inputs

### Extract motion from a video

Use **GEM-X** for a video of one person. A single command submits the video,
waits for the worker and downloads the motion.

```sh
comfy-bridge gemx walk.mp4 --out ./assets
```

The defaults are `--camera static` and `--postprocess`. The job runs GEM-X
without an additional RTMPose-X or MediaPipe check. For a moving camera,
use `--camera background` to estimate camera motion from the background.
Use `--no-postprocess` only when you want the raw estimate.

Read `motion.npz` with `motion-info.json` and inspect the joints in
`motion-preview.json` when available. Use the output frame rate from `receipt.json` when
comparing with the source video. Match elapsed time if the frame rates differ.
The motion is independent of the character mesh. Apply it to a compatible
rig in your animation workflow and check hand contact and body intersections
on the posed character.

### Generate or join motion

[Kimodo 1.2 실전 안내](docs/kimodo.ko.md) covers the matching CLI and ComfyUI controls, frame selection, timing examples and review.

Kimodo SOMA-RP v1.2 generates motion at 30 fps. The default is 3 seconds,
30 steps and seed 42. A prompt is enough. A completed Kimodo, GEM-X or
transition job on the same gateway can guide the new motion.

```sh
comfy-bridge kimodo "One right front kick, then return to guard." --submit-only
comfy-bridge kimodo "One right front kick, then return to guard." --reference MOTION_ID --submit-only
comfy-bridge kimodo "One right front kick, then return to guard." --reference MOTION_ID --reference-frame 49 --at 1.9 --prepare 0 --recover 89 --submit-only
```

The second example uses the first, middle and last poses of the source.
The third assumes a 90-frame reference. It puts source frame 49 at 1.9 s
(output frame 57), using frame 0 to prepare and frame 89 to recover.
Choose the frames by inspecting the original, counting from 0. Both stance
flags are optional. Nearby poses are included automatically. See the
[timing rules and review fields](docs/protocol.md#kimodo-motion).

기본은 설명만으로 생성합니다. 참조 모션 ID만 넣으면 시작·중간·끝 자세를 참고합니다.
원하는 순간이 있다면 갤러리에서 원본을 멈추고 프레임 번호를 확인하세요.
`--reference-frame`에는 원본 번호를, `--at`에는 결과에서 원하는 시점(초)을 넣습니다.
준비·복귀 자세가 필요한 경우에만 `--prepare`와 `--recover`에 원본 프레임 번호를 넣으세요.
접지 표시는 발끝과 발목 높이로 추정합니다. 타격 판정과 캐릭터별 보정은 게임 쪽에서 확인하세요.

To join clips, pass two completed
Kimodo, GEM-X or transition job IDs to `transition`. Cuts are inclusive, zero-based indices in each source. At 30 Hz keep at least four frames per side and at most 8,820 source frames total. The default `align` changes the second clip’s yaw and ground-plane position. Choose `world` for a gap inside one clip. MotionBricks chooses its own duration. Kimodo supports a prompt and 0.4–6 s of new motion (default 1 s). Inspect the transition report for the cuts, placement, seam metrics, interpolation baseline and hand policy. Motion BVH distances are in centimetres, JSON and NPZ positions in metres. Use 0.01 to convert BVH distances to metres.

```sh
comfy-bridge transition WALK_ID DANCE_ID --engine motionbricks --submit-only
comfy-bridge transition WALK_ID DANCE_ID --engine kimodo --seconds 1 --prompt "Shift weight and prepare to dance." --submit-only
comfy-bridge transition CLIP_ID CLIP_ID --engine kimodo --end-frame 14 --start-frame 45 --placement world --seconds 1 --submit-only
```

## Rig a mesh

SkinTokens creates a draft skeleton and skin weights by default. To keep
an existing compatible skeleton and bind transforms, use `--mode weights`
with a skinned GLB or the ID of a completed rig job.

For a character made of multiple objects, pass the complete GLB to `rig`.
The updated worker binds the separate mesh objects to one skeleton, including
small accessories. Each object keeps its own weights. In `receipt.json`,
`info.rig_objects` reports the `input`, `output` and `skinned` mesh object
counts. In automatic mode all three must match. These counts track instances,
so a mesh with several materials can still count as one object. Older workers
may omit this field. Inspect deformation separately.

Worker maintainers can review the [SkinTokens fix and CPU regression test](docs/rig-multi.patch).
It targets the Comfy3D worker layout documented in the patch header.
Installing the CLI leaves the worker unchanged.

```sh
comfy-bridge rig model.glb --submit-only
comfy-bridge rig RIG_ID --mode weights --postprocess --submit-only
```

## Split a mesh into parts

**CPU shape splitting** (`cpu_shape`) is the default since CLI 1.10.0.
Pass a static, uncompressed triangle GLB or a completed mesh job ID.
The gateway still schedules a ComfyUI worker. The worker groups existing
triangles by geometry on its CPU, without rendering views, picking points
or running a model. Cut boundaries can be open. No caps or hidden surfaces
are generated.

```sh
comfy-bridge segment item.glb --out ./assets
comfy-bridge segment SEGMENT_ID --part part_01 --out ./assets
```

The result includes `generated.glb` with all parts, one GLB per part,
`face-labels.npy` and `segment-report.json`. Display the grouped GLB on
its own to avoid duplicate geometry. In the receipt, check `info.engine`
and read `info.parts` for filenames and face counts. The largest part is
`part_01`. Inspect the shapes before assigning names such as “handle”.
A one-part result is valid and carries a warning.

### Optional point-guided splitting

Use GeoSAM2 only when you have points identifying the desired parts.
Run `views` first. Pick points on one of the rendered views and save
`points.json` as a UTF-8 array of 1–32 named parts. Each part needs 1–64
positive points and can have up to 64 negative points. Pixel coordinates
range from 0 to 1023.

```json
[{"name":"handle","positive_points":[[500,510]],"negative_points":[[100,100]]}]
```

Pass the completed views ID and `--parts points.json` to select GeoSAM2.
Add `--split` to export individual GLBs. For either method, use the singular
`--part NAME` with a segmentation ID to select one exported part later.

```sh
comfy-bridge views item.glb --submit-only
comfy-bridge segment VIEWS_ID --view 0 --parts points.json --split --submit-only
comfy-bridge views SEGMENT_ID --part handle --submit-only
comfy-bridge rig SEGMENT_ID --part handle --submit-only
```

## Development

```sh
python -m unittest discover -s tests -v
```

Tests use synthetic data and a loopback HTTP stub. They do not require a GPU. For a live check, compare passive doctor responses on both machines, submit one small job, fetch on both, and compare the SHA-256 values with each other and with the receipt. Repeat in the other direction. See [the release checklist](docs/protocol.md#release-checklist).

Keep the reusable client and portable server sources in Git. Keep real site deployments, credentials, storage and GPU policies, request journals, model binaries, assets and results outside the checkout. A local `.private/` directory is explicitly ignored. The client never reads it automatically.
