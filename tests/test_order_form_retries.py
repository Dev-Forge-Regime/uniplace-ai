import json
import os
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook

from app.config.settings import settings
from app.main import app
from app.services.document import order_form_requests


class OrderFormRetriesTest(unittest.TestCase):
    client = TestClient(app, raise_server_exceptions=False)
    path = "/api/v1/ai/payments/order-forms"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(TemporaryDirectory()))
        self.output = directory / "forms"
        template = directory / "template.xlsx"
        self.template = template
        workbook = Workbook()
        workbook.active.append(["번호", "품명", "수량", "단가", "공급가액"])
        workbook.save(template)
        workbook.close()
        stack.enter_context(patch.object(settings, "payment_order_output_dir", str(self.output)))
        stack.enter_context(patch.object(settings, "payment_order_template_path", str(template)))
        stack.enter_context(patch.object(settings, "ai_internal_token", "synthetic-download-token"))
        self.payload = {"userId": "test-admin", "slots": {
            "requestId": "a" * 32, "buildingId": 2, "approved": True,
            "approvedItems": [{"prod_nm": "테스트 품목", "order_qty": 2, "unit_price": 3500}],
        }}

    def test_concurrent_retries_return_one_download_and_send_one_event(self):
        with (
            patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            first = workers.submit(self.client.post, self.path, json=self.payload)
            second = workers.submit(self.client.post, self.path, json=self.payload)
            first, second = first.result(), second.result()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json(), second.json())
        events.assert_called_once()
        metadata = first.json()["metadata"]
        self.assertEqual(metadata["request_id"], "a" * 32)
        self.assertEqual(len(list(self.output.glob("*.xlsx"))), 1)
        download_path = self.path + "/downloads/" + metadata["file_name"]
        self.assertEqual(self.client.get(download_path).status_code, 401)
        response = self.client.get(download_path, headers={"X-Internal-Token": "synthetic-download-token"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"PK"))

        changed = {**self.payload, "slots": {**self.payload["slots"], "buildingId": 3}}
        rejected = self.client.post(self.path, json=changed)
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["error"]["code"], "AI_ORDER_409")
        self.assertEqual(len(list(self.output.glob("*.xlsx"))), 1)

    def test_reuses_workbook_when_event_result_was_interrupted(self):
        with patch.object(order_form_requests, "publish_action_event", side_effect=RuntimeError) as events:
            failure = self.client.post(self.path, json=self.payload)
            retry = self.client.post(self.path, json=self.payload)
        self.assertEqual(failure.status_code, 500)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["metadata"]["event_status"], {"status": "unconfirmed"})
        self.assertEqual(len(list(self.output.glob("*.xlsx"))), 1)
        events.assert_called_once()

    def test_replays_from_same_storage_in_a_replacement_process(self):
        event_log = self.output.parent / "events.jsonl"
        worker = """
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

def publish(_, event):
    with Path(sys.argv[1]).open("a", encoding="utf-8") as log:
        log.write(json.dumps(event["action_id"]) + "\\n")
    return {"status": "sent"}

with redirect_stdout(sys.stderr):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.services.document import order_form_requests

    with patch.object(order_form_requests, "publish_action_event", side_effect=publish):
        response = TestClient(app).post("/api/v1/ai/payments/order-forms", json=json.load(sys.stdin))
        response.raise_for_status()
print(json.dumps(response.json()))
"""
        env = {
            **os.environ,
            "PAYMENT_ORDER_OUTPUT_DIR": str(self.output),
            "PAYMENT_ORDER_TEMPLATE_PATH": str(self.template),
        }

        def request_in_new_process():
            result = subprocess.run(
                [sys.executable, "-c", worker, str(event_log)],
                input=json.dumps(self.payload), text=True, capture_output=True, env=env, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        first = request_in_new_process()
        workbook = self.output / first["metadata"]["file_name"]
        contents = workbook.read_bytes()
        replayed = request_in_new_process()
        self.assertEqual(replayed, first)
        self.assertEqual(workbook.read_bytes(), contents)
        self.assertEqual(len(list(self.output.glob("*.xlsx"))), 1)
        self.assertEqual(len(event_log.read_text(encoding="utf-8").splitlines()), 1)
