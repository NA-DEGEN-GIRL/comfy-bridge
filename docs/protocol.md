# Protocol and recovery

## Triangle targets

Starting with CLI 1.3.0, the [quality presets](../README.md#choose-mesh-quality)
provide defaults for the prompt. The CLI resolves each setting independently
in descending priority order, from an explicit flag to a preset value to the
ordinary command default. Flag order has no effect. The prompt includes the
preset name whenever supplied. Without a preset or an explicit target the
worker chooses the triangle count.

| Flags for `trellis` | Resolved mesh settings in `Comfy3D_trellis` |
| --- | --- |
| `--quality high` | `"quality": "high", "faces": 120000, "resolution": 1024, "atlas": 2048` |
| `--quality high --faces 6000` | `"quality": "high", "faces": 6000, "resolution": 1024, "atlas": 2048` |
| `--quality max --resolution 512` | `"quality": "max", "faces": 300000, "resolution": 512, "atlas": 4096` |
| `--faces 6000` | `"faces": 6000, "resolution": 512, "atlas": 1024` |
| None | `"resolution": 512, "atlas": 1024` |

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
reports `NODE_INCOMPATIBLE` on unsupported workers. A worker that supports
only numeric targets can still accept `--faces`. The worker's `default`
choice is internal. Omit `--quality` to leave the preset unset.
Older workers may advertise both fields but reject a count that differs
from the preset. Update the worker before using such combinations.
The CLI never retries a rejected prompt by silently dropping the preset.

The worker applies the target before UV mapping. Single-image TRELLIS.2
requests with an explicit target use a build supporting native `--faces`.
The default path keeps its original executable. A change of build can
affect the result even with the same seed.

For workers exposing `info.face_budget`, `target` is the requested or default
triangle count, `actual` is the measured count after cleanup, and `explicit`
records whether the client supplied a target. `info.mesh.triangles` also
reports the measured count on older workers. Workers that retain the
preset record its name in `info.options.quality`. A custom count by itself
does not identify a preset. When present, `info.workflow_version` is a
version string and `info.warnings` is a list of strings. Fetch keeps
the full worker receipt, including these fields.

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
uses the supplied alpha directly. Compare `info.conditioning.views.front.sha256`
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
| `true` | The gateway accepted the task and waiting or fetching failed. Recover with `fetch` and the returned ID. The CLI disables submission retries. |
| Absent | No such assurance. For `SUBMISSION_UNKNOWN` or `JOB_EXISTS`, query the ID before considering another submission. Never default a missing field to `false`. |

Passive commands such as `status` and `fetch` omit this flag. A parser error
before a task is identified also omits it.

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

The eight API graphs use the task names and inputs in the local catalog. Optional images are uploaded separately. The reservation and job ID are shared by all inputs in one graph. Uploaded file names are local to the gateway. The receipt can include source digests and view names, operator-supplied prompts, options, parent job IDs and timing data. Keep these files private.

- Multiview calls use the named view inputs. A matching worker returns a GLB, preview images and a mesh report. Edge counts are per mesh node after exact position welding. Inspect textures as well as topology and silhouette.
- For `segment --split`, map each name to `info.parts[name].filename` and its face count. Pass that name and the segmentation job ID to a later `views` or `rig` command. A name is never interpreted as a path. Weights-only rigging needs a compatible skinned mesh or a previous rig result.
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
