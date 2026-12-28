# Paper Tables

Source: `experiments/results/pilot_results.csv`; 210 measured trials, with no extrapolation.

## Table 1: Tamper Detection & Localization Accuracy

| Attack Category | Attack Type Tested | Trials | TPR | FPR | Localization Accuracy | 95% Wilson CI |
| --- | --- | --- | --- | --- | --- | --- |
| Payload Bit-Flip | bit_flip | 30 | 100.00% | N/A - not in pilot_results.csv | 100.00% | TPR 88.65%–100.00% |
| Temporal Deletion | temporal_deletion | 30 | 100.00% | N/A - not in pilot_results.csv | 0.00% | TPR 88.65%–100.00% |
| Spatial Replacement | spatial_replacement | 30 | 100.00% | N/A - not in pilot_results.csv | 100.00% | TPR 88.65%–100.00% |
| Sequence Permutation | sequence_permutation | 30 | 100.00% | N/A - not in pilot_results.csv | 100.00% | TPR 88.65%–100.00% |
| File Truncation | file_truncation | 30 | 100.00% | N/A - not in pilot_results.csv | 100.00% | TPR 88.65%–100.00% |
| Metadata Tamper | metadata_tampering | 30 | 100.00% | N/A - not in pilot_results.csv | 0.00% | TPR 88.65%–100.00% |
| Untouched Baseline | control | 30 | N/A - not in pilot_results.csv | 0.00% | 100.00% | FPR 0.00%–11.35% |

For each category, TPR/FPR and its interval are shown only when that category contains the corresponding positive/negative ground-truth trials. Localization is exact set match between expected and detected segment IDs.

## Table 1B (Reviewer #6 Statistical Summary)

| Metric | Value | 95% Wilson CI |
| --- | --- | --- |
| TP | 180 | N/A - not in pilot_results.csv |
| TN | 30 | N/A - not in pilot_results.csv |
| FP | 0 | N/A - not in pilot_results.csv |
| FN | 0 | N/A - not in pilot_results.csv |
| Accuracy | 100.00% | 98.20%–100.00% |
| Precision | 100.00% | N/A - not in pilot_results.csv |
| Recall (TPR) | 100.00% | 97.91%–100.00% |
| Specificity (TNR) | 100.00% | 88.65%–100.00% |
| FPR | 0.00% | 0.00%–11.35% |
| F1-Score | 100.00% | N/A - not in pilot_results.csv |
| MCC | 1.00 | N/A - not in pilot_results.csv |
| Exact Segment Localization | 71.43% | 64.98%–77.11% |
| Segment Precision | 70.00% | N/A - not in pilot_results.csv |
| Segment Recall | 100.00% | N/A - not in pilot_results.csv |

Confusion-matrix counts include conclusive clean/tampered classifications; inconclusive trials are reported separately and excluded from rate denominators. CIs are provided for the requested binomial rates; count and non-requested metric intervals are marked N/A.

## Table 2: Segmentation Granularity & Latency Summary (from measured pilot_results.csv)

| Attack / Trial Type | Trials | Mean Latency (ms) | Median Latency (ms) | Std Dev (ms) | Errors / Inconclusive |
| --- | --- | --- | --- | --- | --- |
| Payload Bit-Flip | 30 | 8668.96 | 8659.47 | 41.87 | 0 / 0 |
| Temporal Deletion | 30 | 8673.43 | 8667.11 | 46.17 | 0 / 0 |
| Spatial Replacement | 30 | 8667.51 | 8657.97 | 36.92 | 0 / 0 |
| Sequence Permutation | 30 | 8660.24 | 8662.30 | 34.60 | 0 / 0 |
| File Truncation | 30 | 8667.03 | 8671.08 | 34.58 | 0 / 0 |
| Metadata Tamper | 30 | 8668.94 | 8655.66 | 47.15 | 0 / 0 |
| Untouched Baseline | 30 | 8700.97 | 8679.38 | 136.09 | 0 / 0 |
| Overall | 210 | 8672.44 | 8664.49 | 63.94 | 0 / 0 |

Latency is the measured per-trial sum recorded in `latency_ms`; standard deviation is sample standard deviation.

## Table 3: Full Flow Chain of Custody Latency

| Operational Phase | Smart Contract Invocation | Executing Entity | Mean Latency (ms) | Validation Mechanism |
| --- | --- | --- | --- | --- |
| End-to-end pilot trial (summed measured phases) | All operations recorded in latency_ms | N/A - not in pilot_results.csv | 8672.44 | Per-trial latency_ms in pilot_results.csv |
| Evidence registration | RegisterEvidence | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv |
| Evidence transfer | RecordCustodyEvent (TRANSFERRED_TO_LAB) | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv |
| Forensic receipt | RecordCustodyEvent (RECEIVED_BY_FORENSICS) | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv |
| Evidence verification read | GetVerificationData; GetEvidence | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv |
| Verification outcome | RecordCustodyEvent (VERIFICATION_VERIFIED / VERIFICATION_TAMPER_DETECTED) | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv |
| Custody history read | GetCustodyHistory | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv | N/A - not in pilot_results.csv |

The end-to-end mean is computed from measured per-trial `latency_ms`. The CSV does not provide per-phase latency, executing-entity, or validation-mechanism measurements, so these remain N/A rather than being apportioned from trial totals.
