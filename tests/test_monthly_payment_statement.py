import unittest
from base64 import urlsafe_b64encode
from contextlib import closing
from datetime import datetime
from io import BytesIO
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.config.settings import settings
from app.main import app
from app.services.document import monthly_payment_statement as statement
from app.services.document import payment_summary_doc


class MonthlyPaymentStatementTest(unittest.TestCase):
    client = TestClient(app)
    path = "/api/v1/ai/payments/monthly-statements"
    token = "synthetic-monthly-token"
    owner = "월별-tenant"
    link = "/api/files/123/download"

    def setUp(self):
        configured = patch.object(settings, "ai_internal_token", self.token)
        configured.start()
        self.addCleanup(configured.stop)
        self.headers = {
            "X-Internal-Token": self.token,
            "X-Document-Owner": urlsafe_b64encode(self.owner.encode()).decode(),
        }
        self.payment = {
            "paymentId": 940001, "targetType": "order", "paymentSt": "paid",
            "paidAt": "2026-11-30T15:00:00Z", "createdAt": "2026-11-30T23:59:00",
            "paymentAmounts": {
                "currency": "KRW", "unit": "major", "requested": "10000", "captured": "10000", "refunded": "3500",
            },
            "netPaid": "6500",
        }
        self.total = {
            "currency": "KRW", "captured": "10000", "refunded": "3500", "netPaid": "6500", "unresolvedCount": 0,
        }
        self.slots = {"month": "2026-12", "targetType": None, "payments": [self.payment], "totals": [self.total]}
        self.payload = {
            "intent": "PAYMENT_MONTHLY_STATEMENT", "userId": self.owner, "userSegment": None,
            "prompt": None, "slots": self.slots,
        }

    def workbook(self):
        def upload(path, **kwargs):
            self.exported = path.read_bytes()
            return {"download_url": self.link}

        with (
            patch.object(statement, "upload_generated_file", side_effect=upload) as uploaded,
            patch.object(payment_summary_doc, "write_document_draft") as draft,
            patch.object(payment_summary_doc, "publish_action_event") as event,
        ):
            response = self.client.post(self.path, json=self.payload, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["metadata"], {
            "month": "2026-12", "payment_count": len(self.slots["payments"]), "download_url": self.link,
        })
        draft.assert_not_called()
        event.assert_not_called()
        uploaded.assert_called_once()
        self.assertEqual(uploaded.call_args.kwargs, {"file_parent_type": "AI_DOCUMENT", "document_owner_id": self.owner})
        path, = uploaded.call_args.args
        self.assertRegex(path.name, r"^payment_summary_monthly_202612_[0-9a-f]{32}\.xlsx$")
        self.assertFalse(path.parent.exists())
        return closing(load_workbook(BytesIO(self.exported)))

    def test_seoul_month_currency_totals_and_confirmed_refunds(self):
        self.slots["payments"].extend([
            {
                **self.payment, "paymentId": 940002, "targetType": "monthly_charge",
                "paidAt": "2026-12-10T14:00:00", "createdAt": None,
                "paymentAmounts": {**self.payment["paymentAmounts"], "captured": "6000", "refunded": "6000"},
                "netPaid": "0",
            },
            {
                **self.payment, "paymentId": 940003, "paymentSt": "pending", "paidAt": None,
                "createdAt": "2026-12-31T23:59:59",
                "paymentAmounts": {
                    "currency": "USD", "unit": "major", "requested": "23.50", "captured": "0", "refunded": None,
                },
                "netPaid": None,
            },
        ])
        self.total.update(captured="16000", refunded="9500")
        self.slots["totals"].append({
            "currency": "USD", "captured": "0", "refunded": None, "netPaid": None, "unresolvedCount": 1,
        })
        with self.workbook() as book:
            self.assertEqual(book.sheetnames, ["월별 요약", "거래 내역"])
            summary = list(book["월별 요약"].values)
            self.assertEqual(summary[0][0], "2026-12 결제 내역 · 전체 · 3건")
            self.assertEqual(summary[2:4], [("KRW", 16000, 9500, 6500, 0), ("USD", 0, "-", "-", 1)])
            details = list(book["거래 내역"].values)
            self.assertEqual(details[1], (
                940001, "룸서비스", "결제완료", datetime(2026, 12, 1), datetime(2026, 11, 30, 23, 59),
                "KRW", 10000, 10000, 3500, 6500,
            ))
            self.assertEqual(details[2][1:5], ("월세", "결제완료", datetime(2026, 12, 10, 14), "-"))
            self.assertEqual(details[2][7:], (6000, 6000, 0))
            self.assertEqual(details[3][2:], ("처리중", "-", datetime(2026, 12, 31, 23, 59, 59), "USD", 23.5, 0, "-", "-"))
            self.assertNotIn(self.owner, str(summary + details))

    def test_unresolved_totals_do_not_assume_a_zero_refund(self):
        self.slots["targetType"] = "order"
        self.payment["netPaid"] = None
        self.total.update(refunded=None, netPaid=None, unresolvedCount=1)
        for captured in ("3499", "-1", None):
            with self.subTest(captured=captured):
                self.payment["paymentAmounts"]["captured"] = self.total["captured"] = captured
                with self.workbook() as book:
                    self.assertEqual(list(book["월별 요약"].values)[2][2:], ("-", "-", 1))
                    self.assertEqual(list(book["거래 내역"].values)[1][-2:], (3500, "-"))

    def test_text_is_literal_and_large_amounts_keep_all_digits(self):
        self.payment["targetType"] = "=1+1"
        self.payment["paymentAmounts"]["requested"] = "12345678901234567890"
        with self.workbook() as book:
            for cell, expected in (("B2", "=1+1"), ("G2", "12345678901234567890")):
                self.assertEqual(book["거래 내역"][cell].data_type, "s")
                self.assertEqual(book["거래 내역"][cell].value, expected)

    def test_complete_month_at_the_row_limit_is_not_truncated(self):
        self.slots["targetType"] = "monthly_charge"
        self.payment.update(targetType="monthly_charge", netPaid="0")
        self.payment["paymentAmounts"].update(captured="0", refunded="0")
        self.slots["payments"] = [{**self.payment, "paymentId": index} for index in range(1, 2001)]
        self.total.update(captured="0", refunded="0", netPaid="0")
        with self.workbook() as book:
            self.assertEqual(book["월별 요약"]["A1"].value, "2026-12 결제 내역 · 월세 · 2,000건")
            self.assertEqual(list(book["월별 요약"].values)[2], ("KRW", 0, 0, 0, 0))
            self.assertEqual(book["거래 내역"].auto_filter.ref, "A1:J2001")
            self.assertEqual(book["거래 내역"]["A2001"].value, 2000)

    def test_public_contract_and_generic_execute_do_not_offer_export(self):
        contract = self.client.get("/api/v1/ai/contract").json()
        self.assertNotIn(self.payload["intent"], contract["intents"])
        with patch.object(statement, "export_statement") as export:
            response = self.client.post("/api/v1/ai/execute", json=self.payload, headers=self.headers)
            self.assertNotIn("download_url", response.text)
            export.assert_not_called()

    def test_internal_authentication_and_document_owner_are_required(self):
        cases = (
            ({}, 401),
            ({**self.headers, "X-Internal-Token": "wrong"}, 401),
            ({"X-Internal-Token": self.token}, 400),
            ({**self.headers, "X-Document-Owner": "%%%"}, 400),
            ({**self.headers, "X-Document-Owner": urlsafe_b64encode(b"other").decode()}, 403),
        )
        with patch.object(statement, "export_statement") as export:
            for headers, expected in cases:
                with self.subTest(status=expected):
                    response = self.client.post(self.path, json=self.payload, headers=headers)
                    self.assertEqual(response.status_code, expected, response.text)
            with patch.object(settings, "ai_internal_token", ""):
                self.assertEqual(self.client.post(self.path, json=self.payload, headers=self.headers).status_code, 503)
            export.assert_not_called()

    def test_invalid_or_inconsistent_snapshot_never_reaches_export(self):
        cases = (
            {"month": "2026-13"}, {"targetType": "tour"}, {"targetType": "monthly_charge"},
            {"payments": []}, {"payments": [self.payment] * 2}, {"payments": [self.payment] * 2001},
            {"payments": [{**self.payment, "paidAt": None, "createdAt": None}]},
            {"payments": [{**self.payment, "paidAt": "2026-12-31T15:00:00Z", "createdAt": "2026-12-05T00:00:00"}]},
            {"payments": [{**self.payment, "paidAt": "2026-11-30T14:59:59Z"}]},
            {"payments": [{**self.payment, "paidAt": None, "createdAt": "2027-01-01T00:00:00"}]},
            {"payments": [{**self.payment, "netPaid": "10000"}]},
            {"payments": [{**self.payment, "netPaid": 6500}]},
            {"payments": [{**self.payment, "userId": "another-account"}]},
            {"totals": []}, {"totals": [self.total, self.total]},
            {"totals": [{**self.total, "currency": "USD"}]},
            {"totals": [{**self.total, "captured": "10001"}]},
            {"totals": [{**self.total, "unresolvedCount": 1}]},
        )
        with patch.object(statement, "export_statement") as export:
            for index, changes in enumerate(cases):
                with self.subTest(index=index):
                    payload = {**self.payload, "slots": {**self.slots, **changes}}
                    response = self.client.post(self.path, json=payload, headers=self.headers)
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertNotIn(self.owner, response.text)
            export.assert_not_called()

    def test_upload_error_removes_temporary_file_and_returns_no_link(self):
        for result in (RuntimeError("private failure"), {"download_url": "https://example.org/file"}):
            with (
                self.subTest(result=result),
                patch.object(statement, "upload_generated_file", side_effect=[result]) as upload,
            ):
                response = self.client.post(self.path, json=self.payload, headers=self.headers)
                self.assertEqual(response.status_code, 503, response.text)
                self.assertNotIn("private failure", response.text)
                self.assertNotIn("download_url", response.text)
                self.assertFalse(upload.call_args.args[0].parent.exists())
