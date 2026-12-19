# Using comfy-bridge from an agent

Call `comfy-bridge` on PATH from the project that owns the input files. Both client platforms expose the same commands. Each response is one JSON object by default. Use `--help` only for human-readable help.

1. Inspect `comfy-bridge capabilities --json` for task names, positional inputs, flags, defaults and bounds. This catalog is local.
2. Use `comfy-bridge doctor --json` to check the configured gateway. A sleeping backend is healthy. Do not start a tunnel yourself or change GPU settings.
3. Prefer `--submit-only` for long work. Store `data.id` with the caller's task state. To correlate a request across a crash, generate a unique 32-character lowercase hexadecimal ID in advance and pass it with `--request-id`.
4. Use `comfy-bridge status ID` to inspect `data.status`. A successful status query can report a failed job. Poll every few seconds at most. `comfy-bridge fetch ID --out DIR` waits and downloads. A second client can fetch by ID even without a local journal.
5. Read `data.folder` and `data.files` after a successful fetch. Keep `receipt.json`. Pass the verified local GLB or BVH to the caller's Blender workflow. Review geometry, rigging, coordinate conventions and animation before treating an asset as final.
6. If a submission response is lost, check `comfy-bridge recent` on the submitting client and query the ID. Never automatically submit a second job after an uncertain response. On a wait timeout or download error, recover with the same ID. See [recovery](docs/protocol.md).

Uploads use paths on the calling machine. Results are saved on the machine that runs fetch. Use absolute paths when working directories may change. Store run state privately outside the checkout. Do not forward private config or SSH diagnostics to another model.

## Maintaining the client

Run `python -m unittest discover -s tests -v` with Python 3.11 or newer. Keep the task catalog and API examples consistent. Preserve the single-object JSON interface, explicit transport selection, no-wake reads, no automatic POST replay and verified no-clobber downloads. Only run live tests against an authorized gateway. Publish no host settings, user-specific paths, tokens, model weights, logs or receipts. The installed CLI runs a committed snapshot. Reinstall with `python tools/install.py` after updating the checkout.
