import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app as dashboard


class DashboardRoutesTest(unittest.TestCase):
    def setUp(self):
        self.storage = tempfile.TemporaryDirectory()
        self.storage_root = Path(self.storage.name)
        self.storage_patch = patch.object(dashboard, "STORAGE_ROOT", self.storage_root)
        self.storage_patch.start()
        dashboard.app.config.update(TESTING=True)
        self.client = dashboard.app.test_client()

    def tearDown(self):
        self.storage_patch.stop()
        self.storage.cleanup()

    def test_home_serves_dashboard(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Evidence integrity", response.data)

    def test_dashboard_does_not_offer_court_role(self):
        response = self.client.get("/dashboard?u=officer1")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"court1", response.data)
        self.assertNotIn(b"(Court)", response.data)

        login_response = self.client.get("/login")
        self.assertNotIn(b"court1", login_response.data)
        self.assertNotIn(b"Court Reviewer", login_response.data)

    def test_upload_segments_and_registers_payload(self):
        fabric = Mock()
        fabric.invoke.return_value = {
            "ok": True,
            "tx_id": "a" * 64,
            "latency_ms": 8500,
        }
        dashboard.org1_client = fabric

        def fake_segment(source, output_directory):
            segment = output_directory / "S1.mp4"
            segment.write_bytes(b"segment contents")
            return [segment]

        with patch.object(dashboard, "_segment_video", side_effect=fake_segment):
            response = self.client.post(
                "/api/police/upload",
                data={
                    "evidence_id": " CASE-001 ",
                    "video": (io.BytesIO(b"source video"), "camera.mp4"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["segments"][0]["segment_id"], "S1")
        self.assertEqual(body["tx_id"], "a" * 64)
        payload = fabric.invoke.call_args.args[1]
        self.assertEqual(payload["segment_count"], 1)
        self.assertEqual(
            payload["segments"][0]["sha256_hash"],
            hashlib.sha256(b"segment contents").hexdigest(),
        )
        self.assertTrue((self.storage_root / "CASE-001" / "S1.mp4").exists())
        manifest = json.loads(
            (self.storage_root / "CASE-001" / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(manifest["tx_id"], "a" * 64)

    def test_direct_video_upload_generates_valid_evidence_id(self):
        upload_form = self.client.get("/evidence/upload?u=officer1")
        self.assertIn(
            b'action="/evidence/process?u=officer1"',
            upload_form.data,
        )

        fabric = Mock()
        fabric.invoke.return_value = {"ok": True, "tx_id": "c" * 64}
        dashboard.org1_client = fabric

        def fake_segment(source, output_directory):
            segment = output_directory / "S1.mp4"
            segment.write_bytes(b"segment contents")
            return [segment]

        with patch.object(dashboard, "_segment_video", side_effect=fake_segment):
            response = self.client.post(
                "/evidence/upload/process?u=officer1",
                data={"video_file": (io.BytesIO(b"source video"), "camera.mp4")},
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        self.assertEqual(response.status_code, 200)
        evidence_id = response.request.path.removeprefix("/evidence/")
        self.assertRegex(evidence_id, r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
        self.assertTrue((self.storage_root / evidence_id / "S1.mp4").exists())
        self.assertEqual(fabric.invoke.call_args.args[1]["evidence_id"], evidence_id)
        manifest = json.loads(
            (self.storage_root / evidence_id / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(manifest["tx_id"], "c" * 64)
        self.assertIn(b"ingested and registered successfully", response.data)
        self.assertIn(b"officer1", response.data)

    def test_upload_limit_allows_68_92_mb_video(self):
        self.assertGreaterEqual(
            dashboard.app.config["MAX_CONTENT_LENGTH"],
            68_920_000,
        )

    def test_upload_persists_probed_duration_and_segment_windows(self):
        fabric = Mock()
        fabric.invoke.return_value = {"ok": True, "tx_id": "d" * 64}
        dashboard.org1_client = fabric

        def fake_segment(source, output_directory):
            paths = []
            for number in range(1, 4):
                segment = output_directory / f"S{number}.mp4"
                segment.write_bytes(f"segment {number}".encode())
                paths.append(segment)
            return paths

        with (
            patch.object(dashboard, "_segment_video", side_effect=fake_segment),
            patch.object(dashboard, "_probe_video_duration", return_value=25.5),
        ):
            response = self.client.post(
                "/api/police/upload",
                data={"video": (io.BytesIO(b"video"), "camera.mp4")},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        payload = fabric.invoke.call_args.args[1]
        self.assertEqual(payload["duration_sec"], 25.5)
        self.assertEqual(payload["start_time"], "00:00:00")
        self.assertEqual(payload["end_time"], "00:00:26")
        self.assertEqual(
            [
                (segment["start_time"], segment["end_time"], segment["duration"])
                for segment in payload["segments"]
            ],
            [(0.0, 10.0, 10.0), (10.0, 20.0, 10.0), (20.0, 25.5, 5.5)],
        )
        evidence_id = payload["evidence_id"]
        manifest_path = self.storage_root / evidence_id / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["duration_sec"], 25.5)
        self.assertEqual(
            [
                (segment["start_time"], segment["end_time"], segment["duration"])
                for segment in manifest["segment_timings"]
            ],
            [(0.0, 10.0, 10.0), (10.0, 20.0, 10.0), (20.0, 25.5, 5.5)],
        )

    def test_upload_uses_ffprobe_segment_fallback_when_source_duration_missing(self):
        fabric = Mock()
        fabric.invoke.return_value = {"ok": True, "tx_id": "e" * 64}
        dashboard.org1_client = fabric

        def fake_segment(source, output_directory):
            paths = []
            for number in range(1, 4):
                segment = output_directory / f"S{number}.mp4"
                segment.write_bytes(f"segment {number}".encode())
                paths.append(segment)
            return paths

        with (
            patch.object(dashboard, "_segment_video", side_effect=fake_segment),
            patch.object(
                dashboard,
                "_probe_video_duration",
                side_effect=[None, 10.0, 10.0, 4.25],
            ),
        ):
            response = self.client.post(
                "/api/police/upload",
                data={"video": (io.BytesIO(b"video"), "camera.mp4")},
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        payload = fabric.invoke.call_args.args[1]
        self.assertEqual(payload["duration_source"], "ffprobe_segments")
        self.assertEqual(payload["duration_sec"], 24.25)
        self.assertEqual(payload["segments"][-1]["duration"], 4.25)

    def test_evidence_repository_probes_legacy_segment_durations(self):
        evidence_directory = self.storage_root / "CASE-006"
        evidence_directory.mkdir()
        (evidence_directory / "S1.mp4").write_bytes(b"first")
        (evidence_directory / "S2.mp4").write_bytes(b"last")

        with patch.object(
            dashboard,
            "_probe_video_duration",
            side_effect=[10.0, 4.25],
        ):
            response = self.client.get("/evidence?u=officer1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"00:00:00", response.data)
        self.assertIn(b"00:00:14", response.data)
        self.assertIn(b"14.25s", response.data)
        self.assertNotIn(b"<th>Camera</th>", response.data)
        header_cells = response.data.count(b"<th>") + response.data.count(b"<th ")
        row_cells = response.data.count(b"<td>") + response.data.count(b"<td ")
        self.assertEqual(header_cells, row_cells)

    def test_evidence_detail_header_only_offers_custody_action(self):
        with patch.object(
            dashboard,
            "_available_client",
            side_effect=RuntimeError("Fabric unavailable"),
        ):
            response = self.client.get("/evidence/CASE-007?u=officer1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Chain of Custody", response.data)
        self.assertNotIn(b"Verify Evidence Integrity", response.data)
        self.assertNotIn(b"Forensic Report", response.data)
        self.assertIn(b'href="/blockchain/records"', response.data)
        self.assertIn(b"Off-Chain Video Player", response.data)
        self.assertNotIn(b"Blockchain Record (Fabric-Style Ledger)", response.data)
        self.assertIn(b"Fine-Grained Segment Fingerprints Table", response.data)
        self.assertIn(b"grid-template-columns: minmax(0, 1fr)", response.data)
        self.assertIn(b"Source CCS Recording", response.data)
        self.assertIn(b"Time Window & Duration", response.data)
        self.assertIn(b"Segments Generated", response.data)
        self.assertIn(b"Off-Chain Storage State", response.data)

    def test_evidence_detail_omits_ledger_card_for_missing_ledger_key(self):
        fabric = Mock()
        fabric.query.return_value = {
            "ok": False,
            "not_found": True,
            "state": "NOT_ANCHORED",
            "status": "PENDING",
            "error": "Evidence CASE-008 is not anchored on evidence-channel",
        }
        dashboard.org2_client = fabric

        response = self.client.get("/evidence/CASE-008?u=officer1")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Blockchain Record (Fabric-Style Ledger)", response.data)
        fabric.query.assert_called_once_with("GetEvidence", "CASE-008")

    def test_ledger_explorer_lists_local_evidence_pending_anchor(self):
        (self.storage_root / "CASE-009").mkdir()
        fabric = Mock()
        fabric.query.return_value = {
            "ok": False,
            "not_found": True,
            "state": "NOT_ANCHORED",
            "status": "PENDING",
            "error": "Evidence CASE-009 is not anchored on evidence-channel",
        }
        dashboard.org2_client = fabric

        response = self.client.get("/blockchain/records?u=officer1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"CASE-009", response.data)
        self.assertIn(b"NOT_ANCHORED / PENDING", response.data)
        self.assertIn(b"Retry anchoring", response.data)
        self.assertNotIn(b"endorsement failure", response.data)
        fabric.query.assert_called_once_with("GetEvidence", "CASE-009")

    def test_reanchor_pending_local_evidence_registers_segment_hashes(self):
        evidence_id = "CASE-014"
        evidence_directory = self.storage_root / evidence_id
        evidence_directory.mkdir()
        segment_bytes = [b"segment-one", b"segment-two"]
        for number, content in enumerate(segment_bytes, start=1):
            (evidence_directory / f"S{number}.mp4").write_bytes(content)

        reader = Mock()
        reader.query.return_value = {
            "ok": False,
            "not_found": True,
            "state": "NOT_ANCHORED",
            "status": "PENDING",
            "error": f"Evidence {evidence_id} is not anchored on evidence-channel",
        }
        writer = Mock()
        writer.invoke.return_value = {"ok": True, "tx_id": "d" * 64}
        dashboard.org2_client = reader
        dashboard.org1_client = writer
        timing = {
            "duration_sec": 15.0,
            "duration_source": "ffprobe_segments",
            "start_time": "00:00:00",
            "end_time": "00:00:15",
            "start_time_sec": 0.0,
            "end_time_sec": 15.0,
            "segment_timings": [
                {"start_time": 0.0, "end_time": 10.0, "duration": 10.0},
                {"start_time": 10.0, "end_time": 15.0, "duration": 5.0},
            ],
        }

        with patch.object(dashboard, "_local_video_timing", return_value=timing):
            response = self.client.post(
                f"/evidence/{evidence_id}/reanchor?u=officer1"
            )

        self.assertEqual(response.status_code, 302)
        function, payload = writer.invoke.call_args.args
        self.assertEqual(function, "RegisterEvidence")
        self.assertEqual(payload["evidence_id"], evidence_id)
        self.assertEqual(payload["segment_count"], 2)
        self.assertEqual(
            [segment["sha256_hash"] for segment in payload["segments"]],
            [hashlib.sha256(content).hexdigest() for content in segment_bytes],
        )
        self.assertNotIn("source_sha256", payload)
        saved_manifest = json.loads(
            (evidence_directory / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(saved_manifest["tx_id"], "d" * 64)

    def test_ledger_records_uses_local_source_file_hash_fallback(self):
        evidence_id = "CASE-015"
        evidence_directory = self.storage_root / evidence_id
        evidence_directory.mkdir()
        (evidence_directory / "S1.mp4").write_bytes(b"segment")
        source_bytes = b"original-source-video"
        (evidence_directory / "source.mp4").write_bytes(source_bytes)
        source_hash = hashlib.sha256(source_bytes).hexdigest()

        fabric = Mock()
        fabric.query.side_effect = [
            {
                "ok": True,
                "result": {
                    "evidence_id": evidence_id,
                    "created_by": "police-dashboard-recovery",
                    "segment_count": 1,
                    "segments": [
                        {"segment_id": "S1", "sha256_hash": "b" * 64},
                    ],
                },
            },
            {"ok": True, "result": []},
        ]
        dashboard.org2_client = fabric

        response = self.client.get("/blockchain/records")

        self.assertEqual(response.status_code, 200)
        self.assertIn(source_hash.encode(), response.data)
        self.assertIn(b"LOCAL FALLBACK (not on Fabric)", response.data)
        self.assertIn(b'"segment_count": 1', response.data)
        self.assertIn(b'"segments": [', response.data)

    def test_ledger_records_uses_source_hash_from_local_manifest(self):
        evidence_id = "CASE-018"
        evidence_directory = self.storage_root / evidence_id
        evidence_directory.mkdir()
        (evidence_directory / "S1.mp4").write_bytes(b"segment")
        (evidence_directory / "manifest.json").write_text(
            json.dumps({"source_sha256": "f" * 64}),
            encoding="utf-8",
        )
        fabric = Mock()
        fabric.query.side_effect = [
            {
                "ok": True,
                "result": {
                    "evidence_id": evidence_id,
                    "created_by": "police-dashboard-recovery",
                    "segment_count": 1,
                    "segments": [
                        {"segment_id": "S1", "sha256_hash": "d" * 64},
                    ],
                },
            },
            {"ok": True, "result": []},
        ]
        dashboard.org2_client = fabric

        response = self.client.get("/blockchain/records")

        self.assertEqual(response.status_code, 200)
        self.assertIn(("f" * 64).encode(), response.data)
        self.assertIn(b"LOCAL FALLBACK (not on Fabric)", response.data)

    def test_ledger_records_marks_source_sha_missing_without_video_or_manifest_hash(self):
        evidence_id = "CASE-016"
        evidence_directory = self.storage_root / evidence_id
        evidence_directory.mkdir()
        (evidence_directory / "S1.mp4").write_bytes(b"segment")
        (evidence_directory / "notes.txt").write_text(
            "not a source video",
            encoding="utf-8",
        )
        fabric = Mock()
        fabric.query.side_effect = [
            {
                "ok": True,
                "result": {
                    "evidence_id": evidence_id,
                    "created_by": "police-dashboard-recovery",
                    "segment_count": 1,
                    "segments": [
                        {"segment_id": "S1", "sha256_hash": "c" * 64},
                    ],
                },
            },
            {"ok": True, "result": []},
        ]
        dashboard.org2_client = fabric

        response = self.client.get("/blockchain/records")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"MISSING / PENDING", response.data)
        self.assertIn(b"No source video or hash found locally", response.data)
        self.assertNotIn(b"Not available", response.data)

    def test_ledger_records_rejects_segment_count_mismatch(self):
        evidence_id = "CASE-017"
        (self.storage_root / evidence_id).mkdir()
        fabric = Mock()
        fabric.query.return_value = {
            "ok": True,
            "result": {
                "evidence_id": evidence_id,
                "created_by": "police-dashboard-recovery",
                "segment_count": 2,
                "segments": [
                    {"segment_id": "S1", "sha256_hash": "e" * 64},
                ],
            },
        }
        dashboard.org2_client = fabric

        response = self.client.get("/blockchain/records")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"segment_count does not match", response.data)
        self.assertNotIn(b'"sha256_hash": "eeee', response.data)

    def test_ledger_explorer_keeps_peer_errors_distinct_from_pending(self):
        (self.storage_root / "CASE-010").mkdir()
        fabric = Mock()
        fabric.query.return_value = {
            "ok": False,
            "error": "peer connection refused",
        }
        dashboard.org2_client = fabric

        response = self.client.get("/blockchain/records")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"peer connection refused", response.data)
        self.assertNotIn(b"NOT_ANCHORED / PENDING", response.data)

    def test_fabric_client_normalizes_missing_key_but_not_peer_errors(self):
        client_type = dashboard.fabric_module.FabricClient
        client = client_type.__new__(client_type)
        client.peer = "peer"
        client.peer_address = "localhost:9051"
        client.peer_tls_root = "/tmp/org2-cert.pem"
        missing_key_error = (
            'Error: endorsement failure during query. response: status:500 '
            'message:"Evidence CASE-011 does not exist"'
        )
        with patch.object(
            client,
            "_run",
            return_value={"ok": False, "error": missing_key_error},
        ) as run:
            missing = client.query("GetEvidence", "CASE-011")

        self.assertEqual(missing["state"], "NOT_ANCHORED")
        self.assertEqual(missing["status"], "PENDING")
        self.assertNotIn("endorsement failure", missing["error"])
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-C") + 1], "evidence-channel")
        self.assertEqual(command[command.index("-n") + 1], "evidence")
        query = json.loads(command[command.index("-c") + 1])
        self.assertEqual(query, {"function": "GetEvidence", "Args": ["CASE-011"]})

        with patch.object(
            client,
            "_run",
            return_value={"ok": False, "error": "peer connection refused"},
        ):
            peer_error = client.query("GetEvidence", "CASE-011")
        self.assertFalse(peer_error.get("not_found", False))
        self.assertEqual(peer_error["error"], "peer connection refused")

    def test_fabric_client_invokes_matching_registration_and_waits_for_commit(self):
        client_type = dashboard.fabric_module.FabricClient
        client = client_type.__new__(client_type)
        client.peer = "peer"
        client.timeout_seconds = 30
        client.orderer_ca = "/tmp/orderer-cert.pem"
        with (
            patch.object(client, "_channel_height", return_value=(5, None)),
            patch.object(
                client,
                "_run",
                return_value={
                    "ok": True,
                    "result": "Chaincode invoke successful",
                    "latency_ms": 12.0,
                    "tx_id": "a" * 64,
                },
            ) as run,
        ):
            result = client.invoke(
                "RegisterEvidence",
                {"evidence_id": "CASE-012", "segment_count": 0, "segments": []},
            )

        self.assertTrue(result["ok"])
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-C") + 1], "evidence-channel")
        self.assertEqual(command[command.index("-n") + 1], "evidence")
        self.assertIn("--waitForEvent", command)
        invocation = json.loads(command[command.index("-c") + 1])
        self.assertEqual(invocation["function"], "RegisterEvidence")
        self.assertEqual(
            json.loads(invocation["Args"][0])["evidence_id"],
            "CASE-012",
        )

    def test_empty_fabric_block_has_no_transaction_ids(self):
        self.assertEqual(
            dashboard.fabric_module._block_transaction_ids(b"\x12\x00", b"missing"),
            [],
        )

    def test_verification_returns_mismatch_matrix(self):
        evidence_directory = self.storage_root / "CASE-002"
        evidence_directory.mkdir()
        (evidence_directory / "S1.mp4").write_bytes(b"original")
        (evidence_directory / "S2.mp4").write_bytes(b"changed")
        fabric = Mock()
        fabric.query.return_value = {
            "ok": True,
            "result": {
                "S1": hashlib.sha256(b"original").hexdigest(),
                "S2": hashlib.sha256(b"expected").hexdigest(),
            },
        }
        dashboard.org2_client = fabric

        response = self.client.get("/api/forensic/verify/CASE-002")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "TAMPER_DETECTED")
        self.assertEqual([row["verified"] for row in body["segments"]], [True, False])
        fabric.query.assert_called_once_with("GetVerificationData", "CASE-002")

    def test_custody_maps_status_to_chaincode_event(self):
        fabric = Mock()
        fabric.invoke.return_value = {"ok": True, "tx_id": "b" * 64}
        dashboard.org2_client = fabric

        response = self.client.post(
            "/api/forensic/custody",
            json={
                "evidence_id": "CASE-003",
                "status": "TAMPER_DETECTED",
                "tampered_segments": ["S2"],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(fabric.invoke.call_args.args[0], "RecordCustodyEvent")
        event = fabric.invoke.call_args.args[1]
        self.assertEqual(event["event_type"], "VERIFICATION_TAMPER_DETECTED")
        self.assertEqual(event["tampered_segments"], ["S2"])

    def test_blockchain_records_loads_evidence_from_fabric(self):
        evidence_directory = self.storage_root / "CASE-004"
        evidence_directory.mkdir()
        (evidence_directory / "S1.mp4").write_bytes(b"segment")
        fabric = Mock()
        fabric.query.side_effect = [
            {
                "ok": True,
                "result": {
                    "evidence_id": "CASE-004",
                    "created_by": "police-dashboard",
                    "source_sha256": "a" * 64,
                    "source_metadata": {"file_name": "camera.mp4"},
                    "segment_count": 1,
                    "segments": [{"segment_id": "S1", "sha256_hash": "b" * 64}],
                },
            },
            {
                "ok": True,
                "result": [
                    {
                        "event_id": "CASE-004_REGISTERED",
                        "evidence_id": "CASE-004",
                        "user_id": "police-dashboard",
                        "event_type": "REGISTERED",
                        "timestamp": "2027-01-01T08:00:00Z",
                        "msp_id": "Org1MSP",
                    }
                ],
            },
        ]
        dashboard.org2_client = fabric

        response = self.client.get("/blockchain/records")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"CASE-004", response.data)
        self.assertIn(b"camera.mp4", response.data)
        self.assertIn(b"2027-01-01T08:00:00Z", response.data)
        self.assertIn(b'"segment_count": 1', response.data)
        self.assertIn(b'"segments": [', response.data)
        self.assertEqual(
            [call.args for call in fabric.query.call_args_list],
            [
                ("GetEvidence", "CASE-004"),
                ("GetCustodyHistory", "CASE-004"),
            ],
        )

    def test_custody_page_loads_events_from_fabric(self):
        fabric = Mock()
        fabric.query.return_value = {
            "ok": True,
            "result": [
                {
                    "event_id": "CASE-005_REGISTERED",
                    "evidence_id": "CASE-005",
                    "user_id": "police-dashboard",
                    "event_type": "REGISTERED",
                    "timestamp": "2027-01-01T08:01:00Z",
                    "remarks": "Evidence registered",
                    "msp_id": "Org1MSP",
                }
            ],
        }
        dashboard.org2_client = fabric

        response = self.client.get("/evidence/CASE-005/custody")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"CASE-005_REGISTERED", response.data)
        self.assertIn(b"REGISTERED", response.data)
        self.assertIn(b"2027-01-01T08:01:00Z", response.data)
        fabric.query.assert_called_once_with("GetCustodyHistory", "CASE-005")

    def test_upload_rejects_path_like_evidence_id(self):
        response = self.client.post(
            "/api/police/upload",
            data={"evidence_id": "../outside"},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
