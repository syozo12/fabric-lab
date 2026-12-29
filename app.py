"""Flask dashboard for registering and verifying Fabric evidence."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
)
from werkzeug.datastructures import FileStorage


ROOT = Path(__file__).resolve().parent
CLIENT_PATH = ROOT / "experiments" / "02_fabric_client.py"
STORAGE_ROOT = ROOT / "offchain_storage"
EVIDENCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
SEGMENT_PATTERN = re.compile(r"^S([1-9][0-9]*)\.mp4$")
SEGMENT_SECONDS = 10
FFMPEG_TIMEOUT_SECONDS = int(os.environ.get("FFMPEG_TIMEOUT_SECONDS", "3600"))


def _load_fabric_module() -> Any:
    spec = importlib.util.spec_from_file_location("ccems_fabric_client", CLIENT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load Fabric client module at {CLIENT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fabric_module = _load_fabric_module()
FabricClientError = fabric_module.FabricClientError
org1_client: Any | None = None
org2_client: Any | None = None
fabric_client_errors: dict[str, str] = {}

for msp_id, variable in (("Org1MSP", "org1_client"), ("Org2MSP", "org2_client")):
    try:
        client = fabric_module.FabricClient(msp_id=msp_id)
    except FabricClientError as error:
        fabric_client_errors[msp_id] = str(error)
    else:
        if variable == "org1_client":
            org1_client = client
        else:
            org2_client = client


app = Flask(__name__)
app.json.sort_keys = False
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "ccems-local-development")


def _json_error(message: str, status_code: int, **details: Any):
    return jsonify({"ok": False, "error": message, **details}), status_code


def _validate_evidence_id(evidence_id: str | None) -> str:
    if evidence_id is None or not EVIDENCE_ID_PATTERN.fullmatch(evidence_id):
        raise ValueError(
            "evidence_id must be 1-128 characters using letters, numbers, "
            "underscores, or hyphens, and start with a letter or number"
        )
    return evidence_id


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_handle:
        for chunk in iter(lambda: file_handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _segment_video(source: Path, output_directory: Path) -> list[Path]:
    ffmpeg = os.environ.get("FFMPEG", "ffmpeg")
    output_pattern = output_directory / "S%d.mp4"
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-force_key_frames",
        "expr:gte(t,n_forced*10)",
        "-c:a",
        "aac",
        "-f",
        "segment",
        "-segment_time",
        str(SEGMENT_SECONDS),
        "-segment_start_number",
        "1",
        "-reset_timestamps",
        "1",
        str(output_pattern),
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as error:
        raise RuntimeError(f"FFmpeg executable not found: {ffmpeg}") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"FFmpeg exceeded its {FFMPEG_TIMEOUT_SECONDS}-second timeout"
        ) from error

    if result.returncode != 0:
        message = result.stderr.strip() or f"FFmpeg exited with status {result.returncode}"
        raise RuntimeError(message)

    segments = [
        path
        for path in output_directory.iterdir()
        if SEGMENT_PATTERN.fullmatch(path.name)
    ]
    segments.sort(key=lambda path: int(path.stem[1:]))
    if not segments:
        raise RuntimeError("FFmpeg completed but did not produce any video segments")
    return segments


def _save_upload(upload: FileStorage | None, target: Path) -> None:
    if upload is not None:
        upload.save(target)
        return
    with target.open("wb") as target_file:
        shutil.copyfileobj(request.stream, target_file)


def _available_client(msp_id: str) -> Any:
    client = org1_client if msp_id == "Org1MSP" else org2_client
    if client is None:
        raise RuntimeError(
            fabric_client_errors.get(
                msp_id, f"Fabric client for {msp_id} is unavailable"
            )
        )
    return client


def _segment_number(segment_id: str) -> int:
    match = re.fullmatch(r"S([1-9][0-9]*)", segment_id)
    return int(match.group(1)) if match else sys.maxsize


def _current_user():
    username = request.args.get("u") or request.args.get("username")
    role_map = {
        "officer1": "police",
        "forensic1": "forensic",
        "court1": "court",
        "admin1": "admin",
        "auditor1": "admin",
    }
    if not username:
        return None
    role = role_map.get(username, "police")
    names = {
        "police": "Police Investigator",
        "forensic": "Forensic Examiner",
        "court": "Court Reviewer",
        "admin": "System Administrator",
    }
    return {
        "username": username,
        "role": role,
        "name": names[role],
    }


def _template_context(**values: Any):
    context: dict[str, Any] = {
        "current_user": _current_user(),
        "stats": {
            "total_evidence": 0,
            "total_segments": 0,
            "verified_count": 0,
            "ledger_height": 0,
        },
        "evidence_list": [],
        "recordings": [],
        "events": [],
        "blocks": [],
        "integrity": {"valid": True, "total_blocks": 0},
        "users": [],
        "ledger_stats": {"height": 0},
        "reports": [],
        "selected_evidence_id": None,
    }

    evidence_list = _local_evidence_list()
    context["evidence_list"] = evidence_list
    context["stats"]["total_evidence"] = len(evidence_list)
    context["stats"]["total_segments"] = sum(
        evidence["segment_count"] for evidence in evidence_list
    )
    context.update(values)
    return context


def _local_evidence_list() -> list[dict[str, Any]]:
    evidence_list: list[dict[str, Any]] = []
    if not STORAGE_ROOT.is_dir():
        return evidence_list

    for evidence_directory in sorted(STORAGE_ROOT.iterdir(), key=lambda path: path.name):
        if not evidence_directory.is_dir():
            continue
        segment_paths = sorted(
            (
                path
                for path in evidence_directory.iterdir()
                if path.is_file() and SEGMENT_PATTERN.fullmatch(path.name)
            ),
            key=lambda path: int(path.stem[1:]),
        )
        modified = datetime.fromtimestamp(
            evidence_directory.stat().st_mtime, tz=timezone.utc
        ).isoformat()
        evidence_list.append(
            {
                "evidence_id": evidence_directory.name,
                "source_type": "upload",
                "ccs_id": None,
                "location": "Local evidence ingest",
                "start_time": "00:00:00",
                "end_time": "N/A",
                "duration": len(segment_paths) * SEGMENT_SECONDS,
                "segment_count": len(segment_paths),
                "integrity_status": "UNVERIFIED",
                "block_height": None,
                "created_at": modified,
                "creator_name": "Police Investigator",
                "creator_role": "police",
            }
        )
    return evidence_list


def _evidence_detail(evidence_id: str) -> dict[str, Any]:
    evidence_directory = STORAGE_ROOT / evidence_id
    segment_paths = []
    if evidence_directory.is_dir():
        segment_paths = sorted(
            (
                path
                for path in evidence_directory.iterdir()
                if path.is_file() and SEGMENT_PATTERN.fullmatch(path.name)
            ),
            key=lambda path: int(path.stem[1:]),
        )

    modified = (
        datetime.fromtimestamp(
            evidence_directory.stat().st_mtime, tz=timezone.utc
        ).isoformat()
        if evidence_directory.is_dir()
        else datetime.now(timezone.utc).isoformat()
    )
    evidence = {
        "evidence_id": evidence_id,
        "source_type": "upload",
        "ccs_id": None,
        "location": "Local evidence ingest",
        "start_time": "00:00:00",
        "end_time": "N/A",
        "duration": len(segment_paths) * SEGMENT_SECONDS,
        "segment_count": len(segment_paths),
        "integrity_status": "UNVERIFIED",
        "block_height": None,
        "created_at": modified,
        "creator_name": "Police Investigator",
        "creator_role": "police",
    }
    segments = []
    for number, path in enumerate(segment_paths, start=1):
        segments.append(
            {
                "segment_id": f"S{number}",
                "segment_label": f"S{number:03d}",
                "segment_number": number,
                "start_time": (number - 1) * SEGMENT_SECONDS,
                "end_time": number * SEGMENT_SECONDS,
                "duration": SEGMENT_SECONDS,
                "sha256_hash": _sha256_file(path),
                "file_name": path.name,
                "verification_status": "REGISTERED",
            }
        )
    ledger_record = {
        "block_height": None,
        "tx_id": "",
        "block_hash": "",
        "previous_hash": "",
        "timestamp": "",
    }
    return {
        "evidence": evidence,
        "segments": segments,
        "ledger_record": ledger_record,
    }


@app.get("/static/css/styles.css")
def legacy_styles():
    return send_from_directory(app.static_folder, "styles.css")


@app.get("/")
def index():
    return render_template("login.html", **_template_context())


@app.get("/login")
def login():
    return render_template("login.html", **_template_context())


@app.get("/logout")
def logout():
    return redirect("/login")


@app.get("/dashboard")
def dashboard():
    return render_template("dashboard.html", **_template_context())


@app.get("/evidence")
def evidence_list():
    return render_template("evidence_list.html", **_template_context())


@app.get("/evidence/upload")
def evidence_upload():
    return render_template("evidence_upload.html", **_template_context())


@app.get("/evidence/<evidence_id>")
def evidence_detail(evidence_id: str):
    context = _evidence_detail(evidence_id)
    context.update(_template_context(**context))
    context["latest_verification"] = {
        "remarks": "",
        "tampered_segments": [],
    }
    return render_template("evidence_detail.html", **context)


@app.get("/evidence/<evidence_id>/verify")
def evidence_verify(evidence_id: str):
    context = _evidence_detail(evidence_id)
    context.update(
        _template_context(
            result="NOT_VERIFIED",
            ledger_record=context["ledger_record"],
            comparison=[],
            tampered_count=0,
            tampered_segments=[],
            verification_time="",
            verification_id="",
            examiner=_current_user() or {
                "name": "Forensic Examiner",
                "role": "forensic",
            },
        )
    )
    return render_template("verify.html", **context)


@app.post("/evidence/<evidence_id>/verify")
def evidence_verify_post(evidence_id: str):
    return redirect(f"/verify/{evidence_id}")


@app.post("/evidence/upload/process")
@app.post("/evidence/process")
def evidence_upload_process():
    return police_upload()


@app.post("/evidence/<evidence_id>/custody")
def evidence_custody_post(evidence_id: str):
    return redirect(f"/custody?evidence_id={evidence_id}")


@app.post("/evidence-analysis")
def evidence_analysis_post():
    return redirect("/evidence-analysis")


@app.get("/stream/evidence/<evidence_id>")
def stream_evidence(evidence_id: str):
    evidence_directory = STORAGE_ROOT / evidence_id
    if evidence_directory.is_dir():
        segment_paths = sorted(
            (
                path
                for path in evidence_directory.iterdir()
                if path.is_file() and SEGMENT_PATTERN.fullmatch(path.name)
            ),
            key=lambda path: int(path.stem[1:]),
        )
        if segment_paths:
            return send_from_directory(
                evidence_directory,
                segment_paths[0].name,
                mimetype="video/mp4",
                conditional=True,
            )
    return _json_error("Evidence stream is not available", 404)


@app.get("/stream/segment/<segment_id>")
def stream_segment(segment_id: str):
    if not re.fullmatch(r"S[1-9][0-9]*", segment_id):
        return _json_error("Invalid segment ID", 400)
    if STORAGE_ROOT.is_dir():
        for evidence_directory in STORAGE_ROOT.iterdir():
            segment_path = evidence_directory / f"{segment_id}.mp4"
            if evidence_directory.is_dir() and segment_path.is_file():
                return send_from_directory(
                    evidence_directory,
                    segment_path.name,
                    mimetype="video/mp4",
                    conditional=True,
                )
    return _json_error("Segment stream is not available", 404)


@app.route("/verify", methods=["GET"])
@app.route("/verify/<evidence_id>", methods=["GET"])
def verify(evidence_id: str | None = None):
    evidence_id = evidence_id or request.args.get("evidence_id") or ""
    context = _evidence_detail(evidence_id) if evidence_id else {
        "evidence": {"evidence_id": ""},
        "segments": [],
        "ledger_record": {
            "block_height": None,
            "tx_id": "",
            "block_hash": "",
            "previous_hash": "",
            "timestamp": "",
        },
    }
    context.update(
        _template_context(
            result="NOT_VERIFIED",
            ledger_record=context["ledger_record"],
            comparison=[],
            tampered_count=0,
            tampered_segments=[],
            verification_time="",
            verification_id="",
            examiner=_current_user()
            or {"name": "Forensic Examiner", "role": "forensic"},
        )
    )
    return render_template("verify.html", **context)


@app.get("/custody")
@app.get("/evidence/<evidence_id>/custody")
def custody(evidence_id: str | None = None):
    if evidence_id:
        detail = _evidence_detail(evidence_id)
        context = _template_context(
            evidence=detail["evidence"],
            ledger_record=detail["ledger_record"],
            events=[],
        )
    else:
        context = _template_context(evidence=None, events=[], ledger_record={})
    return render_template("custody.html", **context)


@app.get("/blockchain/records")
def blockchain_records():
    return render_template(
        "blockchain_records.html",
        **_template_context(
            blocks=[],
            integrity={"valid": True, "total_blocks": 0},
        ),
    )


@app.get("/ccs/recordings")
def ccs_recordings():
    return render_template(
        "ccs_recordings.html",
        **_template_context(recordings=[]),
    )


@app.get("/reports")
def reports_list():
    return render_template("reports_list.html", **_template_context(reports=[]))


@app.get("/reports/<report_id>")
def report_detail(report_id: str):
    context = _template_context(
        report={
            "report_id": report_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "verification_result": "UNVERIFIED",
            "findings": "No forensic findings have been recorded.",
        },
        evidence={
            "evidence_id": "",
            "integrity_status": "UNVERIFIED",
            "source_type": "upload",
            "ccs_id": None,
            "location": "External Ingest",
            "start_time": "00:00:00",
            "end_time": "N/A",
            "duration": 0,
            "storage_path": "",
        },
        verification={"verification_result": "UNVERIFIED"},
        comparison=[],
        custody_events=[],
        segments=[],
        ledger_record={
            "block_height": None,
            "tx_id": "",
            "block_hash": "",
            "previous_hash": "",
            "timestamp": "",
        },
        examiner=_current_user()
        or {"name": "Forensic Examiner", "role": "forensic"},
    )
    return render_template("report_detail.html", **context)


@app.get("/evidence/<evidence_id>/report")
def evidence_report(evidence_id: str):
    detail = _evidence_detail(evidence_id)
    detail["evidence"]["storage_path"] = str(STORAGE_ROOT / evidence_id)
    ledger_record = detail["ledger_record"]
    context = _template_context(
        report={
            "report_id": "",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "verification_result": "UNVERIFIED",
            "findings": "No forensic findings have been recorded.",
        },
        evidence=detail["evidence"],
        verification={"verification_result": "UNVERIFIED"},
        comparison=[],
        custody_events=[],
        segments=detail["segments"],
        ledger_record=ledger_record,
        examiner=_current_user()
        or {"name": "Forensic Examiner", "role": "forensic"},
    )
    return render_template("report_detail.html", **context)


@app.get("/evidence-transfer")
def evidence_transfer():
    return render_template(
        "evidence_transfer.html",
        **_template_context(evidence_list=_local_evidence_list()),
    )


@app.get("/evidence-analysis")
def evidence_analysis():
    return render_template(
        "evidence_analysis.html",
        **_template_context(
            evidence_list=_local_evidence_list(),
            selected_evidence_id=None,
        ),
    )


@app.get("/access-control")
def access_control():
    return render_template("access_control.html", **_template_context())


@app.get("/admin")
def admin():
    return render_template(
        "admin.html",
        **_template_context(
            users=[],
            recordings=[],
            ledger_stats={"height": 0},
        ),
    )


@app.get("/audit-log")
def audit_log():
    return render_template(
        "audit_log.html",
        **_template_context(events=[], filter_evidence_id=""),
    )


@app.post("/api/auth/login")
def auth_login():
    username = (
        request.values.get("username")
        or request.args.get("u")
        or ""
    )
    if request.is_json:
        payload = request.get_json(silent=True) or {}
        username = payload.get("username") or username
    return redirect(f"/dashboard?u={username}") if username else redirect("/login")


@app.post("/api/police/upload")
def police_upload():
    upload = (
        request.files.get("video")
        or request.files.get("file")
        or request.files.get("video_file")
    )
    evidence_id_value = (
        request.form.get("evidence_id")
        if request.mimetype == "multipart/form-data"
        else request.args.get("evidence_id") or request.headers.get("X-Evidence-ID")
    )
    try:
        evidence_id = _validate_evidence_id(evidence_id_value)
    except ValueError as error:
        return _json_error(str(error), 400)

    evidence_directory = STORAGE_ROOT / evidence_id
    if evidence_directory.exists():
        return _json_error(
            f"Local evidence storage for {evidence_id} already exists",
            409,
            evidence_id=evidence_id,
        )
    try:
        client = _available_client("Org1MSP")
    except RuntimeError as error:
        return _json_error(str(error), 503)

    if request.mimetype == "multipart/form-data" and upload is None:
        return _json_error("A video file is required", 400)
    if upload is not None and not upload.filename:
        return _json_error("The uploaded video must have a filename", 400)
    suffix = Path(upload.filename).suffix if upload and upload.filename else ".mp4"
    try:
        evidence_directory.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        return _json_error(
            f"Local evidence storage for {evidence_id} already exists",
            409,
            evidence_id=evidence_id,
        )
    except OSError as error:
        return _json_error(f"Could not create local evidence storage: {error}", 500)

    try:
        with tempfile.TemporaryDirectory(prefix=".work-", dir=evidence_directory) as work_dir:
            work_directory = Path(work_dir)
            source = work_directory / f"source{suffix}"
            _save_upload(upload, source)
            if source.stat().st_size == 0:
                raise ValueError("The uploaded video is empty")
            source_hash = _sha256_file(source)
            generated_segments = _segment_video(source, work_directory)
            segments = []
            for number, segment_path in enumerate(generated_segments, start=1):
                final_path = evidence_directory / segment_path.name
                segment_path.replace(final_path)
                segments.append(
                    {
                        "segment_id": f"S{number}",
                        "segment_number": number,
                        "sha256_hash": _sha256_file(final_path),
                        "start_time": (number - 1) * SEGMENT_SECONDS,
                        "duration": SEGMENT_SECONDS,
                    }
                )
    except (OSError, RuntimeError, ValueError) as error:
        try:
            shutil.rmtree(evidence_directory)
        except OSError as cleanup_error:
            return _json_error(
                f"Could not process video: {error}; cleanup also failed: {cleanup_error}",
                500,
            )
        return _json_error(f"Could not process video: {error}", 422)

    payload = {
        "evidence_id": evidence_id,
        "created_by": "police-dashboard",
        "source_sha256": source_hash,
        "source_metadata": {
            "file_name": Path(upload.filename).name if upload and upload.filename else "video",
            "content_type": upload.mimetype if upload else request.mimetype,
        },
        "segment_count": len(segments),
        "segments": segments,
    }
    result = client.invoke("RegisterEvidence", payload)
    if not result.get("ok"):
        return _json_error(
            result.get("error", "RegisterEvidence failed"),
            502,
            evidence_id=evidence_id,
            segments=segments,
            tx_id=result.get("tx_id"),
        )

    return jsonify(
        {
            "ok": True,
            "evidence_id": evidence_id,
            "segments": segments,
            "tx_id": result.get("tx_id"),
            "latency_ms": result.get("latency_ms"),
        }
    )


@app.get("/api/forensic/verify/<evidence_id>")
def forensic_verify(evidence_id: str):
    try:
        evidence_id = _validate_evidence_id(evidence_id)
        client = _available_client("Org2MSP")
    except ValueError as error:
        return _json_error(str(error), 400)
    except RuntimeError as error:
        return _json_error(str(error), 503)

    result = client.query("GetVerificationData", evidence_id)
    if not result.get("ok"):
        return _json_error(
            result.get("error", "GetVerificationData failed"),
            502,
            evidence_id=evidence_id,
        )
    on_chain_hashes = result.get("result")
    if not isinstance(on_chain_hashes, dict) or not all(
        isinstance(segment_id, str) and isinstance(digest, str)
        for segment_id, digest in on_chain_hashes.items()
    ):
        return _json_error("GetVerificationData returned an invalid hash mapping", 502)

    evidence_directory = STORAGE_ROOT / evidence_id
    local_paths: dict[str, Path] = {}
    if evidence_directory.is_dir():
        for path in evidence_directory.iterdir():
            match = SEGMENT_PATTERN.fullmatch(path.name)
            if match and path.is_file():
                local_paths[f"S{match.group(1)}"] = path

    segment_ids = sorted(
        set(on_chain_hashes) | set(local_paths), key=_segment_number
    )
    matrix = []
    for segment_id in segment_ids:
        on_chain_hash = on_chain_hashes.get(segment_id)
        local_path = local_paths.get(segment_id)
        local_hash = _sha256_file(local_path) if local_path else None
        matches = (
            isinstance(on_chain_hash, str)
            and local_hash is not None
            and on_chain_hash.lower() == local_hash.lower()
        )
        matrix.append(
            {
                "segment_id": segment_id,
                "on_chain_hash": on_chain_hash,
                "local_hash": local_hash,
                "verified": matches,
            }
        )

    verified = bool(matrix) and all(row["verified"] for row in matrix)
    return jsonify(
        {
            "ok": True,
            "evidence_id": evidence_id,
            "status": "VERIFIED" if verified else "TAMPER_DETECTED",
            "segments": matrix,
        }
    )


@app.post("/api/forensic/custody")
def forensic_custody():
    payload_data = request.get_json(silent=True)
    if not isinstance(payload_data, dict):
        return _json_error("Request body must be a JSON object", 400)
    try:
        evidence_id = _validate_evidence_id(payload_data.get("evidence_id"))
    except ValueError as error:
        return _json_error(str(error), 400)

    status = payload_data.get("status")
    event_types = {
        "VERIFIED": "VERIFICATION_VERIFIED",
        "TAMPER_DETECTED": "VERIFICATION_TAMPER_DETECTED",
    }
    if status not in event_types:
        return _json_error("status must be VERIFIED or TAMPER_DETECTED", 400)
    tampered_segments = payload_data.get("tampered_segments", [])
    if not isinstance(tampered_segments, list) or not all(
        isinstance(segment_id, str) and segment_id for segment_id in tampered_segments
    ):
        return _json_error("tampered_segments must be an array of non-empty strings", 400)
    if status == "VERIFIED" and tampered_segments:
        return _json_error("tampered_segments must be empty when status is VERIFIED", 400)
    if status == "TAMPER_DETECTED" and not tampered_segments:
        return _json_error(
            "tampered_segments must identify at least one mismatched segment", 400
        )
    try:
        client = _available_client("Org2MSP")
    except RuntimeError as error:
        return _json_error(str(error), 503)

    event = {
        "event_id": f"{evidence_id}_{uuid.uuid4().hex}",
        "evidence_id": evidence_id,
        "user_id": "forensic-dashboard",
        "event_type": event_types[status],
        "remarks": (
            "Evidence verification completed"
            if status == "VERIFIED"
            else f"Hash mismatch in segments: {', '.join(tampered_segments)}"
        ),
        "tampered_segments": tampered_segments,
    }
    result = client.invoke("RecordCustodyEvent", event)
    if not result.get("ok"):
        return _json_error(
            result.get("error", "RecordCustodyEvent failed"),
            502,
            evidence_id=evidence_id,
            tx_id=result.get("tx_id"),
        )

    return jsonify(
        {
            "ok": True,
            "evidence_id": evidence_id,
            "status": status,
            "result": result.get("result"),
            "tx_id": result.get("tx_id"),
            "latency_ms": result.get("latency_ms"),
        }
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
