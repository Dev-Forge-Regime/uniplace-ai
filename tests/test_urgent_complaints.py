import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.services.anomaly import complain_priority_classify as priority


class ComplaintPriorityTest(unittest.TestCase):
    def test_gas_smell_is_flagged_for_immediate_review_before_waiting_on_a_model(self):
        client = TestClient(app)
        self.addCleanup(client.close)
        for ranking in ("low", "medium", None):
            answer = {"importance": ranking, "reason": "일반 문의"} if ranking else {}
            with self.subTest(ranking=ranking), patch.object(priority, "_call_llm_with_fallback", return_value=answer) as model:
                response = client.post("/api/v1/ai/operations/complaint-priority-classification", json={
                    "comp_title": "복도", "comp_ctnt": "가스 냄새가 납니다.",
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["importance"], "high")
                self.assertIn("즉시", response.json()["ai_reason"])
                model.assert_not_called()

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
