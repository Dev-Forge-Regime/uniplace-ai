import json
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from app.services.orchestrator import tool_orchestrator as chat


def ok(*rows):
    return {"success": True, "data": list(rows), "meta": {"total": len(rows)}}


class SpaceChatFallbackTest(unittest.TestCase):
    contract = ok({"building_id": 1, "building_nm": "예시동"})
    rooms = ok({"space_id": 2, "space_nm": "회의실", "space_capacity": 4, "space_floor": 2})
    prompt = "2030-04-01 회의실 예약 현황"

    def query(self, *results, prompt=prompt):
        with (patch.object(chat, "execute_tool", side_effect=results) as tool,
              patch.object(chat, "get_spaces", return_value=[]),
              patch.object(chat, "get_space_option_aliases", return_value=[])):
            answer = chat._force_space_query("tenant", prompt)
            self.assertEqual(tool.call_count, len(results))
            return answer

    def assert_unknown(self, response):
        self.assertEqual(response.confidence, 0)
        self.assertIn("확인할 수 없", response.answer)
        self.assertNotIn("전일 이용 가능", response.answer)
        self.assertNotIn("예약 내역 없음", response.answer)
        labels = [button["label"] for button in response.metadata["action_buttons"]]
        self.assertIn("예약 시간표 확인", labels)
        self.assertNotIn("바로 예약하기", " ".join(labels))

    def test_error_or_non_list_cannot_become_an_empty_calendar(self):
        for result in (
            {"success": False, "error": "timeout"}, {"success": False, "data": []},
            {"success": True, "data": [], "error": "timeout"}, {"success": True},
            {"success": "false", "data": []}, {"success": True, "data": None},
            {"success": True, "data": {}}, {"data": []}, None, [],
            {"success": True, "data": [], "meta": {"total": 1}},
            {"success": True, "data": [], "meta": {"total": False}},
        ):
            with self.subTest(result=result):
                self.assert_unknown(self.query(self.contract, self.rooms, result))

    def test_failed_lookups_do_not_deny_a_contract_or_hide_registered_rooms(self):
        failure = {"success": False, "error": "timeout"}
        self.assert_unknown(self.query(failure))
        self.assert_unknown(self.query(ok({})))
        self.assert_unknown(self.query(ok({"building_id": 0})))
        self.assert_unknown(self.query(self.contract, failure))
        self.assert_unknown(self.query(self.contract, ok({"space_nm": "회의실"})))
        self.assert_unknown(self.query(ok(), failure, prompt="공용공간 목록"))
        self.assertIn("활성 계약", self.query(ok()).answer)
        self.assertIn("등록된 공용공간이 없습니다", self.query(self.contract, ok()).answer)

    def test_malformed_booking_rows_do_not_give_an_all_clear(self):
        for row in (
            None, {}, {"sr_start_at": "invalid", "sr_end_at": "invalid"},
            {"sr_start_at": "2030-04-01T10:00", "sr_end_at": "2030-04-01T09:00"},
            {"sr_start_at": "2030-04-03T10:00", "sr_end_at": "2030-04-03T11:00"},
        ):
            with self.subTest(row=row):
                self.assert_unknown(self.query(self.contract, self.rooms, ok(row)))

    def test_empty_schedule_and_real_intervals_remain_distinguishable(self):
        free = self.query(self.contract, self.rooms, ok())
        self.assertIn("예약 내역 없음", free.answer)
        self.assertNotIn("전일 이용 가능", free.answer)
        busy = self.query(self.contract, self.rooms, ok(
            {"sr_start_at": "2030-04-01T01:00Z", "sr_end_at": "2030-04-01T02:00+00:00"},
            {"sr_start_at": "2030-04-01 14:00", "sr_end_at": "2030-04-01T15:00"},
        ))
        self.assertIn("10:00~11:00, 14:00~15:00 예약됨", busy.answer)
        for result in (free, busy):
            self.assertEqual([b["url"] for b in result.metadata["action_buttons"]],
                             ["/reservations/space/create", "/reservations/space/list"])

    def test_failed_second_day_does_not_look_like_a_successful_recommendation(self):
        result = self.query(self.contract, self.rooms, ok(), {"success": False}, prompt="회의실 예약 현황")
        self.assert_unknown(result)

    def test_invalid_calendar_day_does_not_query_a_fictitious_schedule(self):
        result = self.query(self.contract, self.rooms, prompt="2030-02-30 회의실 예약")
        self.assertIn("날짜를 확인", result.answer)
        self.assertEqual(result.confidence, 0)

    def test_query_and_chat_clock_follow_seoul_midnight(self):
        for instant, today, tomorrow in (
            ("2026-12-31T14:59:59+00:00", "2026-12-31", "2027-01-01"),
            ("2026-12-31T15:00:00+00:00", "2027-01-01", "2027-01-02"),
        ):
            with self.subTest(instant=instant), patch("app.core.business_time.datetime") as clock:
                fixed = datetime.fromisoformat(instant)
                clock.now.side_effect = lambda zone: fixed.astimezone(zone)
                result = self.query(self.contract, self.rooms, ok(), ok(), prompt="회의실 추천")
                self.assertIn(today, result.answer)
                self.assertIn(tomorrow, result.answer)
                self.assertIn("오늘: " + today, chat._build_messages("안녕", [], None)[0]["content"])

    def test_request_crossing_midnight_keeps_the_date_used_in_the_prompt(self):
        choice = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="확인", tool_calls=[]))
        with (patch.object(chat, "seoul_today", side_effect=[date(2026, 12, 31), date(2027, 1, 1)]) as clock,
              patch.object(chat, "_get_chat_endpoint", return_value=object()),
              patch.object(chat, "_call_with_fallback", return_value=(SimpleNamespace(choices=[choice]), "fixture")) as model,
              patch.object(chat, "execute_tool", side_effect=[self.contract, self.rooms, ok()]),
              patch.object(chat, "get_space_keywords", return_value=["회의실"]),
              patch.object(chat, "get_spaces", return_value=[]),
              patch.object(chat, "get_space_option_aliases", return_value=[])):
            response = chat._run("내일 회의실 추천", [], "tenant", "openai")
            self.assertIn("오늘: 2026-12-31", model.call_args.args[3]["messages"][0]["content"])
            self.assertIn("2027-01-01", response.answer)
            clock.assert_called_once()

    def model_query(self, data):
        args = json.dumps({"sql": "SELECT sr_start_at, sr_end_at FROM SPACE_RESERVATIONS"})
        call = SimpleNamespace(id="q", function=SimpleNamespace(name="query_database", arguments=args))
        choice = SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[call]))
        final = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="예약 내역 없음", tool_calls=[]))
        completions = [(SimpleNamespace(choices=[item]), "fixture-model") for item in (choice, final)]
        with (patch.object(chat, "_get_chat_endpoint", return_value=object()),
              patch.object(chat, "_call_with_fallback", side_effect=completions) as model,
              patch.object(chat, "execute_tool", return_value=data)):
            return chat._run(self.prompt, [], "tenant", "openai"), model

    def test_model_requested_booking_failure_stops_before_final_generation(self):
        for data in ({"success": True, "data": None}, {"success": False, "error": "timeout"},
                     ok({"sr_start_at": "invalid"}), None):
            with self.subTest(data=data):
                result, model = self.model_query(data)
                self.assert_unknown(result)
                model.assert_called_once()

    def test_successful_model_query_does_not_instruct_model_to_promise_availability(self):
        result, model = self.model_query(ok())
        self.assertEqual(result.answer, "예약 내역 없음")
        messages = model.call_args.args[3]["messages"]
        self.assertIn("예약 시간표", str(messages))
        self.assertNotIn("전일 이용 가능", str(messages))
