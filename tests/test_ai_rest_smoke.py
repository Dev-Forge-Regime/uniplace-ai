import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ.setdefault("AI_ADMIN_API_KEY", "test-admin-key")
os.environ.setdefault("LEGACY_EXECUTE_ENABLED", "false")

from app.main import app
from app.config.settings import settings
## baby lets test again!!!!!!!!!!!!!!!!!!!!!

class AiRestSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    def test_rest_smoke_endpoints(self) -> None:
        tests = [
            ("post", "/api/v1/ai/chat/general-qa", {"userId": "u1", "prompt": "How do I book a tour?"}),
            ("post", "/api/v1/ai/chat/agent-chatbot", {"userId": "u1", "slots": {"prompt": "Tell me move-in process"}}),
            ("post", "/api/v1/ai/chat/voice-assistant", {"userId": "u1", "prompt": "voice test", "ttsEnabled": False}),
            ("post", "/api/v1/ai/search/rag", {"userId": "u1", "query": "move-in guide"}),
            ("post", "/api/v1/ai/community/content-search", {"userId": "u1", "keyword": "notice"}),
            ("post", "/api/v1/ai/community/content-moderation", {"userId": "u1", "content": "this is a test"}),
            ("post", "/api/v1/ai/contracts/renewal-recommendations", {"userId": "u1"}),
            ("post", "/api/v1/ai/contracts/anomaly-detections", {"userId": "u1"}),
            ("post", "/api/v1/ai/rooms/availability-searches", {"userId": "u1", "buildingAddr": "Gangnam"}),
            ("post", "/api/v1/ai/common-spaces/recommendations", {"userId": "u1"}),
            ("post", "/api/v1/ai/payments/summary-documents", {"userId": "u1"}),
            ("post", "/api/v1/ai/payments/status-summaries", {"userId": "u1"}),
            (
                "post",
                "/api/v1/ai/payments/order-suggestions",
                {"userId": "u1", "items": [{"buildingId": 1, "prodNm": "Detergent", "prodStock": 2, "paidAmount": 120000}]},
            ),
            (
                "post",
                "/api/v1/ai/operations/roomservice-stock-monitoring",
                {
                    "userId": "u1",
                    "items": [{"building_id": 1, "prod_nm": "Detergent", "prod_stock": 3, "affiliate_id": 1}],
                },
            ),
            ("post", "/api/v1/ai/operations/complaint-priority-classification", {"userId": "u1"}),
        ]

        for method, path, payload in tests:
            with self.subTest(path=path):
                response = self._request(method, path, payload)
                self.assertEqual(200, response.status_code, msg=f"{path} -> {response.status_code} {response.text}")
                if path == "/api/v1/ai/payments/summary-documents":
                    self._assert_draft_path(response, path)
                if path == "/api/v1/ai/payments/status-summaries":
                    self._assert_draft_path(response, path)
                if path == "/api/v1/ai/payments/order-suggestions":
                    self._assert_draft_path(response, path)
                if path == "/api/v1/ai/operations/roomservice-stock-monitoring":
                    self._assert_draft_path(response, path)

    def test_rag_admin_endpoints(self) -> None:
        endpoints = [
            ("GET", "/api/v1/ai/admin/rag/status"),
            ("GET", "/api/v1/ai/rag/status"),
            ("POST", "/api/v1/ai/admin/rag/reindex-if-changed?force=true"),
            ("POST", "/api/v1/ai/rag/reindex?force=true"),
        ]
        key = "synthetic-rag-admin-key"
        with (
            patch.object(settings, "ai_admin_api_key", key),
            patch("app.api.v1.routes_ai_rest.get_rag_status", return_value={"milvus_collection": "fixture"}) as status,
            patch("app.services.rag.reindex_daemon.reindex_rag", return_value={"status": "ok"}) as reindex,
        ):
            for method, path in endpoints:
                with self.subTest(path=path):
                    for headers in ({}, {"X-AI-Admin-Key": "incorrect"}):
                        response = self.client.request(method, path, headers=headers)
                        self.assertEqual(response.status_code, 401, response.text)
                    with patch.object(settings, "ai_admin_api_key", ""):
                        response = self.client.request(method, path, headers={"X-AI-Admin-Key": key})
                        self.assertEqual(response.status_code, 503, response.text)
            status.assert_not_called()
            reindex.assert_not_called()

            for method, path in endpoints:
                response = self.client.request(method, path, headers={"X-AI-Admin-Key": key})
                self.assertEqual(response.status_code, 200, response.text)
                expected = {"status": "ok"} if method == "POST" else {"milvus_collection": "fixture"}
                self.assertEqual(response.json(), expected)
            self.assertEqual(status.call_count, 2)
            self.assertEqual(reindex.call_count, 2)
            reindex.assert_called_with(force=True)

    def _request(self, method: str, path: str, payload: dict) -> object:
        if method == "post":
            return self.client.post(path, json=payload)
        if method == "get":
            return self.client.get(path, params=payload)
        raise AssertionError(f"Unsupported method: {method}")

    def _assert_draft_path(self, response: object, path: str) -> None:
        body = response.json()
        self.assertIn("metadata", body, msg=f"{path} metadata missing")
        self.assertIn("draft_path", body["metadata"], msg=f"{path} draft_path missing")


if __name__ == "__main__":
    unittest.main()
