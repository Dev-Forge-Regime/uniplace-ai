import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.services.anomaly import contract_anomaly


class ContractAnomalyTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app, raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.enterContext(patch.object(contract_anomaly, "publish_action_event", return_value={"status": "disabled"}))

    def evaluate(self, **fields):
        response = self.client.post("/api/v1/ai/contracts/anomaly-detections", json={"userId": "fixture", **fields})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_zero_score_does_not_receive_the_missing_score_default(self):
        for score, expected in ((0, 0.30), ("0", 0.30), (0.01, 0.31)):
            fields = {"patternScore": score, "contractCount": 5, "contractSt": "requested"}
            for payload in (fields, {"slots": fields}):
                with self.subTest(payload=payload):
                    result = self.evaluate(**payload)
                    self.assertAlmostEqual(result["confidence"], expected)
                    self.assertEqual(result["metadata"]["action"], "ALLOW")

    def test_missing_and_invalid_scores_retain_the_default(self):
        self.assertEqual(self.evaluate()["confidence"], 0.35)
        for invalid in (None, True, False, "NaN", "Infinity", "-Infinity", "invalid"):
            fields = {"patternScore": invalid}
            with self.subTest(fields=fields):
                self.assertEqual(self.evaluate(**fields)["confidence"], 0.35)

    def test_zero_score_keeps_false_alerts_out_of_the_admin_queue(self):
        with patch.object(contract_anomaly, "publish_action_event") as publish:
            result = self.evaluate(slots={"pattern_score": 0, "contract_count": 10, "contract_st": "REQUESTED"})
        self.assertAlmostEqual(result["confidence"], 0.45)
        self.assertEqual(result["metadata"]["action"], "ALLOW")
        publish.assert_not_called()

    @patch.object(contract_anomaly, "datetime", wraps=datetime)
    def test_seoul_midnight_and_offset_equivalent_history(self, clock):
        instant = datetime(2026, 12, 31, 15, 30, tzinfo=timezone.utc)
        clock.now.side_effect = lambda zone=None: instant.astimezone(zone) if zone else instant.replace(tzinfo=None)
        for timestamp in ("2027-01-01T00:15:00", "2027-01-01T00:15:00+09:00", "2026-12-31T15:15:00Z"):
            with self.subTest(timestamp=timestamp):
                result = self.evaluate(slots={"items": [{"createdAt": timestamp}] * 3})
                # Base, three contracts, night in Seoul, 24-hour window, one-hour window.
                self.assertAlmostEqual(result["confidence"], 0.35 + 0.10 + 0.10 + 0.10 + 0.08)

    @patch.object(contract_anomaly, "datetime", wraps=datetime)
    def test_only_elapsed_history_contributes_to_time_windows(self, clock):
        instant = datetime(2027, 1, 1, 3, tzinfo=timezone.utc)
        clock.now.side_effect = lambda zone=None: instant.astimezone(zone) if zone else instant.replace(tzinfo=None)
        for timestamp, boost in (
            ("2027-01-01T12:00:01", 0),
            ("2027-01-01T03:00:01Z", 0),
            ("2027-01-01T12:00:00", 0.18),
            ("2027-01-01T11:00:00+09:00", 0.18),
            ("2027-01-01T10:59:59", 0.10),
            ("2027-01-01", 0.10),
            ("2026-12-31T12:00:00", 0.10),
            ("2026-12-31T11:59:59", 0),
            ("invalid", 0),
        ):
            with self.subTest(timestamp=timestamp):
                items = [{"created_at": timestamp}] * 3
                self.assertAlmostEqual(contract_anomaly._burst_boost(items), boost)
