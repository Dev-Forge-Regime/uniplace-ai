import json
import unittest
from base64 import urlsafe_b64encode
from contextlib import closing
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from starlette.staticfiles import StaticFiles

from app.config.settings import settings
from app.main import app
from app.schemas.ai_response import AiResponse
from app.services.document import order_form_generator, payment_summary_doc
from app.services.orchestrator import admin_tool_orchestrator


class PaymentSummaryAmountsTest(unittest.TestCase):
    client = TestClient(app)
    path = "/api/v1/ai/payments/summary-documents"
    token = "synthetic-payment-document-token"

    def setUp(self):
        configured = patch.object(settings, "ai_internal_token", self.token)
        configured.start()
        self.addCleanup(configured.stop)

    def headers(self, owner="tenant"):
        return {"X-Internal-Token": self.token, "X-Document-Owner": urlsafe_b64encode(owner.encode()).decode()}

    def test_document_requires_the_internal_service_and_matching_payment_owner(self):
        payload = {"userId": "tenant", "slots": {"paymentId": 34, "totalPrice": 0}}
        paths = (
            (self.path, payload),
            ("/api/v1/ai/execute", {**payload, "intent": "PAYMENT_SUMMARY_DOCUMENT"}),
        )
        cases = (
            ({}, 401),
            ({**self.headers(), "X-Internal-Token": "incorrect"}, 401),
            ({"X-Internal-Token": self.token}, 400),
            ({**self.headers(), "X-Document-Owner": "%%%"}, 400),
            (self.headers("another-tenant"), 403),
        )
        with (
            patch.object(payment_summary_doc, "_write_summary_xlsx") as workbook,
            patch.object(payment_summary_doc, "write_document_draft") as draft,
            patch.object(payment_summary_doc, "publish_action_event") as event,
        ):
            for path, body in paths:
                for headers, expected in cases:
                    with self.subTest(path=path, status=expected):
                        response = self.client.post(path, json=body, headers=headers)
                        self.assertEqual(response.status_code, expected, response.text)
                with patch.object(settings, "ai_internal_token", ""):
                    response = self.client.post(path, json=body, headers=self.headers())
                    self.assertEqual(response.status_code, 503, response.text)
            workbook.assert_not_called()
            draft.assert_not_called()
            event.assert_not_called()

    def test_admin_documents_require_a_verified_administrator(self):
        path = "/api/v1/ai/chat/admin-chatbot"
        body = {"userId": "fixture-admin", "prompt": "결제 내역 리포트"}
        owner = self.headers("fixture-admin")
        with patch("app.api.v1.routes_ai_rest.run_admin_tool_orchestrator", return_value=AiResponse(answer="verified")) as run:
            for headers, expected in (({}, 401), (owner, 403), ({**owner, "X-Policy-Role": "tenant"}, 403),
                                      ({**self.headers("other-admin"), "X-Policy-Role": "admin"}, 403)):
                with self.subTest(status=expected):
                    response = self.client.post(path, json=body, headers=headers)
                    self.assertEqual(response.status_code, expected, response.text)
            run.assert_not_called()
            allowed = self.client.post(path, json=body, headers={**owner, "X-Policy-Role": "admin"})
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["answer"], "verified")
        self.assertEqual(run.call_args.args[0].user_id, "fixture-admin")

    def test_source_amounts_are_preserved_in_answer_and_workbook(self):
        amounts = {"currency": "KRW", "unit": "major", "requested": "2147483648", "captured": "0"}
        source = {"source": "payment", "as_of": "2026-12-01T01:02:03Z"}
        payload = {"userId": "tenant", "slots": {
            "payment_id": 34, "payment_amounts": amounts, "payment_source": source, "total_price": 2147483648,
            "payment_st": "paid", "service_goods_nm": "=1+1", "paid_at": "2026-11-30T15:00:01Z",
        }}

        def upload(path, **kwargs):
            self.assertEqual(kwargs["document_owner_id"], "tenant")
            workbook = load_workbook(path)
            try:
                cells = {row[0]: row[1] for row in workbook.active.values if row[0] and len(row) > 1}
                self.assertEqual(cells["결제 요청 금액"], "2,147,483,648원")
                self.assertEqual(cells["실결제금액"], "0원")
                self.assertEqual(cells["결제 상태"], "결제완료")
                self.assertEqual(cells["결제 일자"], "2026-12-01 00:00:01 (KST)")
                self.assertIn("(KST)", workbook.active["A2"].value)
                service_label = next(row[1] for row in workbook.active if row[0].value == "결제 항목")
                self.assertEqual(service_label.value, "=1+1")
                self.assertEqual(service_label.data_type, "s")
                self.assertNotIn("No.", cells)
                self.assertEqual(cells["금액 출처"], "payment")
                self.assertEqual(cells["조회 기준 시각"], source["as_of"])
            finally:
                workbook.close()
            return {"file_id": 34, "file_name": "summary.xlsx", "download_url": "/download", "view_url": "/view"}

        with (
            TemporaryDirectory() as directory,
            patch.object(payment_summary_doc, "resolve_runtime_path", return_value=Path(directory)),
            patch.object(payment_summary_doc, "upload_generated_file", side_effect=upload),
            patch.object(payment_summary_doc, "write_document_draft", return_value="draft.json"),
            patch.object(payment_summary_doc, "publish_action_event", return_value="published"),
        ):
            response = self.client.post(self.path, json=payload, headers=self.headers())
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertIn("요청 금액: 2,147,483,648원 | 실결제금액: 0원", result["answer"])
        self.assertIn("결제일: 2026-12-01 00:00:01 (KST)", result["answer"])
        self.assertEqual(result["metadata"]["payment_amounts"], amounts)
        self.assertEqual(result["metadata"]["payment_source"], source)
        self.assertEqual(result["metadata"]["file_id"], 34)
        self.assertIn("결제 요약서가 준비되었습니다.", result["answer"])

    def test_confirmed_refund_matches_status_drafts_and_downloaded_workbook(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            downloads = root / "downloads"
            download_url = "/api/files/34/download"
            stored = downloads / download_url.lstrip("/")
            stored.parent.mkdir(parents=True)

            def upload(path, *, document_owner_id, **kwargs):
                self.assertEqual(document_owner_id, "tenant")
                copyfile(path, stored)
                return {"file_id": 34, "file_name": path.name, "download_url": download_url, "view_url": "/view"}

            with (
                closing(TestClient(StaticFiles(directory=downloads))) as files,
                patch.object(settings, "document_output_dir", str(root / "drafts")),
                patch.object(settings, "payment_order_output_dir", str(root / "exports")),
                patch.object(payment_summary_doc, "upload_generated_file", side_effect=upload),
                patch.object(payment_summary_doc, "publish_action_event", return_value={"status": "sent"}),
            ):
                for refund, expected, net in (
                    ({}, None, None),
                    ({"refunded": None}, "-", "-"),
                    ({"refunded": "0"}, "0원", "10,000원"),
                    ({"refunded": "3500"}, "3,500원", "6,500원"),
                    ({"refunded": "10000"}, "10,000원", "0원"),
                    ({"refunded": "10001"}, "10,001원", "-"),
                ):
                    with self.subTest(refund=refund):
                        amounts = {"currency": "KRW", "unit": "major", "requested": "12000",
                                   "captured": "10000", **refund}
                        body = {"userId": "tenant", "paymentId": 34, "paymentAmounts": amounts}
                        document = self.client.post(self.path, json=body, headers=self.headers())
                        status = self.client.post("/api/v1/ai/payments/status-summaries", json=body)
                        for response in (document, status):
                            self.assertEqual(response.status_code, 200, response.text)
                            result = response.json()
                            self.assertIn("실결제금액: 10,000원", result["answer"])
                            if expected is None:
                                self.assertNotIn("확정 환불액", result["answer"])
                                self.assertNotIn("환불 후 결제금액", result["answer"])
                            else:
                                self.assertIn(f"확정 환불액: {expected}", result["answer"])
                                self.assertIn(f"환불 후 결제금액: {net}", result["answer"])
                            draft = json.loads(Path(result["metadata"]["draft_path"]).read_text(encoding="utf-8"))
                            self.assertEqual(draft["payload"]["payment_amounts"], amounts)
                        metadata = document.json()["metadata"]
                        self.assertEqual(metadata["payment_amounts"], amounts)
                        self.assertEqual(status.json()["metadata"]["payment_status_summary"]["payment_amounts"], amounts)
                        downloaded = files.get(metadata["download_url"])
                        self.assertEqual(downloaded.status_code, 200)
                        workbook = load_workbook(BytesIO(downloaded.content), read_only=True)
                        try:
                            fields = {row[0]: row[1] for row in workbook["결제 요약"].values}
                            self.assertEqual(fields["실결제금액"], "10,000원")
                            if expected is None:
                                self.assertNotIn("확정 환불액", fields)
                                self.assertNotIn("환불 후 결제금액", fields)
                            else:
                                self.assertEqual(fields["확정 환불액"], expected)
                                self.assertEqual(fields["환불 후 결제금액"], net)
                        finally:
                            workbook.close()

    def test_net_payment_preserves_decimal_precision_and_rejects_uncertain_amounts(self):
        amounts = {"currency": "USD", "unit": "major", "captured": "12345678901234567890123456789.02",
                   "refunded": "0.01"}
        expected = "12,345,678,901,234,567,890,123,456,789.01 USD"
        self.assertIn(f"환불 후 결제금액: {expected}", payment_summary_doc._payment_amount_text(amounts))
        for change in (
            {"captured": None}, {"captured": "-1"}, {"refunded": "-10"}, {"refunded": "NaN"},
            {"captured": "Infinity"}, {"refunded": "not a number"}, {"currency": None},
            {"unit": "minor"}, {"unit": None},
        ):
            with self.subTest(change=change):
                text = payment_summary_doc._payment_amount_text({**amounts, **change})
                self.assertIn("환불 후 결제금액: -", text)

    def test_billing_report_uses_seoul_month_and_keeps_charge_and_capture_totals_separate(self):
        endpoint = "/api/v1/ai/chat/admin-chatbot"
        headers = {**self.headers("fixture-admin"), "X-Policy-Role": "admin"}
        charges = [
            {"building_nm": "Uniplace A", "user_nm": "resident", "price": "2147483648", "charge_st": "unpaid"},
        ]
        payments = [
            {"building_nm": "Uniplace A", "service_goods_nm": "sample order", "total_price": "10",
             "captured_price": "0", "currency": "KRW"},
            {"building_nm": "Uniplace A", "service_goods_nm": "older order", "total_price": "20",
             "captured_price": None, "currency": "KRW"},
            {"building_nm": "Uniplace A", "service_goods_nm": "another order", "total_price": "25",
             "captured_price": "23", "currency": "KRW"},
        ]

        def upload(path, **kwargs):
            self.assertEqual(kwargs["file_parent_type"], "AI_DOCUMENT")
            workbook = load_workbook(path)
            try:
                zero, missing, paid = list(workbook["기타 결제"].values)[2:5]
                self.assertEqual((zero[5], zero[6]), (10, 0))
                self.assertEqual((missing[5], missing[6]), (20, None))
                self.assertEqual((paid[5], paid[6]), (25, 23))
                summary = list(workbook["전체 상세 내역"].values)
                self.assertEqual(summary[-1][6:8], (2147483648, 23))
                self.assertEqual(summary[-2][6:8], (2147483648, 23))
            finally:
                workbook.close()
            return {"file_id": 34, "file_name": "billing.xlsx", "download_url": "/api/files/34/download", "view_url": "/view"}

        boundary = datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc)
        with (
            TemporaryDirectory() as directory,
            patch.object(admin_tool_orchestrator, "datetime") as clock,
            patch.object(admin_tool_orchestrator, "get_buildings", return_value=[{"building_nm": "Uniplace A"}]),
            patch.object(order_form_generator, "resolve_runtime_path", return_value=Path(directory)),
            patch.object(order_form_generator, "upload_generated_file", side_effect=upload),
            patch.object(order_form_generator, "execute_tool", return_value={
                "success": True, "meta": {"charges": charges, "payments": payments},
            }) as read,
        ):
            clock.now.side_effect = lambda zone: boundary.astimezone(zone)
            body = {"userId": "fixture-admin", "prompt": "A동 지난 달 결제 리포트"}
            response = self.client.post(endpoint, json=body, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            read.assert_called_once_with("read_billing_report", {"month": "2026-12", "buildingName": "Uniplace A"}, "fixture-admin")
            result = response.json()
            self.assertIn("월세·관리비 청구: 1건 / 2,147,483,648원", result["answer"])
            self.assertIn("기타 실결제: 3건 / 23원", result["answer"])
            self.assertEqual(result["metadata"]["download_url"], "/api/files/34/download")
            for error, message in (("AUTH_REQUIRED", "오류"), ("BILLING_REPORT_TOO_LARGE", "건물을 지정")):
                read.return_value = {"success": False, "error": error}
                failed = self.client.post(endpoint, json=body, headers=headers).json()
                self.assertIn(message, failed["answer"])
                self.assertIsNone(failed["metadata"].get("file_id"))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_legacy_amount_keeps_zero_and_leaves_captured_amount_unknown(self):
        with (
            patch.object(payment_summary_doc, "_write_summary_xlsx", side_effect=OSError("synthetic-private-file.xlsx")),
            patch.object(payment_summary_doc, "write_document_draft", return_value="draft.json"),
            patch.object(payment_summary_doc, "publish_action_event", return_value="published"),
            self.assertLogs(payment_summary_doc.__name__, level="INFO") as logs,
        ):
            response = self.client.post(self.path, json={"userId": "tenant", "totalPrice": 0}, headers=self.headers())
        self.assertEqual(response.status_code, 200)
        self.assertIn("요청 금액: 0원 | 실결제금액: -", response.json()["answer"])
        self.assertTrue(response.json()["answer"].startswith("결제 내역 요약입니다."))
        self.assertIsNone(response.json()["metadata"]["payment_amounts"]["captured"])
        self.assertIn("Payment summary export failed type=OSError", logs.output[0])
        self.assertNotIn("synthetic-private-file.xlsx", logs.output[0])

    def test_both_billing_sheets_use_the_same_seoul_deadline_without_changing_totals(self):
        rent = {"building_nm": "Uniplace A", "billing_dt": "2027-01", "charge_type": "rent",
                "charge_st": "unpaid", "price": "100"}
        upcoming = {**rent, "due_date": "2027-01-01"}
        charges = [
            upcoming, {**upcoming, "charge_st": "overdue"}, {**upcoming, "charge_st": "paid"},
            {**upcoming, "charge_type": "manage_fee", "price": "0"},
            {**rent, "due_date": None, "price": None}, rent,
            {**rent, "price": "0"}, {**rent, "price": 0, "charge_st": "overdue"},
            {**upcoming, "price": 0, "payment_id": None},
            {**upcoming, "price": "0", "charge_st": "overdue"},
            {**upcoming, "price": 0, "payment_id": 10},
            {**upcoming, "price": 0, "payment_id": 11, "charge_st": "overdue"},
            {**upcoming, "price": 0, "charge_st": "paid"},
            {key: value for key, value in upcoming.items() if key != "price"},
            {**upcoming, "charge_type": " ReNt  "},
            {**upcoming, "charge_type": "  MONTHLY_rent "},
            {**upcoming, "charge_type": " CHarGe "},
            {**rent, "charge_type": "monthly_rent", "price": "0"},
            {**upcoming, "charge_type": "charge", "price": 0, "payment_id": 12},
        ]
        note = "납부 기한 2027-01-01"
        cases = [
            (datetime(2026, 12, 31, 14, 59, 59, tzinfo=timezone.utc), "⏳ 납부 예정"),
            (datetime(2026, 12, 31, 15, tzinfo=timezone.utc), "❌ 미납"),
        ]

        def upload(path, **kwargs):
            with closing(load_workbook(path, read_only=True)) as workbook:
                summary = list(workbook["전체 상세 내역"].values)
                monthly = list(workbook["월세·관리비 청구"].values)
                self.assertEqual(summary[1][8:], ("납부상태", "비고"))
                self.assertEqual(monthly[1][6:], ("납부상태", "비고"))
                expected = [
                    ("월세", 100, expected_status, note),
                    ("월세", 100, "⚠ 연체", note),
                    ("월세", 100, "✅ 납부", note),
                    ("관리비", 0, "❌ 미납", None),
                    ("월세", None, "❌ 미납", None),
                    ("월세", 100, "❌ 미납", None),
                    ("월세", 0, "결제 불필요", None),
                    ("월세", 0, "결제 불필요", None),
                    ("월세", 0, "결제 불필요", note),
                    ("월세", 0, "결제 불필요", note),
                    ("월세", 0, "결제 확인 필요", note),
                    ("월세", 0, "결제 확인 필요", note),
                    ("월세", 0, "✅ 납부", note),
                    ("월세", None, expected_status, note),
                    ("월세", 100, expected_status, note),
                    ("월세", 100, expected_status, note),
                    ("월세", 100, expected_status, note),
                    ("월세", 0, "결제 불필요", None),
                    ("월세", 0, "결제 확인 필요", note),
                ]
                self.assertEqual([r[5:7] + r[8:] for r in summary[3:-2]], expected)
                self.assertEqual([r[4:] for r in monthly[2:-1]], expected)
                self.assertEqual(summary[-1][6:8], (700, 0))
                self.assertEqual(monthly[-1][5], 700)
            return {"file_id": 34, "file_name": "billing.xlsx", "download_url": "/download", "view_url": "/view"}

        with (
            TemporaryDirectory() as directory,
            patch.object(order_form_generator, "datetime") as clock,
            patch.object(order_form_generator, "resolve_runtime_path", return_value=Path(directory)),
            patch.object(order_form_generator, "upload_generated_file", side_effect=upload),
            patch.object(order_form_generator, "execute_tool", return_value={
                "success": True, "meta": {"charges": charges, "payments": []},
            }),
        ):
            for instant, expected_status in cases:
                with self.subTest(instant=instant):
                    clock.now.side_effect = lambda tz: instant.astimezone(tz)
                    report = order_form_generator.generate_billing_report("fixture-admin", "2027-01")
                    self.assertEqual(report["mc_total"], 700)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_open_rent_linked_to_a_payment_requires_review_even_without_a_deadline(self):
        today = datetime(2040, 2, 1).date()
        rent = {"charge_type": "rent", "price": "71000", "payment_id": 42}
        for state in ("unpaid", "overdue"):
            self.assertEqual(order_form_generator._charge_labels({**rent, "charge_st": state}, today),
                             ("월세", "결제 확인 필요", ""))
        self.assertEqual(order_form_generator._charge_labels({**rent, "charge_st": "paid"}, today),
                         ("월세", "✅ 납부", ""))

    def test_only_explicit_zero_rent_can_skip_payment(self):
        today = datetime(2040, 2, 1).date()
        rent = {"billing_dt": "2040-02", "charge_type": "rent", "charge_st": "unpaid"}
        for price in (False, None, "unknown", "", 0.5):
            with self.subTest(price=price):
                self.assertEqual(order_form_generator._charge_labels({**rent, "price": price}, today),
                                 ("월세", "❌ 미납", ""))
        with self.assertRaises(ValueError):
            order_form_generator._report_amount({**rent, "price": "unknown"}, "price")

    def test_report_ignores_malformed_or_mismatched_rent_deadlines(self):
        today = datetime(2040, 2, 1).date()
        rent = {"billing_dt": "2040-02", "charge_type": "rent", "charge_st": "UNPAID"}
        for due in ["2040-02-30", "2040-02-29 trailing", "20400229", "2040-03-01", 20400229]:
            with self.subTest(due=due):
                self.assertEqual(order_form_generator._charge_labels({**rent, "due_date": due}, today),
                                 ("월세", "❌ 미납", ""))
        self.assertEqual(order_form_generator._charge_labels({**rent, "due_date": "2040-02-29"}, today),
                         ("월세", "⏳ 납부 예정", "납부 기한 2040-02-29"))

    def test_payment_summaries_stay_available_while_draft_storage_is_unavailable(self):
        payload = {"userId": "tenant", "slots": {"paymentId": 34, "totalPrice": 0, "paymentSt": "paid"}}
        with TemporaryDirectory() as directory:
            drafts = Path(directory) / "drafts"
            drafts.touch()
            exports = Path(directory) / "workbooks"
            with (
                patch.object(settings, "document_output_dir", str(drafts)),
                patch.object(settings, "payment_order_output_dir", str(exports)),
                patch.object(payment_summary_doc, "upload_generated_file", return_value={
                    "file_id": 34, "file_name": "summary.xlsx",
                    "download_url": "/api/files/34/download", "view_url": "/api/files/34/view",
                }) as upload,
                patch.object(payment_summary_doc, "publish_action_event", return_value={"status": "sent"}) as event,
            ):
                document = self.client.post(self.path, json=payload, headers=self.headers())
                legacy = self.client.post("/api/v1/ai/execute", json={
                    **payload, "intent": "PAYMENT_SUMMARY_DOCUMENT",
                }, headers=self.headers())
                status_path = "/api/v1/ai/payments/status-summaries"
                status = self.client.post(status_path, json=payload)
                for response in (document, legacy, status):
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertIn("요청 금액: 0원", response.json()["answer"])
                    self.assertIsNone(response.json()["metadata"]["draft_path"])
                    self.assertEqual(response.json()["metadata"]["event_status"], {
                        "status": "skipped", "reason": "draft_unavailable",
                    })
                for response in (document, legacy):
                    self.assertEqual(response.json()["metadata"]["download_url"], "/api/files/34/download")
                self.assertEqual(upload.call_count, 2)
                self.assertEqual(upload.call_args.kwargs["document_owner_id"], "tenant")
                self.assertEqual(list(exports.iterdir()), [])
                event.assert_not_called()

                drafts.unlink()
                restored = self.client.post(status_path, json=payload).json()
                self.assertTrue(Path(restored["metadata"]["draft_path"]).is_file())
                self.assertEqual(restored["metadata"]["event_status"], {"status": "sent"})
                event.assert_called_once()

    def test_status_summary_uses_exact_amounts_without_reporting_a_paid_payment_as_overdue(self):
        endpoint = "/api/v1/ai/payments/status-summaries"
        amounts = {"currency": "KRW", "unit": "major", "requested": "2147483648", "captured": "0"}
        with (
            patch.object(payment_summary_doc, "write_document_draft", return_value="draft.json") as draft,
            patch.object(payment_summary_doc, "publish_action_event", return_value="published") as event,
        ):
            response = self.client.post(endpoint, json={
                "userId": "synthetic-tenant", "paymentId": 42, "billingMonth": "2026-12", "paymentSt": "paid",
                "dueDate": "2020-01-01", "paymentAmounts": amounts, "paidAt": "2026-12-01T00:00:00",
            })
            self.assertEqual(response.status_code, 200, response.text)
            answer = response.json()["answer"]
            self.assertIn("요청 금액: 2,147,483,648원 | 실결제금액: 0원", answer)
            self.assertIn("납부 완료", answer)
            self.assertIn("결제일: 2026-12-01 00:00:00 (KST)", answer)
            self.assertNotIn("연체", answer)
            summary = response.json()["metadata"]["payment_status_summary"]
            self.assertEqual(summary["payment_id"], 42)
            self.assertEqual(summary["paid_at"], "2026-12-01T00:00:00")
            self.assertEqual(summary["payment_amounts"], amounts)
            self.assertEqual(draft.call_args.kwargs["payload"], summary)
            self.assertNotIn("payment_amounts", event.call_args.args[1]["summary"])

            legacy = self.client.post(endpoint, json={"slots": {"total_price": 0}}).json()
            self.assertIn("요청 금액: 0원 | 실결제금액: -", legacy["answer"])
            self.assertIsNone(legacy["metadata"]["payment_status_summary"]["payment_amounts"]["captured"])

    def test_rent_summary_separates_transaction_month_and_current_charge_dates(self):
        class SeoulBoundary(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2040, 2, 28, 15, tzinfo=timezone.utc).astimezone(tz)

        schedule = [
            {"billingMonth": "2040-03", "chargeStatus": "unpaid", "dueDate": "2040-03-01"},
            {"billingMonth": "2040-01", "chargeStatus": "paid", "dueDate": "2040-01-31", "private": "excluded"},
            {"billingMonth": "2040-02", "chargeStatus": "unpaid", "dueDate": "2040-02-29"},
        ]
        with (
            patch.object(payment_summary_doc, "datetime", SeoulBoundary),
            patch.object(payment_summary_doc, "write_document_draft", return_value="draft.json") as draft,
            patch.object(payment_summary_doc, "publish_action_event", return_value="published") as event,
        ):
            response = self.client.post("/api/v1/ai/payments/status-summaries", json={
                "userId": "tenant", "billingMonth": "2039-12", "paymentSt": "cancelled", "chargeStatus": "paid",
                "dueDate": "1999-01-01", "chargeSchedule": schedule, "totalPrice": 0,
            })
            self.assertEqual(response.status_code, 200, response.text)
            answer = response.json()["answer"]
            self.assertIn("조회월=2039-12", answer)
            self.assertIn("2040-01 월세 · 납부 기한 2040-01-31 · 납부 완료", answer)
            self.assertIn("2040-02-29 · 미납 (오늘 마감)", answer)
            self.assertIn("2040-03-01 · 납부 예정 (D-1)", answer)
            self.assertNotIn("미납 (D-", answer)
            self.assertNotIn("연체", answer)
            summary = response.json()["metadata"]["payment_status_summary"]
            self.assertEqual(summary["charge_status"], "UNKNOWN")
            self.assertEqual(summary["due_text"], "N/A")
            self.assertEqual([row["billing_month"] for row in summary["charge_schedule"]],
                             ["2040-01", "2040-02", "2040-03"])
            self.assertEqual(summary["charge_schedule"][-1], {
                "billing_month": "2040-03", "charge_status": "UNPAID", "due_date": "2040-03-01", "due_text": "D-1",
            })
            self.assertNotIn("excluded", str(summary))
            self.assertEqual(draft.call_args.kwargs["payload"], summary)
            self.assertNotIn("charge_schedule", event.call_args.args[1]["summary"])

    def test_unpaid_deadlines_change_at_seoul_midnight_for_single_and_scheduled_rent(self):
        rent = {"chargeStatus": "UNPAID", "dueDate": "2027-01-01", "billingMonth": "2027-01"}
        cases = [
            (datetime(2026, 12, 31, 14, 59, 59, tzinfo=timezone.utc), "D-1", "납부 예정 (D-1)"),
            (datetime(2026, 12, 31, 15, tzinfo=timezone.utc), "오늘 마감", "미납 (오늘 마감)"),
            (datetime(2027, 1, 1, 15, tzinfo=timezone.utc), "연체 1일", "미납 (연체 1일)"),
        ]
        with (
            patch.object(payment_summary_doc, "datetime", wraps=datetime) as clock,
            patch.object(payment_summary_doc, "_record_payment_draft", return_value=(None, {})),
        ):
            for instant, due_text, label in cases:
                clock.now.side_effect = lambda tz: instant.astimezone(tz)
                for body in [rent, {"chargeSchedule": [rent]}]:
                    with self.subTest(instant=instant, body=body):
                        response = self.client.post("/api/v1/ai/payments/status-summaries", json=body)
                        self.assertEqual(response.status_code, 200, response.text)
                        result = response.json()
                        summary = result["metadata"]["payment_status_summary"]
                        self.assertEqual((summary["charge_status"], summary["due_text"]), ("UNPAID", due_text))
                        if "chargeSchedule" in body or due_text == "D-1":
                            self.assertIn(label, result["answer"])
                        else:
                            self.assertIn(f"납부 마감: {due_text}", result["answer"])

    def test_a_malformed_batch_does_not_display_a_partial_schedule(self):
        valid = {"billingMonth": "2040-02", "chargeStatus": "paid", "dueDate": "2040-02-29"}
        for broken in [None, {**valid, "dueDate": "2040-02-30"}, {**valid, "billingMonth": "2040-01"},
                       {**valid, "chargeStatus": "bad"}, {**valid, "dueDate": "2040-02-29 trailing"}]:
            with self.subTest(broken=broken):
                self.assertEqual(payment_summary_doc._rent_schedule([valid, broken], datetime.now().date()), [])
