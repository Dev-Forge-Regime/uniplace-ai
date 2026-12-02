import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.config.settings import settings
from app.integrations import milvus_client
from app.main import app
from app.services.rag import generator, index_pipeline


class PolicyAccessTest(unittest.TestCase):
    token = "synthetic-policy-access-token"
    public = "정책검증 공개된 기준"
    tenant = "정책검증 입주자 전용 기준"
    admin = "정책검증 관리자 전용 기준"

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name)
        for relative, text in (
            ("public.txt", self.public), ("tenant/residents.txt", self.tenant), ("admin/operations.txt", self.admin),
        ):
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        (self.source / "alias.txt").symlink_to(self.source / "admin/operations.txt")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.start_patch(patch.multiple(
            settings, rag_source_dir=str(self.source), rag_manifest_path=str(self.source / "manifest.json"),
            ai_internal_token=self.token, milvus_uri="", milvus_token="", milvus_db_name="default",
            milvus_collection=f"uniplace_policy_test_{uuid4().hex}", top_k=10,
            rag_reindex_strategy="incremental",
        ))
        self.start_patch(patch.object(generator, "_generate_with_llm", side_effect=lambda req, docs: "\n".join(docs)))

    def start_patch(self, override):
        self.addCleanup(override.stop)
        return override.start()

    def search(self, headers=()):
        response = self.client.post("/api/v1/ai/search/rag", headers=list(headers), json={
            "userId": "fixture", "prompt": "정책검증", "userRole": "admin",
            "slots": {"role": "admin", "policy_audience": "admin"},
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["answer"]

    def authorized(self, role):
        return [("X-Policy-Role", role), ("X-Internal-Token", self.token)]

    def assert_visible(self, answer, *, tenant=False, admin=False):
        self.assertIn(self.public, answer)
        self.assertEqual(self.tenant in answer, tenant, answer)
        self.assertEqual(self.admin in answer, admin, answer)

    def test_file_search_uses_verified_request_role(self):
        for headers in (
            (),
            (("X-Policy-Role", "admin"),),
            (("X-Policy-Role", "admin"), ("X-Internal-Token", "incorrect")),
            self.authorized("tenant") + [("X-Policy-Role", "admin")],
        ):
            with self.subTest(headers=headers):
                self.assert_visible(self.search(headers))
        self.assert_visible(self.search(self.authorized("tenant")), tenant=True)
        self.assert_visible(self.search(self.authorized("admin")), tenant=True, admin=True)
        self.assert_visible(self.search())
        with patch.object(settings, "ai_internal_token", ""):
            self.assert_visible(self.search(self.authorized("admin")))

    def test_vector_search_filters_audiences_and_excludes_stale_source_content(self):
        real_uri = os.environ.get("UNIPLACE_RAG_TEST_MILVUS_URI")
        self.start_patch(patch.object(settings, "milvus_uri", real_uri or "http://fixture.invalid"))
        self.start_patch(patch.object(milvus_client, "_embed_query", return_value=[1., 0., 0.]))
        self.start_patch(patch("app.services.rag.retriever.search_policy_files", return_value=[]))
        if real_uri:
            client = index_pipeline._milvus_client()
            self.addCleanup(client.close)
            self.addCleanup(client.drop_collection, collection_name=settings.milvus_collection)
            with patch.object(index_pipeline, "embed_text", return_value=[1., 0., 0.]):
                result = index_pipeline.reindex_rag()
            self.assertEqual(result["status"], "ok", result)
            self.assertEqual(result["indexed"], 3)
            client.upsert(collection_name=settings.milvus_collection, data=[
                {"id": 7, "vector": [1., 0., 0.], "text": "이전 인덱스"},
            ])
        else:
            client = Mock()
            client.has_collection.return_value = True
            documents = index_pipeline._load_source_documents(self.source)
            self.assertEqual(len(documents), 3)
            client.search.return_value = [[{"distance": 1., "entity": document} for document in documents]]
            milvus = SimpleNamespace(MilvusClient=Mock(return_value=client))
            self.start_patch(patch.dict(sys.modules, {"pymilvus": milvus}))

        self.assert_visible(self.search())
        if not real_uri:
            self.assertEqual(client.search.call_args.kwargs["filter"], 'policy_audience in ["public"]')
        self.assert_visible(self.search(self.authorized("tenant")), tenant=True)
        self.assert_visible(self.search(self.authorized("admin")), tenant=True, admin=True)
        if not real_uri:
            self.assertEqual(
                client.search.call_args.kwargs["filter"], 'policy_audience in ["public", "tenant", "admin"]',
            )
        self.assertNotIn("이전 인덱스", self.search(self.authorized("admin")))

        (self.source / "public.txt").rename(self.source / "admin/reclassified.txt")
        (self.source / "tenant/residents.txt").write_text("정책검증 개정된 입주 안내", encoding="utf-8")
        self.assertNotIn(self.public, self.search())
        self.assertNotIn(self.tenant, self.search(self.authorized("tenant")))
