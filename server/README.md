# Comfy3D reference server

[한국어 설치·이전 설명서](../docs/rebuild.ko.md) · [Client setup](../README.md#install-from-a-git-checkout) · [Gateway contract](../docs/protocol.md#gateway-contract) · [Motion guide](../docs/kimodo.ko.md)

Use this directory to build a **new, single-user Linux GPU host**. For a workstation change, install the client, create the SSH alias and reconnect to your existing gateway. Leave the GPU host as it is.

The example implements the nine Comfy3D output nodes, browser integration, loopback gateway, GPU pool, task adapters, receipts and service used by CLI 1.19. The portable template replaces site-specific volumes and hardware grants with local settings. It preserves GPU allow-list checks, filesystem identity checks, one user service cgroup, per-device leases and offline inference. No root services, credentials, job history, model weights or GPU-specific executables are in the checkout. Model and dependency acquisition requires network access or your own approved copies.

## Build a new host

The reference baseline is Ubuntu 24.04 x86-64 with systemd user services and cgroup v2, an NVIDIA driver supporting CUDA 12.8 and 13, a CUDA compiler for each native target, Git, Python 3.12, [uv](https://docs.astral.sh/uv/), Node 22, FFmpeg with Vorbis, GCC/G++, CMake 3.20+, Ninja, Eigen 3, xz and system OpenSSH. Use local filesystems with UUIDs, symlinks, hard links and file locking. The full model set is 124.1 GiB. Allow space for downloads, five environments, builds, jobs and backups as well. Check model access first, especially [Meta Llama 3 8B Instruct](https://huggingface.co/meta-llama/Meta-Llama-3-8B-Instruct). Review the licenses for your use before downloading. The server runs code and loads checkpoints as the service user. Restrict it to trusted operators, inputs and sources.

Use a clean Git checkout. Run these commands from its root as the service user. Choose a **new** installation path with simple ASCII characters outside the checkout. Check where the volumes are mounted before staging. To reuse model storage, append `--weights /absolute/model-root --scratch /absolute/scratch-root` to `stage`. Both directories must already exist. The defaults are separate subdirectories under `$ROOT`. `vendor/mv-adapter/models` is a separate 10 GiB tree.

```bash
export REPO="$(pwd -P)" ROOT="$HOME/comfy3d-v1"
umask 077
python3 server/models.py plan
python3 server/rebuild.py stage --root "$ROOT"
python3 server/rebuild.py sources --root "$ROOT"
nvidia-smi --query-gpu=name,memory.total,uuid --format=csv
```

Use one operator-approved UUID from that output in place of `GPU-REPLACE-ME`. Repeating `--gpu` selects multiple cards. A suffix of `:2` enables two lanes only on cards with at least 81,920 MiB. The default is one. Existing shared resource policies remain authoritative. Verify all three selected paths with `findmnt -T` before recording mount identities.

```bash
for path in "$ROOT" "$ROOT/weights" "$ROOT/scratch"; do findmnt -T "$(realpath "$path")"; done
python3 server/rebuild.py configure --root "$ROOT" --gpu GPU-REPLACE-ME
python3 server/install.py --root "$ROOT" core kimodo gem rig parts adapter blender
```

Build against your card's compute capability and actual CUDA toolkit paths. The reference Blackwell architecture is `120`. An existing host can supply its verified binary directories instead. See [build fingerprints](builds.json) and retain licenses. Keep the CUDA toolkit paths available if the build linked to their libraries. Rebuild in a fresh root after changing compiler or architecture.

```bash
CUDAARCHS=120 CUDA_HOME=/usr/local/cuda-12.8 python3 server/install.py --root "$ROOT" trellis
CUDAARCHS=120 CUDA_HOME=/usr/local/cuda-13.0 python3 server/install.py --root "$ROOT" audio
```

Use a separate download environment and authenticate through your normal Hugging Face configuration when access is required. For a computer move, copy your authorized model trees first and run `verify`. To obtain missing files, choose specific profiles or explicitly request `all`. Downloads use a separate cache and verified, no-replace writes. Check the available space on the cache volume.

```bash
uv venv --python 3.12 "$ROOT/.download"
uv pip install --python "$ROOT/.download/bin/python" huggingface_hub
"$ROOT/.download/bin/python" server/models.py fetch all --root "$ROOT"
python3 server/models.py verify all --root "$ROOT"
python3 server/rebuild.py check --root "$ROOT"
python3 server/check_ui.py --root "$ROOT"
```

The CPU check uses a private, temporary ComfyUI process, requests the actual node schemas, checks UI and API graphs and verifies the web extension. It submits no jobs. Check `logs/ui-check.log` on failure. The full GPU test is separate.

## Start and validate

Reserve gateway port 8188 and internal ports starting at 18188 on loopback. Use the exact unit name below. The service checks its cgroup before supervising children. Inspect any existing unit before proceeding. This example refuses to replace the user's unit file.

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

Expect `ok=true`, `data.service=Comfy3D` and possibly `data.backend=false` while asleep. Configure the per-user CLI file on each client. Run one authorized short job, retain `data.id`, fetch from both clients and compare the hashes. [Release checklist](../docs/protocol.md#release-checklist). For UI access use `ssh -NT -o ExitOnForwardFailure=yes -L 127.0.0.1:18189:127.0.0.1:8188 my-gpu-alias` and open `http://127.0.0.1:18189/`. The gateway has no multi-user authentication. Keep it on loopback.

## Files to maintain

| File | Purpose |
| --- | --- |
| [runtime](runtime/) | Portable first-party service and workers. The bundled meshoptimizer module has an [MIT notice](runtime/meshopt-LICENSE.md). |
| [sources.json](sources.json), [rig.patch](patches/rig.patch) | Exact Git revisions and the full SkinTokens integration patch, including local RPC and multi-object rigging. |
| [locks](locks/), [install.py](install.py) | Version snapshots for five Python environments and two isolated dependency directories, plus native build recipes. The locks record package versions. Preserve approved wheels for offline restores. |
| [models.json](models.json), [models.py](models.py) | Model origin, revision, remote path, installed path, byte count, SHA-256, inventory, fetch and verification. MotionBricks uses GitHub LFS. GEM-X also needs the detector in the listed OpenMMLab archive. |
| [rebuild.py](rebuild.py), [check_ui.py](check_ui.py) | Fresh staging and read-only checks. Run them from the checkout. Run the service from the staged installation. |

For updates, stage a second installation and test it before switching. Keep a private backup of the old unit, data and program revision. Drain the queue and stop the old service before switching or copying mutable state. Reuse the old installation for rollback. Never run two services on the same ports or writable job tree. Do not apply the older incremental patches in `docs/` to this runtime.
