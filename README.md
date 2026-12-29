# fabric-lab

## CCEMS web dashboard

The Flask dashboard serves the police ingestion and forensic verification UI on
port 5000. It uses the existing Fabric CLI client in
`experiments/02_fabric_client.py` and writes video segments under
`offchain_storage/<evidence_id>/`.

Requirements: Python dependencies from `requirements.txt`, FFmpeg (including
the `libx264` encoder), and the existing Fabric network/CLI configuration
expected by the experiments client.

Run from the repository root:

```sh
pip install -r requirements.txt
flask --app app run --host 0.0.0.0 --port 5000
```

Or run `python app.py`. Evidence IDs may contain letters, numbers, underscores,
and hyphens; each ID must be unique for a new upload. The forensic custody
events require the existing chaincode lifecycle state to be
`RECEIVED_BY_FORENSICS` before a verification outcome can be sealed.
