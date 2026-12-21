import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.services.anomaly import complain_priority_classify as priority


class ComplaintPriorityTest(unittest.TestCase):
    endpoint = "/api/v1/ai/operations/complaint-priority-classification"

    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_gas_smell_is_flagged_for_immediate_review_before_waiting_on_a_model(self):
        for ranking in ("low", "medium", None):
            answer = {"importance": ranking, "reason": "일반 문의"} if ranking else {}
            with self.subTest(ranking=ranking), patch.object(priority, "_call_llm_with_fallback", return_value=answer) as model:
                response = self.client.post(self.endpoint, json={
                    "comp_title": None, "comp_ctnt": "복도에서 가스 냄새가 납니다.",
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["importance"], "high")
                self.assertIn("즉시", response.json()["ai_reason"])
                model.assert_not_called()

    def test_direct_and_gateway_fields_with_spaces_and_missing_details(self):
        with patch.object(priority, "_call_llm_with_fallback") as model:
            for payload in (
                {"comp_title": "가 스  냄 새\t가 납 니 다", "comp_ctnt": None},
                {"compTitle": "가스 누출 의심"},
                {"slots": {"comp_title": None, "comp_ctnt": "복도에서 가스 냄새가 납니다."}},
                {"slots": {"compTitle": None, "compCtnt": "가스가 새고 있어요"}},
                {"comp_title": "가스 냄새", "comp_ctnt": "나지 않지만 옆방에 불이 났어요."},
                {"comp_title": None, "comp_ctnt": " ", "slots": {"compCtnt": "복도에서 불이 났어요."}},
            ):
                with self.subTest(payload=payload):
                    response = self.client.post(self.endpoint, json=payload)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["importance"], "high")
                    self.assertTrue(response.json()["ai_reason"].strip())
            model.assert_not_called()

    def test_negation_and_routine_gas_questions_do_not_require_immediate_review(self):
        for title, body in (
            ("가스 냄새", "나지 않습니다"),
            ("복도 가스 냄새", "가스 냄새가 안 납니다."),
            ("문의", "가스 냄새가 없습니다"),
            ("가스 누출 경보기 점검 문의", None),
            (None, "가스 요금 문의"),
            ("화재 발생 시 대피 훈련", "교육 일정이 궁금해요"),
            ("점검", "화재가 발생하지 않았습니다"),
        ):
            for result in ({}, {"importance": "low", "reason": "일반 문의"}):
                with self.subTest(title=title, body=body, result=result), patch.object(
                    priority, "_call_llm_with_fallback", return_value=result
                ) as model:
                    response = self.client.post(self.endpoint, json={"comp_title": title, "comp_ctnt": body})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["importance"], "medium")
                    model.assert_called_once()

    def test_routine_context_does_not_hide_a_second_report(self):
        with patch.object(priority, "_call_llm_with_fallback", return_value={}) as model:
            answer = priority.classify_complain("가스 요금 문의", "그리고 복도에 불이 붙었어요")
            self.assertEqual(answer["importance"], "high")
            model.assert_not_called()
            answer = priority.classify_complain("가스 요금 문의", "출동 요청")
            self.assertEqual(answer["importance"], "high")
            model.assert_called_once()

    def test_ai_reason_is_a_bounded_string_for_spring_storage(self):
        for reason in (None, 12, " " * 501 + "확인", "사유" * 500):
            with self.subTest(reason_length=len(str(reason))), patch.object(
                priority, "_call_llm_with_fallback", return_value={"importance": "low", "reason": reason}
            ):
                response = self.client.post(self.endpoint, json={"comp_title": "택배 보관 위치 문의"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["importance"], "low")
                self.assertIsInstance(response.json()["ai_reason"], str)
                self.assertTrue(0 < len(response.json()["ai_reason"]) <= 500)

    def test_clear_danger_signs_in_title_or_detail_are_not_downgraded(self):
        with patch.object(priority, "_call_llm_with_fallback", return_value={"importance": "low"}):
            for title, body in (
                ("가스누출 의심", "확인해주세요"), ("주방", "가스가 새고 있어요"),
                ("복도에 불이 났어요", ""), ("도와주세요", "사람이 쓰러져서 의식이 없어요"),
                ("화재 발생", "빠른 확인 부탁드립니다"), ("문의", "콘센트에서 감전됐어요"),
            ):
                with self.subTest(title=title, body=body):
                    self.assertEqual(priority.classify_complain(title, body)["importance"], "high")

    def test_routine_questions_and_negative_descriptions_keep_the_existing_classifier(self):
        with patch.object(priority, "_call_llm_with_fallback", return_value={"importance": "low", "reason": "일반 문의"}):
            for text in ("가스비 납부 문의", "화재 예방 교육 일정", "가스 누출 경보기 점검 문의", "가스 냄새가 안 납니다"):
                with self.subTest(text=text):
                    answer = priority.classify_complain("문의", text)
                    self.assertEqual(answer["importance"], "medium")
                    self.assertEqual(answer["ai_reason"], "일반 문의")
            self.assertEqual(priority.classify_complain("문의", "택배 보관 위치가 궁금해요")["importance"], "low")
