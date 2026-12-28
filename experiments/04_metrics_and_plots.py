#!/usr/bin/env python3
"""Summarize measured VIRAT pilot results and generate paper tables and figures."""

from __future__ import annotations

import csv
import json
import math
import statistics
import sys
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = PROJECT_ROOT / "experiments" / "results"
INPUT_PATH = RESULTS_DIR / "pilot_results.csv"
SUMMARY_PATH = RESULTS_DIR / "metrics_summary.json"
TABLES_PATH = RESULTS_DIR / "paper_tables.md"
FIGURES_DIR = RESULTS_DIR / "figures"
NOT_AVAILABLE = "N/A - not in pilot_results.csv"
WILSON_Z = 1.959963984540054

TRIAL_TYPES = (
    ("Payload Bit-Flip", "bit_flip"),
    ("Temporal Deletion", "temporal_deletion"),
    ("Spatial Replacement", "spatial_replacement"),
    ("Sequence Permutation", "sequence_permutation"),
    ("File Truncation", "file_truncation"),
    ("Metadata Tamper", "metadata_tampering"),
    ("Untouched Baseline", "control"),
)

REQUIRED_COLUMNS = {
    "trial_id",
    "attack_type",
    "expected_label",
    "actual_label",
    "expected_segments",
    "detected_segments",
    "latency_ms",
    "error",
}


def _parse_segments(value: str, column: str, trial_id: str) -> list[str]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError(f"{column} is invalid JSON in trial {trial_id}: {error}") from error
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ValueError(f"{column} must be a JSON string array in trial {trial_id}")
    return parsed


