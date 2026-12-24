import json
import os
import subprocess
import sys
import unittest
from base64 import b64decode, urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
from io import BytesIO
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app.config.settings import settings
from app.main import app
from app.services.actions import order_form_delivery
from app.services.document import order_form_generator, order_form_requests, order_form_retention


class OrderFormRetriesTest(unittest.TestCase):
    client = TestClient(app, raise_server_exceptions=False)
    path = "/api/v1/ai/payments/order-forms"

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(TemporaryDirectory()))
        self.output = directory / "forms"
        self.drafts = directory / "drafts"
        template = directory / "template.xlsx"
        self.template = template
        workbook = Workbook()
        workbook.active.append(["번호", "품명", "수량", "단가", "공급가액"])
        workbook.save(template)
        workbook.close()
        stack.enter_context(patch.object(settings, "payment_order_output_dir", str(self.output)))
        stack.enter_context(patch.object(settings, "payment_order_template_path", str(template)))
        stack.enter_context(patch.object(settings, "ai_internal_token", "synthetic-download-token"))
        stack.enter_context(patch.object(settings, "document_output_dir", str(self.drafts)))
        stack.enter_context(patch.object(settings, "action_webhook_url", ""))
        stack.enter_context(patch.object(settings, "payment_order_notification_via_spring", False))
        self.payload = {"userId": "test-admin", "slots": {
            "requestId": "a" * 32, "buildingId": 2, "approved": True,
            "approvedItems": [{"prod_nm": "테스트 품목", "order_qty": 2, "unit_price": 3500}],
        }}

    def submit_order(self, *, json):
        return self.client.post(self.path, json=json, headers=self.order_headers())

    @staticmethod
    def order_headers(owner="test-admin"):
        return {
            "X-Internal-Token": "synthetic-download-token",
            "X-Order-Owner": urlsafe_b64encode(owner.encode()).decode(),
        }

    def order_status(self, owner="test-admin"):
        return self.client.get(f"{self.path}/requests/{self.payload['slots']['requestId']}", headers=self.order_headers(owner))

    def retry_notification(self, owner="test-admin", *, headers=None):
        path = f"{self.path}/requests/{self.payload['slots']['requestId']}/notification/retry"
        return self.client.post(path, headers=self.order_headers(owner) if headers is None else headers)

    def test_retry_requires_the_owner_and_a_matching_receipt_and_preserves_the_workbook(self):
        request_id = self.payload["slots"]["requestId"]
        action_id = order_form_requests._paths_for("test-admin", request_id).action_id
        acknowledgement = {"actionId": action_id, "status": "accepted"}
        with (
            patch.object(settings, "payment_order_notification_via_spring", True),
            patch.object(settings, "spring_base_url", "http://spring.invalid/"),
            patch.object(order_form_requests, "publish_action_event") as webhook,
            patch.object(order_form_delivery.httpx, "post", side_effect=[
                httpx.ReadTimeout("lost acknowledgement"),
                httpx.Response(200, json={**acknowledgement, "actionId": "0" * 64}),
                httpx.Response(200, json={**acknowledgement, "status": "pending"}),
                httpx.Response(503, json=acknowledgement),
                httpx.Response(200, text="invalid"),
                httpx.Response(200, json=acknowledgement),
            ]) as send,
        ):
            created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            metadata = created.json()["metadata"]
            self.assertEqual(metadata["event_status"], {"status": "unconfirmed", "retryable": True})
            link = f"{self.path}/downloads/{metadata['file_name']}"
            workbook = self.client.get(link, headers=self.order_headers()).content
            self.assertTrue(workbook.startswith(b"PK"))
            self.assertEqual(self.submit_order(json=self.payload).json(), created.json())
            ready = self.order_status().json()
            self.assertEqual(ready["status"], "ready")
            self.assertEqual(ready["metadata"], metadata)
            self.assertEqual(self.retry_notification(headers={}).status_code, 401)
            self.assertEqual(self.retry_notification(headers={**self.order_headers(), "X-Order-Owner": "%%%"}).status_code, 400)
            self.assertEqual(self.retry_notification("another-admin").json(), {"status": "missing"})
            send.assert_called_once()
            for _ in range(4):
                self.assertEqual(self.retry_notification().json(), ready)
            sent = self.retry_notification()
            self.assertEqual(sent.headers["cache-control"], "no-store")
            self.assertEqual(sent.json()["metadata"], {**metadata, "event_status": {"status": "sent", "retryable": False}})
            self.assertEqual(self.retry_notification().json(), sent.json())
            self.assertEqual(self.order_status().json(), sent.json())
            self.assertEqual(self.client.get(link, headers=self.order_headers()).content, workbook)
            self.assertEqual(send.call_count, 6)
            for call in send.call_args_list:
                self.assertEqual(call.args, ("http://spring.invalid/api/v1/ai/order-notifications",))
                self.assertEqual(call.kwargs["headers"]["X-Internal-Token"], "synthetic-download-token")
                self.assertEqual(call.kwargs["json"], {
                    "actionId": action_id, "requestId": request_id, "ownerId": "test-admin",
                })
            webhook.assert_not_called()

    def test_lock_failure_leaves_a_ready_workbook_and_an_explicitly_retryable_notification(self):
        paths = order_form_requests._paths_for("test-admin", self.payload["slots"]["requestId"])
        blocked = paths.lock.with_suffix(".notification.lock")
        blocked.mkdir(parents=True)
        with patch.object(order_form_requests, "send_order_form_notification", return_value=True) as send:
            with patch.object(settings, "payment_order_notification_via_spring", True):
                created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(created.json()["metadata"]["event_status"], {"status": "pending", "retryable": True})
            self.assertEqual(self.order_status().json()["status"], "ready")
            blocked.rmdir()
            send.assert_not_called()
            self.assertEqual(self.retry_notification().json()["metadata"]["event_status"]["status"], "sent")
            send.assert_called_once()

    def test_a_lost_local_receipt_retries_the_same_action_only_while_the_workbook_is_available(self):
        save = order_form_requests._save_receipt

        def fail_confirmation(path, receipt):
            if receipt.get("metadata", {}).get("event_status", {}).get("status") == "sent":
                raise PermissionError
            save(path, receipt)

        with (
            patch.object(settings, "payment_order_notification_via_spring", True),
            patch.object(order_form_requests, "send_order_form_notification", return_value=True) as send,
        ):
            with patch.object(order_form_requests, "_save_receipt", side_effect=fail_confirmation):
                metadata = self.submit_order(json=self.payload).json()["metadata"]
            self.assertEqual(metadata["event_status"], {"status": "unconfirmed", "retryable": True})
            self.assertEqual(self.order_status().json()["metadata"], metadata)
            workbook = self.output / metadata["file_name"]
            staged = workbook.rename(workbook.with_suffix(".staged"))
            self.assertEqual(self.retry_notification().json(), {"status": "unavailable"})
            staged.rename(workbook)
            with patch.object(order_form_retention, "time", return_value=10**12):
                self.assertEqual(self.retry_notification().json(), {"status": "expired"})
            send.assert_called_once()
            self.assertEqual(self.retry_notification().json()["metadata"]["event_status"]["status"], "sent")
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])

    def test_retry_during_delivery_observes_the_receipt_without_waiting_or_sending_again(self):
        started, release = Event(), Event()

        def delayed_ack(*_):
            started.set()
            return release.wait(8)

        with (
            patch.object(settings, "payment_order_notification_via_spring", True),
            patch.object(order_form_requests, "send_order_form_notification", side_effect=delayed_ack) as send,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            first = workers.submit(self.submit_order, json=self.payload)
            try:
                self.assertTrue(started.wait(5))
                state = workers.submit(self.retry_notification).result(timeout=3).json()
                self.assertEqual(state, self.order_status().json())
                self.assertEqual(state["status"], "ready")
                self.assertEqual(state["metadata"]["event_status"], {"status": "unconfirmed", "retryable": True})
            finally:
                release.set()
            self.assertEqual(first.result().json()["metadata"]["event_status"]["status"], "sent")
            send.assert_called_once()

    def test_download_denials_are_not_cached_and_aliases_cannot_expose_other_files(self):
        self.output.mkdir()
        other = self.output / "other.xlsx"
        other.write_bytes(b"unrelated")
        alias = self.output / "purchase_order_alias.xlsx"
        alias.symlink_to(other)
        url = f"{self.path}/downloads/"
        for name, headers, expected in (
            (alias.name, {}, 401),
            (alias.name, self.order_headers(), 404),
            ("purchase_order_bad%00.xlsx", self.order_headers(), 400),
            ("purchase_order_missing.xlsx", self.order_headers(), 404),
        ):
            with self.subTest(name=name, status=expected):
                response = self.client.get(url + name, headers=headers)
                self.assertEqual(response.status_code, expected)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertNotIn(other.read_bytes(), response.content)

    def test_order_write_routes_require_the_authenticating_service_and_matching_owner(self):
        suggestion_path = "/api/v1/ai/payments/order-suggestions"
        execute_path = "/api/v1/ai/execute"
        suggestion = {"userId": "test-admin", "items": [{"prod_nm": "테스트 비품", "prod_stock": 1}]}
        requests = (
            (suggestion_path, suggestion),
            (self.path, self.payload),
            (execute_path, {**suggestion, "intent": "PAYMENT_ORDER_SUGGESTION"}),
            (execute_path, {**self.payload, "intent": " payment_order_form_create "}),
        )
        headers = self.order_headers()
        states = (
            ({}, 401),
            ({**headers, "X-Internal-Token": "incorrect"}, 401),
            ({"X-Internal-Token": headers["X-Internal-Token"]}, 400),
            ({**headers, "X-Order-Owner": "%%%"}, 400),
            (self.order_headers("another-admin"), 403),
        )
        with patch.object(order_form_requests, "publish_action_event") as events:
            for path, payload in requests:
                for request_headers, status in states:
                    with self.subTest(path=path, status=status):
                        response = self.client.post(path, json=payload, headers=request_headers)
                        self.assertEqual(response.status_code, status, response.text)
                with patch.object(settings, "ai_internal_token", ""):
                    response = self.client.post(path, json=payload, headers=headers)
                    self.assertEqual(response.status_code, 503, response.text)
            events.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertFalse(self.drafts.exists())

        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            created = self.submit_order(json=self.payload)
            replay = self.client.post(execute_path, json=requests[-1][1], headers=headers)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(created.json(), replay.json())
        events.assert_called_once()

        suggested = self.client.post(execute_path, json=requests[2][1], headers=headers)
        self.assertEqual(suggested.status_code, 200, suggested.text)
        self.assertEqual(suggested.json()["metadata"]["suggestions"][0]["prod_nm"], "테스트 비품")

    def test_download_writes_literal_text_and_preserves_zero_amounts(self):
        workbook = load_workbook(self.template)
        sheet = workbook.active
        sheet["F1"] = "세액"
        sheet["G1"] = "비고"
        sheet["E3"] = "=C3*D3"
        sheet["E4"] = "=C4*D4"
        sheet["E5"] = "=C5*D5"
        workbook.save(self.template)
        workbook.close()
        self.payload["slots"].update({
            "building_nm": "=1+1",
            "approvedItems": [
                {"prod_nm": "=2+2", "order_qty": 2, "unit_price": 0, "prod_price": 3000, "note": "=3+3"},
                {"prod_nm": "공급가 0원", "order_qty": 1, "unit_price": 3000, "supply_amount": 0, "amount": 3000},
                {"prod_nm": "이전 금액 필드", "order_qty": 2, "prod_price": 3500, "amount": 7500},
                {"prod_nm": "정수 금액", "order_qty": 1, "unit_price": 900719925474099},
            ],
        })

        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}):
            created = self.submit_order(json=self.payload)
        self.assertEqual(created.status_code, 200, created.text)
        filename = created.json()["metadata"]["file_name"]
        download = self.client.get(f"{self.path}/downloads/{filename}", headers={
            "X-Internal-Token": "synthetic-download-token",
        })
        self.assertEqual(download.status_code, 200, download.text if not download.is_success else "")
        result = load_workbook(BytesIO(download.content))
        self.addCleanup(result.close)
        sheet = result.active
        for address, value in (("W7", "=1+1"), ("B2", "=2+2"), ("G2", "=3+3")):
            self.assertEqual((sheet[address].value, sheet[address].data_type), (value, "s"))
        for address in ("D2", "E2", "F2", "E3", "F3"):
            self.assertEqual((sheet[address].value, sheet[address].data_type), (0, "n"))
        self.assertEqual(sheet["D4"].value, 3500)
        self.assertEqual((sheet["E4"].value, sheet["E4"].data_type), (7500, "n"))
        self.assertEqual(sheet["F4"].value, 750)
        self.assertEqual((sheet["E5"].value, sheet["E5"].data_type), ("=C5*D5", "f"))
        self.assertEqual(sheet["F5"].value, 90071992547409)

    def test_rejected_approval_can_be_corrected_without_reserving_the_request(self):
        valid = self.payload["slots"]
        for changes in (
            {"approved": None},
            {"approved": False},
            {"approvedItems": [], "items": valid["approvedItems"]},
            {"approvedItems": [{"prod_nm": " ", "order_qty": 1}]},
            {"approvedItems": [{"prod_nm": {"name": "테스트 품목"}, "order_qty": 1}]},
            *({"approvedItems": [{"prod_nm": "테스트 품목", "order_qty": quantity}]}
              for quantity in (0, -1, 1.5, "1.5", "1,2", "", True, 1_000_000_000_000_000)),
        ):
            with self.subTest(changes=changes):
                with patch.object(order_form_requests, "publish_action_event") as events:
                    invalid = self.submit_order(json={**self.payload, "slots": {**valid, **changes}})
                self.assertEqual(invalid.status_code, 400, invalid.text)
                self.assertEqual(invalid.json()["error"]["code"], "AI_ORDER_REQUEST_INVALID")
                self.assertEqual(self.order_status().json(), {"status": "missing"})
                self.assertFalse(list(self.output.glob("*.xlsx")))
                events.assert_not_called()

        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            created = self.submit_order(json=self.payload)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(self.order_status().json()["status"], "ready")
        events.assert_called_once()

    def test_rejects_amounts_that_cannot_be_written_exactly(self):
        item = {"prod_nm": "테스트 품목", "order_qty": 1, "unit_price": 0}
        invalid_items = (
            [{**item, "unit_price": 1_000_000_000_000_000}],
            [{**item, "unit_price": "1.25"}],
            [{**item, "unit_price": "1,2"}],
            [{**item, "unit_price": "NaN"}],
            [{**item, "unit_price": -1}],
            [{**item, "tax_amount": "잘못된 세액"}],
            [{**item, "amount": 0.5}],
            [{**item, "unit_price": 900_000_000_000_000, "order_qty": 2}],
            [{**item, "unit_price": 500_000_000_000_000}] * 2,
        )
        with patch.object(order_form_requests, "publish_action_event") as events:
            for items in invalid_items:
                with self.subTest(items=items):
                    slots = {**self.payload["slots"], "approvedItems": items}
                    response = self.submit_order(json={**self.payload, "slots": slots})
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(response.json()["error"]["code"], "AI_ORDER_REQUEST_INVALID")
                    self.assertEqual(self.order_status().json(), {"status": "missing"})
            events.assert_not_called()

        self.payload["slots"]["approvedItems"] = [{**item, "supply_amount": "999,999,999,999,999", "tax_amount": 0}]
        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}):
            response = self.submit_order(json=self.payload)
        self.assertEqual(response.status_code, 200, response.text)
        workbook = load_workbook(self.output / response.json()["metadata"]["file_name"])
        self.addCleanup(workbook.close)
        self.assertEqual(workbook.active["E2"].value, 999_999_999_999_999)

    def test_repairs_a_missing_item_table_and_retries_with_the_same_request(self):
        valid_template = self.template.read_bytes()
        workbook = Workbook()
        workbook.active["A1"] = "품목표가 없는 양식"
        workbook.save(self.template)
        workbook.close()
        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            unavailable = self.submit_order(json=self.payload)
            self.assertEqual(unavailable.status_code, 503, unavailable.text)
            self.assertEqual(unavailable.json()["error"]["code"], "FILE_AI_503")
            self.assertEqual(self.order_status().json(), {"status": "retryable"})
            self.assertFalse(list(self.output.glob("*.xlsx")))
            events.assert_not_called()

            self.template.write_bytes(valid_template)
            created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            events.assert_called_once()

    def test_preserves_a_product_named_total_and_respects_merged_item_rows(self):
        workbook = load_workbook(self.template)
        sheet = workbook.active
        sheet["A4"] = "합 계"
        sheet.merge_cells("A3:E3")
        workbook.save(self.template)
        workbook.close()
        item = {"prod_nm": "합계", "order_qty": 2, "unit_price": 3500}
        self.payload["slots"]["approvedItems"] = [item, item]
        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            overflow = self.submit_order(json=self.payload)
            self.assertEqual(overflow.status_code, 400, overflow.text)
            self.assertEqual(self.order_status().json(), {"status": "missing"})
            events.assert_not_called()

            self.payload["slots"]["approvedItems"] = [item]
            created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            events.assert_called_once()
        workbook = load_workbook(self.output / created.json()["metadata"]["file_name"])
        self.addCleanup(workbook.close)
        sheet = workbook.active
        self.assertEqual((sheet["B2"].value, sheet["C2"].value), ("합계", 2))
        self.assertEqual((sheet["A4"].value, sheet["B4"].value), ("합 계", 7700))

    def test_replays_an_existing_receipt_from_before_approval_validation(self):
        self.payload["slots"].pop("approved")
        with (
            patch.object(order_form_requests, "_validate_approval"),
            patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events,
        ):
            created = self.submit_order(json=self.payload)
        self.assertEqual(created.status_code, 200, created.text)
        events.assert_called_once()
        with patch.object(order_form_requests, "publish_action_event") as events:
            retry = self.submit_order(json=self.payload)
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json(), created.json())
        events.assert_not_called()

    def test_order_date_uses_seoul_midnight_and_keeps_an_explicit_date(self):
        examples = (
            ("2026-12-01T14:59:59+00:00", None, "2026-12-01"),
            ("2026-12-01T15:00:00+00:00", None, "2026-12-02"),
            ("2026-12-01T15:00:00+00:00", "2026-11-30", "2026-11-30"),
        )
        for index, (instant, order_date, expected) in enumerate(examples):
            with (
                self.subTest(instant=instant, order_date=order_date),
                patch.object(order_form_generator, "datetime") as clock,
                patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}),
            ):
                utc_time = datetime.fromisoformat(instant)
                clock.now.side_effect = lambda tz=None: utc_time.astimezone(tz) if tz else utc_time
                self.payload["slots"].update({"requestId": str(index) * 32, "orderDate": order_date})
                created = self.submit_order(json=self.payload)
                self.assertEqual(created.status_code, 200, created.text)
                filename = created.json()["metadata"]["file_name"]
                workbook = load_workbook(self.output / filename)
                try:
                    self.assertEqual(workbook.active["B6"].value, f"발 주 일 :  {expected}")
                finally:
                    workbook.close()

    def test_bundled_template_uses_order_total_in_the_header(self):
        template = Path(__file__).resolve().parents[1] / "data/payments/raw/purchase_order_form.xlsx"
        items = [{"prod_nm": f"테스트 품목 {index}", "order_qty": 1, "unit_price": 3500} for index in range(1, 22)]
        self.payload["slots"]["approvedItems"] = items
        with (
            patch.object(settings, "payment_order_template_path", str(template)),
            patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events,
        ):
            overflow = self.submit_order(json=self.payload)
            self.assertEqual(overflow.status_code, 400, overflow.text)
            self.assertIn("only 20 items", overflow.json()["error"]["message"])
            self.assertEqual(self.order_status().json(), {"status": "missing"})
            self.assertFalse(list(self.output.glob("*.xlsx")))
            events.assert_not_called()

            self.payload["slots"]["approvedItems"] = items[:20]
            created = self.submit_order(json=self.payload)
            events.assert_called_once()
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["metadata"]["item_count"], 20)
        filename = created.json()["metadata"]["file_name"]
        workbook = load_workbook(self.output / filename)
        self.addCleanup(workbook.close)
        sheet = workbook["발주서"]
        self.assertEqual(sheet["F12"].value, "=X12")
        self.assertEqual(sheet["X12"].value, '=IF(COUNTA(C15:C34)=0,"",SUM(AB15:AJ34))')
        self.assertEqual(sheet["AB15"].value, '=IF(C15="","",U15*X15)')
        self.assertEqual(sheet["AB34"].value, '=IF(C34="","",U34*X34)')
        self.assertEqual(sheet["AB35"].value, '=IF(COUNTA(C15:C34)=0,"",SUM(AB15:AF34))')
        self.assertEqual(sheet["C34"].value, "테스트 품목 20")
        self.assertEqual(sheet["A35"].value, "합      계")
        self.assertEqual(sheet["A36"].value, "1. 납      기 :")

    def test_status_reads_the_request_without_waiting_for_generation(self):
        started, release = Event(), Event()
        generate = order_form_requests.create_order_form_from_suggestion

        def slow_generate(*args, **kwargs):
            started.set()
            if not release.wait(10):
                raise TimeoutError("Test did not release the generator")
            return generate(*args, **kwargs)

        self.assertEqual(self.order_status().json(), {"status": "missing"})
        self.assertFalse(self.output.exists())

        with (
            patch.object(order_form_requests, "create_order_form_from_suggestion", side_effect=slow_generate),
            patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            job = workers.submit(self.submit_order, json=self.payload)
            try:
                self.assertTrue(started.wait(5))
                pending = workers.submit(self.order_status).result(timeout=3)
                self.assertEqual(pending.json(), {"status": "processing"})
            finally:
                release.set()
            created = job.result(timeout=5)
            self.assertEqual(created.status_code, 200, created.text)
            ready = self.order_status()
            self.assertEqual(ready.headers["cache-control"], "no-store")
            self.assertEqual(ready.json(), {
                "status": "ready", "answer": created.json()["answer"], "metadata": created.json()["metadata"],
            })
            self.assertEqual(self.order_status("another-admin").json(), {"status": "missing"})
            status_path = f"{self.path}/requests/{self.payload['slots']['requestId']}"
            for token in ("", "invalid"):
                self.assertEqual(self.client.get(status_path, headers={
                    "X-Internal-Token": token, "X-Order-Owner": urlsafe_b64encode(b"test-admin").decode(),
                }).status_code, 401)
            (self.output / ready.json()["metadata"]["file_name"]).unlink()
            self.assertEqual(self.order_status().json(), {"status": "unavailable"})
            events.assert_called_once()

    def test_status_allows_retry_after_generation_is_interrupted(self):
        with patch.object(order_form_requests, "create_order_form_from_suggestion", side_effect=RuntimeError):
            interrupted = self.submit_order(json=self.payload)
        self.assertEqual(interrupted.status_code, 500)
        self.assertEqual(self.order_status().json(), {"status": "retryable"})
        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            self.assertEqual(self.submit_order(json=self.payload).status_code, 200)
            self.assertEqual(self.order_status().json()["status"], "ready")
            events.assert_called_once()

    def test_incomplete_restore_never_reissues_a_completed_order_form(self):
        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            paths = order_form_requests._paths_for("test-admin", self.payload["slots"]["requestId"])
            url = f"{self.path}/downloads/{paths.workbook.name}"
            headers = {"X-Internal-Token": "synthetic-download-token"}
            workbook_bytes = paths.workbook.read_bytes()
            paths.lock.unlink()
            self.assertEqual(self.order_status().json()["status"], "ready")

            unknown = self.client.get(f"{self.path}/downloads/purchase_order_{'0' * 64}.xlsx", headers=headers)
            self.assertEqual(unknown.status_code, 404)

            for missing in ((paths.workbook,), (paths.receipt,), (paths.workbook, paths.receipt)):
                with self.subTest(missing=missing):
                    contents = {file: file.read_bytes() for file in missing}
                    for file in missing:
                        file.unlink()
                    self.assertEqual(self.order_status().json(), {"status": "unavailable"})
                    unavailable = self.submit_order(json=self.payload)
                    self.assertEqual(unavailable.status_code, 503, unavailable.text)
                    self.assertEqual(unavailable.json()["error"]["code"], "FILE_AI_503")
                    self.assertEqual(unavailable.headers["cache-control"], "no-store")
                    if paths.workbook in missing:
                        unavailable_download = self.client.get(url, headers=headers)
                        self.assertEqual(unavailable_download.status_code, 503)
                        self.assertEqual(unavailable_download.headers["cache-control"], "no-store")
                    for file, content in contents.items():
                        self.assertFalse(file.exists())
                        file.write_bytes(content)
                    self.assertEqual(self.submit_order(json=self.payload).json(), created.json())
                    self.assertEqual(self.client.get(url, headers=headers).content, workbook_bytes)
            events.assert_called_once()

    def test_pending_receipt_with_a_missing_tracked_workbook_waits_for_original_bytes(self):
        paths = order_form_requests._paths_for("test-admin", self.payload["slots"]["requestId"])
        save_receipt = order_form_requests._save_receipt

        def interrupt_completion(path, receipt):
            if "answer" in receipt:
                raise OSError
            save_receipt(path, receipt)

        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            with patch.object(order_form_requests, "_save_receipt", side_effect=interrupt_completion):
                self.assertEqual(self.submit_order(json=self.payload).status_code, 503)
            self.assertEqual(self.order_status().json(), {"status": "retryable"})
            self.assertEqual(order_form_retention.order_form_retention_state(paths.workbook), "active")
            pending_receipt = paths.receipt.read_bytes()
            workbook_bytes = paths.workbook.read_bytes()
            paths.workbook.unlink()

            self.assertEqual(self.order_status().json(), {"status": "unavailable"})
            rejected = self.submit_order(json=self.payload)
            self.assertEqual(rejected.status_code, 503, rejected.text)
            self.assertEqual(rejected.json()["error"]["code"], "FILE_AI_503")
            self.assertEqual(rejected.headers["cache-control"], "no-store")
            self.assertFalse(paths.workbook.exists())
            self.assertEqual(paths.receipt.read_bytes(), pending_receipt)
            events.assert_not_called()

            paths.workbook.write_bytes(workbook_bytes)
            completed = self.submit_order(json=self.payload)
            self.assertEqual(completed.status_code, 200, completed.text)
            self.assertEqual(self.order_status().json()["status"], "ready")
            downloaded = self.client.get(f"{self.path}/downloads/{paths.workbook.name}", headers=self.order_headers())
            self.assertEqual(downloaded.content, workbook_bytes)
            self.assertEqual(self.submit_order(json=self.payload).json(), completed.json())
            events.assert_called_once()

    def test_invalid_expiration_blocks_access_until_the_original_metadata_returns(self):
        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            file_name = created.json()["metadata"]["file_name"]
            download_path = f"{self.path}/downloads/{file_name}"
            marker = self.output / ".expirations" / file_name
            deadline = marker.read_bytes()
            workbook = (self.output / file_name).read_bytes()
            headers = {"X-Internal-Token": "synthetic-download-token"}
            for invalid in (b"NaN", b"inf", b"invalid", b"\xff"):
                with self.subTest(invalid=invalid):
                    marker.write_bytes(invalid)
                    for response in (self.order_status(), self.submit_order(json=self.payload),
                                     self.client.get(download_path, headers=headers)):
                        self.assertEqual(response.status_code, 503, response.text)
                        self.assertEqual(response.headers["cache-control"], "no-store")
            marker.write_bytes(deadline)
            self.assertEqual(self.order_status().json()["status"], "ready")
            self.assertEqual(self.submit_order(json=self.payload).json(), created.json())
            self.assertEqual(self.client.get(download_path, headers=headers).content, workbook)
            events.assert_called_once()

    def test_unreadable_receipt_cannot_be_replaced_by_a_retry(self):
        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            paths = order_form_requests._paths_for("test-admin", self.payload["slots"]["requestId"])
            saved = paths.receipt.read_text(encoding="utf-8")
            invalid = json.loads(saved)
            invalid["metadata"]["file_name"] = "purchase_order_unrelated.xlsx"
            for corruption in ("{", "[]", '{"fingerprint":"invalid"}', json.dumps(invalid)):
                with self.subTest(corruption=corruption):
                    paths.receipt.write_text(corruption, encoding="utf-8")
                    self.assertEqual(self.order_status().status_code, 503)
                    self.assertEqual(self.submit_order(json=self.payload).status_code, 503)
                    self.assertEqual(paths.receipt.read_text(encoding="utf-8"), corruption)
            paths.receipt.write_text(saved, encoding="utf-8")
            self.assertEqual(self.submit_order(json=self.payload).json(), created.json())
            events.assert_called_once()

    def test_unavailable_request_registry_can_be_restored_and_retried(self):
        paths = order_form_requests._paths_for("test-admin", self.payload["slots"]["requestId"])
        paths.lock.parent.parent.mkdir()
        paths.lock.parent.touch()
        with patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events:
            for response in (self.submit_order(json=self.payload), self.order_status()):
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.headers["cache-control"], "no-store")
            events.assert_not_called()
            self.assertFalse(paths.workbook.exists())
            paths.lock.parent.unlink()
            self.assertEqual(self.submit_order(json=self.payload).status_code, 200)
            self.assertEqual(self.order_status().json()["status"], "ready")
            events.assert_called_once()

    def test_unreadable_workbook_can_be_downloaded_from_its_original_link_after_recovery(self):
        created = self.submit_order(json=self.payload)
        self.assertEqual(created.status_code, 200, created.text)
        filename = created.json()["metadata"]["file_name"]
        workbook = self.output / filename
        content = workbook.read_bytes()
        download = f"{self.path}/downloads/{filename}"
        original_open = Path.open

        def open_with_unavailable_file(path, *args, **kwargs):
            if path == workbook:
                raise PermissionError
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", open_with_unavailable_file):
            unavailable = self.client.get(download, headers=self.order_headers())
            self.assertEqual(unavailable.status_code, 503, unavailable.text)
            self.assertEqual(unavailable.headers["cache-control"], "no-store")
        self.assertEqual(self.client.get(download, headers=self.order_headers()).content, content)

    def test_workbook_remains_ready_if_the_event_result_cannot_be_saved(self):
        original_save = order_form_requests._save_receipt

        def save_before_event(path, receipt):
            if receipt.get("metadata", {}).get("event_status") == {"status": "sent"}:
                raise PermissionError
            original_save(path, receipt)

        with (
            patch.object(order_form_requests, "_save_receipt", side_effect=save_before_event),
            patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events,
        ):
            created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            metadata = created.json()["metadata"]
            self.assertEqual(metadata["event_status"], {"status": "unconfirmed"})
            self.assertEqual(self.order_status().json()["metadata"], metadata)
            self.assertEqual(self.submit_order(json=self.payload).json(), created.json())
            filename = metadata["file_name"]
            downloaded = self.client.get(f"{self.path}/downloads/{filename}", headers=self.order_headers())
            self.assertEqual(downloaded.content, (self.output / filename).read_bytes())
            events.assert_called_once()

    def test_concurrent_retries_return_one_download_and_send_one_event(self):
        with (
            patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            first = workers.submit(self.submit_order, json=self.payload)
            second = workers.submit(self.submit_order, json=self.payload)
            first, second = first.result(), second.result()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        replayed = first.json()
        simultaneous = second.json()
        for response in (replayed, simultaneous):
            self.assertIn(response["metadata"].pop("event_status")["status"], ("sent", "unconfirmed"))
        self.assertEqual(replayed, simultaneous)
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
        rejected = self.submit_order(json=changed)
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["error"]["code"], "AI_ORDER_409")
        self.assertEqual(len(list(self.output.glob("*.xlsx"))), 1)

    def test_replay_can_download_while_the_creation_event_is_still_sending(self):
        started, release = Event(), Event()

        def slow_event(*_args):
            started.set()
            if not release.wait(6):
                raise RuntimeError("The fixture did not release the event")
            return {"status": "sent"}

        with (
            patch.object(order_form_requests, "publish_action_event", side_effect=slow_event) as events,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            first = workers.submit(self.submit_order, json=self.payload)
            try:
                self.assertTrue(started.wait(5))
                retry = workers.submit(self.submit_order, json=self.payload).result(timeout=3)
                self.assertEqual(retry.status_code, 200, retry.text)
                pending = retry.json()["metadata"]
                self.assertEqual(pending["event_status"], {"status": "unconfirmed"})
                self.assertEqual(self.order_status().json()["status"], "ready")
                file_response = self.client.get(f"{self.path}/downloads/{pending['file_name']}", headers={
                    "X-Internal-Token": "synthetic-download-token",
                })
                self.assertEqual(file_response.status_code, 200)
                self.assertEqual(file_response.content, (self.output / pending["file_name"]).read_bytes())
                self.assertFalse(first.done())
            finally:
                release.set()
            submitted = first.result(timeout=5)
            self.assertEqual(submitted.status_code, 200, submitted.text)
            self.assertEqual(submitted.json()["metadata"]["event_status"], {"status": "sent"})
            self.assertEqual(self.submit_order(json=self.payload).json(), submitted.json())
            self.assertEqual(len(list(self.output.glob("*.xlsx"))), 1)
            events.assert_called_once()

    def test_reuses_workbook_when_event_result_was_interrupted(self):
        with patch.object(order_form_requests, "publish_action_event", side_effect=RuntimeError) as events:
            failure = self.submit_order(json=self.payload)
            recovered = self.order_status().json()
            retry = self.submit_order(json=self.payload)
        self.assertEqual(failure.status_code, 500)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["metadata"]["event_status"], {"status": "unconfirmed"})
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(recovered["metadata"], retry.json()["metadata"])
        self.assertEqual(len(list(self.output.glob("*.xlsx"))), 1)
        events.assert_called_once()
        with (
            patch.object(settings, "payment_order_notification_via_spring", True),
            patch.object(order_form_requests, "send_order_form_notification") as send,
        ):
            self.assertEqual(self.retry_notification().json(), recovered)
            send.assert_not_called()

    def test_expiration_releases_bytes_and_keeps_the_replay_receipt(self):
        with (
            patch.object(settings, "ai_document_retention_days", 1),
            patch.object(order_form_retention, "time", return_value=100) as clock,
            patch.object(order_form_requests, "publish_action_event", return_value={"status": "sent"}) as events,
        ):
            created = self.submit_order(json=self.payload)
            self.assertEqual(created.status_code, 200, created.text)
            filename = created.json()["metadata"]["file_name"]
            workbook = self.output / filename
            download = f"{self.path}/downloads/{filename}"
            headers = {"X-Internal-Token": "synthetic-download-token"}
            legacy = self.output / "purchase_order_legacy.xlsx"
            legacy.write_bytes(b"existing workbook")

            clock.return_value = 86499
            self.assertEqual(self.client.get(download, headers=headers).status_code, 200)
            order_form_retention.purge_expired_order_forms()
            self.assertTrue(workbook.exists())

            clock.return_value = 86500
            self.assertEqual(self.client.get(download).status_code, 401)
            expired = self.client.get(download, headers=headers)
            self.assertEqual(expired.status_code, 410)
            self.assertEqual(expired.headers["cache-control"], "no-store")
            for _ in range(2):
                order_form_retention.purge_expired_order_forms()
            self.assertFalse(workbook.exists())
            self.assertTrue(legacy.exists())
            self.assertEqual(self.client.get(download, headers=headers).status_code, 410)
            self.assertEqual(self.order_status().json(), {"status": "expired"})
            retry = self.submit_order(json=self.payload)
            self.assertEqual(retry.status_code, 410)
            self.assertEqual(retry.json()["error"]["code"], "FILE_AI_410")
            events.assert_called_once()

            next_request = {**self.payload, "slots": {**self.payload["slots"], "requestId": "b" * 32}}
            fresh = self.submit_order(json=next_request)
            self.assertEqual(fresh.status_code, 200)
            self.assertNotEqual(fresh.json()["metadata"]["file_name"], filename)
            self.assertEqual(events.call_count, 2)

    def order_process(self, mode, output, file_name=None):
        worker = r"""
import json
import os
import sys
from base64 import b64encode, urlsafe_b64encode
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

mode, event_log = sys.argv[1:]
payload, file_name = json.load(sys.stdin)
owner = payload["userId"]
request_id = payload["slots"]["requestId"]
path = "/api/v1/ai/payments/order-forms"
token = {"X-Internal-Token": os.environ["AI_INTERNAL_TOKEN"]}


def headers(owner):
    return {**token, "X-Order-Owner": urlsafe_b64encode(owner.encode()).decode()}


def publish(_, event):
    with Path(event_log).open("a", encoding="utf-8") as log:
        log.write(json.dumps(event["action_id"]) + "\n")
    if mode == "after_delivery":
        os._exit(76)
    return {"status": "sent"}


def stop_after_workbook(_):
    os._exit(75)


with redirect_stdout(sys.stderr):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.services.document import order_form_generator, order_form_requests

    client = TestClient(app)
    with patch.object(order_form_requests, "publish_action_event", side_effect=publish):
        if mode == "before_notification":
            # The completed receipt must be durable before the very first delivery attempt.
            with patch.object(order_form_requests, "retry_order_form_notification", side_effect=lambda *_: os._exit(77)):
                client.post(path, json=payload, headers=headers(owner)).raise_for_status()
            raise RuntimeError("The notification checkpoint was not reached")
        elif mode == "after_workbook":
            with patch.object(order_form_generator, "register_order_form_expiration", side_effect=stop_after_workbook):
                client.post(path, json=payload, headers=headers(owner)).raise_for_status()
            raise RuntimeError("The workbook checkpoint was not reached")
        elif mode == "recover":
            status = f"{path}/requests/{request_id}"
            before = client.get(status, headers=headers(owner))
            other = client.get(status, headers=headers("another-admin"))
            retry = client.post("/api/v1/ai/execute", json={**payload, "intent": "PAYMENT_ORDER_FORM_CREATE"}, headers=headers(owner))
            after = client.get(status, headers=headers(owner))
            download = client.get(f"{path}/downloads/{file_name}", headers=token)
            for response in (before, other, retry, after, download):
                response.raise_for_status()
            result = {
                "before": before.json(), "other": other.json(), "retry": retry.json(), "after": after.json(),
                "bytes": b64encode(download.content).decode(), "cache_control": download.headers["cache-control"],
            }
        else:
            response = client.post(path, json=payload, headers=headers(owner))
            response.raise_for_status()
            result = response.json()
print(json.dumps(result))
"""
        return subprocess.run(
            [sys.executable, "-c", worker, mode, str(self.output.parent / "events.jsonl")],
            cwd=Path(__file__).resolve().parents[1],
            input=json.dumps((self.payload, file_name)), text=True, capture_output=True, timeout=30,
            env={
                **os.environ,
                "AI_INTERNAL_TOKEN": self.order_headers()["X-Internal-Token"],
                "PAYMENT_ORDER_TEMPLATE_PATH": str(self.template),
                "PAYMENT_ORDER_OUTPUT_DIR": str(output),
                "PAYMENT_ORDER_NOTIFICATION_VIA_SPRING": "true" if mode == "before_notification" else "false",
                "RAG_MANIFEST_PATH": str(self.output.parent / "manifest.json"),
                "MILVUS_URI": "", "SPRING_BASE_URL": "", "ACTION_WEBHOOK_URL": "",
            },
        )

    def recover_order_in_new_process(self, output, file_name):
        recovery = self.order_process("recover", output, file_name)
        self.assertEqual(recovery.returncode, 0, recovery.stderr)
        recovered = json.loads(recovery.stdout)
        self.assertEqual(recovered["other"], {"status": "missing"})
        self.assertEqual(recovered["after"], {
            "status": "ready", "answer": recovered["retry"]["answer"], "metadata": recovered["retry"]["metadata"],
        })
        self.assertEqual(recovered["retry"]["metadata"]["download_url"], f"/api/ai/payment/order-form/download/{file_name}")
        self.assertEqual(recovered["cache_control"], "no-store")
        self.assertEqual(list(output.glob("*.xlsx")), [output / file_name])
        events = (self.output.parent / "events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(event) for event in events], [Path(file_name).stem.removeprefix("purchase_order_")])
        return recovered

    def test_restart_after_the_completed_receipt_preserves_a_pending_delivery(self):
        stopped = self.order_process("before_notification", self.output)
        self.assertEqual(stopped.returncode, 77, stopped.stderr)
        workbook, = self.output.glob("*.xlsx")
        original = workbook.read_bytes()
        with patch.object(order_form_requests, "send_order_form_notification", return_value=True) as send:
            status = self.order_status().json()
            self.assertEqual(status["status"], "ready")
            self.assertEqual(status["metadata"]["event_status"], {"status": "pending", "retryable": True})
            self.assertEqual(self.submit_order(json=self.payload).json()["metadata"], status["metadata"])
            send.assert_not_called()
            for _ in range(2):
                confirmed = self.retry_notification().json()["metadata"]
                self.assertEqual(confirmed["event_status"], {"status": "sent", "retryable": False})
                self.assertEqual(confirmed["download_url"], status["metadata"]["download_url"])
            send.assert_called_once()
            download = self.client.get(f"{self.path}/downloads/{workbook.name}", headers=self.order_headers())
            self.assertEqual(download.content, original)

    def test_replays_from_restored_storage_in_a_replacement_process(self):
        creation = self.order_process("create", self.output)
        self.assertEqual(creation.returncode, 0, creation.stderr)
        first = json.loads(creation.stdout)
        filename = first["metadata"]["file_name"]
        restored = copytree(self.output, self.output.with_name("restored-forms"))
        recovered = self.recover_order_in_new_process(restored, filename)
        self.assertEqual(recovered["before"], recovered["after"])
        self.assertEqual(recovered["retry"], first)
        self.assertEqual(b64decode(recovered["bytes"]), (self.output / filename).read_bytes())
        self.assertEqual((restored / ".expirations" / filename).read_bytes(),
                         (self.output / ".expirations" / filename).read_bytes())

    def test_restarts_on_the_same_volume_after_writing_the_workbook_or_delivering_the_event(self):
        event_log = self.output.parent / "events.jsonl"
        for mode, exit_code, status, event_status in (
            ("after_workbook", 75, "retryable", "sent"),
            ("after_delivery", 76, "ready", "unconfirmed"),
        ):
            with self.subTest(mode=mode):
                event_log.unlink(missing_ok=True)
                output = self.output / mode
                stopped = self.order_process(mode, output)
                self.assertEqual(stopped.returncode, exit_code, stopped.stderr)
                paths = list(output.glob("*.xlsx"))
                self.assertEqual(len(paths), 1)
                original = paths[0].read_bytes()
                self.assertEqual(event_log.is_file(), mode == "after_delivery")

                recovered = self.recover_order_in_new_process(output, paths[0].name)
                self.assertEqual(recovered["before"]["status"], status)
                self.assertEqual(recovered["retry"]["metadata"]["event_status"], {"status": event_status})
                self.assertEqual(b64decode(recovered["bytes"]), original)
                if mode == "after_delivery":
                    self.assertEqual(recovered["before"], recovered["after"])
