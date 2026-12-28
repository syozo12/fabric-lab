#!/usr/bin/env python3
"""Run the VIRAT pilot against the existing evidence-channel Fabric ledger."""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_DIR = PROJECT_ROOT / "experiments" / "manifests"
SEGMENT_DURATION_SECONDS = 10
RESULTS_PATH = PROJECT_ROOT / "experiments" / "results" / "pilot_results.csv"
CLIENT_PATH = PROJECT_ROOT / "experiments" / "02_fabric_client.py"
DATASET_DIR = PROJECT_ROOT / "dataset" / "real_cctv"

CSV_COLUMNS = (
    "trial_id",
    "source_video",
    "evidence_id",
    "attack_type",
    "expected_label",
    "actual_label",
    "expected_segments",
    "detected_segments",
    "tx_id",
    "latency_ms",
    "error",
)

ATTACK_TYPES = (
    "bit_flip",
    "temporal_deletion",
    "spatial_replacement",
    "sequence_permutation",
    "file_truncation",
    "metadata_tampering",
)


class PilotError(RuntimeError):
    """Raised when prepared inputs or experiment tooling are invalid."""


@dataclass(frozen=True)
class PreparedVideo:
    manifest_path: Path
    data: dict[str, Any]
    source_path: Path
    segment_paths: tuple[Path, ...]

    @property
    def filename(self) -> str:
        return str(self.data["source"]["filename"])

    @property
    def segments(self) -> list[dict[str, Any]]:
        return self.data["segments"]