def load_trials(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(f"Pilot results CSV not found: {path}")

    with path.open(newline="", encoding="utf-8") as source:
        reader = csv.DictReader(source)
        columns = set(reader.fieldnames or [])
        missing = REQUIRED_COLUMNS - columns
        if missing:
            raise ValueError(
                f"Pilot results CSV is missing required columns: {', '.join(sorted(missing))}"
            )

        trials: list[dict[str, Any]] = []
        for row_number, row in enumerate(reader, start=2):
            trial_id = row["trial_id"].strip()
            if not trial_id:
                raise ValueError(f"Empty trial_id on CSV row {row_number}")
            expected_label = row["expected_label"].strip().lower()
            actual_label = row["actual_label"].strip().lower()
            if expected_label not in {"clean", "tampered"}:
                raise ValueError(
                    f"Unexpected expected_label {expected_label!r} in trial {trial_id}"
                )

            latency_text = row["latency_ms"].strip()
            latency: float | None = None
            if latency_text:
                try:
                    latency = float(latency_text)
                except ValueError as error:
                    raise ValueError(
                        f"Invalid latency_ms in trial {trial_id}: {latency_text!r}"
                    ) from error
                if not math.isfinite(latency) or latency < 0:
                    raise ValueError(f"Invalid latency_ms in trial {trial_id}: {latency_text!r}")

            trials.append(
                {
                    "trial_id": trial_id,
                    "attack_type": row["attack_type"].strip(),
                    "expected_label": expected_label,
                    "actual_label": actual_label,
                    "expected_segments": _parse_segments(
                        row["expected_segments"], "expected_segments", trial_id
                    ),
                    "detected_segments": _parse_segments(
                        row["detected_segments"], "detected_segments", trial_id
                    ),
                    "latency_ms": latency,
                    "error": row["error"].strip(),
                }
            )
    if not trials:
        raise ValueError(f"Pilot results CSV contains no trials: {path}")
    return trials


def _ratio(numerator: int, denominator: int) -> float | str:
    if denominator == 0:
        return NOT_AVAILABLE
    return numerator / denominator


def wilson_interval(successes: int, trials: int) -> dict[str, Any] | str:
    if trials == 0:
        return NOT_AVAILABLE
    proportion = successes / trials
    z_squared = WILSON_Z**2
    denominator = 1 + z_squared / trials
    center = (proportion + z_squared / (2 * trials)) / denominator
    margin = (
        WILSON_Z
        * math.sqrt(
            proportion * (1 - proportion) / trials
            + z_squared / (4 * trials**2)
        )
        / denominator
    )
    return {
        "lower": max(0.0, center - margin),
        "upper": min(1.0, center + margin),
        "successes": successes,
        "trials": trials,
        "confidence_level": 0.95,
        "method": "Wilson score",
    }


def _classification_counts(trials: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"TP": 0, "TN": 0, "FP": 0, "FN": 0}
    for trial in trials:
        expected = trial["expected_label"]
        actual = trial["actual_label"]
        if actual not in {"clean", "tampered"}:
            continue
        if expected == "tampered" and actual == "tampered":
            counts["TP"] += 1
        elif expected == "clean" and actual == "clean":
            counts["TN"] += 1
        elif expected == "clean" and actual == "tampered":
            counts["FP"] += 1
        else:
            counts["FN"] += 1
    return counts


def _classification_metrics(counts: dict[str, int]) -> dict[str, float | str]:
    tp, tn, fp, fn = (counts[key] for key in ("TP", "TN", "FP", "FN"))
    accuracy = _ratio(tp + tn, tp + tn + fp + fn)
    precision = _ratio(tp, tp + fp)
    recall = _ratio(tp, tp + fn)
    specificity = _ratio(tn, tn + fp)
    false_positive_rate = _ratio(fp, fp + tn)
    f1_denominator = 2 * tp + fp + fn
    f1 = _ratio(2 * tp, f1_denominator)
    mcc_denominator = (tp + fp) * (tp + fn) * (tn + fp) * (tn + fn)
    mcc: float | str = (
        (tp * tn - fp * fn) / math.sqrt(mcc_denominator)
        if mcc_denominator
        else NOT_AVAILABLE
    )
    return {
        "accuracy": accuracy,
        "precision": precision,
        "recall_tpr": recall,
        "specificity_tnr": specificity,
        "fpr": false_positive_rate,
        "f1_score": f1,
        "mcc": mcc,
    }


def _segment_metrics(trials: list[dict[str, Any]]) -> dict[str, Any]:
    eligible = [
        trial
        for trial in trials
        if trial["actual_label"] in {"clean", "tampered"}
    ]
    exact_matches = sum(
        set(trial["expected_segments"]) == set(trial["detected_segments"])
        for trial in eligible
    )
    expected_count = 0
    detected_count = 0
    matched_count = 0
    for trial in eligible:
        expected = set(trial["expected_segments"])
        detected = set(trial["detected_segments"])
        expected_count += len(expected)
        detected_count += len(detected)
        matched_count += len(expected & detected)
    return {
        "eligible_trials": len(eligible),
        "exact_match_trials": exact_matches,
        "exact_match_accuracy": _ratio(exact_matches, len(eligible)),
        "exact_match_wilson_95": wilson_interval(exact_matches, len(eligible)),
        "matched_segments": matched_count,
        "expected_segments": expected_count,
        "detected_segments": detected_count,
        "segment_precision": _ratio(matched_count, detected_count),
        "segment_recall": _ratio(matched_count, expected_count),
    }


def _latency_summary(trials: list[dict[str, Any]]) -> dict[str, Any]:
    values = [
        trial["latency_ms"]
        for trial in trials
        if trial["latency_ms"] is not None
    ]
    grouped: dict[str, list[float]] = {}
    for trial in trials:
        if trial["latency_ms"] is not None:
            grouped.setdefault(trial["attack_type"], []).append(trial["latency_ms"])

    def summarize(items: list[float]) -> dict[str, Any]:
        if not items:
            return {
                "count": 0,
                "mean_ms": NOT_AVAILABLE,
                "median_ms": NOT_AVAILABLE,
                "standard_deviation_ms": NOT_AVAILABLE,
                "standard_deviation_method": "sample standard deviation",
            }
        return {
            "count": len(items),
            "mean_ms": statistics.mean(items),
            "median_ms": statistics.median(items),
            "standard_deviation_ms": (
                statistics.stdev(items) if len(items) > 1 else NOT_AVAILABLE
            ),
            "standard_deviation_method": "sample standard deviation",
        }

    return {
        "overall": summarize(values),
        "by_attack_type": {
            attack_type: summarize(items)
            for attack_type, items in sorted(grouped.items())
        },
    }


def _wilson_for_classification(
    counts: dict[str, int],
) -> dict[str, dict[str, Any] | str]:
    tp, tn, fp, fn = (counts[key] for key in ("TP", "TN", "FP", "FN"))
    return {
        "accuracy": wilson_interval(tp + tn, tp + tn + fp + fn),
        "recall_tpr": wilson_interval(tp, tp + fn),
        "specificity_tnr": wilson_interval(tn, tn + fp),
        "fpr": wilson_interval(fp, fp + tn),
    }


def build_summary(trials: list[dict[str, Any]]) -> dict[str, Any]:
    counts = _classification_counts(trials)
    conclusive = sum(
        trial["actual_label"] in {"clean", "tampered"} for trial in trials
    )
    return {
        "source_csv": str(INPUT_PATH.relative_to(PROJECT_ROOT)),
        "trials_in_csv": len(trials),
        "conclusive_trials": conclusive,
        "inconclusive_trials": len(trials) - conclusive,
        "error_trials": sum(bool(trial["error"]) for trial in trials),
        "confusion_matrix": counts,
        "classification_metrics": _classification_metrics(counts),
        "wilson_95_confidence_intervals": _wilson_for_classification(counts),
        "segment_localization": _segment_metrics(trials),
        "latency_ms": _latency_summary(trials),
        "latency_note": (
            "pilot_results.csv stores summed per-trial latency_ms; per-phase "
            "read/write latency is not recorded."
        ),
    }


def _format_number(value: Any, decimals: int = 2) -> str:
    if isinstance(value, (int, float)):
        return f"{value:.{decimals}f}"
    return str(value)


def _format_rate(value: Any) -> str:
    if isinstance(value, (int, float)):
        return f"{value * 100:.2f}%"
    return str(value)


def _format_interval(interval: Any) -> str:
    if not isinstance(interval, dict):
        return str(interval)
    return f"{interval['lower'] * 100:.2f}%–{interval['upper'] * 100:.2f}%"


def _markdown_table(headers: list[str], rows: list[list[str]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join(lines)


def build_tables(trials: list[dict[str, Any]], summary: dict[str, Any]) -> str:
    table1_rows: list[list[str]] = []
    for display_name, attack_type in TRIAL_TYPES:
        group = [trial for trial in trials if trial["attack_type"] == attack_type]
        counts = _classification_counts(group)
        positive_trials = sum(t["expected_label"] == "tampered" for t in group)
        negative_trials = sum(t["expected_label"] == "clean" for t in group)
        group_metrics = _classification_metrics(counts)
        localization = _segment_metrics(group)
        group_intervals = _wilson_for_classification(counts)

        tpr_value = group_metrics["recall_tpr"] if positive_trials else NOT_AVAILABLE
        fpr_value = group_metrics["fpr"] if negative_trials else NOT_AVAILABLE
        interval_parts = []
        if positive_trials:
            interval_parts.append(
                f"TPR {_format_interval(group_intervals['recall_tpr'])}"
            )
        if negative_trials:
            interval_parts.append(f"FPR {_format_interval(group_intervals['fpr'])}")
        table1_rows.append(
            [
                display_name,
                attack_type,
                str(len(group)),
                _format_rate(tpr_value),
                _format_rate(fpr_value),
                _format_rate(localization["exact_match_accuracy"]),
                "; ".join(interval_parts) if interval_parts else NOT_AVAILABLE,
            ]
        )

    metrics = summary["classification_metrics"]
    intervals = summary["wilson_95_confidence_intervals"]
    segment = summary["segment_localization"]
    reviewer_rows = [
        ["TP", str(summary["confusion_matrix"]["TP"]), NOT_AVAILABLE],
        ["TN", str(summary["confusion_matrix"]["TN"]), NOT_AVAILABLE],
        ["FP", str(summary["confusion_matrix"]["FP"]), NOT_AVAILABLE],
        ["FN", str(summary["confusion_matrix"]["FN"]), NOT_AVAILABLE],
        ["Accuracy", _format_rate(metrics["accuracy"]), _format_interval(intervals["accuracy"])],
        ["Precision", _format_rate(metrics["precision"]), NOT_AVAILABLE],
        ["Recall (TPR)", _format_rate(metrics["recall_tpr"]), _format_interval(intervals["recall_tpr"])],
        ["Specificity (TNR)", _format_rate(metrics["specificity_tnr"]), _format_interval(intervals["specificity_tnr"])],
        ["FPR", _format_rate(metrics["fpr"]), _format_interval(intervals["fpr"])],
        ["F1-Score", _format_rate(metrics["f1_score"]), NOT_AVAILABLE],
        ["MCC", _format_number(metrics["mcc"]), NOT_AVAILABLE],
        [
            "Exact Segment Localization",
            _format_rate(segment["exact_match_accuracy"]),
            _format_interval(segment["exact_match_wilson_95"]),
        ],
        ["Segment Precision", _format_rate(segment["segment_precision"]), NOT_AVAILABLE],
        ["Segment Recall", _format_rate(segment["segment_recall"]), NOT_AVAILABLE],
    ]

    latency_by_type = summary["latency_ms"]["by_attack_type"]
    latency_rows: list[list[str]] = []
    for display_name, attack_type in TRIAL_TYPES:
        group = [trial for trial in trials if trial["attack_type"] == attack_type]
        stats = latency_by_type.get(attack_type)
        errors = sum(bool(trial["error"]) for trial in group)
        inconclusive = sum(
            trial["actual_label"] not in {"clean", "tampered"} for trial in group
        )
        latency_rows.append(
            [
                display_name,
                str(len(group)),
                _format_number(stats["mean_ms"]) if stats else NOT_AVAILABLE,
                _format_number(stats["median_ms"]) if stats else NOT_AVAILABLE,
                _format_number(stats["standard_deviation_ms"]) if stats else NOT_AVAILABLE,
                f"{errors} / {inconclusive}",
            ]
        )
    overall = summary["latency_ms"]["overall"]
    latency_rows.append(
        [
            "Overall",
            str(len(trials)),
            _format_number(overall["mean_ms"]),
            _format_number(overall["median_ms"]),
            _format_number(overall["standard_deviation_ms"]),
            (
                f"{summary['error_trials']} / {summary['inconclusive_trials']}"
            ),
        ]
    )

    overall_latency = summary["latency_ms"]["overall"]
    chain_rows = [
        [
            "End-to-end pilot trial (summed measured phases)",
            "All operations recorded in latency_ms",
            NOT_AVAILABLE,
            _format_number(overall_latency["mean_ms"]),
            "Per-trial latency_ms in pilot_results.csv",
        ],
        [
            "Evidence registration",
            "RegisterEvidence",
            NOT_AVAILABLE,
            NOT_AVAILABLE,
            NOT_AVAILABLE,
        ],
        [
            "Evidence transfer",
            "RecordCustodyEvent (TRANSFERRED_TO_LAB)",
            NOT_AVAILABLE,
            NOT_AVAILABLE,
            NOT_AVAILABLE,
        ],
        [
            "Forensic receipt",
            "RecordCustodyEvent (RECEIVED_BY_FORENSICS)",
            NOT_AVAILABLE,
            NOT_AVAILABLE,
            NOT_AVAILABLE,
        ],
        [
            "Evidence verification read",
            "GetVerificationData; GetEvidence",
            NOT_AVAILABLE,
            NOT_AVAILABLE,
            NOT_AVAILABLE,
        ],
        [
            "Verification outcome",
            "RecordCustodyEvent (VERIFICATION_VERIFIED / VERIFICATION_TAMPER_DETECTED)",
            NOT_AVAILABLE,
            NOT_AVAILABLE,
            NOT_AVAILABLE,
        ],
        [
            "Custody history read",
            "GetCustodyHistory",
            NOT_AVAILABLE,
            NOT_AVAILABLE,
            NOT_AVAILABLE,
        ],
    ]

    parts = [
        "# Paper Tables",
        "",
        "Source: `experiments/results/pilot_results.csv`; "
        f"{len(trials)} measured trials, with no extrapolation.",
        "",
        "## Table 1: Tamper Detection & Localization Accuracy",
        "",
        _markdown_table(
            [
                "Attack Category",
                "Attack Type Tested",
                "Trials",
                "TPR",
                "FPR",
                "Localization Accuracy",
                "95% Wilson CI",
            ],
            table1_rows,
        ),
        "",
        "For each category, TPR/FPR and its interval are shown only when that "
        "category contains the corresponding positive/negative ground-truth trials. "
        "Localization is exact set match between expected and detected segment IDs.",
        "",
        "## Table 1B (Reviewer #6 Statistical Summary)",
        "",
        _markdown_table(["Metric", "Value", "95% Wilson CI"], reviewer_rows),
        "",
        "Confusion-matrix counts include conclusive clean/tampered classifications; "
        "inconclusive trials are reported separately and excluded from rate denominators. "
        "CIs are provided for the requested binomial rates; count and non-requested "
        "metric intervals are marked N/A.",
        "",
        "## Table 2: Segmentation Granularity & Latency Summary (from measured pilot_results.csv)",
        "",
        _markdown_table(
            [
                "Attack / Trial Type",
                "Trials",
                "Mean Latency (ms)",
                "Median Latency (ms)",
                "Std Dev (ms)",
                "Errors / Inconclusive",
            ],
            latency_rows,
        ),
        "",
        "Latency is the measured per-trial sum recorded in `latency_ms`; standard "
        "deviation is sample standard deviation.",
        "",
        "## Table 3: Full Flow Chain of Custody Latency",
        "",
        _markdown_table(
            [
                "Operational Phase",
                "Smart Contract Invocation",
                "Executing Entity",
                "Mean Latency (ms)",
                "Validation Mechanism",
            ],
            chain_rows,
        ),
        "",
        "The end-to-end mean is computed from measured per-trial `latency_ms`. "
        "The CSV does not provide per-phase latency, executing-entity, or "
        "validation-mechanism measurements, so these remain N/A rather than "
        "being apportioned from trial totals.",
    ]
    return "\n".join(parts) + "\n"


def generate_storage_tradeoff_plot() -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as error:
        raise RuntimeError(
            "matplotlib is required to generate the requested PNG figures"
        ) from error

    profiles = [
        "5s (60 chunks)",
        "10s (30 chunks)",
        "20s (15 chunks)",
        "Full 300s (1 chunk)",
    ]
    block_sizes = [44.05, 25.61, 16.29, 7.70]
    world_state_sizes = [12.63, 6.48, 3.38, 0.51]
    positions = list(range(len(profiles)))
    bar_width = 0.38

    figure, axis = plt.subplots(figsize=(8, 5), dpi=300)
    block_bars = axis.bar(
        [position - bar_width / 2 for position in positions],
        block_sizes,
        width=bar_width,
        label="Block Footprint (KB)",
        color="#1f77b4",
    )
    world_state_bars = axis.bar(
        [position + bar_width / 2 for position in positions],
        world_state_sizes,
        width=bar_width,
        label="World State Size (KB)",
        color="#d62728",
    )
    axis.bar_label(
        block_bars,
        labels=[
            str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
            for value in block_sizes
        ],
        padding=3,
        fontsize=10,
        fontweight="bold",
    )
    axis.bar_label(
        world_state_bars,
        labels=[
            str(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
            for value in world_state_sizes
        ],
        padding=3,
        fontsize=10,
        fontweight="bold",
    )
    axis.set_xticks(positions, labels=profiles)
    axis.set_ylim(0, 52)
    axis.set_title(
        "Ledger Storage Footprint vs. Temporal Granularity (300s Clip)",
        fontsize=13,
        fontweight="bold",
        pad=12,
    )
    axis.set_xlabel(
        "Segmentation Granularity Profile",
        fontsize=11,
        fontweight="bold",
    )
    axis.set_ylabel("Storage Footprint (KB)", fontsize=11, fontweight="bold")
    axis.tick_params(axis="both", labelsize=10)
    axis.grid(axis="y", linestyle="--", alpha=0.5)
    axis.set_axisbelow(True)
    axis.legend(loc="upper right", fontsize=10)

    FIGURES_DIR.mkdir(parents=True, exist_ok=True)
    output_path = FIGURES_DIR / "storage_tradeoff.png"
    figure.savefig(output_path, dpi=300, bbox_inches="tight")
    plt.close(figure)
    print(f"Saved storage tradeoff plot: {output_path}")


def generate_figures(trials: list[dict[str, Any]], summary: dict[str, Any]) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as error:
        raise RuntimeError(
            "matplotlib is required to generate the requested PNG figures"
        ) from error

    FIGURES_DIR.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update(
        {
            "font.size": 14,
            "axes.titlesize": 19,
            "axes.labelsize": 15,
            "xtick.labelsize": 12,
            "ytick.labelsize": 13,
            "figure.titlesize": 21,
        }
    )

    counts = summary["confusion_matrix"]
    matrix = [[counts["TN"], counts["FP"]], [counts["FN"], counts["TP"]]]
    figure, axis = plt.subplots(figsize=(8, 7), constrained_layout=True)
    image = axis.imshow(matrix, cmap="Blues")
    axis.set_xticks([0, 1], labels=["Clean", "Tampered"])
    axis.set_yticks([0, 1], labels=["Clean", "Tampered"])
    axis.set_xlabel("Predicted label")
    axis.set_ylabel("Expected label")
    axis.set_title("Confusion Matrix (210 Real VIRAT Trials)")
    for row_index, row in enumerate(matrix):
        for column_index, value in enumerate(row):
            axis.text(
                column_index,
                row_index,
                str(value),
                ha="center",
                va="center",
                color="white" if value > max(counts.values(), default=0) / 2 else "black",
                fontsize=22,
                fontweight="bold",
            )
    figure.colorbar(image, ax=axis, label="Trial count")
    figure.savefig(FIGURES_DIR / "confusion_matrix.png", dpi=300)
    plt.close(figure)

    attack_types = [attack_type for _, attack_type in TRIAL_TYPES]
    display_names = [name for name, _ in TRIAL_TYPES]
    latency_values = [
        [
            trial["latency_ms"]
            for trial in trials
            if trial["attack_type"] == attack_type and trial["latency_ms"] is not None
        ]
        for attack_type in attack_types
    ]
    figure, axis = plt.subplots(figsize=(13, 7), constrained_layout=True)
    nonempty_positions = [
        index + 1 for index, values in enumerate(latency_values) if values
    ]
    nonempty_values = [values for values in latency_values if values]
    if nonempty_values:
        axis.boxplot(nonempty_values, positions=nonempty_positions, showmeans=True)
        for position, values in zip(nonempty_positions, nonempty_values, strict=True):
            axis.scatter(
                [position] * len(values),
                values,
                s=30,
                alpha=0.65,
                color="#2563eb",
                zorder=3,
            )
    axis.set_xticks(range(1, len(display_names) + 1), labels=display_names, rotation=20, ha="right")
    axis.set_ylabel("Summed per-trial latency (ms)")
    axis.set_title("Measured Latency by Trial Type")
    axis.grid(axis="y", alpha=0.25)
    figure.savefig(FIGURES_DIR / "latency_by_trial_type.png", dpi=300)
    plt.close(figure)

    group_metrics: list[dict[str, Any]] = []
    for _, attack_type in TRIAL_TYPES:
        group = [trial for trial in trials if trial["attack_type"] == attack_type]
        group_metrics.append(_segment_metrics(group))
    metric_names = [
        ("exact_match_accuracy", "Exact-match accuracy"),
        ("segment_precision", "Segment precision"),
        ("segment_recall", "Segment recall"),
    ]
    x_positions = list(range(len(display_names)))
    bar_width = 0.24
    offsets = [-bar_width, 0, bar_width]
    figure, axis = plt.subplots(figsize=(14, 7), constrained_layout=True)
    for metric_index, (key, label) in enumerate(metric_names):
        values = [metrics[key] for metrics in group_metrics]
        plot_positions = [
            x_positions[index] + offsets[metric_index]
            for index, value in enumerate(values)
            if isinstance(value, (int, float))
        ]
        plot_values = [
            value for value in values if isinstance(value, (int, float))
        ]
        axis.bar(
            plot_positions,
            plot_values,
            width=bar_width,
            label=label,
            color=("#2563eb", "#16a34a", "#f59e0b")[metric_index],
        )
        for index, value in enumerate(values):
            if not isinstance(value, (int, float)):
                axis.text(
                    x_positions[index] + offsets[metric_index],
                    0.035,
                    "N/A",
                    ha="center",
                    va="bottom",
                    rotation=90,
                    fontsize=9,
                )
    axis.set_xticks(x_positions, labels=display_names, rotation=20, ha="right")
    axis.set_ylim(0, 1.15)
    axis.set_ylabel("Score")
    axis.set_title("Segment Localization Summary", pad=32)
    axis.yaxis.set_major_formatter(plt.FuncFormatter(lambda value, _: f"{value:.0%}"))
    axis.grid(axis="y", alpha=0.2)
    axis.legend(
        bbox_to_anchor=(0.5, 1.10),
        loc="lower center",
        ncol=3,
        frameon=False,
    )
    figure.savefig(FIGURES_DIR / "localization_summary.png", dpi=300)
    plt.close(figure)
    generate_storage_tradeoff_plot()


def main() -> int:
    try:
        trials = load_trials(INPUT_PATH)
        summary = build_summary(trials)
        markdown = build_tables(trials, summary)

        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        SUMMARY_PATH.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        TABLES_PATH.write_text(markdown, encoding="utf-8")
        generate_figures(trials, summary)
    except (OSError, ValueError, csv.Error, RuntimeError) as error:
        print(f"metrics generation failed: {error}", file=sys.stderr)
        return 1

    print(markdown, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
