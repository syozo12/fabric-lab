#!/usr/bin/env python3
"""Use the existing Fabric CLI and running evidence network."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLES_DIR = Path(os.environ.get("FABRIC_SAMPLES_DIR", "/workspaces/fabric-samples"))
FABRIC_BIN_DIR = SAMPLES_DIR / "bin"
PEER_CLI = Path(os.environ.get("FABRIC_PEER_CLI", FABRIC_BIN_DIR / "peer"))
CHANNEL = "evidence-channel"
CHAINCODE = "evidence"
ORDERER_ADDRESS = "localhost:7050"
ORDERER_TLS_HOSTNAME = "orderer.example.com"
DEFAULT_TIMEOUT_SECONDS = 60

ORGANIZATIONS = {
    "Org1MSP": {
        "host_peer_address": "localhost:7051",
        "msp_path": (
            SAMPLES_DIR
            / "test-network/organizations/peerOrganizations/org1.example.com/"
            "users/Admin@org1.example.com/msp"
        ),
        "peer_tls_root": (
            SAMPLES_DIR
            / "test-network/organizations/peerOrganizations/org1.example.com/"
            "tlsca/tlsca.org1.example.com-cert.pem"
        ),
    },
    "Org2MSP": {
        "host_peer_address": "localhost:9051",
        "msp_path": (
            SAMPLES_DIR
            / "test-network/organizations/peerOrganizations/org2.example.com/"
            "users/Admin@org2.example.com/msp"
        ),
        "peer_tls_root": (
            SAMPLES_DIR
            / "test-network/organizations/peerOrganizations/org2.example.com/"
            "tlsca/tlsca.org2.example.com-cert.pem"
        ),
    },
}

ORDERER_TLS_ROOT = (
    SAMPLES_DIR
    / "test-network/organizations/ordererOrganizations/example.com/"
    "tlsca/tlsca.example.com-cert.pem"
)


class FabricClientError(RuntimeError):
    """Raised when the existing Fabric CLI or its configuration is unavailable."""


def _wire_fields(message: bytes) -> list[tuple[int, int, bytes | int]]:
    """Decode protobuf wire fields needed to read block transaction IDs."""
    fields: list[tuple[int, int, bytes | int]] = []
    offset = 0

    def read_varint(data: bytes, start: int) -> tuple[int, int]:
        value = 0
        shift = 0
        while start < len(data):
            byte = data[start]
            start += 1
            value |= (byte & 0x7F) << shift
            if byte < 0x80:
                return value, start
            shift += 7
            if shift >= 70:
                break
        raise ValueError("invalid protobuf varint")

    while offset < len(message):
        tag, offset = read_varint(message, offset)
        field_number, wire_type = tag >> 3, tag & 0x07
        if field_number == 0:
            raise ValueError("invalid protobuf field number")
        if wire_type == 0:
            value, offset = read_varint(message, offset)
            fields.append((field_number, wire_type, value))
        elif wire_type == 1:
            end = offset + 8
            if end > len(message):
                raise ValueError("truncated fixed64 protobuf field")
            fields.append((field_number, wire_type, message[offset:end]))
            offset = end
        elif wire_type == 2:
            length, offset = read_varint(message, offset)
            end = offset + length
            if end > len(message):
                raise ValueError("truncated length-delimited protobuf field")
            fields.append((field_number, wire_type, message[offset:end]))
            offset = end
        elif wire_type == 5:
            end = offset + 4
            if end > len(message):
                raise ValueError("truncated fixed32 protobuf field")
            fields.append((field_number, wire_type, message[offset:end]))
            offset = end
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")
    return fields


def _length_delimited(message: bytes, field_number: int) -> list[bytes]:
    return [
        value
        for number, wire_type, value in _wire_fields(message)
        if number == field_number and wire_type == 2 and isinstance(value, bytes)
    ]


def _first_length_delimited(message: bytes, field_number: int) -> bytes | None:
    values = _length_delimited(message, field_number)
    return values[0] if values else None


def _block_transaction_ids(block_bytes: bytes, marker: bytes) -> list[str]:
    block_data = _first_length_delimited(block_bytes, 2)
    if block_data is None:
        return []

    transaction_ids: list[str] = []
    for envelope in _length_delimited(block_data, 1):
        if marker not in envelope:
            continue
        payload = _first_length_delimited(envelope, 1)
        if payload is None:
            continue
        header = _first_length_delimited(payload, 1)
        if header is None:
            continue
        channel_header = _first_length_delimited(header, 1)
        if channel_header is None:
            continue
        tx_id = _first_length_delimited(channel_header, 5)
        if tx_id is not None:
            transaction_ids.append(tx_id.decode("utf-8"))
    return transaction_ids


class FabricClient:
    def __init__(self, msp_id: str, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS):
        if msp_id not in ORGANIZATIONS:
            raise FabricClientError(f"Unsupported caller MSP identity: {msp_id}")
        if timeout_seconds < 1:
            raise FabricClientError("timeout must be at least one second")

        self.msp_id = msp_id
        self.organization = ORGANIZATIONS[msp_id]
        self.timeout_seconds = timeout_seconds
        self.peer = str(PEER_CLI)
        self.orderer_ca = str(ORDERER_TLS_ROOT)
        self.peer_address = str(self.organization["host_peer_address"])
        self.peer_tls_root = str(self.organization["peer_tls_root"])
        self.environment = os.environ.copy()
        self.environment.update(
            {
                "PATH": f"{FABRIC_BIN_DIR}:{os.environ.get('PATH', '')}",
                "FABRIC_CFG_PATH": str(SAMPLES_DIR / "config"),
                "CORE_PEER_TLS_ENABLED": "true",
                "CORE_PEER_LOCALMSPID": msp_id,
                "CORE_PEER_MSPCONFIGPATH": str(self.organization["msp_path"]),
                "CORE_PEER_ADDRESS": self.peer_address,
                "CORE_PEER_TLS_ROOTCERT_FILE": self.peer_tls_root,
            }
        )
        self._check_configuration()

    def _check_configuration(self) -> None:
        required_paths = (
            Path(self.peer),
            Path(self.environment["FABRIC_CFG_PATH"]),
            Path(self.environment["CORE_PEER_MSPCONFIGPATH"]),
            ORDERER_TLS_ROOT,
            Path(self.peer_tls_root),
        )
        missing = [str(path) for path in required_paths if not path.exists()]
        if missing:
            raise FabricClientError(
                "Required existing Fabric CLI/configuration path(s) are missing: "
                + ", ".join(missing)
            )

    def _base_command(self) -> list[str]:
        return [self.peer]

    def _run(
        self,
        command: Sequence[str],
        *,
        started_at: float | None = None,
    ) -> dict[str, Any]:
        start = time.perf_counter() if started_at is None else started_at
        try:
            process = subprocess.run(
                list(command),
                check=False,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                env=self.environment,
            )
        except subprocess.TimeoutExpired as error:
            latency_ms = round((time.perf_counter() - start) * 1000, 3)
            partial = error.stderr or error.stdout or ""
            message = partial.strip() or (
                f"Fabric CLI command timed out after {self.timeout_seconds} seconds; "
                "transaction outcome may be unknown"
            )
            return {
                "ok": False,
                "error": message,
                "latency_ms": latency_ms,
                "tx_id": self._extract_tx_id(message),
            }
        except OSError as error:
            return {
                "ok": False,
                "error": str(error),
                "latency_ms": round((time.perf_counter() - start) * 1000, 3),
                "tx_id": None,
            }

        latency_ms = round((time.perf_counter() - start) * 1000, 3)
        output = process.stdout.strip()
        error_output = process.stderr.strip()
        combined = "\n".join(part for part in (output, error_output) if part)
        tx_id = self._extract_tx_id(combined)
        if process.returncode != 0:
            return {
                "ok": False,
                "error": combined or f"Fabric CLI exited with status {process.returncode}",
                "latency_ms": latency_ms,
                "tx_id": tx_id,
            }

        return {
            "ok": True,
            "result": self._parse_result(output),
            "latency_ms": latency_ms,
            "tx_id": tx_id,
        }

    @staticmethod
    def _extract_tx_id(output: str) -> str | None:
        match = re.search(
            r"\b(?:tx(?:_?id)?|transaction(?:\s+id)?)\s*[:=]\s*([0-9a-fA-F]{64})\b",
            output,
            re.IGNORECASE,
        )
        return match.group(1).lower() if match else None

    @staticmethod
    def _parse_result(output: str) -> Any:
        if not output:
            return None
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            return output

    @staticmethod
    def _is_missing_evidence_error(output: str, evidence_id: str) -> bool:
        message = re.search(
            r'message:\s*"Evidence ([^"\r\n]+) does not exist"',
            output,
        )
        if message is not None and message.group(1) == evidence_id:
            return True
        return output.strip() in {
            f"Evidence {evidence_id} does not exist",
            f"Error: Evidence {evidence_id} does not exist",
        }

    def query(self, function: str, evidence_id: str) -> dict[str, Any]:
        if function not in (
            "GetVerificationData",
            "GetEvidence",
            "GetCustodyHistory",
        ):
            return {
                "ok": False,
                "error": f"{function} is not a supported read-only contract function",
                "latency_ms": 0.0,
                "tx_id": None,
            }
        if not evidence_id.strip():
            return {
                "ok": False,
                "error": "evidence_id must not be empty",
                "latency_ms": 0.0,
                "tx_id": None,
            }

        constructor = json.dumps(
            {"function": function, "Args": [evidence_id]},
            separators=(",", ":"),
        )
        command = [
            *self._base_command(),
            "chaincode",
            "query",
            "-C",
            CHANNEL,
            "-n",
            CHAINCODE,
            "-c",
            constructor,
            "--peerAddresses",
            self.peer_address,
            "--tlsRootCertFiles",
            self.peer_tls_root,
        ]
        result = self._run(command)
        if not result["ok"] and self._is_missing_evidence_error(
            str(result.get("error", "")),
            evidence_id,
        ):
            result.update(
                {
                    "error": f"Evidence {evidence_id} is not anchored on {CHANNEL}",
                    "not_found": True,
                    "state": "NOT_ANCHORED",
                    "status": "PENDING",
                }
            )
            return result
        if result["ok"]:
            result["transaction_id_note"] = (
                "Read-only evaluate call; the peer CLI does not expose its proposal "
                "transaction ID, and no committed transaction ID exists."
            )
            result["tx_id"] = None
        return result

    def _channel_height(self) -> tuple[int | None, dict[str, Any] | None]:
        command = [
            *self._base_command(),
            "channel",
            "getinfo",
            "-c",
            CHANNEL,
        ]
        result = self._run(command)
        if not result["ok"]:
            return None, result
        match = re.search(r"Blockchain info:\s*(\{.*\})", str(result["result"]))
        if not match:
            return None, {
                "ok": False,
                "error": f"Could not parse live channel height: {result['result']}",
                "latency_ms": result["latency_ms"],
                "tx_id": None,
            }
        try:
            height = int(json.loads(match.group(1))["height"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            return None, {
                "ok": False,
                "error": f"Could not parse live channel height: {error}",
                "latency_ms": result["latency_ms"],
                "tx_id": None,
            }
        return height, None

    def _find_committed_tx_id(
        self,
        first_block: int,
        marker: bytes,
    ) -> tuple[str | None, str | None]:
        end_height, error = self._channel_height()
        if error is not None:
            return None, str(error["error"])
        assert end_height is not None

        for block_number in range(first_block, end_height):
            with tempfile.TemporaryDirectory(prefix="fabric-evidence-block-") as tmp_dir:
                block_path = Path(tmp_dir) / f"block-{block_number}.block"
                command = [
                    *self._base_command(),
                    "channel",
                    "fetch",
                    str(block_number),
                    str(block_path),
                    "-c",
                    CHANNEL,
                    "--cafile",
                    self.orderer_ca,
                    "--tls",
                    "--ordererTLSHostnameOverride",
                    ORDERER_TLS_HOSTNAME,
                    "-o",
                    ORDERER_ADDRESS,
                ]
                result = self._run(command)
                if not result["ok"]:
                    return None, str(result["error"])
                try:
                    tx_ids = _block_transaction_ids(block_path.read_bytes(), marker)
                except (OSError, UnicodeDecodeError, ValueError) as error:
                    return None, f"Could not inspect committed block {block_number}: {error}"
                if tx_ids:
                    return tx_ids[-1], None

        return None, "No committed transaction containing the submitted identifier was found"

    def invoke(self, function: str, payload: dict[str, Any]) -> dict[str, Any]:
        if function not in ("RegisterEvidence", "RecordCustodyEvent"):
            return {
                "ok": False,
                "error": f"{function} is not a supported write contract function",
                "latency_ms": 0.0,
                "tx_id": None,
            }
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "error": f"{function} payload must be a JSON object",
                "latency_ms": 0.0,
                "tx_id": None,
            }

        marker_value = (
            payload.get("evidence_id")
            if function == "RegisterEvidence"
            else payload.get("event_id")
        )
        if not isinstance(marker_value, str) or not marker_value:
            required_field = "evidence_id" if function == "RegisterEvidence" else "event_id"
            return {
                "ok": False,
                "error": f"{function} payload must include a non-empty {required_field}",
                "latency_ms": 0.0,
                "tx_id": None,
            }

        starting_height, error = self._channel_height()
        if error is not None:
            return error
        assert starting_height is not None

        argument = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        constructor = json.dumps(
            {"function": function, "Args": [argument]},
            separators=(",", ":"),
            ensure_ascii=False,
        )
        org1 = ORGANIZATIONS["Org1MSP"]
        org2 = ORGANIZATIONS["Org2MSP"]
        command = [
            *self._base_command(),
            "chaincode",
            "invoke",
            "-C",
            CHANNEL,
            "-n",
            CHAINCODE,
            "-c",
            constructor,
            "--peerAddresses",
            str(org1["host_peer_address"]),
            "--tlsRootCertFiles",
            str(org1["peer_tls_root"]),
            "--peerAddresses",
            str(org2["host_peer_address"]),
            "--tlsRootCertFiles",
            str(org2["peer_tls_root"]),
            "--waitForEvent",
            "--waitForEventTimeout",
            f"{self.timeout_seconds}s",
            "--cafile",
            self.orderer_ca,
            "--tls",
            "--ordererTLSHostnameOverride",
            ORDERER_TLS_HOSTNAME,
            "-o",
            ORDERER_ADDRESS,
        ]
        result = self._run(command)
        if not result["ok"]:
            return result

        transaction_latency = result["latency_ms"]
        tx_id = result["tx_id"]
        if tx_id is None:
            tx_id, tx_error = self._find_committed_tx_id(
                starting_height,
                marker_value.encode("utf-8"),
            )
            if tx_error is not None:
                return {
                    "ok": False,
                    "error": (
                        "The peer CLI reported success, but the committed transaction "
                        f"ID could not be verified: {tx_error}"
                    ),
                    "latency_ms": transaction_latency,
                    "tx_id": None,
                }

        return {
            "ok": True,
            "result": result["result"],
            "latency_ms": transaction_latency,
            "tx_id": tx_id,
        }


def _read_json_object(value: str) -> dict[str, Any]:
    if value == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(value).read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("payload must be a JSON object")
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Invoke or query the real evidence chaincode on evidence-channel."
    )
    parser.add_argument(
        "--org",
        choices=tuple(ORGANIZATIONS),
        default="Org1MSP",
        help="caller identity (default: Org1MSP)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"CLI command timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="read EVD001 using GetEvidence; does not write to the ledger",
    )
    subparsers = parser.add_subparsers(dest="function")

    for function in ("GetVerificationData", "GetEvidence", "GetCustodyHistory"):
        subparser = subparsers.add_parser(function)
        subparser.add_argument("evidence_id")

    for function in ("RegisterEvidence", "RecordCustodyEvent"):
        subparser = subparsers.add_parser(function)
        subparser.add_argument(
            "json_file",
            help="path to a JSON object, or '-' to read it from standard input",
        )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.self_test and args.function:
        parser.error("--self-test cannot be combined with a contract function")
    if not args.self_test and not args.function:
        parser.error("choose --self-test or an exact contract function name")

    try:
        client = FabricClient(args.org, args.timeout)
        if args.self_test:
            result = client.query("GetEvidence", "EVD001")
        elif args.function in (
            "GetVerificationData",
            "GetEvidence",
            "GetCustodyHistory",
        ):
            result = client.query(args.function, args.evidence_id)
        else:
            try:
                payload = _read_json_object(args.json_file)
            except (OSError, json.JSONDecodeError, ValueError) as error:
                result = {
                    "ok": False,
                    "error": str(error),
                    "latency_ms": 0.0,
                    "tx_id": None,
                }
            else:
                result = client.invoke(args.function, payload)
    except (FabricClientError, OSError) as error:
        result = {
            "ok": False,
            "error": str(error),
            "latency_ms": 0.0,
            "tx_id": None,
        }

    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
