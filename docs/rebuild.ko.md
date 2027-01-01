# comfy-bridge 설치와 컴퓨터 이전

이 문서는 CLI 1.19와 Kimodo SOMA-RP v1.2를 사용하는 구성을 기준으로 한다.
**기존 GPU 서버를 계속 쓴다면 1단계와 6단계만 진행한다.** 서버까지 교체하면 순서대로 진행한다.

[작업 PC](#workstation) · [서버 준비](#host) · [프로그램 설치](#install) · [모델 복원](#models) · [서비스 시작](#start) · [검증](#verify) · [데이터 이전](#move-data) · [문제 해결](#trouble) · [AI에 전달할 지시](#agent)

```text
Windows 또는 Linux 작업 PC                 Ubuntu GPU 서버
comfy-bridge ─── OpenSSH 임시 터널 ───→ 127.0.0.1:8188  Comfy3D 게이트웨이
서버 안의 CLI ─────── direct ──────────→        │
브라우저 ─── 사용자가 연 SSH 터널 ────→        ├─ 상태 조회와 결과 다운로드
                                              └─ 작업 접수 → GPU 예약
                                                    └─ ComfyUI 워커 18188부터
                                                         └─ 커스텀 노드 → 로컬 추론
                                                              └─ 작업 기록과 결과
작업 PC의 프로젝트 ←── fetch + SHA-256 검증 ←──────────────────────┘
```

**CLI만 설치하면 서버는 설치되지 않는다.** 저장소의 [서버 원본](../server/runtime/)에는
게이트웨이, GPU 배정, 워커, 커스텀 노드, 브라우저 확장과 서비스 템플릿이 있다.
[설치 도구](../server/README.md)는 이 원본을 전용 폴더에 배치한다. 외부 소스·파이썬 패키지·모델은
승인된 배포처 또는 개인 백업에서 확보한다. 이전 장비의 작업 내역과 목소리는 Git에 포함되지 않는다.

<a id="workstation"></a>
## 1. 작업 PC에서 기존 서버에 연결하기

Git, Python 3.11 이상, OpenSSH 클라이언트를 준비한다. Windows는 `ensurepip`가 포함된 표준 CPython을 사용한다.
저장소 루트에서 아래 명령을 실행한다. 설치기는 Git에 커밋된 CLI를 묶으므로 ZIP 소스만 받았다면
Git으로 다시 복제한다. 개인 Git 번들이 있다면 `git clone comfy-bridge.bundle comfy-bridge`로 복원할 수 있다.

```powershell
python tools/install.py
$env:Path = "$HOME\.local\bin;$env:Path"
comfy-bridge version
comfy-bridge config
```

다른 터미널과 편집기에서도 쓰려면 사용자 PATH에 `%USERPROFILE%\.local\bin`을 추가한다.
Linux는 `python3 tools/install.py` 후 `~/.local/bin`을 PATH에 넣는다. 설치본을 갱신할 때도 같은 명령을 쓴다.

### SSH와 연결 설정

작업 PC의 `~/.ssh/config`에 전용 별칭을 만든다. 아래 호스트·사용자·키는 예시다.
서버 관리자가 알려 준 호스트 키 지문을 확인하고 새 PC의 공개키를 등록한다.

```sshconfig
Host my-gpu-alias
    HostName gpu-host.example
    User bridge-user
    IdentityFile ~/.ssh/id_ed25519
    IdentitiesOnly yes
```

`ssh -o BatchMode=yes my-gpu-alias true`가 대화 없이 성공해야 한다.
키에 암호가 있다면 SSH 에이전트를 사용한다. 호스트 키 검증을 끄지 않는다.
기본 SSH 설정에 상시 포트 포워딩을 넣을 필요는 없다.

`comfy-bridge config`의 `data.config_file` 위치에 UTF-8 TOML 파일을 만든다.
Windows는 `%APPDATA%\comfy-bridge\config.toml`, Linux는 기본적으로
`~/.config/comfy-bridge/config.toml`이다. 기존 파일이 있다면 먼저 백업한다.

**작업 PC**

```toml
[connection]
transport = "ssh"
host = "my-gpu-alias"
port = 8188
```

**GPU 서버에서 직접 실행할 때**

```toml
[connection]
transport = "direct"
port = 8188
```

`port`는 두 경우 모두 **서버의 게이트웨이 포트**다. 설정 적용 순서는 명령행 옵션,
`COMFY_BRIDGE_TRANSPORT`·`COMFY_BRIDGE_HOST`·`COMFY_BRIDGE_PORT`, TOML 순이다.
별도 설정 파일을 쓸 때는 `--config` 또는 `COMFY_BRIDGE_CONFIG`에 절대 경로를 넣는다.
[예제 설정](../config.example.toml)을 참고한다.

```sh
comfy-bridge version
comfy-bridge capabilities --json
comfy-bridge doctor --json
```

`capabilities`는 설치된 클라이언트가 지원하는 기능을 오프라인으로 보여 준다.
`doctor`가 `ok=true`, `data.service=Comfy3D`를 반환하면 게이트웨이까지 연결됐다.
유휴 상태의 `data.backend=false`는 정상이다. 새 서버를 구성하는 중이라면 5단계 이후에 연결을 확인한다.

<a id="host"></a>
## 2. Ubuntu GPU 서버를 새로 준비하기

### 실제 구성과 다른 장비에서 바꿀 값

| 항목 | 기준 구성 | 새 장비에서 확인할 내용 |
| --- | --- | --- |
| 운영체제 | Ubuntu 24.04 x86-64, systemd 사용자 서비스, cgroup v2 | `systemctl --user`, `findmnt`, `nvidia-smi`가 같은 사용자로 실행돼야 한다. |
| ComfyUI | 0.49.0, 프런트엔드 1.61.21, 커스텀 출력 노드 9개 | [소스 8개와 커밋](../server/sources.json)을 고정한다. 기존 ComfyUI 설치는 별도 경로에 둔다. |
| GPU | Blackwell, 드라이버 595.112.13에서 사용. 32GB급 1개와 96GB급 4개를 각각 1·2슬롯으로 운용 | 처음에는 허용된 GPU 1개, 1슬롯으로 확인한다. 같은 장비 구성이 필수는 아니다. |
| CPU | 최대 16스레드, Blender 작업당 최대 8스레드, Blender 동시 작업 상한 10 | 전용 정책 기본값은 사용 가능한 CPU 수에 맞춰 스레드 수를 줄인다. 메모리가 작으면 동시 작업 수도 낮춘다. |
| CUDA | ComfyUI·GEM-X는 cu130, Kimodo·리그·파츠는 cu128 | 드라이버가 두 런타임을 모두 지원해야 한다. 소스 빌드에는 `nvcc`와 개발 헤더가 따로 필요하다. |
| 네이티브 프로그램 | Node 22, FFmpeg 6.1 계열, Blender 4.5.13 LTS | `node`, `ffmpeg`, `ffprobe`가 **서비스 PATH**에도 있어야 한다. FFmpeg의 Vorbis 인코더를 확인한다. |
| 저장 공간 | 현재 모델 104개 파일 약 124.1 GiB. 파이썬 환경 5개는 약 38 GiB | 다운로드 캐시, 빌드, 결과물에 추가 공간이 필요하다. 처음부터 전부 받을 때는 캐시가 모델만큼 더 커질 수 있다. |

일반 사용자 계정으로 진행한다. Git, Python 3.12, python3-venv, [uv](https://docs.astral.sh/uv/),
GCC/G++, CMake 3.20 이상, Ninja, Eigen 3 개발 헤더, xz, OpenSSH, Node와 FFmpeg를 준비한다.
CUDA 경로와 GPU 아키텍처는 실제 장비에 맞춘다. `nvidia-smi`에 표시된 CUDA 지원 버전과
`nvcc --version`으로 확인하는 설치된 컴파일러 버전을 구별한다.

```bash
python3 --version
git --version
uv --version
node --version
ffmpeg -version
ffprobe -version
systemctl --user is-system-running
nvidia-smi --query-gpu=name,uuid,memory.total,compute_cap --format=csv
```

### 폴더와 권한

저장소 루트에서 시작한다. 아래 예시의 `ROOT`는 아직 존재하지 않는 최종 설치 경로다.
`stage`는 새 디렉터리만 생성한다. 기존 서버를 업데이트할 때도 새 버전 경로를 사용한다.

```bash
umask 077
export REPO="$(pwd -P)"
export ROOT="$HOME/comfy3d-v1"
python3 server/models.py plan
python3 server/rebuild.py stage --root "$ROOT"
python3 server/rebuild.py sources --root "$ROOT"
for path in "$ROOT" "$ROOT/weights" "$ROOT/scratch"; do findmnt -T "$(realpath "$path")"; done
```

모델과 임시 파일을 별도 디스크에 두려면 **위의 stage 한 줄만** 다음으로 교체한다.
미리 두 경로를 만들고 실제로 의도한 디스크가 마운트됐는지 확인한다. 설치 경로, 모델 경로,
임시 경로 모두 UUID가 있는 로컬 파일시스템을 사용한다.

```bash
python3 server/rebuild.py stage --root "$ROOT" --weights /data/models/comfy3d --scratch /data/tmp/comfy3d
```

| 설치 경로 | 저장하는 내용 |
| --- | --- |
| `$ROOT/ComfyUI/custom_nodes/comfy3d` | `__init__.py`는 `extension.py`에 연결된다. `web/comfy3d.js`는 업로드와 결과 다운로드 UI를 제공한다. |
| `$ROOT/weights` | 모델 루트. ComfyUI는 `weights/native`를 사용하고 각 워커는 자기 하위 폴더를 사용한다. |
| `$ROOT/vendor/mv-adapter/models` | MV-Adapter, SDXL, VAE 모델. **이 디렉터리도 모델 이전 대상**이다. |
| `$ROOT/scratch` | 임시 파일과 다운로드 캐시. 경로를 바꾸면 다시 확인한다. |
| `$ROOT/.private` | 이 장비 전용 마운트 정보, 자원 정책, GPU 선택과 실행 상태 |
| `$ROOT/runs`, `$ROOT/logs` | 입력, 작업 기록, 출력, UI 설정과 개인 로그 |

`sources`는 [지정된 소스](../server/sources.json)를 받고 SkinTokens의 [통합 패치](../server/patches/rig.patch)를 적용한다.
루프백 RPC, 프로세스별 세션 검증과 다중 오브젝트 리깅 수정이 포함된다. 기존 `docs/*.patch`를 다시 적용하지 않는다.

### GPU를 한 번 지정하기

관리자가 허용한 UUID로 `GPU-REPLACE-ME`를 바꾼다. 장치 번호는 재부팅 뒤 바뀔 수 있다.
`configure`는 이 설치의 설정만 생성한다. 등록된 마운트나 GPU가 달라지면 자동으로 다른 디스크나 GPU를 사용하지 않는다.

```bash
python3 server/rebuild.py configure --root "$ROOT" --gpu GPU-REPLACE-ME
```

- 여러 장을 쓰려면 **첫 설정 시** `--gpu GPU-FIRST --gpu GPU-SECOND:2`처럼 나열한다.
  2슬롯은 총 VRAM 81,920 MiB 이상에서만 허용한다. 동시 실행 가능 여부는 작업별 메모리와 다른 작업에 따라 달라진다.
- `~/.config/codex-skill-runtimes/resources.json`이 있으면 기존 공용 정책을 존중한다.
  없을 때만 전용 정책을 만든다. 다른 컴퓨터의 GPU UUID, PCI 버스, 보호 장치 설정을 복사하지 않는다.
- 현재 선택은 설치 폴더에서 `.venv/bin/python poolctl.py show`로 확인한다. 실제 UUID가 나오므로 결과는 개인 기록에만 남긴다.
- 생성 워커는 한 번에 선택한 GPU 하나만 보며, 같은 계정의 GPU 잠금과 Blender 슬롯을 공유한다.
  대사는 물리 GPU를 단독 사용한다. 사용 가능 RAM 64 GiB 이상과 GPU 여유 VRAM 28 GiB 이상이 필요하다.
  여유 VRAM 48 GiB 이상이면 GPU 상주, 미만이면 전문가 레이어 20개를 CPU로 나눈다. 이 수치는 대사 전용이다.

<a id="install"></a>
## 3. 추론 프로그램 설치하기

[버전 목록](../server/locks/)과 [설치 코드](../server/install.py)는 역할별 파이썬 환경을 분리한다.
저장소 루트에서 실행한다. 한 단계에서 실패하면 원인을 확인한 뒤 해당 단계만 실행할 수 있다.

```bash
python3 server/install.py --root "$ROOT" core kimodo gem rig parts adapter blender
```

| 단계 | 설치 위치 | 기준 버전과 용도 |
| --- | --- | --- |
| `core` | `.venv`, `vendor/mv-adapter/deps` | Python 3.12, torch 2.14.1+cu130, ComfyUI와 메시 처리. MV-Adapter 의존성은 별도 경로 |
| `kimodo` | `vendor/kimodo/.venv`, `vendor/motionbricks/ort` | Python 3.11.13, torch 2.7.0+cu128, 로컬 인코더와 MotionCorrection, ONNX Runtime GPU 1.23.2 |
| `gem` | `.gem` | Python 3.12, torch 2.14.1+cu130, GEM-X의 `gem-infer` |
| `rig` | `.rig` | Python 3.11.13, torch 2.7.0+cu128, bpy 4.2.0과 flash-attn. 가중치 전송에는 Kimodo 환경도 사용 |
| `parts` | `vendor/local-parts/.venv` | Python 3.11.13, torch 2.7.0+cu128, GeoSAM2 |
| `adapter`, `blender` | `vendor/mv-adapter`, `vendor/blender` | CPU 투영 라이브러리 `raster.so` 빌드, Blender 4.5.13 배포본의 SHA-256 확인과 압축 해제 |

TRELLIS와 음성 실행 파일은 각각 맞는 CUDA Toolkit으로 빌드한다.
아래 `120`은 기준 Blackwell 장비의 계산 능력 12.0이다. 다른 GPU는 `compute_cap`에 맞춰 설정한다.
기존 장비와 같은 실행 파일을 옮겼다면 아래 빌드를 생략하고 [실행 파일 지문](../server/builds.json),
`ldd` 결과와 실제 작업을 확인한다. 직접 재빌드한 파일은 컴파일러와 장치에 따라 해시가 달라질 수 있다.

```bash
CUDAARCHS=120 CUDA_HOME=/usr/local/cuda-12.8 python3 server/install.py --root "$ROOT" trellis
CUDAARCHS=120 CUDA_HOME=/usr/local/cuda-13.0 python3 server/install.py --root "$ROOT" audio
LD_LIBRARY_PATH="$ROOT/vendor/trellis-mv" ldd "$ROOT/vendor/trellis-mv/trellis-cli"
LD_LIBRARY_PATH="$ROOT/vendor/zonos3-small/lib" ldd "$ROOT/vendor/zonos3-small/audiocpp_cli"
```

단일 이미지와 멀티뷰 TRELLIS는 모두 `vendor/trellis-mv/trellis-cli`를 사용한다.
기존 `trellis`·`trellis-0.8.1` 폴더는 복원할 필요가 없다. `audio.cpp`는 `zonos3_small`
모델을 선택하고 동일 커밋의 모델 사양 JSON을 사용한다. CUDA 라이브러리를 심볼릭 링크로 배치한
경우 해당 Toolkit 경로를 유지한다. [TRELLIS 소스](https://github.com/pwilkin/trellis.cpp)와
[audio.cpp 소스](https://github.com/0xShug0/audio.cpp)에서 지원 플랫폼도 확인할 수 있다.

<a id="models"></a>
## 4. 모델을 내려받거나 백업에서 복원하기

[모델 목록](../server/models.json)에 원격 저장소, 리비전, 원본 파일명, 설치 위치, 바이트 수와
SHA-256이 있다. 모델별 접근 조건과 사용 범위를 확인한다. 특히 Kimodo 텍스트 인코더는
[Meta Llama 3 8B Instruct](https://huggingface.co/meta-llama/Meta-Llama-3-8B-Instruct) 접근 권한이 필요하다.
승인된 계정으로 다운로드 환경에서 인증한다. 토큰은 문서, 명령행 인자, 저장소와 서비스 설정에 넣지 않는다.

| 기능 | `models.py`에 줄 이름 | 실제 사용 방식 |
| --- | --- | --- |
| 텍스트·참조 자세 생성, Kimodo 전환 | `kimodo` | SOMA-RP v1.2, Llama 기반 인코더, MNTP·supervised 어댑터. 외부 인코더 서비스 없이 로컬 실행 |
| 자동 전환 | `motionbricks` | [NVlabs/MotionBricks](https://github.com/NVlabs/MotionBricks/tree/54fc563aeaaf819a753d72cc9fdc6713989cdd43) SOMA ONNX와 리그. 실행 시 Kimodo 코드 환경도 필요 |
| 단일 인물 영상 | `gem` | GEM-X native77, SOMA-X, 별도 YOLOX 검출기 |
| 정면 한 장·여러 방향 이미지 | `trellis`, `pixal` | TRELLIS.2 GGUF 또는 Pixal3D INT8. BiRefNet과 필요한 VAE는 함께 선택 |
| 기본 재질·선택 재질 | `mv-adapter`, `ultratex` | 기본은 정면 우선, 6×1024, 이음새 보정. UltraTex는 명시할 때만 사용 |
| 리깅·지정점 분리 | `rig`, `parts` | SkinTokens·Qwen 토크나이저, GeoSAM2. 자동 형태 분리는 별도 모델 없이 CPU 처리 |
| 로컬 대사 | `speech` | ZONOS3-Small의 Q4_0 백본, refcomp, wave-encoder, zac 네 파일 |
| ComfyUI 기본 노드로 편집하는 07 | `native` | TRELLIS.2 BF16, DINO, VAE, BiRefNet. CLI의 기본 경로와 구별 |

**기존 모델이 있으면** `weights`와 `vendor/mv-adapter/models`를 먼저 복원한다.
`verify`는 네트워크를 사용하지 않는다. `--fast`는 경로와 크기만 확인하므로 최종 검증에는 생략한다.

```bash
python3 server/models.py plan
python3 server/models.py verify all --root "$ROOT" --fast
python3 server/models.py verify all --root "$ROOT"
```

**새로 받을 때**는 다운로드용 가상환경에서 진행한다. 이미 일치하는 파일은 재사용한다.
크기나 SHA-256이 다른 기존 파일은 덮어쓰지 않는다. 원인을 확인하고 필요한 파일을 개인 백업으로 옮긴 뒤 다시 시도한다.

```bash
uv venv --python 3.12 "$ROOT/.download"
uv pip install --python "$ROOT/.download/bin/python" huggingface_hub
"$ROOT/.download/bin/python" server/models.py fetch all --root "$ROOT"
python3 server/models.py verify all --root "$ROOT"
```

모션부터 확인하려면 `all` 대신 `kimodo motionbricks`를 사용한다. `fetch`만으로는 추론 환경이 설치되지 않는다.
전체 서버의 `check`는 모든 기능의 실행 파일을 요구한다. 캐시는 기본적으로 `$ROOT/scratch/downloads`에 둔다.
`--cache`로 별도 디스크를 선택할 수 있다. 설치 후 모델 추론은 오프라인으로 실행된다.

<a id="start"></a>
## 5. 서비스 등록과 ComfyUI 접속

```bash
python3 server/rebuild.py check --root "$ROOT"
python3 server/check_ui.py --root "$ROOT"
systemd-analyze --user verify "$ROOT/comfy-3d.service"
```

`check`는 소스 버전, 파일 배치, GPU·스토리지 설정을 점검한다. `check_ui.py`는 임시 루프백
포트에서 CPU 모드 ComfyUI를 열어 실제 노드 9개, UI 그래프 9개, API 예제 13개와 JavaScript를
확인한 뒤 종료한다. 데이터와 GPU 추론 품질은 6단계에서 확인한다.

최초 설치 시에만 아래를 실행한다. 기존 유닛이 있으면 [이전 절차](#move-data)를 따른다.
`comfy-3d.service` 이름은 워커의 cgroup 검증에 사용되므로 유지한다.

```bash
mkdir -p "$HOME/.config/systemd/user"
UNIT="$HOME/.config/systemd/user/comfy-3d.service"
test ! -e "$UNIT" && test ! -L "$UNIT" &&
  install -m 600 "$ROOT/comfy-3d.service" "$UNIT" &&
  systemctl --user daemon-reload &&
  systemctl --user enable --now comfy-3d.service
systemctl --user status comfy-3d.service --no-pager
python3 tools/install.py
export PATH="$HOME/.local/bin:$PATH"
comfy-bridge --transport direct doctor --json
```

로그아웃 뒤에도 계속 사용할 필요가 있으면 관리자가 해당 사용자에 대해 systemd lingering을
허용했는지 확인한다. 게이트웨이는 `127.0.0.1:8188`, 내부 워커는 `127.0.0.1:18188`부터
슬롯별로 하나씩 사용한다. 포트를 인터넷이나 LAN에 공개하지 않는다. 서비스는 단일 신뢰 사용자용이다.

브라우저가 필요할 때만 작업 PC에서 아래 터널을 열고 창을 유지한다.

```sh
ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:18189:127.0.0.1:8188 my-gpu-alias
```

브라우저에서 `http://127.0.0.1:18189/`를 연다. 터널의 왼쪽 포트는 빈 번호로 바꿀 수 있다.
CLI는 별도의 임시 터널을 자동으로 연다. 브라우저 터널을 닫아도 접수된 작업은 계속된다.

| Comfy3D 메뉴 | 시작 설정 |
| --- | --- |
| 01 Image to GLB | 이미지 한 장, `quality=high`, `texture=auto`. 빠른 확인은 `preview` |
| 02 Text to Motion | 3초, 30단계, 시드 42. [참조 자세와 타이밍 설정](kimodo.ko.md) |
| 03 Video to Motion | 한 사람의 짧은 영상, `static`, 후처리 켬 |
| 04 Rig GLB | 리소스가 내장된 GLB, `auto`, beams 10. 기존 뼈대를 유지하려면 `weights` |
| 05 Prepare Part Views | 1024px 시점 12개. 지정점 분리가 필요할 때만 사용 |
| 06 Segment Parts | 자동 분리는 GLB만 입력. 지정점 방식은 05 ID, 시점, 픽셀 좌표를 입력 |
| 07 TRELLIS.2 Native BF16 | Load Image에서 본인 이미지 선택. ComfyUI 자체 기록과 저장 경로를 사용 |
| 08 Matched Views to GLB | TRELLIS는 정면과 다른 방향 1~3개. Pixal3D는 정면 한 장도 가능 |
| 09 Join Motions | 서로 다른 두 클립은 `align`, 길이 자동은 MotionBricks, 길이·프롬프트 지정은 Kimodo |
| 대사 | 노드 추가 → Comfy3D → ZONOS3-Small. 별도 번호 그래프는 없다. 참고 녹음 업로드와 프로필 재사용은 CLI가 편하다. |

07을 제외한 새 작업은 `request_id`를 비워 두고 실행한다. **Download results**에서
클라이언트가 조회할 작업 ID를 확인한다. [API 그래프](../workflows/3d/)는 자동화용이다.

<a id="verify"></a>
## 6. 설치가 끝났는지 확인하기

1. 두 기기에서 `comfy-bridge version`으로 커밋을 대조하고 `doctor --json`으로 연결을 확인한다.
2. **한 곳에서만** 짧은 작업을 한 번 제출한다. 아래 동작은 Kimodo 환경과 관련 모델을 검증한다.
3. 반환된 `data.id`를 저장하고 두 클라이언트에서 같은 ID를 받는다. `status` 호출 성공과 `data.status=completed`는 별개다.
4. `receipt.json`의 `files`에 기록된 이름, 크기와 SHA-256이 양쪽에서 같은지 확인한다. `info.engine`이 `Kimodo-SOMA-RP-v1.2`인지 확인한다.
5. [기능별 예시](../README.md#workflow-at-a-glance)로 실제 사용할 작업도 한 건씩 확인한다. 메시 재질은 `info.texture.applied`와 경고를 확인한다. 대사는 새 목소리 5테이크, 참고 WAV 또는 프로필 3테이크가 CLI 기본이다. 한 테이크로 시험할 때는 `--takes 1`을 사용한다.

```sh
comfy-bridge kimodo "A person takes two steps forward and stops." --seconds 2 --submit-only
comfy-bridge status JOB_ID --wait 60
comfy-bridge fetch JOB_ID --out ./bridge-check
```

결과는 호출한 컴퓨터의 `bridge-check/JOB_ID/`에 저장된다. 하나의 영수증과 결과 파일을 함께 보관한다.
작업이 없으면 기본 180초 뒤 워커가 GPU를 반납한다. 게이트웨이는 계속 실행되며 상태와 기존 결과는 계속 조회할 수 있다.

<a id="move-data"></a>
## 7. 기존 PC나 서버에서 보존할 데이터

| 보존 대상 | 옮길 범위와 이유 |
| --- | --- |
| 서버 작업 ID와 참조 | `runs/jobs/ID/`와 `runs/output/comfy3d/ID/`를 쌍으로 보존한다. 모션 참조, 메시 ID, 05의 분리 컨텍스트는 서버 기록과 중간 파일도 사용한다. |
| 개인 입력과 브라우저 작업 | 필요한 `runs/input`, `runs/user`, 07의 `runs/output/native-trellis`를 별도 백업한다. 개인 그래프는 새 기본 그래프와 이름이 겹치지 않게 복원한다. |
| 클라이언트 결과와 캐릭터 | 각 프로젝트의 결과 폴더, `receipt.json`, 음성 프로필 전체와 원본 WAV, 대본, 캐릭터와 프로필 경로의 연결을 보관한다. 절대 경로가 바뀌면 호출 프로젝트의 설정도 바꾼다. |
| 로컬 제출 기록 | Windows `%LOCALAPPDATA%\comfy-bridge\journal`, Linux `$XDG_STATE_HOME/comfy-bridge/journal` 또는 `~/.local/state/comfy-bridge/journal`. ID를 아는 경우 다른 클라이언트의 저널 없이도 조회할 수 있다. |
| 개인 설치 자료 | 승인된 모델 두 경로, 재설치할 수 없는 휠과 네이티브 실행 파일, 각 라이선스, 사용한 Git 커밋을 별도 보관한다. SSH 개인키, 인증 토큰, 모델과 영수증은 공유 Git에 넣지 않는다. |

이전 순서는 다음과 같다.

1. 기존 서버에서 새 제출을 멈춘다. 실제 큐와 실행 중인 작업을 확인하고 완료될 때까지 기다린다. 저장하지 않은 브라우저 그래프를 내보낸다.
2. 새 설치는 별도 폴더에서 점검한다. 이전 서버의 `.venv`나 `.private`, GPU 잠금, `runs/pending`, 실행 중 상태를 새 설치에 복사하지 않는다.
3. 전환 시 기존 사용자 서비스를 중지하고 변경 가능한 작업 데이터의 최종 사본을 만든다. 백업 파일 목록과 해시를 비교한다. 새 설치에 필요한 기록과 결과를 쌍으로 복원한다. 소유자와 읽기 권한을 확인한다.
4. 새 서비스에서 기존 ID 한 건을 `status`와 `fetch`로 확인한 뒤 새 작업 한 건을 시험한다. 같은 장비에서 전환할 때는 기존 유닛 파일을 별도 보관하고 새 파일로 교체한 다음 `systemctl --user daemon-reload`와 `systemctl --user start comfy-3d.service`를 실행한다.
5. 실패하면 새 서비스를 중지하고 이전 유닛과 데이터 경로를 복원한 뒤 다시 로드한다. 두 인스턴스가 같은 쓰기 가능한 작업 폴더를 함께 사용하지 않게 한다. 새 설치의 검증이 끝날 때까지 이전 장비와 백업을 유지한다.

<a id="trouble"></a>
## 막혔을 때

| 증상 | 먼저 확인할 것 |
| --- | --- |
| `doctor`에서 서비스 식별 실패 | SSH 별칭, `comfy-bridge config`의 설정 출처, 8188을 점유한 프로세스를 확인한다. 일반 ComfyUI 또는 내부 18188에 연결하면 계약이 다르다. |
| 서비스가 시작되지 않음 | `journalctl --user -u comfy-3d.service -n 80 --no-pager`, 실제 마운트와 서비스 이름, `WorkingDirectory`, `.venv/bin/python`을 확인한다. |
| GPU가 바쁘거나 503 발생 | 다른 프로세스, GPU 허용 목록과 VRAM, `logs/comfy.log`와 `logs/comfy-포트.log`를 확인한다. 보호 정책을 해제하거나 다른 GPU로 몰래 전환하지 않는다. |
| `NODE_INCOMPATIBLE` 또는 위젯이 다름 | `check_ui.py`로 실제 노드와 API를 대조한다. 클라이언트와 서버 커밋을 맞추고 최신 기본 그래프를 새로 연다. |
| 작업이 실패하거나 결과가 없음 | `runs/jobs/ID/status.json`과 `worker.log`를 해당 장비에서 확인한다. 결과를 삭제한 ID는 로컬 영수증만으로 재구성할 수 없다. |
| 제출 중 연결 끊김 | `recent`와 `status ID`로 먼저 조회한다. `submitted=true` 또는 불명확한 상태에서는 자동 재제출하지 않는다. [복구 규약](protocol.md#recovery)을 따른다. |
| 모션은 되는데 특정 기능만 실패 | `server/models.py verify`로 해당 모델을 검사하고 전용 파이썬 환경, `ldd`, FFmpeg와 Node의 서비스 PATH를 확인한다. |

<a id="agent"></a>
## AI에 전달할 작업 지시

> 이 저장소의 AGENTS.md, docs/rebuild.ko.md, server/README.md를 먼저 읽어. 현재 PC가 작업용 클라이언트인지, GPU 서버까지 새로 구축할지 확인해. 기존 서버가 있으면 우선 버전과 수동 상태 조회로 확인하고 중복 설치하지 마. 새 서버라면 별도 경로에 stage와 sources를 실행하고, 디스크 마운트와 관리자가 지정한 GPU UUID를 확인해서 configure해. 설치 스크립트와 잠금 파일을 사용하고 모델은 승인된 원본이나 개인 백업으로 복원해. 모델 SHA-256, 서버 설정, CPU 노드 검사와 실제 생성·다운로드를 각각 검증해. 이전 데이터가 있다면 기존 ID도 조회해. 진행 상태와 미검증 항목을 구분해서 기록하고, 계정 정보와 개인 데이터는 저장소에 넣지 마. 기존 서비스 중단이나 교체는 전환 시점에만 진행해.
