# comfy-bridge

Run 3D and motion jobs from a terminal or an agent. Both hosts use the same commands. A workstation uses a short-lived OpenSSH tunnel. The machine running the gateway connects to its own loopback interface. The only runtime dependencies are Python 3.11+ and, for SSH mode, the system OpenSSH client.

**For live jobs you need a compatible Comfy3D gateway and matching ComfyUI output nodes.** This repository provides the client, API examples and tests. It does not install the gateway, nodes or models. A stock ComfyUI port will fail the identity check.

Use this project if you want an agent to submit a job on one computer, recover it by ID from another and verify every downloaded file. For an existing ComfyUI deployment, start with the [gateway contract](docs/protocol.md#gateway-contract) and [API graphs](workflows/3d/). The [loopback test server](tests/test_bridge.py) shows how to exercise the client without a live worker.

## Try it without a GPU

From the checkout, use Python 3.11 or later (`python3` on Linux).

```sh
python -m comfy_bridge capabilities --json
python -m unittest discover -s tests -v
```

The first command prints the six local task schemas. The tests exercise submission, recovery and file verification on synthetic data. These commands need no SSH configuration, model files or running ComfyUI instance.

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
comfy-bridge status JOB_ID
comfy-bridge fetch JOB_ID --out ./assets
comfy-bridge kimodo "A person walks forward at a relaxed pace." --seconds 2 --out ./assets
comfy-bridge gemx walk.mp4 --camera static --postprocess --submit-only
comfy-bridge rig mesh.glb --submit-only
comfy-bridge views mesh.glb --submit-only
comfy-bridge segment VIEWS_ID --view 0 --parts points.json --submit-only
```

Use the actual 32-character lowercase ID in place of `JOB_ID` or `VIEWS_ID`. Every input is read on the calling computer. Fetch writes into `OUT/ID/` on that computer. Completed TRELLIS.2 or segment IDs can replace GLB paths for `rig` and `views`. The same ID works on both clients connected to the same gateway. Windows uses a no-replace rename for downloads. On Linux use a filesystem with hard-link support, such as ext4.

| Command | Model or step | Result |
| --- | --- | --- |
| `trellis` | TRELLIS.2 from PNG, JPEG or WebP | Textured GLB |
| `kimodo` | Kimodo from a motion description | BVH, NPZ and JSON |
| `gemx` | GEM-X from a single-person video | NPZ, JSON and PT |
| `rig` | SkinTokens from a mesh | Skinned GLB |
| `views` | GeoSAM2 preparation | Twelve 1024 × 1024 views |
| `segment` | GeoSAM2 with a views ID and point prompts | Segmented GLB and masks |

Pick points on the selected view. Supply 1–32 named parts in a UTF-8 JSON array, each with 1–64 positive pixels and up to 64 optional negatives. Pixel coordinates range from 0 to 1023.

```json
[{"name":"handle","positive_points":[[500,510]],"negative_points":[[100,100]]}]
```

The command catalog is offline. Only task submission wakes a sleeping backend. The gateway owns GPU selection, locking and idle shutdown. Change hardware using the existing server administration tools when idle. The bridge never chooses another GPU on a busy response.

Read the [agent instructions](AGENTS.md) and [protocol and recovery guide](docs/protocol.md) before integrating a skill. The [API graph examples](workflows/3d/) document the six worker nodes. The separate native TRELLIS graph is a manual ComfyUI API example with its own model requirements and no bridge job receipt. Replace its placeholder input with an uploaded image name.

## Development

```sh
python -m unittest discover -s tests -v
```

Tests use synthetic data and a loopback HTTP stub. They do not require a GPU. For a live check, compare passive doctor responses on both machines, submit one small job, fetch on both, and compare the SHA-256 values with each other and with the receipt. Repeat in the other direction. See [the release checklist](docs/protocol.md#release-checklist).

Only the reusable client, documentation, tests and sanitized examples belong in Git. Keep credentials, site deployment files, storage and GPU policies, request journals, assets and results outside the checkout. A local `.private/` directory is explicitly ignored. The client never reads it automatically.
