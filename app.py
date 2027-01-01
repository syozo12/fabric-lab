"""Flask dashboard for registering and verifying Fabric evidence."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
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
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from werkzeug.datastructures import FileStorage


ROOT = Path(__file__).resolve().parent
CLIENT_PATH = ROOT / "experiments" / "02_fabric_client.py"
STORAGE_ROOT = ROOT / "offchain_storage"
EVIDENCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
SEGMENT_PATTERN = re.compile(r"^S([1-9][0-9]*)\.mp4$")
SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
VIDEO_SUFFIXES = {".avi", ".m4v", ".mkv", ".mov", ".mp4", ".webm"}
SEGMENT_SECONDS = 10
FFMPEG_TIMEOUT_SECONDS = int(os.environ.get("FFMPEG_TIMEOUT_SECONDS", "3600"))
MAX_UPLOAD_SIZE_BYTES = int(
    os.environ.get("MAX_UPLOAD_SIZE_BYTES", str(250 * 1024 * 1024))
)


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
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_SIZE_BYTES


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


def _probe_video_duration(path: Path) -> float | None:
    ffprobe = os.environ.get("FFPROBE", "ffprobe")
    command = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        probe = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(probe, dict):
        return None

    streams = probe.get("streams", [])
    if not isinstance(streams, list):
        streams = []
    video_stream = next(
        (
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "video"
        ),
        {},
    )
    format_info = probe.get("format", {})
    if not isinstance(format_info, dict):
        format_info = {}
    for value in (format_info.get("duration"), video_stream.get("duration")):
        try:
            duration = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(duration) and duration > 0:
            return duration
    return None


def _format_timecode(seconds: float) -> str:
    total_seconds = max(0, math.floor(seconds + 0.5))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds_part = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}"


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _segment_timing(segment_durations: list[float]) -> list[dict[str, float]]:
    timings = []
    start_time = 0.0
    for duration in segment_durations:
        end_time = start_time + duration
        timings.append(
            {
                "start_time": round(start_time, 3),
                "end_time": round(end_time, 3),
                "duration": round(duration, 3),
            }
        )
        start_time = end_time
    return timings


def _resolve_video_timing(
    source: Path, segment_paths: list[Path]
) -> dict[str, Any]:
    source_duration = _probe_video_duration(source)
    if source_duration is not None:
        segment_durations = [
            min(SEGMENT_SECONDS, max(0.0, source_duration - index * SEGMENT_SECONDS))
            for index in range(len(segment_paths))
        ]
        duration_source = "ffprobe_source"
        duration_sec = source_duration
    else:
        probed_durations = [
            _probe_video_duration(segment_path) for segment_path in segment_paths
        ]
        segment_durations = [
            duration if duration is not None else float(SEGMENT_SECONDS)
            for duration in probed_durations
        ]
        duration_source = (
            "ffprobe_segments"
            if all(duration is not None for duration in probed_durations)
            else "segment_estimate"
        )
        duration_sec = sum(segment_durations)

    duration_sec = round(duration_sec, 3)
    return {
        "duration_sec": duration_sec,
        "duration_source": duration_source,
        "start_time": "00:00:00",
        "end_time": _format_timecode(duration_sec),
        "start_time_sec": 0.0,
        "end_time_sec": duration_sec,
        "segment_timings": _segment_timing(segment_durations),
    }


def _read_ingest_manifest(evidence_directory: Path) -> dict[str, Any] | None:
    manifest_path = evidence_directory / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _local_source_file(
    evidence_directory: Path,
    manifest: dict[str, Any] | None,
) -> Path | None:
    source_metadata = manifest.get("source_metadata") if manifest else None
    file_name = source_metadata.get("file_name") if isinstance(source_metadata, dict) else None
    if (
        isinstance(file_name, str)
        and file_name not in {"", ".", ".."}
        and Path(file_name).name == file_name
        and "\\" not in file_name
        and Path(file_name).suffix.lower() in VIDEO_SUFFIXES
    ):
        candidate = evidence_directory / file_name
        if candidate.is_file() and not SEGMENT_PATTERN.fullmatch(candidate.name):
            return candidate

    candidates = [
        path
        for path in evidence_directory.iterdir()
        if path.is_file()
        and path.name != "manifest.json"
        and not SEGMENT_PATTERN.fullmatch(path.name)
        and path.suffix.lower() in VIDEO_SUFFIXES
    ] if evidence_directory.is_dir() else []
    return candidates[0] if len(candidates) == 1 else None


def _source_sha256_fallback(
    evidence_directory: Path,
    ledger_record: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    ledger_hash = ledger_record.get("source_sha256") if ledger_record else None
    if isinstance(ledger_hash, str) and SHA256_PATTERN.fullmatch(ledger_hash):
        return ledger_hash, "FABRIC"

    manifest = _read_ingest_manifest(evidence_directory)
    manifest_hash = manifest.get("source_sha256") if manifest else None
    if isinstance(manifest_hash, str) and SHA256_PATTERN.fullmatch(manifest_hash):
        return manifest_hash, "LOCAL MANIFEST"

    source_file = _local_source_file(evidence_directory, manifest)
    if source_file is not None:
        return _sha256_file(source_file), "LOCAL SOURCE FILE"
    return None, None


def _ledger_manifest_error(record: dict[str, Any], evidence_id: str) -> str | None:
    if record.get("evidence_id") != evidence_id:
        return "GetEvidence returned a manifest for a different evidence_id"
    segments = record.get("segments")
    if not isinstance(segments, list):
        return "GetEvidence returned a manifest without a segment list"
    segment_count = record.get("segment_count")
    if type(segment_count) is not int or segment_count != len(segments):
        return "Ledger segment_count does not match the manifest segment list"
    for index, segment in enumerate(segments, start=1):
        if (
            not isinstance(segment, dict)
            or not isinstance(segment.get("segment_id"), str)
            or not isinstance(segment.get("sha256_hash"), str)
            or not SHA256_PATTERN.fullmatch(segment["sha256_hash"])
        ):
            return f"Ledger manifest contains an invalid segment at index {index}"
    return None


def _build_reanchor_manifest(
    evidence_id: str,
    evidence_directory: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    segment_paths = sorted(
        (
            path
            for path in evidence_directory.iterdir()
            if path.is_file() and SEGMENT_PATTERN.fullmatch(path.name)
        ),
        key=lambda path: int(SEGMENT_PATTERN.fullmatch(path.name).group(1)),
    )
    if not segment_paths:
        raise ValueError("No local video segments are available to anchor")

    timing = _local_video_timing(evidence_directory, segment_paths)
    segment_timings = timing["segment_timings"]
    if len(segment_timings) != len(segment_paths):
        raise ValueError("Could not determine timing for every local segment")

    prior_manifest = _read_ingest_manifest(evidence_directory) or {}
    source_metadata = prior_manifest.get("source_metadata")
    if not isinstance(source_metadata, dict):
        source_metadata = {
            "file_name": "Recovered local segments",
            "content_type": "video/mp4",
        }
    payload: dict[str, Any] = {
        "evidence_id": evidence_id,
        "created_by": (
            prior_manifest.get("created_by")
            if isinstance(prior_manifest.get("created_by"), str)
            and prior_manifest["created_by"].strip()
            else "police-dashboard-recovery"
        ),
        "source_metadata": source_metadata,
        "duration_sec": timing["duration_sec"],
        "duration": timing["duration_sec"],
        "duration_source": timing["duration_source"],
        "start_time": timing["start_time"],
        "end_time": timing["end_time"],
        "start_time_sec": timing.get("start_time_sec", 0.0),
        "end_time_sec": timing.get("end_time_sec", timing["duration_sec"]),
        "segment_count": len(segment_paths),
        "segments": [
            {
                "segment_id": path.stem,
                "segment_number": int(SEGMENT_PATTERN.fullmatch(path.name).group(1)),
                "sha256_hash": _sha256_file(path),
                **segment_timing,
            }
            for path, segment_timing in zip(segment_paths, segment_timings)
        ],
    }
    for optional_field in ("source_type", "ccs_id", "recording_id", "location", "created_at"):
        value = prior_manifest.get(optional_field)
        if value is not None:
            payload[optional_field] = value

    source_hash, _ = _source_sha256_fallback(evidence_directory)
    if source_hash is not None:
        payload["source_sha256"] = source_hash

    manifest = {**payload, "segment_timings": segment_timings}
    return payload, manifest


def _local_video_timing(
    evidence_directory: Path,
    segment_paths: list[Path],
) -> dict[str, Any]:
    manifest = _read_ingest_manifest(evidence_directory)
    if manifest is not None:
        duration_sec = _finite_number(manifest.get("duration_sec"))
        if duration_sec is not None and duration_sec > 0:
            segment_timings = manifest.get("segment_timings")
            validated_timings: list[dict[str, float]] = []
            if isinstance(segment_timings, list) and len(segment_timings) == len(
                segment_paths
            ):
                for item in segment_timings:
                    if not isinstance(item, dict):
                        break
                    start_time = _finite_number(item.get("start_time"))
                    end_time = _finite_number(item.get("end_time"))
                    segment_duration = _finite_number(item.get("duration"))
                    if (
                        start_time is None
                        or end_time is None
                        or segment_duration is None
                        or start_time < 0
                        or end_time < start_time
                        or segment_duration < 0
                    ):
                        break
                    validated_timings.append(
                        {
                            "start_time": start_time,
                            "end_time": end_time,
                            "duration": segment_duration,
                        }
                    )
            if len(validated_timings) == len(segment_paths):
                start_time = manifest.get("start_time")
                end_time = manifest.get("end_time")
                duration_source = manifest.get("duration_source")
                return {
                    "duration_sec": duration_sec,
                    "duration_source": (
                        duration_source
                        if isinstance(duration_source, str)
                        else "manifest"
                    ),
                    "start_time": start_time if isinstance(start_time, str) else "00:00:00",
                    "end_time": (
                        end_time
                        if isinstance(end_time, str)
                        else _format_timecode(duration_sec)
                    ),
                    "segment_timings": validated_timings,
                }
            segment_durations = [
                min(
                    SEGMENT_SECONDS,
                    max(0.0, duration_sec - index * SEGMENT_SECONDS),
                )
                for index in range(len(segment_paths))
            ]
            duration_source = manifest.get("duration_source")
            return {
                "duration_sec": duration_sec,
                "duration_source": (
                    duration_source
                    if isinstance(duration_source, str)
                    else "manifest"
                ),
                "start_time": "00:00:00",
                "end_time": _format_timecode(duration_sec),
                "segment_timings": _segment_timing(segment_durations),
            }

    if not segment_paths:
        return {
            "duration_sec": None,
            "duration_source": "unavailable",
            "start_time": "00:00:00",
            "end_time": "Duration unavailable",
            "segment_timings": [],
        }

    probed_durations = [
        _probe_video_duration(segment_path) for segment_path in segment_paths
    ]
    segment_durations = [
        duration if duration is not None else float(SEGMENT_SECONDS)
        for duration in probed_durations
    ]
    duration_sec = round(sum(segment_durations), 3)
    return {
        "duration_sec": duration_sec,
        "duration_source": (
            "ffprobe_segments"
            if all(duration is not None for duration in probed_durations)
            else "segment_estimate"
        ),
        "start_time": "00:00:00",
        "end_time": _format_timecode(duration_sec),
        "segment_timings": _segment_timing(segment_durations),
    }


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


def _ledger_evidence_record(
    evidence_id: str, client: Any
) -> tuple[dict[str, Any] | None, str | None]:
    result = client.query("GetEvidence", evidence_id)
    if result.get("state") == "NOT_ANCHORED":
        return None, None
    if not result.get("ok"):
        return None, str(result.get("error", "GetEvidence failed"))
    record = result.get("result")
    if not isinstance(record, dict):
        return None, "GetEvidence returned an invalid evidence record"
    return record, None


def _ledger_custody_events(
    evidence_ids: list[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    try:
        client = _available_client("Org2MSP")
    except RuntimeError as error:
        return [], [str(error)]

    labels = {
        "REGISTERED": "Registered",
        "TRANSFERRED_TO_LAB": "Transferred to lab",
        "RECEIVED_BY_FORENSICS": "Received by forensics",
        "VERIFICATION_VERIFIED": "Verification passed",
        "VERIFICATION_TAMPER_DETECTED": "Tampering detected",
    }
    roles = {"Org1MSP": "police", "Org2MSP": "forensic"}
    events: list[dict[str, Any]] = []
    errors: list[str] = []
    for evidence_id in evidence_ids:
        result = client.query("GetCustodyHistory", evidence_id)
        if result.get("state") == "NOT_ANCHORED":
            continue
        if not result.get("ok"):
            errors.append(
                f"{evidence_id}: {result.get('error', 'GetCustodyHistory failed')}"
            )
            continue
        history = result.get("result")
        if not isinstance(history, list):
            errors.append(f"{evidence_id}: GetCustodyHistory returned invalid data")
            continue
        for event in history:
            if not isinstance(event, dict):
                errors.append(f"{evidence_id}: custody history contains an invalid event")
                continue
            event_type = str(event.get("event_type", "Unknown"))
            events.append(
                {
                    **event,
                    "event_type_label": labels.get(event_type, event_type),
                    "user_name": event.get("user_id", "Unknown"),
                    "user_role": roles.get(event.get("msp_id"), "unknown"),
                }
            )

    events.sort(key=lambda event: (event.get("timestamp", ""), event.get("event_id", "")))
    return events, errors


def _ledger_evidence_records() -> tuple[list[dict[str, Any]], list[str], list[str]]:
    try:
        client = _available_client("Org2MSP")
    except RuntimeError as error:
        return [], [str(error)], []

    records: list[dict[str, Any]] = []
    errors: list[str] = []
    pending_evidence_ids: list[str] = []
    for local_evidence in _local_evidence_list():
        evidence_id = local_evidence["evidence_id"]
        record, error = _ledger_evidence_record(evidence_id, client)
        if error:
            errors.append(f"{evidence_id}: {error}")
            continue
        if record is None:
            pending_evidence_ids.append(evidence_id)
            continue
        manifest_error = _ledger_manifest_error(record, evidence_id)
        if manifest_error:
            errors.append(f"{evidence_id}: {manifest_error}")
            continue
        source_hash, source_hash_origin = _source_sha256_fallback(
            STORAGE_ROOT / evidence_id,
            record,
        )
        history, history_error = _ledger_custody_events([evidence_id])
        if history_error:
            errors.extend(history_error)
        registration_event = next(
            (event for event in history if event.get("event_type") == "REGISTERED"),
            {},
        )
        records.append(
            {
                **record,
                "source_sha256_display": source_hash,
                "source_sha256_origin": source_hash_origin,
                "source_sha256_pending": source_hash is None,
                "registration_timestamp": registration_event.get("timestamp", ""),
            }
        )
    records.sort(key=lambda record: record.get("registration_timestamp", ""), reverse=True)
    return records, errors, pending_evidence_ids


def _segment_number(segment_id: str) -> int:
    match = re.fullmatch(r"S([1-9][0-9]*)", segment_id)
    return int(match.group(1)) if match else sys.maxsize


def _current_user():
    username = request.args.get("u") or request.args.get("username")
    role_map = {
        "officer1": "police",
        "forensic1": "forensic",
        "admin1": "admin",
        "auditor1": "admin",
    }
    if not username:
        return None
    role = role_map.get(username, "police")
    names = {
        "police": "Police Investigator",
        "forensic": "Forensic Examiner",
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
        "ledger_errors": [],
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
        timing = _local_video_timing(evidence_directory, segment_paths)
        duration_sec = timing["duration_sec"]
        evidence_list.append(
            {
                "evidence_id": evidence_directory.name,
                "source_type": "upload",
                "ccs_id": None,
                "location": "Local evidence ingest",
                "start_time": timing["start_time"],
                "end_time": timing["end_time"],
                "duration": duration_sec or 0,
                "duration_sec": duration_sec,
                "duration_source": timing["duration_source"],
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
    timing = _local_video_timing(evidence_directory, segment_paths)
    evidence = {
        "evidence_id": evidence_id,
        "source_type": "upload",
        "ccs_id": None,
        "location": "Local evidence ingest",
        "start_time": timing["start_time"],
        "end_time": timing["end_time"],
        "duration": timing["duration_sec"] or 0,
        "duration_sec": timing["duration_sec"],
        "duration_source": timing["duration_source"],
        "segment_count": len(segment_paths),
        "integrity_status": "UNVERIFIED",
        "block_height": None,
        "created_at": modified,
        "creator_name": "Police Investigator",
        "creator_role": "police",
    }
    segments = []
    for number, path in enumerate(segment_paths, start=1):
        segment_timing = timing["segment_timings"][number - 1]
        segments.append(
            {
                "segment_id": f"S{number}",
                "segment_label": f"S{number:03d}",
                "segment_number": number,
                "start_time": segment_timing["start_time"],
                "end_time": segment_timing["end_time"],
                "duration": segment_timing["duration"],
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
        "registered": False,
        "created_by": "",
        "source_sha256": "",
        "segment_count": 0,
    }
    manifest = _read_ingest_manifest(evidence_directory) or {}
    transaction_id = manifest.get("tx_id")
    if isinstance(transaction_id, str) and re.fullmatch(
        r"[0-9a-fA-F]{64}", transaction_id
    ):
        ledger_record["tx_id"] = transaction_id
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
    ledger_errors: list[str] = []
    try:
        client = _available_client("Org2MSP")
    except RuntimeError as error:
        ledger_errors.append(str(error))
    else:
        ledger_record, error = _ledger_evidence_record(evidence_id, client)
        if error:
            ledger_errors.append(error)
        elif ledger_record is None:
            context["ledger_record"]["state"] = "NOT_ANCHORED"
        else:
            context["ledger_record"].update(
                {
                    "registered": True,
                    "created_by": ledger_record.get("created_by", ""),
                    "source_sha256": ledger_record.get("source_sha256", ""),
                    "segment_count": ledger_record.get("segment_count", 0),
                }
            )
            events, event_errors = _ledger_custody_events([evidence_id])
            context["custody_events"] = events
            ledger_errors.extend(event_errors)
            registration = next(
                (event for event in events if event.get("event_type") == "REGISTERED"),
                {},
            )
            context["ledger_record"]["timestamp"] = registration.get("timestamp", "")
    context["ledger_errors"] = ledger_errors
    context.update(_template_context(**context))
    context["latest_verification"] = {
        "remarks": "",
        "tampered_segments": [],
    }
    return render_template("evidence_detail.html", **context)


@app.post("/evidence/<evidence_id>/reanchor")
def evidence_reanchor(evidence_id: str):
    user = _current_user()
    if user is None or user["role"] not in ("police", "admin"):
        return _json_error("Only police or admin users may retry evidence anchoring", 403)
    try:
        evidence_id = _validate_evidence_id(evidence_id)
    except ValueError as error:
        return _json_error(str(error), 400)

    evidence_directory = STORAGE_ROOT / evidence_id
    if not evidence_directory.is_dir():
        return _json_error("No local evidence folder exists for this ID", 404)

    try:
        reader = _available_client("Org2MSP")
    except RuntimeError as error:
        return _json_error(str(error), 503)
    existing_record, query_error = _ledger_evidence_record(evidence_id, reader)
    if query_error:
        return _json_error(query_error, 503)
    if existing_record is not None:
        return _json_error("Evidence is already anchored on Fabric", 409)

    try:
        payload, manifest = _build_reanchor_manifest(evidence_id, evidence_directory)
    except (OSError, ValueError) as error:
        return _json_error(f"Could not rebuild local evidence manifest: {error}", 422)

    manifest_path = evidence_directory / "manifest.json"
    try:
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    except OSError as error:
        return _json_error(f"Could not save rebuilt evidence manifest: {error}", 500)

    try:
        writer = _available_client("Org1MSP")
    except RuntimeError as error:
        return _json_error(str(error), 503)
    result = writer.invoke("RegisterEvidence", payload)
    if not result.get("ok"):
        return _json_error(
            result.get("error", "RegisterEvidence failed"),
            502,
            evidence_id=evidence_id,
            tx_id=result.get("tx_id"),
        )

    transaction_id = result.get("tx_id")
    if isinstance(transaction_id, str) and SHA256_PATTERN.fullmatch(transaction_id):
        manifest["tx_id"] = transaction_id
        try:
            manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        except OSError as error:
            return _json_error(
                f"Evidence was registered on Fabric, but its transaction ID could "
                f"not be saved locally: {error}",
                500,
                evidence_id=evidence_id,
                tx_id=transaction_id,
                ledger_status="ANCHORED",
            )

    flash(f"Evidence {evidence_id} was re-anchored successfully.", "success")
    return redirect(url_for("blockchain_records", u=request.args.get("u")))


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
    evidence_id = evidence_id or request.args.get("evidence_id")
    if evidence_id:
        try:
            evidence_id = _validate_evidence_id(evidence_id)
        except ValueError as error:
            return _json_error(str(error), 400)
        detail = _evidence_detail(evidence_id)
        events, ledger_errors = _ledger_custody_events([evidence_id])
        context = _template_context(
            evidence=detail["evidence"],
            ledger_record=detail["ledger_record"],
            events=events,
            ledger_errors=ledger_errors,
        )
    else:
        evidence_ids = [
            evidence["evidence_id"] for evidence in _local_evidence_list()
        ]
        events, ledger_errors = _ledger_custody_events(evidence_ids)
        context = _template_context(
            evidence=None,
            events=events,
            ledger_record={},
            ledger_errors=ledger_errors,
        )
    return render_template("custody.html", **context)


@app.get("/blockchain/records")
def blockchain_records():
    records, ledger_errors, pending_evidence_ids = _ledger_evidence_records()
    return render_template(
        "blockchain_records.html",
        **_template_context(
            records=records,
            ledger_errors=ledger_errors,
            pending_evidence_ids=pending_evidence_ids,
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
    evidence_id_value = evidence_id_value.strip() if evidence_id_value else ""
    if not evidence_id_value:
        evidence_id_value = (
            f"ev_{datetime.now(timezone.utc):%Y%m%dT%H%M%S}_{uuid.uuid4().hex[:12]}"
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
            timing = _resolve_video_timing(source, generated_segments)
            segments = []
            for number, segment_path in enumerate(generated_segments, start=1):
                segment_timing = timing["segment_timings"][number - 1]
                final_path = evidence_directory / segment_path.name
                segment_path.replace(final_path)
                segments.append(
                    {
                        "segment_id": f"S{number}",
                        "segment_number": number,
                        "sha256_hash": _sha256_file(final_path),
                        **segment_timing,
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
        "duration_sec": timing["duration_sec"],
        "duration": timing["duration_sec"],
        "duration_source": timing["duration_source"],
        "start_time": timing["start_time"],
        "end_time": timing["end_time"],
        "start_time_sec": timing["start_time_sec"],
        "end_time_sec": timing["end_time_sec"],
        "segment_count": len(segments),
        "segments": segments,
    }
    manifest = {**payload, "segment_timings": timing["segment_timings"]}
    manifest_path = evidence_directory / "manifest.json"
    try:
        manifest_path.write_text(
            json.dumps(manifest, indent=2),
            encoding="utf-8",
        )
    except OSError as error:
        return _json_error(
            f"Could not save evidence timing manifest: {error}",
            500,
            evidence_id=evidence_id,
            segments=segments,
        )

    result = client.invoke("RegisterEvidence", payload)
    if not result.get("ok"):
        return _json_error(
            result.get("error", "RegisterEvidence failed"),
            502,
            evidence_id=evidence_id,
            segments=segments,
            tx_id=result.get("tx_id"),
        )

    transaction_id = result.get("tx_id")
    if isinstance(transaction_id, str) and re.fullmatch(
        r"[0-9a-fA-F]{64}", transaction_id
    ):
        manifest["tx_id"] = transaction_id
        try:
            manifest_path.write_text(
                json.dumps(manifest, indent=2),
                encoding="utf-8",
            )
        except OSError as error:
            return _json_error(
                f"Evidence was registered on Fabric, but its transaction ID could "
                f"not be saved locally: {error}",
                500,
                evidence_id=evidence_id,
                tx_id=transaction_id,
                ledger_status="ANCHORED",
            )

    if request.path != "/api/police/upload":
        flash(
            f"Evidence {evidence_id} was ingested and registered successfully.",
            "success",
        )
        return redirect(
            url_for(
                "evidence_detail",
                evidence_id=evidence_id,
                u=request.args.get("u"),
            )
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
    if result.get("state") == "NOT_ANCHORED":
        return _json_error(
            result.get("error", "Evidence is not anchored yet"),
            404,
            evidence_id=evidence_id,
            status="NOT_ANCHORED",
            state="PENDING",
        )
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
