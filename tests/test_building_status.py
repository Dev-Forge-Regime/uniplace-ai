import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config.settings import settings
from app.main import app


class BuildingStatusTest(unittest.TestCase):
    endpoint = "/api/v1/ai/buildings/status-summary"
    headers = {"X-Internal-Token": "synthetic-status-key"}

    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.enterContext(patch.object(settings, "ai_internal_token", self.headers["X-Internal-Token"]))

    def test_checks_internal_caller_before_interpreting_a_payload(self):
        for headers in ({}, {"X-Internal-Token": "incorrect"}):
            self.assertEqual(self.client.post(self.endpoint, headers=headers, content=b"not json").status_code, 401)
        with patch.object(settings, "ai_internal_token", ""):
            self.assertEqual(self.client.post(self.endpoint, headers=self.headers, json={}).status_code, 503)

    def test_separates_contract_and_inspection_counts_and_handles_empty_buildings(self):
        for scope, counts, expected in (
            ("CONTRACT_READ", {"ended": 1, "active": 3, "requested": 0}, "계약 총 4건입니다. 진행 중 3건, 종료 1건입니다."),
            ("INSPECTION_READ", {"no_change": 1, "analysis_failed": 1, "issue_detected": 2},
             "점검 총 4건입니다. 문제 감지 2건, 분석 실패 1건, 변화 없음 1건입니다."),
            ("CONTRACT_READ", {}, "이 건물에 조회할 계약 기록이 없습니다."),
            ("INSPECTION_READ", {"completed": 0}, "이 건물에 조회할 점검 기록이 없습니다."),
        ):
            with self.subTest(scope=scope, counts=counts):
                response = self.client.post(self.endpoint, headers=self.headers, json={"scope": scope, "counts": counts})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {"answer": expected})
                self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_rejects_unscoped_data_mixed_categories_and_non_counts_without_echoing_data(self):
        for bad in (
            {"counts": {"issue_detected": 1}}, {"counts": {"private-fixture": 1}}, {"counts": {"active": -1}},
            {"counts": {"active": 2.5}}, {"counts": {"active": True}}, {"counts": {"active": "3"}},
            {"scope": "OTHER"}, {"buildingId": 42}, {"userId": "private-fixture"}, {"items": ["private-fixture"]},
        ):
            response = self.client.post(self.endpoint, headers=self.headers,
                                        json={"scope": "CONTRACT_READ", "counts": {}, **bad})
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("private-fixture", response.text)
        self.assertEqual(self.client.post(self.endpoint, headers=self.headers, content=b"x" * 4097).status_code, 413)