@dataclass
class TrialInput:
    segments: list[dict[str, Any]]
    source_path: Path
    expected_segments: list[str]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source_file:
        for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_tool(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() or error.stdout.strip() or str(error)
        raise PilotError(detail) from error


def extract_metadata(path: Path, ffprobe: str) -> dict[str, Any]:
    result = run_tool(
        [
            ffprobe,
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ]
    )
    try:
        probed = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise PilotError(f"ffprobe returned invalid JSON for {path.name}: {error}") from error

    format_data = probed.get("format", {})
    format_metadata = {
        key: format_data[key]
        for key in ("format_name", "duration", "size", "bit_rate", "tags")
        if key in format_data
    }
    streams = []
    for stream in probed.get("streams", []):
        selected = {
            key: stream[key]
            for key in (
                "codec_type",
                "codec_name",
                "width",
                "height",
                "avg_frame_rate",
                "r_frame_rate",
                "bit_rate",
                "sample_rate",
                "channels",
                "tags",
            )
            if key in stream
        }
        streams.append(selected)
    return {"format": format_metadata, "streams": streams}


def _safe_resolve(path: Path, root: Path, description: str) -> Path:
    resolved = path.resolve()
    root_resolved = root.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise PilotError(f"{description} escapes its allowed directory: {path}")
    if not resolved.is_file():
        raise PilotError(f"{description} does not exist or is not a file: {resolved}")
    return resolved


def load_manifest(path: Path) -> PreparedVideo:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PilotError(f"Could not read manifest {path.name}: {error}") from error
    if not isinstance(data, dict):
        raise PilotError(f"Manifest {path.name} must contain a JSON object")

    source = data.get("source")
    segments = data.get("segments")
    segmentation = data.get("segmentation")
    if not isinstance(source, dict) or not isinstance(segments, list):
        raise PilotError(f"Manifest {path.name} is missing source or segments data")
    if not isinstance(segmentation, dict) or (
        segmentation.get("segment_duration_seconds") != SEGMENT_DURATION_SECONDS
    ):
        raise PilotError(
            f"Manifest {path.name} must use "
            f"{SEGMENT_DURATION_SECONDS}-second segments"
        )
    if data.get("segment_count") != len(segments) or len(segments) < 3:
        raise PilotError(
            f"Manifest {path.name} must have a matching segment_count and at least "
            "three segments"
        )

    expected_source_hash = source.get("sha256_hash")
    if not isinstance(expected_source_hash, str) or not re.fullmatch(
        r"[0-9a-fA-F]{64}", expected_source_hash
    ):
        raise PilotError(f"Manifest {path.name} has an invalid source SHA-256")
    relative_source = source.get("relative_path")
    if not isinstance(relative_source, str) or not relative_source:
        raise PilotError(f"Manifest {path.name} has no source relative_path")
    source_path = _safe_resolve(
        DATASET_DIR / relative_source,
        DATASET_DIR,
        "Original video",
    )

    segment_paths: list[Path] = []
    segment_ids: set[str] = set()
    for index, segment in enumerate(segments, start=1):
        if not isinstance(segment, dict):
            raise PilotError(f"Manifest {path.name} segment {index} is not an object")
        segment_id = segment.get("segment_id")
        segment_hash = segment.get("sha256_hash")
        segment_file = segment.get("file")
        if (
            not isinstance(segment_id, str)
            or not segment_id
            or segment_id in segment_ids
        ):
            raise PilotError(f"Manifest {path.name} has an invalid or duplicate segment ID")
        if not isinstance(segment_hash, str) or not re.fullmatch(
            r"[0-9a-fA-F]{64}", segment_hash
        ):
            raise PilotError(f"Manifest {path.name} has an invalid segment SHA-256")
        if not isinstance(segment_file, str) or not segment_file:
            raise PilotError(f"Manifest {path.name} segment {index} has no file path")
        segment_ids.add(segment_id)
        segment_paths.append(
            _safe_resolve(PROJECT_ROOT / segment_file, PROJECT_ROOT, "Segment")
        )

    return PreparedVideo(path, data, source_path, tuple(segment_paths))


def load_client_module() -> Any:
    spec = importlib.util.spec_from_file_location("fabric_evidence_client", CLIENT_PATH)
    if spec is None or spec.loader is None:
        raise PilotError(f"Could not load Fabric client module: {CLIENT_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def flip_mdat_payload_bit(path: Path) -> None:
    file_size = path.stat().st_size
    offset = 0
    mdat_payload: tuple[int, int] | None = None
    with path.open("rb") as video_file:
        while offset + 8 <= file_size:
            video_file.seek(offset)
            header = video_file.read(8)
            box_size = int.from_bytes(header[:4], "big")
            box_type = header[4:8]
            header_size = 8
            if box_size == 1:
                extended_size = video_file.read(8)
                if len(extended_size) != 8:
                    break
                box_size = int.from_bytes(extended_size, "big")
                header_size = 16
            elif box_size == 0:
                box_size = file_size - offset
            if box_size < header_size or offset + box_size > file_size:
                break
            if box_type == b"mdat" and box_size > header_size:
                mdat_payload = (offset + header_size, offset + box_size)
                break
            offset += box_size

    if mdat_payload is None:
        raise PilotError(f"No valid MP4 mdat payload found in {path.name}")
    payload_start, payload_end = mdat_payload
    byte_offset = payload_start + (payload_end - payload_start) // 2
    with path.open("r+b") as video_file:
        video_file.seek(byte_offset)
        original_byte = video_file.read(1)
        if len(original_byte) != 1:
            raise PilotError(f"Could not read payload byte in {path.name}")
        video_file.seek(byte_offset)
        video_file.write(bytes((original_byte[0] ^ 0x01,)))


def _copy_segment_set(
    video: PreparedVideo,
    destination: Path,
) -> list[dict[str, Any]]:
    destination.mkdir(parents=True, exist_ok=True)
    copied: list[dict[str, Any]] = []
    for segment, original_path in zip(video.segments, video.segment_paths, strict=True):
        copied_path = destination / original_path.name
        shutil.copy2(original_path, copied_path)
        copied.append(
            {
                "segment_id": segment["segment_id"],
                "path": copied_path,
            }
        )
    return copied


def prepare_trial_input(
    attack_type: str,
    video: PreparedVideo,
    other_videos: list[PreparedVideo],
    temp_root: Path,
    *,
    ffmpeg: str,
) -> TrialInput:
    original_segments = [
        {"segment_id": segment["segment_id"], "path": path}
        for segment, path in zip(video.segments, video.segment_paths, strict=True)
    ]
    if attack_type == "control":
        return TrialInput(original_segments, video.source_path, [])

    trial_dir = temp_root / attack_type
    copied = _copy_segment_set(video, trial_dir / "segments")
    count = len(copied)
    target_index = count // 2
    pair_index = max(0, min(count // 2 - 1, count - 2))
    expected_segments: list[str] = []
    trial_source = video.source_path

    if attack_type == "bit_flip":
        target = copied[target_index]
        flip_mdat_payload_bit(target["path"])
        expected_segments = [target["segment_id"]]
    elif attack_type == "temporal_deletion":
        copied[target_index]["path"].unlink()
        expected_segments = [copied[target_index]["segment_id"]]
        del copied[target_index]
    elif attack_type == "spatial_replacement":
        replacement_video = other_videos[0]
        replacement_index = min(target_index, len(replacement_video.segment_paths) - 1)
        replacement_source = replacement_video.segment_paths[replacement_index]
        target = copied[target_index]
        shutil.copyfile(replacement_source, target["path"])
        expected_segments = [target["segment_id"]]
    elif attack_type == "sequence_permutation":
        expected_segments = [
            copied[pair_index]["segment_id"],
            copied[pair_index + 1]["segment_id"],
        ]
        copied[pair_index], copied[pair_index + 1] = (
            copied[pair_index + 1],
            copied[pair_index],
        )
    elif attack_type == "file_truncation":
        copied[-1]["path"].unlink()
        expected_segments = [copied[-1]["segment_id"]]
        copied.pop()
    elif attack_type == "metadata_tampering":
        trial_source = temp_root / "metadata_tampered.mp4"
        run_tool(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-i",
                str(video.source_path),
                "-map",
                "0",
                "-c",
                "copy",
                "-metadata",
                "comment=tampered",
                str(trial_source),
            ]
        )
        expected_segments = ["__source_metadata__"]
    else:
        raise PilotError(f"Unsupported trial type: {attack_type}")

    return TrialInput(copied, trial_source, expected_segments)


def custody_event(
    client: Any,
    evidence_id: str,
    event_type: str,
    user_id: str,
    remarks: str,
    transaction_ids: dict[str, str],
    latencies: list[float],
) -> str | None:
    event = {
        "event_id": f"{evidence_id}_{event_type}",
        "evidence_id": evidence_id,
        "user_id": user_id,
        "event_type": event_type,
        "remarks": remarks,
    }
    result = client.invoke("RecordCustodyEvent", event)
    if isinstance(result.get("latency_ms"), (int, float)):
        latencies.append(float(result["latency_ms"]))
    if result.get("ok"):
        tx_id = result.get("tx_id")
        if isinstance(tx_id, str):
            transaction_ids[event_type] = tx_id
            return None
        return f"{event_type} succeeded without a verified transaction ID"
    return f"{event_type}: {result.get('error', 'unknown Fabric error')}"


def compare_trial(
    trial: TrialInput,
    ledger_evidence: dict[str, Any],
    verification_data: dict[str, Any],
    *,
    ffprobe: str,
) -> list[str]:
    detected: set[str] = set()
    registered_segments = ledger_evidence.get("segments")
    if not isinstance(registered_segments, list):
        raise PilotError("GetEvidence returned no registered segment list")
    expected_order = [segment.get("segment_id") for segment in registered_segments]
    if not all(isinstance(segment_id, str) for segment_id in expected_order):
        raise PilotError("GetEvidence returned an invalid segment ID")
    if not isinstance(verification_data, dict):
        raise PilotError("GetVerificationData did not return a hash mapping")

    actual_order = [entry["segment_id"] for entry in trial.segments]
    actual_set = set(actual_order)
    expected_set = set(expected_order)
    detected.update(expected_set - actual_set)
    detected.update(actual_set - expected_set)

    for index in range(max(len(expected_order), len(actual_order))):
        expected_id = expected_order[index] if index < len(expected_order) else None
        actual_id = actual_order[index] if index < len(actual_order) else None
        if expected_id != actual_id:
            if expected_id is not None:
                detected.add(expected_id)
            if actual_id is not None:
                detected.add(actual_id)

    for entry in trial.segments:
        segment_id = entry["segment_id"]
        expected_hash = verification_data.get(segment_id)
        if not isinstance(expected_hash, str):
            detected.add(segment_id)
            continue
        if sha256_file(entry["path"]) != expected_hash:
            detected.add(segment_id)

    expected_source_hash = ledger_evidence.get("source_sha256")
    if not isinstance(expected_source_hash, str):
        raise PilotError("Registered evidence has no source_sha256")
    if sha256_file(trial.source_path) != expected_source_hash:
        detected.add("__source_hash__")

    registered_metadata = ledger_evidence.get("source_metadata")
    if not isinstance(registered_metadata, dict) or not isinstance(
        registered_metadata.get("ffprobe"), dict
    ):
        raise PilotError("Registered evidence has no source_metadata")
    if extract_metadata(trial.source_path, ffprobe) != registered_metadata["ffprobe"]:
        detected.add("__source_metadata__")
    return sorted(detected)


def run_one_trial(
    *,
    police_client: Any,
    forensic_client: Any,
    video: PreparedVideo,
    all_videos: list[PreparedVideo],
    attack_type: str,
    run_id: str,
    video_index: int,
    trial_index: int,
    ffmpeg: str,
    ffprobe: str,
) -> dict[str, Any]:
    trial_id = f"{run_id}_{video_index:02d}_{trial_index:02d}_{attack_type}"
    evidence_id = f"PILOT_{run_id}_{video_index:02d}_{trial_index:02d}"
    expected_label = "clean" if attack_type == "control" else "tampered"
    transaction_ids: dict[str, str] = {}
    latencies: list[float] = []
    errors: list[str] = []
    detected_segments: list[str] = []
    expected_segments: list[str] = []
    actual_label = "inconclusive"

    try:
        with tempfile.TemporaryDirectory(prefix=f"fabric-pilot-{attack_type}-") as tmp:
            trial = prepare_trial_input(
                attack_type,
                video,
                [item for item in all_videos if item.filename != video.filename],
                Path(tmp),
                ffmpeg=ffmpeg,
            )
            expected_segments = trial.expected_segments

            source_data = video.data["source"]
            original_hash = source_data["sha256_hash"].lower()
            if sha256_file(video.source_path) != original_hash:
                raise PilotError("Original source hash no longer matches its manifest")
            for segment, segment_path in zip(
                video.segments,
                video.segment_paths,
                strict=True,
            ):
                if sha256_file(segment_path) != segment["sha256_hash"].lower():
                    raise PilotError(
                        f"Original segment hash no longer matches manifest: "
                        f"{segment['segment_id']}"
                    )

            source_metadata = extract_metadata(video.source_path, ffprobe)
            evidence = {
                "evidence_id": evidence_id,
                "recording_id": video.filename,
                "source_type": "VIRAT Ground Camera",
                "created_by": "pilot-police",
                "source_sha256": original_hash,
                "source_metadata": {
                    "manifest_source": source_data,
                    "ffprobe": source_metadata,
                },
                "duration": source_data.get("duration_seconds"),
                "segment_count": len(video.segments),
                "segments": [
                    {
                        "segment_id": segment["segment_id"],
                        "segment_number": segment["segment_number"],
                        "sha256_hash": segment["sha256_hash"].lower(),
                        "start_time": segment.get("start_time_seconds"),
                        "duration": segment.get("duration_seconds"),
                    }
                    for segment in video.segments
                ],
            }
            registration = police_client.invoke("RegisterEvidence", evidence)
            if isinstance(registration.get("latency_ms"), (int, float)):
                latencies.append(float(registration["latency_ms"]))
            if not registration.get("ok"):
                errors.append(
                    f"RegisterEvidence: {registration.get('error', 'unknown Fabric error')}"
                )
                return _trial_row(
                    trial_id,
                    video,
                    evidence_id,
                    attack_type,
                    expected_label,
                    actual_label,
                    expected_segments,
                    detected_segments,
                    transaction_ids,
                    latencies,
                    errors,
                )
            registration_tx_id = registration.get("tx_id")
            if not isinstance(registration_tx_id, str):
                errors.append("RegisterEvidence succeeded without a verified transaction ID")
                return _trial_row(
                    trial_id,
                    video,
                    evidence_id,
                    attack_type,
                    expected_label,
                    actual_label,
                    expected_segments,
                    detected_segments,
                    transaction_ids,
                    latencies,
                    errors,
                )
            transaction_ids["RegisterEvidence"] = registration_tx_id

            error = custody_event(
                police_client,
                evidence_id,
                "TRANSFERRED_TO_LAB",
                "pilot-police",
                "Pilot evidence transferred to forensic laboratory",
                transaction_ids,
                latencies,
            )
            if error:
                errors.append(error)
                return _trial_row(
                    trial_id,
                    video,
                    evidence_id,
                    attack_type,
                    expected_label,
                    actual_label,
                    expected_segments,
                    detected_segments,
                    transaction_ids,
                    latencies,
                    errors,
                )

            error = custody_event(
                forensic_client,
                evidence_id,
                "RECEIVED_BY_FORENSICS",
                "pilot-forensics",
                "Pilot evidence received for verification",
                transaction_ids,
                latencies,
            )
            if error:
                errors.append(error)
                return _trial_row(
                    trial_id,
                    video,
                    evidence_id,
                    attack_type,
                    expected_label,
                    actual_label,
                    expected_segments,
                    detected_segments,
                    transaction_ids,
                    latencies,
                    errors,
                )

            verification = forensic_client.query("GetVerificationData", evidence_id)
            if isinstance(verification.get("latency_ms"), (int, float)):
                latencies.append(float(verification["latency_ms"]))
            if not verification.get("ok"):
                errors.append(
                    f"GetVerificationData: {verification.get('error', 'unknown Fabric error')}"
                )
                return _trial_row(
                    trial_id,
                    video,
                    evidence_id,
                    attack_type,
                    expected_label,
                    actual_label,
                    expected_segments,
                    detected_segments,
                    transaction_ids,
                    latencies,
                    errors,
                )

            evidence_query = forensic_client.query("GetEvidence", evidence_id)
            if isinstance(evidence_query.get("latency_ms"), (int, float)):
                latencies.append(float(evidence_query["latency_ms"]))
            if not evidence_query.get("ok"):
                errors.append(
                    f"GetEvidence: {evidence_query.get('error', 'unknown Fabric error')}"
                )
                return _trial_row(
                    trial_id,
                    video,
                    evidence_id,
                    attack_type,
                    expected_label,
                    actual_label,
                    expected_segments,
                    detected_segments,
                    transaction_ids,
                    latencies,
                    errors,
                )

            try:
                detected_segments = compare_trial(
                    trial,
                    evidence_query["result"],
                    verification["result"],
                    ffprobe=ffprobe,
                )
            except (OSError, PilotError, TypeError, KeyError) as error:
                errors.append(f"Verification comparison: {error}")
                return _trial_row(
                    trial_id,
                    video,
                    evidence_id,
                    attack_type,
                    expected_label,
                    actual_label,
                    expected_segments,
                    detected_segments,
                    transaction_ids,
                    latencies,
                    errors,
                )

            actual_label = "tampered" if detected_segments else "clean"
            final_event_type = (
                "VERIFICATION_TAMPER_DETECTED"
                if detected_segments
                else "VERIFICATION_VERIFIED"
            )
            error = custody_event(
                forensic_client,
                evidence_id,
                final_event_type,
                "pilot-forensics",
                (
                    "Tampering detected during pilot verification"
                    if detected_segments
                    else "Pilot verification passed without detected changes"
                ),
                transaction_ids,
                latencies,
            )
            if error:
                errors.append(error)

            history = forensic_client.query("GetCustodyHistory", evidence_id)
            if isinstance(history.get("latency_ms"), (int, float)):
                latencies.append(float(history["latency_ms"]))
            if not history.get("ok"):
                errors.append(
                    f"GetCustodyHistory: {history.get('error', 'unknown Fabric error')}"
                )
            else:
                history_result = history.get("result")
                event_types = [
                    event.get("event_type")
                    for event in history_result
                    if isinstance(event, dict)
                ] if isinstance(history_result, list) else []
                required_events = [
                    "REGISTERED",
                    "TRANSFERRED_TO_LAB",
                    "RECEIVED_BY_FORENSICS",
                    final_event_type,
                ]
                if not all(event_type in event_types for event_type in required_events):
                    errors.append(
                        "GetCustodyHistory did not return the expected completed custody path"
                    )
    except (OSError, PilotError, subprocess.SubprocessError, ValueError) as error:
        errors.append(str(error))

    return _trial_row(
        trial_id,
        video,
        evidence_id,
        attack_type,
        expected_label,
        actual_label,
        expected_segments,
        detected_segments,
        transaction_ids,
        latencies,
        errors,
    )


def _trial_row(
    trial_id: str,
    video: PreparedVideo,
    evidence_id: str,
    attack_type: str,
    expected_label: str,
    actual_label: str,
    expected_segments: list[str],
    detected_segments: list[str],
    transaction_ids: dict[str, str],
    latencies: list[float],
    errors: list[str],
) -> dict[str, Any]:
    return {
        "trial_id": trial_id,
        "source_video": video.filename,
        "evidence_id": evidence_id,
        "attack_type": attack_type,
        "expected_label": expected_label,
        "actual_label": actual_label,
        "expected_segments": json.dumps(expected_segments, separators=(",", ":")),
        "detected_segments": json.dumps(detected_segments, separators=(",", ":")),
        "tx_id": json.dumps(transaction_ids, sort_keys=True, separators=(",", ":")),
        "latency_ms": round(sum(latencies), 3),
        "error": " | ".join(errors),
    }


def prepare_results_file() -> tuple[Any, csv.DictWriter]:
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    exists_with_content = RESULTS_PATH.exists() and RESULTS_PATH.stat().st_size > 0
    if exists_with_content:
        with RESULTS_PATH.open("r", newline="", encoding="utf-8") as existing_file:
            existing_header = next(csv.reader(existing_file), [])
        if tuple(existing_header) != CSV_COLUMNS:
            raise PilotError(
                f"Existing results file has an incompatible header: {RESULTS_PATH}"
            )
    results_file = RESULTS_PATH.open("a", newline="", encoding="utf-8")
    writer = csv.DictWriter(results_file, fieldnames=CSV_COLUMNS)
    if not exists_with_content:
        writer.writeheader()
        results_file.flush()
    return results_file, writer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the real VIRAT evidence-channel pilot and append measured results."
    )
    parser.parse_args(argv)

    manifest_paths = sorted(MANIFEST_DIR.glob("*.json"))
    if len(manifest_paths) != 30:
        print(
            f"ERROR: expected 30 prepared video manifests in {MANIFEST_DIR}, "
            f"found {len(manifest_paths)}",
            file=sys.stderr,
        )
        return 1

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        print("ERROR: ffmpeg and ffprobe must both be available on PATH", file=sys.stderr)
        return 1

    try:
        videos = [load_manifest(path) for path in manifest_paths]
        for video in videos:
            if not video.filename.startswith("VIRAT_"):
                raise PilotError(f"Expected a VIRAT source video, found {video.filename}")
            if sha256_file(video.source_path) != video.data["source"]["sha256_hash"].lower():
                raise PilotError(f"Original source hash mismatch: {video.filename}")
            for segment, segment_path in zip(
                video.segments,
                video.segment_paths,
                strict=True,
            ):
                if sha256_file(segment_path) != segment["sha256_hash"].lower():
                    raise PilotError(
                        f"Original segment hash mismatch: {segment['segment_id']}"
                    )
        if not any(len(video.segment_paths) >= 3 for video in videos):
            raise PilotError("At least three segments are required for deletion/permutation trials")
        client_module = load_client_module()
        police_client = client_module.FabricClient("Org1MSP")
        forensic_client = client_module.FabricClient("Org2MSP")
        results_file, writer = prepare_results_file()
    except (OSError, PilotError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1

    run_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "_"
        + uuid.uuid4().hex[:10]
    )
    trial_types = ("control", *ATTACK_TYPES)
    trial_number = 0
    failures = 0
    try:
        with results_file:
            for video_index, video in enumerate(videos, start=1):
                for attack_type in trial_types:
                    trial_number += 1
                    row = run_one_trial(
                        police_client=police_client,
                        forensic_client=forensic_client,
                        video=video,
                        all_videos=videos,
                        attack_type=attack_type,
                        run_id=run_id,
                        video_index=video_index,
                        trial_index=trial_number,
                        ffmpeg=ffmpeg,
                        ffprobe=ffprobe,
                    )
                    writer.writerow(row)
                    results_file.flush()
                    print(
                        f"{row['trial_id']}: expected={row['expected_label']} "
                        f"actual={row['actual_label']}"
                    )
                    if row["actual_label"] == "inconclusive" or row["error"]:
                        failures += 1
    except OSError as error:
        print(f"ERROR writing pilot results: {error}", file=sys.stderr)
        return 1

    print(
        f"Pilot run {run_id} finished: {trial_number} trial(s), "
        f"{failures} inconclusive/error trial(s). Results: {RESULTS_PATH}"
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
