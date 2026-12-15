import json
import multiprocessing
import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from app.config.settings import settings
from app.services.rag import index_pipeline as pipeline
from app.services.rag.reindex_daemon import trigger_reindex


def _worker(config, mode, pipe):
    import fcntl

    save = pipeline._save_manifest
    flock = fcntl.flock

    def pause_after_marker(record):
        save(record)
        if record["status"] == "reindexing":
            pipe.send("reindexing")
            pipe.recv()

    def observe_contention(fd, operation):
        # Confirm real contention on the same inode before releasing the writer.
        if operation == fcntl.LOCK_EX:
            try:
                return flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                pipe.send("blocked")
        return flock(fd, operation)

    with pipe, ExitStack() as stack:
        stack.enter_context(patch.multiple(settings, **config))
        if not os.environ.get("UNIPLACE_RAG_TEST_MILVUS_URI"):
            # Keep the synthetic collection visible to later workers and force runs.
            rows = Path(settings.rag_source_dir).parent / "rows.json"
            client = Mock()
            client.has_collection.side_effect = lambda **kw: rows.exists()
            client.upsert.side_effect = lambda **kw: rows.write_text(json.dumps(kw["data"]))
            client.query_iterator.side_effect = lambda **kw: Mock(
                next=Mock(side_effect=[json.loads(rows.read_text()), []]),
            )
            stack.enter_context(patch.object(pipeline, "_milvus_client", return_value=client))
        embed = stack.enter_context(patch.object(pipeline, "embed_text", return_value=[1., 0., 0.]))
        sync = stack.enter_context(patch.object(pipeline, "_sync_collection", wraps=pipeline._sync_collection))
        if mode == "writer":
            stack.enter_context(patch.object(pipeline, "_save_manifest", pause_after_marker))
        elif mode == "waiter":
            stack.enter_context(patch.object(fcntl, "flock", observe_contention))
        result = trigger_reindex(force=mode == "force")
        pipe.send((result, sync.call_count, embed.call_count))


@unittest.skipUnless(sys.platform.startswith("linux"), "Process locking requires Linux")
class SharedRagReindexTest(unittest.TestCase):
    def setUp(self):
        source = Path(self.enterContext(TemporaryDirectory())) / "policies"
        source.mkdir()
        (source / "policy.md").write_text("합성 공용공간 이용 안내", encoding="utf-8")
        self.manifest = source / ".manifest.json"
        self.lock = source / ".manifest.json.lock"
        real_uri = os.environ.get("UNIPLACE_RAG_TEST_MILVUS_URI")
        self.config = dict(
            rag_source_dir=str(source), rag_manifest_path=str(self.manifest),
            rag_reindex_strategy="incremental", milvus_collection=f"uniplace_shared_{uuid4().hex}",
            milvus_uri=real_uri or "http://fixture.invalid", milvus_token="", milvus_db_name="default",
            embedding_provider="openai", openai_embedding_model="synthetic",
        )
        self.client = None
        if real_uri:
            self.enterContext(patch.multiple(settings, **self.config))
            self.client = pipeline._milvus_client()
            self.addCleanup(self.client.close)
            self.addCleanup(self.client.drop_collection, collection_name=settings.milvus_collection)

    @staticmethod
    def stop(worker):
        if worker.is_alive():
            worker.kill()
            worker.join(5)
        worker.close()

    def start(self, mode):
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        self.addCleanup(parent.close)
        worker = context.Process(target=_worker, args=(self.config, mode, child))
        with child:
            worker.start()
        self.addCleanup(self.stop, worker)
        return worker, parent

    def receive(self, pipe):
        self.assertTrue(pipe.poll(60), "Reindex worker timed out")
        return pipe.recv()

    def finish(self, worker, pipe, *, calls):
        result, syncs, embeds = self.receive(pipe)
        worker.join(15)
        self.assertEqual(worker.exitcode, 0)
        self.assertEqual((syncs, embeds), (calls, calls), result)
        self.assertEqual(result["documents"], 1)
        if self.client is not None:
            rows = self.client.query(
                collection_name=settings.milvus_collection, filter="", output_fields=["text"],
                limit=2, consistency_level="Strong",
            )
            self.assertEqual([row["text"] for row in rows], ["합성 공용공간 이용 안내"])
        return result

    def contend(self):
        writer = self.start("writer")
        self.assertEqual(self.receive(writer[1]), "reindexing")
        inode = self.lock.stat().st_ino
        waiter = self.start("waiter")
        self.assertEqual(self.receive(waiter[1]), "blocked")
        self.assertEqual(json.loads(self.manifest.read_text())["status"], "reindexing")
        return writer, waiter, inode

    def test_waiter_rechecks_completed_manifest_and_force_reindexes(self):
        writer, waiter, inode = self.contend()
        writer[1].send("resume")
        first = self.finish(*writer, calls=1)
        self.assertEqual(first["status"], "ok", first)
        second = self.finish(*waiter, calls=0)
        self.assertEqual((second["status"], second["reason"]), ("skipped", "no_changes"))
        self.assertEqual(second["fingerprint"], first["fingerprint"])
        self.assertEqual(json.loads(self.manifest.read_text()), first)
        forced = self.finish(*self.start("force"), calls=1)
        self.assertEqual(forced["status"], "ok", forced)
        self.assertEqual(forced["fingerprint"], first["fingerprint"])
        self.assertEqual(self.lock.stat().st_ino, inode)

    def test_killed_writer_releases_lock_and_waiter_recovers_partial_manifest(self):
        writer, waiter, inode = self.contend()
        writer[0].kill()
        writer[0].join(10)
        self.assertLess(writer[0].exitcode, 0)
        recovered = self.finish(*waiter, calls=1)
        self.assertEqual(recovered["status"], "ok", recovered)
        self.assertEqual(json.loads(self.manifest.read_text()), recovered)
        self.assertEqual(self.lock.stat().st_ino, inode)
