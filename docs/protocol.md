# Protocol and recovery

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

`retryable` applies to the current operation. After a task is accepted, a wait or download failure sets `data.submitted` to true, keeps the ID and disables replay of the task. Use `fetch` with that ID. `--timeout` limits polling for job completion, including a zero-second one-shot check. It defaults to 120 seconds for task commands and 3600 for fetch. Connection setup, GPU wait and file transfer have separate timeouts. `--gpu-wait` retries a busy preparation request before submission. It defaults to zero.

## Gateway contract

A compatible deployment needs a loopback HTTP gateway, durable job storage and the output nodes listed in the [workflow examples](../workflows/3d/). The [test server](../tests/test_bridge.py) supplies example responses for integration tests. It keeps one synthetic job in memory and has no GPU worker.

An idle gateway can answer `GET /api/comfy3d/health` with the following JSON. The client adds its own envelope and transport fields when printing the result of `doctor`.

```json
{"service":"Comfy3D","backend":false,"idle_seconds":180}
```

Health, job lookup and artifact reads must work without starting the worker. The client signals explicit preparation with `X-Comfy3D-Wake: 1` on `GET /api/system_stats`. Use the client-generated `request_id` as the durable job ID and return a separate `prompt_id` from `POST /api/prompt`. Store a completed job with `id`, `task`, `status` and a `files` array. Each file requires a plain `filename`, `type` equal to `output`, `subfolder` equal to `comfy3d/ID`, its byte count in `bytes` and its SHA-256 in `sha256`. See [receipt validation](../comfy_bridge/artifacts.py) for the full checks.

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
