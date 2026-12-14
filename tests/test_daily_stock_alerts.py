import json
import multiprocessing
import stat
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.config.settings import settings
from app.services.monitor import stock_alert_service as stock


START = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)  # 09:00 KST
MIDNIGHT = START + timedelta(hours=15)
ROWS = [{"building_nm": "합성 건물", "prod_nm": "합성 세제", "stock": 0}]
HEADERS = {"X-Internal-Token": "synthetic-stock-token"}
PATH = "/api/v1/ai/admin/stock-alerts"


def _worker(directory, barrier, queries, entered, release, results, rows):
    def lookup(*args):
        with queries.get_lock():
            queries.value += 1
        entered.set()
        if not release.wait(15):
            raise TimeoutError("Stock lookup was not released")
        return {"success": True, "data": rows}

    with (
        patch.object(settings, "stock_alert_state_dir", directory),
        patch.object(stock, "datetime") as clock,
        patch.object(stock, "execute_tool", side_effect=lookup),
    ):
        clock.now.side_effect = START.astimezone
        initial = stock.get_pending_alert("other-admin")
        if barrier is not None:
            barrier.wait(timeout=20)
        daily = stock.run_check_now()
        results.put((initial, daily["message"], stock.get_pending_alert("admin")))


@unittest.skipUnless(sys.platform.startswith("linux"), "Shared stock state requires Linux")
class DailyStockAlertTest(unittest.TestCase):
    def setUp(self):
        # Spawned workers need only the stock service. The parent verifies HTTP.
        from fastapi.testclient import TestClient
        from app.main import app

        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.file = self.state / "stock-alert.json"
        self.enterContext(patch.multiple(settings, stock_alert_state_dir=str(self.state),
                                        ai_internal_token=HEADERS["X-Internal-Token"]))
        self.enterContext(patch.object(stock, "_last_alert", None))
        self.clock = self.enterContext(patch.object(stock, "datetime"))
        self.clock.now.side_effect = START.astimezone
        self.tool = self.enterContext(patch.object(stock, "execute_tool", return_value={"success": True, "data": ROWS}))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def read(self, status=200, headers=HEADERS):
        response = self.client.get(PATH, headers=headers)
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response.json()

    def test_two_processes_and_a_restart_share_one_lookup_and_one_publication(self):
        self.assert_shared_publication(ROWS)

    def test_two_processes_and_a_restart_reuse_a_successful_empty_snapshot(self):
        self.assert_shared_publication([])

    def assert_shared_publication(self, rows):
        context = multiprocessing.get_context("spawn")
        barrier = context.Barrier(2)
        queries = context.Value("i", 0)
        entered, release = context.Event(), context.Event()
        results = context.Queue()
        self.addCleanup(results.close)

        def start(gate):
            process = context.Process(
                target=_worker, args=(str(self.state), gate, queries, entered, release, results, rows),
            )
            process.start()
            self.addCleanup(self.stop_worker, process)
            return process

        workers = [start(barrier), start(barrier)]
        try:
            self.assertTrue(entered.wait(25))
            self.assertEqual(self.read(), {"alert": None})
            self.assertFalse(self.file.exists())
        finally:
            release.set()
        for worker in workers:
            worker.join(20)
            self.assertEqual(worker.exitcode, 0)
        message = self.read()["alert"]
        if rows:
            self.assertIn("합성 세제", message)
            self.assertIn("2027-01-01", message)
        else:
            self.assertIsNone(message)
        for _ in workers:
            self.assertEqual(results.get(timeout=2), (None, message or "", message))
        snapshot = self.file.stat()
        self.assertEqual(stat.S_IMODE(snapshot.st_mode), 0o600)
        self.assertEqual(set(json.loads(self.file.read_text(encoding="utf-8"))), {"date", "message"})
        restarted = start(None)
        restarted.join(20)
        self.assertEqual(restarted.exitcode, 0)
        self.assertEqual(results.get(timeout=2), (message, message or "", message))
        self.assertEqual(self.file.stat().st_ino, snapshot.st_ino)
        self.assertEqual(queries.value, 1)
        self.tool.assert_not_called()

    @staticmethod
    def stop_worker(process):
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()

    def test_failed_checks_retry_and_a_successful_empty_day_expires(self):
        self.clock.now.side_effect = (START - timedelta(seconds=1)).astimezone
        self.assertIsNone(stock.run_check_now())
        self.assertEqual(self.read(), {"alert": None})
        self.tool.assert_not_called()
        self.clock.now.side_effect = START.astimezone
        self.tool.side_effect = [{"success": False}, {"success": True}, {"success": True, "data": []}]
        for _ in range(2):
            self.assertIsNone(stock.run_check_now())
            self.assertFalse(self.file.exists())
        self.assertEqual(stock.run_check_now()["message"], "")
        self.assertEqual(stock.run_check_now()["message"], "")
        self.assertEqual(self.read(), {"alert": None})
        self.assertEqual(self.tool.call_count, 3)
        self.tool.side_effect = None
        self.clock.now.side_effect = (START + timedelta(days=1)).astimezone
        self.assertIn("합성 세제", stock.run_check_now()["message"])
        self.assertIn("2027-01-02", self.read()["alert"])
        self.assertEqual(self.tool.call_count, 4)

    def test_midnight_drops_stale_alerts_and_results_that_cross_the_boundary(self):
        stock.run_check_now()
        self.clock.now.side_effect = (MIDNIGHT - timedelta(seconds=1)).astimezone
        self.assertIn("합성 세제", self.read()["alert"])
        self.clock.now.side_effect = MIDNIGHT.astimezone
        self.assertEqual(self.read(), {"alert": None})
        original = self.file.read_bytes()

        def cross_midnight(*args):
            self.clock.now.side_effect = (MIDNIGHT + timedelta(days=1)).astimezone
            return {"success": True, "data": ROWS}

        self.clock.now.side_effect = (START + timedelta(days=1)).astimezone
        self.tool.side_effect = cross_midnight
        self.assertIsNone(stock.run_check_now())
        self.assertEqual(original, self.file.read_bytes())
        self.assertEqual(self.read(), {"alert": None})

    def test_state_failure_is_not_a_successful_empty_result_or_a_memory_fallback(self):
        with patch.object(settings, "stock_alert_state_dir", ""):
            stock.run_check_now()
        self.tool.reset_mock()
        self.read(401, headers={})
        self.read(401, headers={"X-Internal-Token": "wrong"})
        with patch.object(settings, "ai_internal_token", ""):
            self.read(503)
        self.assertEqual(self.read(), {"alert": None})
        self.file.write_text("invalid-private-stock", encoding="utf-8")
        self.assertNotIn("invalid-private-stock", str(self.read(503)))
        with self.assertRaises(ValueError):
            stock.run_check_now()
        self.assertEqual(self.file.read_text(encoding="utf-8"), "invalid-private-stock")
        self.file.unlink()
        backup = self.state.rename(self.root / "unmounted")
        self.read(503)
        with self.assertRaises(FileNotFoundError):
            stock.run_check_now()
        self.tool.assert_not_called()
        backup.rename(self.state)
        self.assertIn("합성 세제", stock.run_check_now()["message"])
        self.assertIn("합성 세제", self.read()["alert"])

    def test_missing_published_snapshot_requires_restore_before_reuse(self):
        original = stock.run_check_now()
        backup = self.file.rename(self.root / "saved")
        self.read(503)
        with self.assertRaises(FileNotFoundError):
            stock.run_check_now()
        backup.rename(self.file)
        self.assertEqual(stock.run_check_now(), original)
        self.assertEqual(self.read(), {"alert": original["message"]})
        self.tool.assert_called_once_with("list_low_stock_alerts", {})

    def test_interrupted_replacement_keeps_previous_result_and_retries(self):
        stock.run_check_now()
        original = self.file.read_bytes()
        self.clock.now.side_effect = (START + timedelta(days=1)).astimezone
        with patch("app.services.monitor.stock_alert_state.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                stock.run_check_now()
        self.assertEqual(self.file.read_bytes(), original)
        self.assertEqual(self.read(), {"alert": None})
        self.assertEqual({p.name for p in self.state.iterdir()}, {"stock-alert.json", "stock-alert.lock"})
        stock.run_check_now()
        self.assertIn("2027-01-02", self.read()["alert"])
        self.assertEqual(self.tool.call_count, 3)

    def test_public_or_document_storage_is_rejected_before_querying_stock(self):
        for field in ("rag_source_dir", "document_output_dir", "payment_order_output_dir"):
            with self.subTest(field=field), patch.object(settings, field, str(self.state)):
                with self.assertRaises(ValueError):
                    stock.run_check_now()
                self.read(503)
        self.state.chmod(0o755)
        with self.assertRaises(PermissionError):
            stock.run_check_now()
        self.assertEqual(list(self.state.iterdir()), [])
        self.tool.assert_not_called()

    def test_links_to_external_files_are_rejected(self):
        external = self.root / "unrelated"
        payload = '{"date":"2027-01-01","message":"private"}'
        external.write_text(payload, encoding="utf-8")
        for path in (self.file, self.state / "stock-alert.lock"):
            path.unlink(missing_ok=True)
            for link in (path.symlink_to, path.hardlink_to):
                with self.subTest(path=path.name, link=link.__name__):
                    link(external)
                    self.read(503)
                    with self.assertRaises((OSError, ValueError)):
                        stock.run_check_now()
                    self.assertEqual(external.read_text(encoding="utf-8"), payload)
                    path.unlink()
        self.tool.assert_not_called()
