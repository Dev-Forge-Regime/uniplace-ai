import hashlib
import json
import os
import sys
import unittest
from base64 import urlsafe_b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event
from time import monotonic
from types import SimpleNamespace
from unicodedata import normalize
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.config.settings import settings
from app.integrations import milvus_client
from app.main import app
from app.services.orchestrator import admin_tool_orchestrator, tool_orchestrator
from app.services.rag import generator, index_pipeline
from app.services.rag.policy_document import PolicyExcerpt, PolicyLookup
from app.services.rag.policy_search import NO_POLICY_EVIDENCE, POLICY_SEARCH_UNAVAILABLE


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
        self.model = self.start_patch(patch.object(generator, "_generate_with_llm"))

    def start_patch(self, override):
        self.addCleanup(override.stop)
        return override.start()

    def search_reply(self, headers=(), *, prompt="정책검증", extra_slots=None):
        response = self.client.post("/api/v1/ai/search/rag", headers=list(headers), json={
            "userId": "fixture", "prompt": prompt, "userRole": "admin", "intent": "GENERAL_QA",
            "slots": {"role": "admin", "policy_audience": "admin", **(extra_slots or {})},
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.model.assert_not_called()
        return response.json()

    def search(self, headers=()):
        return self.search_reply(headers)["answer"]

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
        guest = self.search_reply()["metadata"]
        self.assertEqual(guest["policy_status"], "source_found")
        revision = hashlib.sha256(self.public.encode()).hexdigest()
        self.assertEqual(guest["policy_sources"], [{
            "path": "public.txt", "title": "public", "version": revision[:12], "revision": revision, "entry": 0,
        }])
        tenant = self.search_reply(self.authorized("tenant"))["metadata"]
        self.assertEqual({source["path"] for source in tenant["policy_sources"]}, {"public.txt", "tenant/residents.txt"})
        with patch.object(settings, "ai_internal_token", ""):
            self.assert_visible(self.search(self.authorized("admin")))

    def test_missing_policy_directory_reports_an_outage_and_recovers_when_restored(self):
        offline = self.source / "unmounted"
        with (
            patch.object(settings, "rag_source_dir", str(offline)),
            patch("app.services.rag.policy_search.search_policy_vectors") as vector,
        ):
            unavailable = self.search_reply()
            self.assertEqual(unavailable["answer"], POLICY_SEARCH_UNAVAILABLE)
            self.assertEqual(unavailable["metadata"]["policy_status"], "temporarily_unavailable")
            self.assertTrue(unavailable["metadata"]["policy_source_unavailable"])
            self.assertEqual(unavailable["metadata"]["policy_sources"], [])
            vector.assert_not_called()

        self.assert_visible(self.search())
        healthy = self.search_reply(prompt="검색불일치검증")
        self.assertEqual(healthy["answer"], NO_POLICY_EVIDENCE)
        self.assertNotIn("policy_source_unavailable", healthy["metadata"])

    def test_manifest_identity_is_checked_again_after_replacement_for_search_index_and_source(self):
        policy = self.source / "release.json"
        text = "임시자료검증 개정판"
        policy.write_text(json.dumps([{"text": text}]), encoding="utf-8")
        manifest = Path(settings.rag_manifest_path)
        headers = self.authorized("admin")
        reference = self.search_reply(headers, prompt="임시자료검증")["metadata"]["policy_sources"][0]

        def open_source():
            return self.client.post("/api/v1/ai/policies/source", headers=headers, json={"slots": reference})

        self.assertEqual(open_source().status_code, 200)
        for link in (manifest.hardlink_to, manifest.symlink_to):
            with self.subTest(link=link.__name__):
                link(policy)
                self.assertEqual(self.search_reply(headers, prompt="임시자료검증")["metadata"]["policy_sources"], [])
                indexed = index_pipeline._load_source_documents(self.source)
                self.assertNotIn(text, [doc["text"] for doc in indexed])
                self.assertEqual(open_source().status_code, 404)
                replacement = self.source / "replacement.tmp"
                replacement.write_text("{}", encoding="utf-8")
                replacement.replace(manifest)
                self.assertEqual(open_source().json()["answer"], text)
                manifest.unlink()

    def test_only_inaccessible_directories_in_the_callers_audience_degrade_search(self):
        def source_walk(root, *, onerror):
            directories = ["tenant", "admin"]
            yield str(root), directories, ["public.txt"]
            if "admin" in directories:
                onerror(PermissionError("synthetic administrator directory"))

        with patch("app.services.rag.policy_search.os.walk", side_effect=source_walk):
            public = self.search_reply(prompt="검색불일치검증")
            administrator = self.search_reply(self.authorized("admin"), prompt="검색불일치검증")
            partial = self.search_reply(self.authorized("admin"))
        self.assertEqual(public["metadata"]["policy_status"], "no_evidence")
        self.assertNotIn("policy_source_unavailable", public["metadata"])
        self.assertEqual(administrator["metadata"]["policy_status"], "temporarily_unavailable")
        self.assertTrue(administrator["metadata"]["policy_source_unavailable"])
        self.assert_visible(partial["answer"])
        self.assertEqual(partial["metadata"]["policy_status"], "source_found")
        self.assertTrue(partial["metadata"]["policy_source_unavailable"])

    def test_unreadable_policy_degrades_search_and_source_only_for_authorized_callers(self):
        role = self.authorized("tenant")
        reference = next(source for source in self.search_reply(role)["metadata"]["policy_sources"]
                         if source["path"] == "tenant/residents.txt")
        policy = self.source / reference["path"]
        read_bytes = Path.read_bytes

        def read_with_offline_source(path):
            if path == policy:
                raise PermissionError("synthetic policy volume")
            return read_bytes(path)

        def open_source(headers):
            return self.client.post("/api/v1/ai/policies/source", headers=list(headers), json={"slots": reference})

        with patch.object(Path, "read_bytes", read_with_offline_source):
            unavailable = self.search_reply(role, prompt="입주자")
            self.assertEqual(unavailable["answer"], POLICY_SEARCH_UNAVAILABLE)
            self.assertTrue(unavailable["metadata"]["policy_source_unavailable"])
            self.assertEqual(self.search_reply(prompt="입주자")["metadata"]["policy_status"], "no_evidence")
            still_available = self.search_reply(role)
            self.assert_visible(still_available["answer"])
            self.assertEqual(still_available["metadata"]["policy_status"], "source_found")
            self.assertTrue(still_available["metadata"]["policy_source_unavailable"])
            source = open_source(role)
            self.assertEqual(source.status_code, 503)
            self.assertEqual(source.headers["cache-control"], "no-store")
            self.assertEqual(open_source([]).status_code, 404)

        restored = open_source(role)
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.json()["answer"], self.tenant)

    @unittest.skipUnless(os.name == "posix", "Shared index locking requires POSIX")
    def test_failed_index_lock_keeps_existing_source_links_scoped_to_the_reader(self):
        headers = self.authorized("tenant")
        reference = next(source for source in self.search_reply(headers)["metadata"]["policy_sources"]
                         if source["path"] == "tenant/residents.txt")
        Path(f"{settings.rag_manifest_path}.lock").mkdir()
        with patch.multiple(settings, ai_admin_api_key="test-key", milvus_uri="http://fixture.invalid"):
            for route in ("admin/rag/reindex-if-changed", "rag/reindex"):
                response = self.client.post(f"/api/v1/ai/{route}", headers={"X-AI-Admin-Key": "test-key"})
                self.assertEqual(response.json(), {"status": "error", "reason": "reindex_lock_unavailable"})
            url = "/api/v1/ai/policies/source"
            result = self.client.post(url, headers=headers, json={"slots": reference})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["answer"], self.tenant)
            self.assertEqual(self.client.post(url, json={"slots": reference}).status_code, 404)

    def test_source_view_rechecks_role_and_requires_the_original_revision(self):
        policy = self.source / "tenant" / "entries.json"
        rows = [
            {"text": "다른 정책 안내", "version": "1"},
            {"title": "입주자 시설", "text": "선택행검증 시설 운영 시간은 밤 10시까지입니다.", "version": "1"},
        ]
        policy.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        headers = self.authorized("tenant")
        source = self.search_reply(headers, prompt="선택행검증")["metadata"]["policy_sources"][0]
        self.assertEqual(source["entry"], 1)

        def open_source(reference=source, request_headers=headers):
            return self.client.post("/api/v1/ai/policies/source", headers=list(request_headers), json={"slots": reference})

        result = open_source()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(result.json()["answer"], rows[1]["text"])
        self.assertEqual(open_source(request_headers=[("X-Policy-Role", "tenant")]).status_code, 404)
        self.assertEqual(open_source(request_headers=self.authorized("admin")).status_code, 200)

        rows[1]["text"] = "선택행검증 시설 운영 시간이 변경되었습니다."
        policy.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(open_source().status_code, 409)
        self.assertEqual(open_source(request_headers=[]).status_code, 404)
        updated = self.search_reply(headers, prompt="선택행검증")["metadata"]["policy_sources"][0]
        self.assertEqual(updated["version"], source["version"])
        self.assertNotEqual(updated["revision"], source["revision"])
        self.assertEqual(open_source(updated).json()["answer"], rows[1]["text"])
        policy.unlink()
        self.assertEqual(open_source(updated).status_code, 404)

    def test_structured_vector_hits_resolve_to_the_matching_source_row(self):
        policy = self.source / "tenant" / "indexed.json"
        policy.write_text(json.dumps([
            {"text": "다른 정책 안내", "version": "1"},
            {"title": "검색 시설", "text": "현재문서검증 실제 이용 시간은 오전 9시부터입니다.", "version": "2"},
        ], ensure_ascii=False), encoding="utf-8")
        record = next(doc for doc in index_pipeline._load_source_documents(self.source)
                      if doc["policy_path"] == "tenant/indexed.json" and doc["version"] == "2")
        client = Mock()
        client.has_collection.return_value = True
        client.search.return_value = [[{"distance": 1., "entity": record}]]
        with (
            patch.object(settings, "milvus_uri", "http://fixture.invalid"),
            patch.object(milvus_client, "_embed_query", return_value=[1., 0., 0.]),
            patch.dict(sys.modules, {"pymilvus": SimpleNamespace(MilvusClient=Mock(return_value=client))}),
            patch("app.services.rag.policy_search._policy_files", return_value=PolicyLookup([])),
        ):
            headers = self.authorized("tenant")
            reply = self.search_reply(headers, prompt="현재문서검증")
            self.assertIn("오전 9시", reply["answer"])
            self.assertEqual(reply["metadata"]["policy_sources"][0]["entry"], 1)
            client.search.return_value = [[{"distance": 1., "entity": {**record, "text": "다른 인덱스 내용"}}]]
            self.assertEqual(self.search_reply(headers, prompt="현재문서검증")["answer"], NO_POLICY_EVIDENCE)

    def test_partial_vector_results_are_supplemented_with_current_authorized_sources(self):
        from app.services.rag.policy_document import read_policy_file

        indexed = read_policy_file(Path("public.txt"), self.source)
        with patch("app.services.rag.policy_search.search_policy_vectors", return_value=indexed):
            guest = self.search_reply()
            tenant = self.search_reply(self.authorized("tenant"))
        self.assert_visible(guest["answer"])
        self.assert_visible(tenant["answer"], tenant=True)
        self.assertEqual({source["path"] for source in tenant["metadata"]["policy_sources"]},
                         {"public.txt", "tenant/residents.txt"})

    def test_partial_vector_results_keep_distinct_entries_from_the_same_policy_file(self):
        relative = Path("tenant") / "facilities.json"
        rows = [
            {"text": "시설항목검증 회의실 운영 시간은 오전 9시부터입니다."},
            {"text": "시설항목검증 세탁실 운영 시간은 오전 7시부터입니다."},
            {"text": "시설항목검증 체육실 운영 시간은 오전 10시부터입니다."},
            {"text": "시설항목검증 주차장 운영 시간은 오전 6시부터입니다."},
        ]
        (self.source / relative).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        headers = self.authorized("tenant")
        entries = self.search_reply(headers, prompt="시설항목검증")["metadata"]["policy_sources"]
        self.assertEqual([source["entry"] for source in entries], [0, 1, 2])
        self.assertEqual(self.search_reply(prompt="시설항목검증")["metadata"]["policy_sources"], [])

        indexed = PolicyExcerpt(text=rows[0]["text"], **entries[0])
        with patch("app.services.rag.policy_search.search_policy_vectors", return_value=PolicyLookup([indexed])):
            found = self.search_reply(headers, prompt="시설항목검증")
        self.assertEqual([source["entry"] for source in found["metadata"]["policy_sources"]], [0, 1, 2])
        self.assertEqual(found["metadata"]["docs"], 3)
        for entry in range(3):
            self.assertEqual(found["answer"].count(rows[entry]["text"]), 1)

    def test_policy_search_matches_unicode_variants_and_keeps_the_original_document_text(self):
        body = normalize("NFD", "시설약관검증") + " Ａ３동 안내입니다."
        (self.source / "운영.txt").write_text(body, encoding="utf-8")
        result = self.search_reply(prompt="시설약관검증 A3동")
        self.assertIn(body, result["answer"])
        self.assertEqual(result["metadata"]["policy_sources"][0]["revision"], hashlib.sha256(body.encode()).hexdigest())

    def test_vector_search_filters_audiences_and_excludes_stale_source_content(self):
        real_uri = os.environ.get("UNIPLACE_RAG_TEST_MILVUS_URI")
        self.start_patch(patch.object(settings, "milvus_uri", real_uri or "http://fixture.invalid"))
        self.start_patch(patch.object(milvus_client, "_embed_query", return_value=[1., 0., 0.]))
        self.start_patch(patch("app.services.rag.policy_search._policy_files", return_value=PolicyLookup([])))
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
        sources = self.search_reply(self.authorized("admin"))["metadata"]["policy_sources"]
        self.assertEqual({source["path"] for source in sources}, {"public.txt", "tenant/residents.txt", "admin/operations.txt"})

        read_bytes = Path.read_bytes

        def read_with_offline_admin_file(path):
            if path == self.source / "admin/operations.txt":
                raise PermissionError
            return read_bytes(path)

        with patch.object(Path, "read_bytes", read_with_offline_admin_file):
            administrator = self.search_reply(self.authorized("admin"))
            self.assert_visible(administrator["answer"], tenant=True)
            self.assertTrue(administrator["metadata"]["policy_source_unavailable"])
            self.assertNotIn("policy_source_unavailable", self.search_reply(self.authorized("tenant"))["metadata"])

        (self.source / "public.txt").rename(self.source / "admin/reclassified.txt")
        (self.source / "tenant/residents.txt").write_text("정책검증 개정된 입주 안내", encoding="utf-8")
        self.assertNotIn(self.public, self.search())
        self.assertNotIn(self.tenant, self.search(self.authorized("tenant")))

    def test_structured_policy_files_keep_versions_and_permissions_during_vector_failure(self):
        public = self.source / "rules.json"
        tenant = self.source / "tenant" / "rules.jsonl"
        administrator = self.source / "admin" / "rules.json"
        public.write_text(json.dumps({"documents": [
            {"title": "공개 시설", "version": "public-7", "body": "구조정책검증 방문 시간은 오전 10시입니다."},
        ]}, ensure_ascii=False), encoding="utf-8")
        tenant.write_text(json.dumps({
            "title": "입주자 시설", "version": "tenant-4", "content": "구조정책검증 입주자 시설은 밤 10시까지 운영합니다.",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        administrator.write_text(json.dumps([{"chunk": "구조정책검증 관리자 승인 내역입니다."}], ensure_ascii=False), encoding="utf-8")
        (self.source / "broken.jsonl").write_text('{"text":"구조정책검증 미완료 문서"}\n{', encoding="utf-8")
        (self.source / "manifest.json").write_text('{"documents":[{"text":"구조정책검증 내부 기록"}]}', encoding="utf-8")

        with (
            patch.object(settings, "milvus_uri", "http://fixture.invalid"),
            patch.object(milvus_client, "_embed_query", side_effect=RuntimeError),
        ):
            for headers, visible in (
                ([], {"rules.json": "public-7"}),
                (self.authorized("tenant"), {"rules.json": "public-7", "tenant/rules.jsonl": "tenant-4"}),
                (self.authorized("admin"), {
                    "rules.json": "public-7", "tenant/rules.jsonl": "tenant-4",
                    "admin/rules.json": hashlib.sha256(administrator.read_bytes()).hexdigest()[:12],
                }),
            ):
                reply = self.search_reply(headers, prompt="구조정책검증")
                self.assertEqual(reply["metadata"]["policy_status"], "source_found")
                self.assertEqual(reply["metadata"]["policy_vector_error"], "unavailable")
                sources = {source["path"]: source["version"] for source in reply["metadata"]["policy_sources"]}
                self.assertEqual(sources, visible)
                self.assertNotIn("미완료 문서", reply["answer"])
                self.assertNotIn("내부 기록", reply["answer"])
                self.assertEqual("승인 내역" in reply["answer"], "admin/rules.json" in visible)
                self.assertEqual("밤 10시" in reply["answer"], "tenant/rules.jsonl" in visible)

    def test_policy_response_defers_unknown_and_inaccessible_questions(self):
        for prompt, slots in (
            ("정책검증 외부인 심야출입", {}),
            ("정책검증 관리자 전용 기준", {}),
            ("수영장 이용 규정", {"items": [{"title": "수영장", "content": "수영장 이용은 무료입니다."}]}),
        ):
            with self.subTest(prompt=prompt):
                reply = self.search_reply(prompt=prompt, extra_slots=slots)
                self.assertEqual(reply["answer"], NO_POLICY_EVIDENCE)
                self.assertEqual(reply["metadata"], {"policy_status": "no_evidence", "policy_sources": [], "docs": 0})

    def test_embedding_failure_uses_current_authorized_file_evidence(self):
        with (
            patch.object(settings, "milvus_uri", "http://fixture.invalid"),
            patch.object(milvus_client, "_embed_query", side_effect=RuntimeError),
        ):
            reply = self.search_reply()
        self.assert_visible(reply["answer"])
        self.assertEqual(reply["metadata"]["policy_sources"][0]["path"], "public.txt")
        self.assertEqual(reply["metadata"]["policy_vector_error"], "unavailable")

    def test_slow_embedding_times_out_and_does_not_queue_more_work(self):
        started, release = Event(), Event()
        slots = BoundedSemaphore(1)

        def stall(*args, **kwargs):
            started.set()
            if not release.wait(3):
                raise AssertionError("test did not release embedding worker")
            return [1., 0., 0.]

        try:
            with (
                patch.multiple(settings, milvus_uri="http://fixture.invalid", rag_vector_timeout_seconds=0.15),
                patch.object(milvus_client, "_vector_slots", slots),
                patch.object(milvus_client, "_embed_query", side_effect=stall) as embed,
            ):
                began = monotonic()
                delayed = self.search_reply()
                self.assertLess(monotonic() - began, 1.0)
                self.assertTrue(started.is_set())
                self.assert_visible(delayed["answer"])
                self.assertEqual(delayed["metadata"]["policy_vector_error"], "timeout")
                self.assertEqual(delayed["metadata"]["policy_status"], "source_found")

                busy = self.search_reply(prompt="수영장 심야출입")
                self.assertEqual(busy["answer"], POLICY_SEARCH_UNAVAILABLE)
                self.assertEqual(busy["metadata"]["policy_status"], "temporarily_unavailable")
                self.assertEqual(busy["metadata"]["policy_vector_error"], "busy")
                embed.assert_called_once()
        finally:
            release.set()
            self.assertTrue(slots.acquire(timeout=2))
            slots.release()

    def test_expired_embedding_deadline_skips_loading_milvus(self):
        with (
            patch.object(milvus_client, "monotonic", side_effect=[10.0, 10.2]),
            patch.object(milvus_client, "_embed_query", return_value=[1., 0., 0.]),
            patch.dict(sys.modules, {"pymilvus": None}),
        ):
            with self.assertRaises(TimeoutError):
                milvus_client._lookup_policy_vectors("대여 규정", 10.1)

    def test_stalled_milvus_search_falls_back_with_the_remaining_budget(self):
        started, release = Event(), Event()
        slots = BoundedSemaphore(1)
        client = Mock()
        client.has_collection.return_value = True

        def stall(**kwargs):
            started.set()
            if not release.wait(3):
                raise AssertionError("test did not release Milvus worker")
            return []

        client.search.side_effect = stall
        milvus = SimpleNamespace(MilvusClient=Mock(return_value=client))
        try:
            with (
                patch.multiple(settings, milvus_uri="http://fixture.invalid", rag_vector_timeout_seconds=0.15),
                patch.object(milvus_client, "_vector_slots", slots),
                patch.object(milvus_client, "_embed_query", return_value=[1., 0., 0.]),
                patch.dict(sys.modules, {"pymilvus": milvus}),
            ):
                delayed = self.search_reply(prompt="수영장 심야출입")
                self.assertTrue(started.is_set())
                self.assertEqual(delayed["answer"], POLICY_SEARCH_UNAVAILABLE)
                self.assertEqual(delayed["metadata"]["policy_vector_error"], "timeout")
                timeout = client.search.call_args.kwargs["timeout"]
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, 0.15)
        finally:
            release.set()
            self.assertTrue(slots.acquire(timeout=2))
            slots.release()
        client.close.assert_called_once()

    def test_chat_policy_questions_work_without_a_model(self):
        guide = self.source / "반려동물.md"
        guide.write_text("반려동물은 허용으로 표시된 방에서만 동반할 수 있습니다.", encoding="utf-8")
        with patch("app.services.orchestrator.tool_orchestrator._get_chat_endpoint") as endpoint:
            for prompt, expected in (
                ("반려동물 규정 알려주세요", "반려동물은 허용으로 표시된 방"),
                (normalize("NFD", "반려동물 규정 알려주세요"), "반려동물은 허용으로 표시된 방"),
                ("환불 정책 심야출장", NO_POLICY_EVIDENCE),
            ):
                response = self.client.post("/api/v1/ai/chat/agent-chatbot", json={"prompt": prompt})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(expected, response.json()["answer"])
            endpoint.assert_not_called()

    def test_korean_policy_questions_keep_the_relevant_section_and_its_exceptions(self):
        root = Path(__file__).resolve().parents[1] / "rag_docs"
        with patch.object(settings, "rag_source_dir", str(root)):
            for prompt, expected_source, passage in (
                ("반려동물에 대한 규정이 뭐야?", "반려동물규정.txt", "반려동물"),
                ("월세 환불 기준이 어떻게 되나요?", "결제환불정책.txt", "남은 기간 월세 일할 환불"),
                ("투어 예약 취소 방법", "투어예약안내.txt", "24시간 전까지 무료 취소 가능"),
            ):
                with self.subTest(prompt=prompt):
                    reply = self.search_reply(prompt=prompt)
                    self.assertEqual(reply["metadata"]["policy_sources"][0]["path"], expected_source)
                    self.assertIn(passage, reply["answer"])

    def test_admin_policy_tool_returns_sources_without_second_model_call(self):
        tool_call = SimpleNamespace(function=SimpleNamespace(name="rag_search", arguments='{"query":"정책검증"}'))
        message = SimpleNamespace(tool_calls=[tool_call])
        completion = SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls", message=message)])
        with (
            patch.object(admin_tool_orchestrator, "configured_chat_endpoint"),
            patch.object(admin_tool_orchestrator, "_call_with_fallback", return_value=(completion, "fixture")) as model,
        ):
            response = self.client.post(
                "/api/v1/ai/chat/admin-chatbot", json={"userId": "fixture-admin", "prompt": "그러면 기준은요?"},
                headers=self.authorized("admin") + [("X-Document-Owner", urlsafe_b64encode(b"fixture-admin").decode())],
            )
        self.assertEqual(response.status_code, 200, response.text)
        reply = response.json()
        self.assertIn(self.admin, reply["answer"])
        self.assertIn("admin/operations.txt", {source["path"] for source in reply["metadata"]["policy_sources"]})
        model.assert_called_once()

    def test_follow_up_uses_the_first_valid_policy_query_with_the_callers_role(self):
        calls = [SimpleNamespace(function=SimpleNamespace(name="rag_search", arguments=arguments)) for arguments in (
            '[{"query":"형식 불일치"}]',
            '{"query":"정책검증","role":"admin"}',
            '{"query":"선택되지 않는 질의"}',
        )]
        message = SimpleNamespace(content=None, tool_calls=calls)
        completion = SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls", message=message)])
        with (
            patch.object(tool_orchestrator, "_get_chat_endpoint"),
            patch.object(tool_orchestrator, "_call_with_fallback", return_value=(completion, "fixture")) as model,
        ):
            response = self.client.post("/api/v1/ai/chat/agent-chatbot", json={
                "prompt": "그럼 자세히 알려줄래요?", "slots": {"history": [
                    {"role": "user", "content": "이용 기준에 관한 질문"},
                    {"role": "assistant", "content": "공개 정책을 확인 중입니다."},
                ]},
            }, headers=self.authorized("tenant"))
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_visible(response.json()["answer"], tenant=True)
        self.assertEqual({source["path"] for source in response.json()["metadata"]["policy_sources"]},
                         {"public.txt", "tenant/residents.txt"})
        model.assert_called_once()

    def test_malformed_policy_tool_arguments_fall_back_to_the_user_prompt(self):
        for arguments in ('{', '{"query":["정책검증"]}', '{"query":"  "}'):
            with self.subTest(arguments=arguments):
                call = SimpleNamespace(function=SimpleNamespace(name="rag_search", arguments=arguments))
                message = SimpleNamespace(content=None, tool_calls=[call])
                completion = SimpleNamespace(choices=[SimpleNamespace(finish_reason="tool_calls", message=message)])
                with (
                    patch.object(tool_orchestrator, "_get_chat_endpoint"),
                    patch.object(tool_orchestrator, "_call_with_fallback", return_value=(completion, "fixture")) as model,
                ):
                    response = self.client.post("/api/v1/ai/chat/agent-chatbot", json={"prompt": "정책검증"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assert_visible(response.json()["answer"])
                model.assert_called_once()
