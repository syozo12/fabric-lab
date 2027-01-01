# fabric-lab

## CCEMS web dashboard

The Flask dashboard serves the police ingestion and forensic verification UI on
port 5000. It uses the existing Fabric CLI client in
`experiments/02_fabric_client.py` and writes video segments under
`offchain_storage/<evidence_id>/`.

Requirements: Python dependencies from `requirements.txt`, FFmpeg (including
the `libx264` encoder), `ffprobe`, and the existing Fabric network/CLI
configuration expected by the experiments client.

Direct multipart video uploads are streamed by Flask/Werkzeug to a temporary
file and the dashboard allows up to 250 MiB per request by default. Set
`MAX_UPLOAD_SIZE_BYTES` to change this limit. A Codespaces ingress or another
reverse proxy may impose a lower request-size limit; configure that ingress
accordingly (for example, Nginx `client_max_body_size`) if large uploads still
receive HTTP 413 before reaching Flask.

Run from the repository root:

```sh
pip install -r requirements.txt
flask --app app run --host 0.0.0.0 --port 5000
```

Or run `python app.py`. Evidence IDs may contain letters, numbers, underscores,
and hyphens; each ID must be unique for a new upload. The forensic custody
events require the existing chaincode lifecycle state to be
`RECEIVED_BY_FORENSICS` before a verification outcome can be sealed.

Direct upload invokes `RegisterEvidence` on `evidence-channel` / `evidence`
with the uploaded `evidence_id` and waits for peer commit events. Reads use
`GetEvidence` on the same channel and chaincode. The Blockchain Records and
Chain of Custody pages query locally stored evidence IDs because the current
chaincode does not provide a global query for ledger-only IDs. Local records
whose key is absent are displayed as `NOT_ANCHORED / PENDING`; peer, endorsement,
and connection failures remain visible as ledger errors.
Pending local records have a **Retry anchoring** action that rebuilds their
manifest from on-disk segments, recomputes each segment hash, and submits
`RegisterEvidence` with commit confirmation. The Source SHA-256 column uses the
Fabric value first, then a valid local manifest hash or stored source-file hash;
local fallbacks are labeled. If neither source is available, the UI shows
`MISSING / PENDING` rather than inventing a source hash from segment hashes;
re-anchoring can still register the verified segment hashes without that field.

To check a specific ID in the Evidence Details page, compare its `REGISTERED ON
evidence-channel` or `NOT_ANCHORED / PENDING` ledger status:

```sh
curl -sS "http://127.0.0.1:5000/evidence/<evidence_id>?u=officer1" \
  | grep -E "REGISTERED ON evidence-channel|NOT_ANCHORED / PENDING|STATUS UNAVAILABLE"
```

Uploads store `duration_sec`, a formatted start/end time window, and per-segment
timings in both the Fabric evidence record and the local `manifest.json`.
Duration is read with `ffprobe`; when source duration metadata is unavailable,
the ingest probes generated segments, then falls back to a clearly marked
segment-count estimate. Older local records are probed from their stored
segments when no manifest exists.

Verify direct video intake and server-generated Evidence IDs with:

```sh
.venv/bin/python -m unittest tests.test_app.DashboardRoutesTest.test_direct_video_upload_generates_valid_evidence_id tests.test_app.DashboardRoutesTest.test_upload_limit_allows_68_92_mb_video
```

The multipart test exercises `/evidence/upload/process`, checks for a successful
response (not HTTP 413), and verifies the returned ID and stored path use the
allowed Evidence ID format.
