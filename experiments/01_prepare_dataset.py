#!/usr/bin/env python3
"""Prepare real MP4 source videos and contract-compatible segment manifests."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATASET_DIR = PROJECT_ROOT / "dataset" / "real_cctv"
MANIFEST_DIR = PROJECT_ROOT / "experiments" / "manifests"
SEGMENT_DIR = PROJECT_ROOT / "experiments" / "segments"


class PreparationError(RuntimeError):
    """Raised when a source video cannot be safely prepared."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source_file:
        for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_frame_rate(value: str | None) -> Fraction | None:
    if not value or value == "0/0":
        return None
    try:
        rate = Fraction(value)
    except (ValueError, ZeroDivisionError):
        return None
    return rate if rate > 0 else None


def probe_video(path: Path, ffprobe: str) -> dict[str, Any]:
    command = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        (
            "format=duration,bit_rate,size:"
            "stream=codec_type,codec_name,width,height,avg_frame_rate,"
            "r_frame_rate,duration,bit_rate"
        ),
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as error:
        detail = error.stderr.strip() or str(error)
        raise PreparationError(f"ffprobe failed: {detail}") from error

    try:
        probe = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise PreparationError(f"ffprobe returned invalid JSON: {error}") from error

    streams = probe.get("streams", [])
    video_stream = next(
        (stream for stream in streams if stream.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        raise PreparationError("ffprobe found no video stream")

    format_info = probe.get("format", {})
    duration_value = format_info.get("duration") or video_stream.get("duration")
    try:
        duration = float(duration_value)
    except (TypeError, ValueError) as error:
        raise PreparationError("video duration is missing or invalid") from error
    if not math.isfinite(duration) or duration <= 0:
        raise PreparationError("video duration must be greater than zero")

    frame_rate = parse_frame_rate(video_stream.get("avg_frame_rate"))
    if frame_rate is None:
        frame_rate = parse_frame_rate(video_stream.get("r_frame_rate"))
    if frame_rate is None:
        raise PreparationError("ffprobe could not determine a usable video frame rate")

    bitrate_value = format_info.get("bit_rate") or video_stream.get("bit_rate")
    try:
        bitrate = int(bitrate_value) if bitrate_value else None
    except (TypeError, ValueError):
        bitrate = None

    try:
        file_size = int(format_info.get("size") or path.stat().st_size)
    except (TypeError, ValueError, OSError) as error:
        raise PreparationError(f"could not determine file size: {error}") from error

    width = video_stream.get("width")
    height = video_stream.get("height")
    resolution = f"{width}x{height}" if width and height else None

    return {
        "codec": video_stream.get("codec_name"),
        "resolution": resolution,
        "fps": float(frame_rate),
        "frame_rate": str(frame_rate),
        "duration_seconds": duration,
        "bitrate_bps": bitrate,
        "file_size_bytes": file_size,
    }


def safe_stem(path: Path) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", path.stem).strip("._-")
    return stem or "video"


def prepare_video(
    source: Path,
    *,
    ffmpeg: str,
    ffprobe: str,
    segment_duration: int,
) -> Path:
    relative_source = source.relative_to(DATASET_DIR).as_posix()
    source_hash = sha256_file(source)
    source_info = probe_video(source, ffprobe)

    path_key = hashlib.sha256(relative_source.encode("utf-8")).hexdigest()[:8]
    evidence_id = f"{safe_stem(source)}_{path_key}"
    output_stem = f"{evidence_id}_{segment_duration}s"
    final_segment_dir = SEGMENT_DIR / output_stem
    manifest_path = MANIFEST_DIR / f"{output_stem}.json"

    if final_segment_dir.exists() or manifest_path.exists():
        raise PreparationError(
            "output already exists; refusing to overwrite "
            f"{final_segment_dir} or {manifest_path}"
        )

    frame_rate = Fraction(source_info["frame_rate"])
    gop_frames = max(1, round(float(frame_rate) * segment_duration))
    keyframe_expression = f"expr:gte(t,n_forced*{segment_duration})"
    segment_time_delta = 0.5 / float(frame_rate)

    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    SEGMENT_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix=f".{output_stem}.",
        dir=SEGMENT_DIR,
    ) as staging_name:
        staging_dir = Path(staging_name)
        output_pattern = staging_dir / "segment_%04d.mp4"
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-n",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-r",
            str(frame_rate),
            "-fps_mode",
            "cfr",
            "-g",
            str(gop_frames),
            "-keyint_min",
            str(gop_frames),
            "-sc_threshold",
            "0",
            "-force_key_frames",
            keyframe_expression,
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-f",
            "segment",
            "-segment_time",
            str(segment_duration),
            "-segment_time_delta",
            f"{segment_time_delta:.12f}",
            "-segment_start_number",
            "1",
            "-reset_timestamps",
            "1",
            "-segment_format",
            "mp4",
            str(output_pattern),
        ]
        try:
            subprocess.run(command, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as error:
            detail = error.stderr.strip() or str(error)
            raise PreparationError(f"ffmpeg failed: {detail}") from error

        segment_files = sorted(staging_dir.glob("segment_*.mp4"))
        if not segment_files:
            raise PreparationError("ffmpeg completed without producing any segments")

        segments: list[dict[str, Any]] = []
        for number, segment_path in enumerate(segment_files, start=1):
            segment_info = probe_video(segment_path, ffprobe)
            final_path = final_segment_dir / segment_path.name
            segments.append(
                {
                    "segment_id": f"{evidence_id}_S{number:04d}",
                    "segment_number": number,
                    "start_time_seconds": (number - 1) * segment_duration,
                    "duration_seconds": segment_info["duration_seconds"],
                    "sha256_hash": sha256_file(segment_path),
                    "file_size_bytes": segment_path.stat().st_size,
                    "file": final_path.relative_to(PROJECT_ROOT).as_posix(),
                }
            )

        manifest = {
            "evidence_id": evidence_id,
            "source": {
                "filename": source.name,
                "relative_path": relative_source,
                "resolution": source_info["resolution"],
                "codec": source_info["codec"],
                "fps": source_info["fps"],
                "fps_fraction": source_info["frame_rate"],
                "duration_seconds": source_info["duration_seconds"],
                "bitrate_bps": source_info["bitrate_bps"],
                "file_size_bytes": source_info["file_size_bytes"],
                "sha256_hash": source_hash,
            },
            "segmentation": {
                "segment_duration_seconds": segment_duration,
                "video_codec": "libx264",
                "preset": "medium",
                "crf": 18,
                "fps_mode": "cfr",
                "gop_frames": gop_frames,
                "force_key_frames": keyframe_expression,
                "sc_threshold": 0,
                "threads": 1,
            },
            "segment_count": len(segments),
            "segments": segments,
        }

        if final_segment_dir.exists():
            raise PreparationError(
                f"segment output appeared during processing: {final_segment_dir}"
            )
        staging_dir.rename(final_segment_dir)

    try:
        with manifest_path.open("x", encoding="utf-8") as manifest_file:
            json.dump(manifest, manifest_file, indent=2, sort_keys=True)
            manifest_file.write("\n")
    except FileExistsError as error:
        raise PreparationError(
            f"manifest appeared during processing; refusing to overwrite {manifest_path}"
        ) from error

    return manifest_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Hash real CCTV MP4 files and create deterministic video segments."
    )
    parser.add_argument(
        "--segment-duration",
        type=int,
        choices=(5, 10, 15, 30),
        default=10,
        help="segment duration in seconds (default: 10)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not DATASET_DIR.is_dir():
        print(f"ERROR: dataset directory does not exist: {DATASET_DIR}", file=sys.stderr)
        return 1

    sources = sorted(
        (
            path
            for path in DATASET_DIR.rglob("*")
            if path.is_file() and path.suffix.lower() == ".mp4"
        ),
        key=lambda path: path.relative_to(DATASET_DIR).as_posix(),
    )
    if not sources:
        print(f"ERROR: no real .mp4 files found in {DATASET_DIR}", file=sys.stderr)
        return 1

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        missing = [
            name for name, executable in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe))
            if not executable
        ]
        print(
            f"ERROR: required media tool(s) not found on PATH: {', '.join(missing)}",
            file=sys.stderr,
        )
        return 1

    failures = 0
    for source in sources:
        try:
            manifest_path = prepare_video(
                source,
                ffmpeg=ffmpeg,
                ffprobe=ffprobe,
                segment_duration=args.segment_duration,
            )
        except (OSError, PreparationError, subprocess.SubprocessError) as error:
            print(f"ERROR: {source.relative_to(DATASET_DIR)}: {error}", file=sys.stderr)
            failures += 1
            continue
        print(f"Prepared {source.name}: manifest={manifest_path.relative_to(PROJECT_ROOT)}")

    if failures:
        print(f"Completed with {failures} video(s) failed.", file=sys.stderr)
        return 1

    print(f"Prepared {len(sources)} real video(s) at {args.segment_duration}s per segment.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
