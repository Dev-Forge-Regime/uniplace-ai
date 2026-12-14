"""Run explicitly in a fresh environment installed from requirements/search.txt."""
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config.settings import settings
from app.main import app


class SearchRuntimeTest(unittest.TestCase):
    def test_scoped_policy_lookup_without_speech_or_local_embeddings(self):
        for package in ("torch", "melo", "faster_whisper", "sentence_transformers"):
            self.assertIsNone(find_spec(package), package)
        root = Path(self.enterContext(TemporaryDirectory()))
        policies = root / "policies"
        (policies / "admin").mkdir(parents=True)
        (policies / "info.txt").write_text("공지규정 공개 기준", encoding="utf-8")
        restricted = policies / "admin" / "internal.txt"
        restricted.write_text("공지규정 관리자 전용", encoding="utf-8")
        token = "synthetic-search-key"
        self.enterContext(patch.multiple(
            settings, ai_internal_token=token, rag_source_dir=str(policies),
            rag_manifest_path=str(root / "manifest.json"), spring_base_url="", milvus_uri="",
            voice_enabled=True, rag_auto_reindex_enabled=False, action_webhook_url="",
            document_output_dir=str(root / "drafts"), payment_order_output_dir=str(root / "orders"),
        ))
        client = TestClient(app)
        self.addCleanup(client.close)
        self.assertEqual(client.get("/health").status_code, 200)
        for path in ("stt", "tts"):
            self.assertEqual(client.post(f"/api/v1/ai/voice/{path}", data={"text": "확인"}).status_code, 503)

        def search(headers):
            response = client.post("/api/v1/ai/search/rag", headers=headers, json={"prompt": "공지규정"})
            self.assertEqual(response.status_code, 200)
            return response.json()["answer"]

        public = search({})
        self.assertIn("공개 기준", public)
        self.assertNotIn("관리자 전용", public)
        administrator = {"X-Policy-Role": "admin", "X-Internal-Token": token}
        self.assertIn("관리자 전용", search(administrator))
        restricted.unlink()
        self.assertNotIn("관리자 전용", search(administrator))
