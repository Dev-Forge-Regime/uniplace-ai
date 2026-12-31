import io
import json
import unittest
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from app.config.settings import settings
from app.services.orchestrator import admin_tool_orchestrator as admin
from app.services.tools import nearby_property_tool as market


def transactions(rent="60", deposit="0", count=1, area="20"):
    item = (
        f"<item><deposit>{deposit}</deposit><monthlyRent>{rent}</monthlyRent>"
        f"<excluUseAr>{area}</excluUseAr><aptNm>테스트 주택</aptNm></item>"
    )
    return io.BytesIO(("<response><items>" + item * count + "</items></response>").encode())


class MarketReportTest(unittest.TestCase):
    def setUp(self):
        self.open = self.enterContext(patch("urllib.request.urlopen"))
        self.enterContext(patch.object(settings, "molit_api_key", "test-key"))
        self.open.side_effect = lambda *args, **kwargs: transactions()

    def search(self, address, **kwargs):
        return market.execute_nearby_property_search({
            "address": address, "room_type": "three_room", "rent_type": "monthly_rent",
            "room_size_sqm": 20, "current_price_wan": 51, **kwargs,
        })

    def requested(self, field):
        return [parse_qs(urlsplit(call.args[0].full_url).query)[field][0]
                for call in self.open.call_args_list]

    def test_requests_the_building_district_even_with_similar_place_names(self):
        for address, code in [
            ("서울특별시 강남구 테헤란로 1", "11680"),
            ("경기도 수원시 영통구 광교중앙로 1", "41117"),
            ("경기 성남시 분당구 판교역로 1", "41135"),
            ("수원시 장안구 테스트로 1", "41111"),
            ("성남시 수정구 테스트로 1", "41131"),
            ("부산광역시 중구 테스트로 1", "26110"),
            ("서울시 중구 삼성로 1", "11140"),
            ("서울 마포구 강남빌딩", "11440"),
            ("부산 강서구 테스트로 1", "26440"),
            ("인천광역시 연수구 테스트로 1", "28185"),
            ("광주시 북구 테스트로 1", "29170"),
            ("경기도 광주시 테스트로 1", "41610"),
        ]:
            with self.subTest(address=address):
                self.open.reset_mock()
                self.assertEqual(self.search(address)["__type"], "price_report")
                self.assertEqual(self.requested("LAWD_CD"), [code] * 3)

    def test_unsupported_or_ambiguous_addresses_never_use_a_default_district(self):
        for address in ("주소 미등록", "광주시", "중구", "서울", "경기도 수원시", "서울시 강남대로 1",
                        "경기도 성남시 영통구", "부산광역시 강남구", "강남구청역"):
            with self.subTest(address=address):
                result = self.search(address)
                self.assertEqual(result["__type"], "error")
                self.assertIn("시군구", result["error"])
        self.open.assert_not_called()

    def test_current_and_previous_months_follow_seoul_at_new_year(self):
        instant = datetime(2026, 12, 31, 15, tzinfo=timezone.utc)
        with patch.object(market, "datetime") as clock:
            clock.now.side_effect = lambda tz=None: instant.astimezone(tz) if tz else instant
            self.search("서울 강남구")
        self.assertEqual(self.requested("DEAL_YMD"), ["202701", "202612", "202611"])

    def test_reports_the_actual_scope_and_separates_the_sample_from_the_preview(self):
        self.open.side_effect = lambda *args, **kwargs: transactions(count=6)
        result = self.search("경기도 수원시 영통구", radius_km=5)
        answer = market.format_nearby_property_result(result)
        text, marker = answer.split("__PRICE_REPORT__")
        data = json.loads(marker.removesuffix("__END_PRICE_REPORT__"))
        self.assertEqual(data, result)
        self.assertEqual(data["search_params"]["radius_km"], 5)
        self.assertEqual(len(data["listings"]), 12)
        self.assertEqual(data["total_collected"], 18)
        self.assertEqual(data["market"]["sample_count"], 18)
        self.assertEqual(data["listings"][0]["deposit_wan"], 0)
        self.assertEqual(data["listings"][0]["source"], "국토부실거래(아파트)")
        self.assertIn("국토부실거래(아파트) 18건", text)
        self.assertIn("수원시 영통구", data["basis_text"])
        self.assertIn("환산 월세", text)
        self.assertIn("월 최대 100건", text)
        self.assertNotRegex(text, "반경|5km|직방|다방|보정 전")
        self.assertTrue(all(call.args[0].type == "https" for call in self.open.call_args_list))

    def test_missing_amounts_never_turn_into_zero_deposit_or_jeonse(self):
        self.open.side_effect = [transactions(deposit=""), transactions(rent="", deposit="1000"),
                                 transactions(deposit="0", rent="0")]
        result = self.search("서울 강남구", rent_type="all")
        self.assertEqual(result["__type"], "error")
        self.assertNotIn("__PRICE_REPORT__", market.format_nearby_property_result(result))

    def test_zero_monthly_rent_with_a_deposit_is_a_valid_lease(self):
        self.open.side_effect = lambda *a, **kw: transactions(rent="0", deposit="10,000")
        result = self.search("서울 강남구", rent_type="jeonse", current_price_wan=0, deposit_wan=10000)
        self.assertEqual(result["recommendation"]["current_equiv_wan"], 50)
        self.assertEqual(result["listings"][0]["monthly_rent_wan"], 0)
        self.assertEqual(result["listings"][0]["rent_type"], "jeonse")
        self.assertEqual(result["market"]["avg"], 50)
        self.assertIn("환산 월세", result["basis_text"])

    def test_no_recommendation_for_samples_that_round_to_zero(self):
        self.open.side_effect = lambda *a, **kw: transactions(rent="0", deposit="1")
        result = self.search("서울 강남구", rent_type="jeonse")
        self.assertEqual(result["__type"], "error")

    def test_missing_area_does_not_bypass_the_size_filter(self):
        self.open.side_effect = [transactions(area=""), transactions(area="0"), transactions(area="25")]
        report = self.search("서울 강남구")
        self.assertEqual(report["total_collected"], 1)

    def test_direct_and_saved_room_queries_apply_the_same_deposit(self):
        room = {"building_addr": "서울 강남구", "rent_price": 505000, "deposit": 10000000}
        args = admin._market_search_args(room)
        context = "[query_database] " + json.dumps({"data": [room]})
        self.assertEqual(admin._extract_room_from_context([context]), args)
        self.assertEqual(args["current_price_wan"], 50.5)
        self.assertEqual(args["deposit_wan"], 1000)
        report = market.execute_nearby_property_search(args)
        self.assertEqual(report["recommendation"]["current_equiv_wan"], 55.5)
        self.assertNotIn("None", market.format_nearby_property_result(report))

    def test_missing_current_deposit_is_not_treated_as_a_zero_deposit(self):
        result = self.search("서울 강남구", deposit_wan=None)
        self.assertNotIn("current_equiv_wan", result["recommendation"])
        self.assertIn("보증금 미확인", market.format_nearby_property_result(result))
        result = self.search("서울 강남구", deposit_wan=0)
        self.assertEqual(result["recommendation"]["current_equiv_wan"], 51)

    def test_admin_answer_uses_the_database_room_and_the_actual_sample(self):
        data = {"building_addr": "경기도 성남시 분당구", "room_id": 17,
                "room_type": "three_room", "room_size": 20, "rent_price": 500000, "deposit": 10000000}
        with patch.object(admin, "get_buildings", return_value=[{"building_nm": "테스트 B"}]), \
             patch.object(admin, "execute_tool", return_value={"success": True, "data": [data]}):
            result = admin._run_admin("테스트 B 101호 시세 분석", [], "test-admin", "test")
        self.assertEqual(self.requested("LAWD_CD"), ["41135"] * 3)
        text, marker = result.answer.split("__PRICE_REPORT__")
        self.assertIn("경기 성남시 분당구", text)
        report = json.loads(marker.removesuffix("__END_PRICE_REPORT__"))
        self.assertEqual(report["target_room"]["room_id"], 17)
        self.assertEqual(report["recommendation"]["current_equiv_wan"], 55)

    def test_legacy_string_amounts_and_invalid_values_are_safe_for_json(self):
        result = self.search("서울 강남구", current_price_wan="50.5", deposit_wan="1000")
        self.assertEqual(result["recommendation"]["current_equiv_wan"], 55.5)
        result = self.search("서울 강남구", current_price_wan="NaN", deposit_wan=-10)
        self.assertEqual(result["recommendation"]["verdict"], "unknown")
        json.dumps(result, allow_nan=False)
