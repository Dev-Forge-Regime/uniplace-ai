import json
import os
import unittest
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch
from uuid import uuid4

from app.config.settings import settings
from app.integrations import milvus_client
from app.services.rag import index_pipeline
from app.services.rag.reindex_daemon import run_scheduled_reindex, trigger_reindex


class RagReindexScheduleTest(unittest.TestCase):
    def test_missing_source_is_not_created_for_its_lock(self):
        source = Path(self.enterContext(TemporaryDirectory())) / "offline"
        with patch.multiple(settings, rag_source_dir=str(source), rag_manifest_path=str(source / "index.json"),
                            milvus_uri="http://fixture.invalid", milvus_collection="test"):
            self.assertEqual(trigger_reindex()["reason"], "source_dir_missing")
            self.assertFalse(source.exists())

    def test_file_only_search_requires_no_writable_index_directory(self):
        source = Path(self.enterContext(TemporaryDirectory()))
        (source / "notice.txt").write_text("운영 안내", encoding="utf-8")
        with patch.multiple(settings, rag_source_dir=str(source), rag_manifest_path=str(source / "index.json"),
                            milvus_uri=""):
            self.assertEqual(trigger_reindex()["reason"], "milvus_not_configured")
            self.assertEqual(list(source.iterdir()), [source / "notice.txt"])

    def test_scheduler_waits_before_the_first_run_and_stops_on_shutdown(self):
        lifecycle = Mock()
        lifecycle.wait.side_effect = [False, True]
        lifecycle.reindex.return_value = {"status": "ok"}
        with (
            patch.multiple(settings, rag_auto_reindex_enabled=True, rag_reindex_interval_seconds=30),
            patch("app.services.rag.reindex_daemon.trigger_reindex", lifecycle.reindex),
        ):
            run_scheduled_reindex(lifecycle)
        self.assertEqual(lifecycle.mock_calls, [call.wait(30), call.reindex(force=False), call.wait(30)])

    def test_disabled_scheduler_does_not_wait_or_reindex(self):
        lifecycle = Mock()
        with (
            patch.object(settings, "rag_auto_reindex_enabled", False),
            patch("app.services.rag.reindex_daemon.trigger_reindex", lifecycle.reindex),
        ):
            run_scheduled_reindex(lifecycle)
        self.assertEqual(lifecycle.mock_calls, [])

    def test_restore_mode_skips_scheduled_runs_without_touching_the_volume(self):
        source = Path(self.enterContext(TemporaryDirectory()))
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with (
            patch.multiple(settings, rag_source_dir=str(source), rag_manifest_path=str(source / "index.json"),
                           milvus_uri="http://fixture.invalid", milvus_collection="test",
                           rag_restore_mode=True, rag_auto_reindex_enabled=True),
            patch.object(index_pipeline, "_load_source_documents") as scan,
        ):
            run_scheduled_reindex(stop)
            scan.assert_not_called()
            self.assertEqual(list(source.iterdir()), [])


class RagReindexTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name) / "policy"
        self.source.mkdir()
        self.manifest = self.source / ".manifest.json"
        self.collection = f"uniplace_rag_test_{uuid4().hex}"
        self.real_uri = os.environ.get("UNIPLACE_RAG_TEST_MILVUS_URI")
        self.start_patch(patch.multiple(
            settings, rag_source_dir=str(self.source), rag_manifest_path=str(self.manifest),
            rag_chunk_size=400, rag_reindex_strategy="incremental", milvus_collection=self.collection,
            milvus_uri=self.real_uri or "http://fixture.invalid", milvus_token="", milvus_db_name="default",
            top_k=20,
        ))
        self.embed = self.start_patch(patch.object(index_pipeline, "embed_text", return_value=[1., 0., 0.]))
        self.start_patch(patch.object(index_pipeline, "_BATCH_SIZE", 2))
        if self.real_uri:
            self.client = index_pipeline._milvus_client()
            self.addCleanup(self.client.close)
            self.addCleanup(self.client.drop_collection, collection_name=self.collection)
        else:
            self.client = MemoryCollection()
            self.start_patch(patch.object(index_pipeline, "_milvus_client", return_value=self.client))

    def start_patch(self, override):
        self.addCleanup(override.stop)
        return override.start()

    def rows(self):
        return self.client.query(
            collection_name=self.collection, filter="", output_fields=["id", "text", "version", "source"],
            limit=40, consistency_level="Strong",
        )

    @unittest.skipUnless(os.name == "posix", "Shared index locking requires POSIX")
    def test_unusable_lock_preserves_the_previous_index_until_recovery(self):
        policy = self.source / "guide.txt"
        policy.write_text("기존 계약 안내", encoding="utf-8")
        self.assertEqual(trigger_reindex()["status"], "ok")
        previous = self.manifest.read_bytes()
        old_rows = self.rows()
        lock = Path(f"{self.manifest}.lock")
        self.assertTrue(lock.is_file())
        lock.unlink()
        lock.symlink_to(policy)
        policy.write_text("개정된 계약 안내", encoding="utf-8")
        self.assertEqual(trigger_reindex(force=True), {"status": "error", "reason": "reindex_lock_unavailable"})
        self.assertEqual(self.manifest.read_bytes(), previous)
        self.assertEqual(self.rows(), old_rows)
        self.assertEqual(self.embed.call_count, 1)
        lock.unlink()
        self.assertEqual(trigger_reindex()["status"], "ok")
        self.assertEqual([row["text"] for row in self.rows()], ["개정된 계약 안내"])

    def test_replaces_legacy_rows_and_prunes_revised_and_retired_chunks(self):
        self.client.create_collection(
            collection_name=self.collection, dimension=3, metric_type="COSINE", consistency_level="Strong",
        )
        self.client.upsert(collection_name=self.collection, data=[
            {
                "id": 0, "vector": [1., 0., 0.], "text": "이전 인덱스",
                "source": "기존.md", "title": "기존", "version": "old", "updated_at": "2026-01-01T00:00:00Z",
            },
        ])
        # Older manifests should still trigger the new index layout.
        self.manifest.write_text('{"status":"ok","fingerprint":"legacy"}', encoding="utf-8")
        contract = self.source / "계약.md"
        contract.write_text("기존 계약 기간\n" + "예전 안내" * 100, encoding="utf-8")
        payment = self.source / "결제.json"
        payment.write_text(json.dumps({"documents": [{"text": "결제 안내", "version": "v1"}]}), encoding="utf-8")
        guest = self.source / "방문.jsonl"
        guest.write_text(json.dumps({"body": "방문 규정", "source": "계약.md", "version": "v7"}) + "\n", encoding="utf-8")

        first = index_pipeline.reindex_rag()
        indexed = self.rows()
        self.assertEqual(first["status"], "ok", first)
        self.assertEqual(first["indexed"], 5)
        self.assertEqual(len(indexed), 5)
        self.assertEqual(len({row["id"] for row in indexed}), 5)
        self.assertTrue(all(row["id"] < 0 for row in indexed))
        old_contract = next(row for row in indexed if row["text"] == "기존 계약 기간")
        guest_id = next(row["id"] for row in indexed if row["text"] == "방문 규정")

        contract.write_text("개정 계약 기간", encoding="utf-8")
        payment.unlink()
        self.embed.reset_mock()

        updated = index_pipeline.reindex_rag()
        self.assertEqual(updated["status"], "ok", updated)
        self.assertEqual(updated["indexed"], 2)
        self.embed.assert_called_once_with("개정 계약 기간")
        remaining = {row["text"]: row for row in self.rows()}
        self.assertEqual(set(remaining), {"개정 계약 기간", "방문 규정"})
        self.assertEqual(remaining["개정 계약 기간"]["id"], old_contract["id"])
        self.assertNotEqual(remaining["개정 계약 기간"]["version"], old_contract["version"])
        self.assertEqual(remaining["방문 규정"]["id"], guest_id)
        self.embed.reset_mock()
        self.assertEqual(index_pipeline.reindex_rag()["reason"], "no_changes")
        self.embed.assert_not_called()

        if self.real_uri:
            with patch.object(milvus_client, "_embed_query", return_value=[1., 0., 0.]):
                excerpts = milvus_client.search_policy_vectors("계약 기간을 알려 주세요").excerpts
                self.assertEqual({excerpt.text for excerpt in excerpts}, set(remaining))
                guest_source = next(excerpt for excerpt in excerpts if excerpt.text == "방문 규정")
                self.assertEqual(guest_source.path, "방문.jsonl")
                self.assertEqual(guest_source.version, "v7")

        contract.unlink()
        guest.unlink()
        self.embed.reset_mock()
        self.assertEqual(index_pipeline.reindex_rag()["indexed"], 0)
        self.embed.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_reconcile_restored_sources_with_an_out_of_step_collection_of_the_same_size(self):
        (self.source / "keep.txt").write_text("공통 규정", encoding="utf-8")
        (self.source / "change.txt").write_text("백업 당시 규정", encoding="utf-8")
        (self.source / "retained.txt").write_text("복원할 규정", encoding="utf-8")
        first = trigger_reindex()
        self.assertEqual(first["status"], "ok", first)
        snapshot = copytree(self.source, self.source.with_name("snapshot"))
        (self.source / "change.txt").write_text("백업 이후 개정", encoding="utf-8")
        (self.source / "retained.txt").rename(self.source / "added.txt")
        self.assertEqual(trigger_reindex()["status"], "ok")
        self.client.upsert(collection_name=self.collection, data=[
            {"id": 23, "vector": [1., 0., 0.], "text": "다른 서비스의 자료"},
        ])

        # Restore sources and their matching manifest while Milvus still has the later rows.
        with patch.multiple(settings, rag_source_dir=str(snapshot),
                            rag_manifest_path=str(snapshot / self.manifest.name), rag_reindex_strategy="rebuild"):
            self.assertEqual(trigger_reindex()["reason"], "no_changes")
            original = {row["id"]: row["text"] for row in self.rows()}
            self.assertIn("백업 이후 개정", original.values())
            self.embed.return_value = []
            self.assertEqual(trigger_reindex(reconcile=True)["reason"], "embedding_failed")
            self.assertEqual({row["id"]: row["text"] for row in self.rows()}, original)

            self.embed.reset_mock()
            self.embed.return_value = [1., 0., 0.]
            restored = trigger_reindex(reconcile=True)
            self.assertEqual(restored["status"], "ok", restored)
            self.assertEqual(restored["fingerprint"], first["fingerprint"])
            self.assertEqual((restored["reused"], restored["upserted"], restored["removed"]), (1, 2, 1))
            self.assertEqual(self.embed.call_count, 2)
            self.assertCountEqual([row["text"] for row in self.rows()],
                                  ["공통 규정", "백업 당시 규정", "복원할 규정", "다른 서비스의 자료"])
            self.embed.reset_mock()
            verified = trigger_reindex(reconcile=True)
            self.assertEqual((verified["reused"], verified["upserted"], verified["removed"]), (3, 0, 0))
            self.embed.assert_not_called()

    def test_reconcile_does_not_clear_an_index_when_the_restored_volume_is_empty(self):
        policy = self.source / "guide.txt"
        policy.write_text("기존 정책", encoding="utf-8")
        self.assertEqual(trigger_reindex()["status"], "ok")
        manifest = self.manifest.read_bytes()
        policy.unlink()
        self.assertEqual(trigger_reindex(reconcile=True)["reason"], "empty_restore_source")
        self.assertEqual(self.manifest.read_bytes(), manifest)
        self.assertEqual([row["text"] for row in self.rows()], ["기존 정책"])

    def test_restore_mode_protects_empty_and_partial_sources_until_explicit_reconciliation(self):
        first, second = self.source / "a.txt", self.source / "b.txt"
        first.write_text("기존 계약", encoding="utf-8")
        second.write_text("기존 시설", encoding="utf-8")
        self.assertEqual(trigger_reindex()["status"], "ok")
        published = self.manifest.read_bytes()
        self.embed.reset_mock()
        first.unlink()
        second.unlink()
        paused = {"status": "skipped", "reason": "restore_mode"}
        with patch.multiple(settings, rag_restore_mode=True, rag_reindex_strategy="rebuild"):
            self.assertEqual(trigger_reindex(), paused)
            self.assertEqual(trigger_reindex(reconcile=True)["reason"], "empty_restore_source")
            first.write_text("복원한 계약", encoding="utf-8")
            self.assertEqual(trigger_reindex(), paused)
            self.assertEqual(trigger_reindex(force=True), paused)
            self.assertEqual(index_pipeline.reindex_rag(force=True), paused)
            self.embed.assert_not_called()
            self.assertEqual(self.manifest.read_bytes(), published)
            self.assertCountEqual([row["text"] for row in self.rows()], ["기존 계약", "기존 시설"])

            second.write_text("복원한 시설", encoding="utf-8")
            result = trigger_reindex(reconcile=True)
            self.assertEqual(result["status"], "ok", result)
            self.assertCountEqual([row["text"] for row in self.rows()], ["복원한 계약", "복원한 시설"])
            self.assertEqual(trigger_reindex(), paused)

        second.unlink()
        self.assertEqual(trigger_reindex()["status"], "ok")
        self.assertEqual([row["text"] for row in self.rows()], ["복원한 계약"])

    def test_existing_foreign_id_blocks_incremental_writes_before_embedding(self):
        (self.source / "policy.txt").write_text("정책", encoding="utf-8")
        self.assertEqual(trigger_reindex()["status"], "ok")
        key = self.rows()[0]["id"]
        self.client.upsert(collection_name=self.collection, data=[
            {"id": key, "vector": [1., 0., 0.], "text": "외부 자료", "index_owner": "other"},
        ])
        (self.source / "extra.txt").write_text("추가 정책", encoding="utf-8")
        self.embed.reset_mock()
        for reconcile in (True, False):
            result = trigger_reindex(reconcile=reconcile)
            self.assertEqual(result["reason"], "policy_id_conflict", result)
            self.assertEqual([row["text"] for row in self.rows()], ["외부 자료"])
        self.embed.assert_not_called()

    def test_model_change_and_force_reembed_unchanged_source(self):
        (self.source / "계약.txt").write_text("계약 이용 안내", encoding="utf-8")
        with patch.multiple(settings, embedding_provider="openai", openai_embedding_model="fixture-first"):
            self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
            self.embed.reset_mock()
            self.assertEqual(index_pipeline.reindex_rag()["reason"], "no_changes")
            self.embed.assert_not_called()
            with patch.object(settings, "openai_embedding_model", "fixture-second"):
                self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
                self.embed.assert_called_once_with("계약 이용 안내")
                self.embed.reset_mock()
                self.assertEqual(index_pipeline.reindex_rag(force=True)["status"], "ok")
                self.embed.assert_called_once_with("계약 이용 안내")

    def test_removing_one_source_updates_the_index_when_embeddings_are_unavailable(self):
        keep = self.source / "계약.txt"
        retired = self.source / "방문.txt"
        keep.write_text("계약 이용 안내", encoding="utf-8")
        retired.write_text("방문 이용 안내", encoding="utf-8")
        self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")

        retired.unlink()
        self.embed.reset_mock()
        self.embed.return_value = []
        result = index_pipeline.reindex_rag()
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["indexed"], 1)
        self.embed.assert_not_called()
        self.assertEqual([row["text"] for row in self.rows()], ["계약 이용 안내"])

    def test_bad_source_or_partial_embedding_failure_keeps_current_index(self):
        policy = self.source / "계약.txt"
        policy.write_text("기존 계약 안내", encoding="utf-8")
        self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
        stable_rows = self.rows()
        policy.write_text("변경된 계약 안내", encoding="utf-8")
        json_policy = self.source / "방문.json"
        json_policy.write_text('{"documents": [', encoding="utf-8")
        self.assertEqual(index_pipeline.reindex_rag()["reason"], "source_read_failed")
        self.assertEqual(self.rows(), stable_rows)

        json_policy.write_text(json.dumps([{"text": "새 방문 안내"}]), encoding="utf-8")
        self.embed.side_effect = [[1., 0., 0.], []]
        self.assertEqual(index_pipeline.reindex_rag()["reason"], "embedding_failed")
        self.assertEqual(self.rows(), stable_rows)

        self.embed.side_effect = None
        self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
        self.assertEqual({row["text"] for row in self.rows()}, {"변경된 계약 안내", "새 방문 안내"})

    def test_partial_sync_retries_even_if_source_reverts(self):
        keep = self.source / "계약.txt"
        retired = self.source / "방문.txt"
        keep.write_text("기존 계약 안내", encoding="utf-8")
        retired.write_text("기존 방문 안내", encoding="utf-8")
        self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
        keep_times = keep.stat()
        retired_times = retired.stat()
        keep.write_text("변경된 계약 안내", encoding="utf-8")
        retired.unlink()
        if self.real_uri:
            deletion = patch("pymilvus.MilvusClient.delete", side_effect=RuntimeError)
        else:
            deletion = patch.object(self.client, "delete", side_effect=RuntimeError)
        with deletion:
            self.assertEqual(index_pipeline.reindex_rag()["status"], "error")
        self.assertEqual({row["text"] for row in self.rows()}, {"변경된 계약 안내", "기존 방문 안내"})

        keep.write_text("기존 계약 안내", encoding="utf-8")
        retired.write_text("기존 방문 안내", encoding="utf-8")
        os.utime(keep, ns=(keep_times.st_atime_ns, keep_times.st_mtime_ns))
        os.utime(retired, ns=(retired_times.st_atime_ns, retired_times.st_mtime_ns))
        self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
        self.assertEqual({row["text"] for row in self.rows()}, {"기존 계약 안내", "기존 방문 안내"})

    def test_a_missing_source_directory_does_not_clear_the_index(self):
        (self.source / "계약.txt").write_text("기존 계약 안내", encoding="utf-8")
        self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
        old_rows = self.rows()
        self.source.rename(self.source.with_name("offline"))
        self.assertEqual(index_pipeline.reindex_rag()["reason"], "source_dir_missing")
        self.assertFalse(self.source.exists())
        self.assertEqual(self.rows(), old_rows)

    def test_pruning_preserves_rows_written_outside_policy_indexing(self):
        document = self.source / "계약.txt"
        document.write_text("계약 안내", encoding="utf-8")
        self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
        self.client.upsert(collection_name=self.collection, data=[
            {"id": 10, "vector": [1., 0., 0.], "text": "다른 경로에서 색인한 참고 데이터"},
        ])
        document.unlink()
        self.assertEqual(index_pipeline.reindex_rag()["status"], "ok")
        self.assertEqual([row["id"] for row in self.rows()], [10])


class MemoryCollection:
    def __init__(self):
        self.records = None

    def has_collection(self, **kwargs):
        return self.records is not None

    def create_collection(self, **kwargs):
        self.records = {}

    def query_iterator(self, *, batch_size, **kwargs):
        rows = list(self.records.values())
        batches = [rows[start:start + batch_size] for start in range(0, len(rows), batch_size)]
        return Mock(next=Mock(side_effect=[*batches, []]))

    def query(self, **kwargs):
        return list(self.records.values())

    def upsert(self, *, data, **kwargs):
        self.records.update({record["id"]: record for record in data})

    def delete(self, *, ids, **kwargs):
        for key in ids:
            self.records.pop(key)

    def close(self):
        pass
