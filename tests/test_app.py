import hashlib
import io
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
                    "evidence_id": "CASE-001",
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

    def test_upload_rejects_path_like_evidence_id(self):
        response = self.client.post(
            "/api/police/upload",
            data={"evidence_id": "../outside"},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
