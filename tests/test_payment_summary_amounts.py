import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.main import app
from app.services.document import payment_summary_doc


class PaymentSummaryAmountsTest(unittest.TestCase):
    client = TestClient(app)
    path = "/api/v1/ai/payments/summary-documents"

    def test_source_amounts_are_preserved_in_answer_and_workbook(self):
        amounts = {"currency": "KRW", "unit": "major", "requested": "2147483648", "captured": "0"}
        source = {"source": "payment", "as_of": "2026-12-01T01:02:03Z"}
        payload = {"userId": "tenant", "slots": {
            "payment_id": 34, "payment_amounts": amounts, "payment_source": source, "total_price": 2147483648,
            "payment_st": "paid", "service_goods_nm": "=1+1",
        }}

        def upload(path, **kwargs):
            self.assertEqual(kwargs["document_owner_id"], "tenant")
            workbook = load_workbook(path)
            try:
                cells = {row[0]: row[1] for row in workbook.active.values if row[0] and len(row) > 1}
                self.assertEqual(cells["결제 요청 금액"], "2,147,483,648원")
                self.assertEqual(cells["실결제금액"], "0원")
                self.assertEqual(cells["결제 상태"], "결제완료")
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
            response = self.client.post(self.path, json=payload)
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertIn("요청 금액: 2,147,483,648원 | 실결제금액: 0원", result["answer"])
        self.assertEqual(result["metadata"]["payment_amounts"], amounts)
        self.assertEqual(result["metadata"]["payment_source"], source)
        self.assertEqual(result["metadata"]["file_id"], 34)
        self.assertIn("결제 요약서가 준비되었습니다.", result["answer"])

    def test_legacy_amount_keeps_zero_and_leaves_captured_amount_unknown(self):
        with (
            patch.object(payment_summary_doc, "_write_summary_xlsx", side_effect=OSError("synthetic-private-file.xlsx")),
            patch.object(payment_summary_doc, "write_document_draft", return_value="draft.json"),
            patch.object(payment_summary_doc, "publish_action_event", return_value="published"),
            self.assertLogs(payment_summary_doc.__name__, level="INFO") as logs,
        ):
            response = self.client.post(self.path, json={"userId": "tenant", "totalPrice": 0})
        self.assertEqual(response.status_code, 200)
        self.assertIn("요청 금액: 0원 | 실결제금액: -", response.json()["answer"])
        self.assertTrue(response.json()["answer"].startswith("결제 내역 요약입니다."))
        self.assertIsNone(response.json()["metadata"]["payment_amounts"]["captured"])
        self.assertIn("Payment summary export failed type=OSError", logs.output[0])
        self.assertNotIn("synthetic-private-file.xlsx", logs.output[0])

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
            self.assertNotIn("연체", answer)
            summary = response.json()["metadata"]["payment_status_summary"]
            self.assertEqual(summary["payment_id"], 42)
            self.assertEqual(summary["payment_amounts"], amounts)
            self.assertEqual(draft.call_args.kwargs["payload"], summary)
            self.assertNotIn("payment_amounts", event.call_args.args[1]["summary"])

            legacy = self.client.post(endpoint, json={"slots": {"total_price": 0}}).json()
            self.assertIn("요청 금액: 0원 | 실결제금액: -", legacy["answer"])
            self.assertIsNone(legacy["metadata"]["payment_status_summary"]["payment_amounts"]["captured"])
