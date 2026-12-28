import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.main import app


class StructuredSpaceRecommendationTest(unittest.TestCase):
    client = TestClient(app)
    path = "/api/v1/ai/common-spaces/recommendations"
    def setUp(self):
        self.day = (datetime.now(ZoneInfo("Asia/Seoul")).date() + timedelta(days=7)).isoformat()
        self.slot = {"start_at": self.day + "T10:00", "end_at": self.day + "T12:00"}

    def post(self, **slots):
        result = self.client.post(self.path, json={"userId": "tenant", "slots": slots})
        self.assertEqual(result.status_code, 200)
        return result.json()

    def test_promptless_request_returns_a_supplied_time(self):
        item = {"space_id": 1, "building_id": 2, "space_name": "회의실",
                "available_slots": [self.slot]}
        result = self.post(items=[item], spaceId=1)
        self.assertIn("10:00", result["answer"])
        self.assertEqual(result["metadata"]["recommendations"], [
            {"space_id": 1, "building_id": 2, "space_name": "회의실", **self.slot}
        ])

    def test_morning_preference_matches_local_times_with_either_separator(self):
        for separator in ("T", " "):
            with self.subTest(separator=separator):
                morning = {key: value.replace("T", separator) for key, value in self.slot.items()}
                times = [{"start_at": self.day + "T18:00", "end_at": self.day + "T20:00"}, morning]
                item = {"space_id": 1, "building_id": 2, "available_slots": times}
                result = self.post(items=[item], usage_pattern="morning", sr_start_at=morning["start_at"])
                options = result["metadata"]["recommendations"]
                self.assertEqual([option["start_at"] for option in options], [morning["start_at"]])

    def test_stale_inventory_skips_elapsed_slots_and_keeps_the_next_available_slot(self):
        old = {"start_at": "2001-01-01T10:00", "end_at": "2001-01-01T12:00"}
        item = {"space_id": 1, "building_id": 2, "available_slots": [old, self.slot]}
        options = self.post(items=[item])["metadata"]["recommendations"]
        self.assertEqual([option["start_at"] for option in options], [self.slot["start_at"]])
        self.assertEqual(self.post(items=[{**item, "available_slots": [old]}])["metadata"]["recommendations"], [])

    def test_explicit_slot_lists_override_the_representative_time_in_both_spellings(self):
        item = {"spaceId": 1, "buildingId": 2, "spaceNm": "회의실",
                "startAt": self.day + "T09:00", "endAt": self.day + "T10:00"}
        available = {"startAt": self.slot["start_at"], "endAt": self.slot["end_at"]}
        for key in ("available_slots", "availableSlots"):
            with self.subTest(key=key):
                result = self.post(items=[{**item, key: [available]}])
                self.assertEqual(result["metadata"]["recommendations"], [
                    {"space_id": 1, "building_id": 2, "space_name": "회의실", **self.slot}
                ])
                for unavailable in ([], None, "invalid"):
                    empty = self.post(items=[{**item, key: unavailable}])
                    self.assertEqual(empty["metadata"]["recommendations"], [])

    def test_offset_start_excludes_earlier_slots_and_other_days_without_a_separate_date(self):
        day = datetime.fromisoformat(self.day)
        next_day = (day + timedelta(days=1)).date().isoformat()
        requested = (day - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%MZ")  # 08:30 in Seoul
        earlier = {"start_at": self.day + "T08:00", "end_at": self.day + "T10:00"}
        later = {"start_at": next_day + "T10:00", "end_at": next_day + "T12:00"}
        items = [
            {"space_id": 1, "building_id": 2, "available_slots": [earlier, self.slot]},
            {"space_id": 2, "building_id": 2, **later},
        ]
        result = self.post(srStartAt=requested, items=items)
        self.assertEqual(result["metadata"]["recommendations"], [
            {"space_id": 1, "building_id": 2, "space_name": "공용시설", **self.slot}
        ])

    def test_filters_candidates_by_requested_date_and_headcount(self):
        next_day = (datetime.fromisoformat(self.day).date() + timedelta(days=1)).isoformat()
        wrong_date = {"start_at": next_day + "T10:00", "end_at": next_day + "T12:00"}
        items = [
            {"space_id": 1, "building_id": 2, "capacity": 8, "available_slots": [self.slot]},
            {"space_id": 2, "building_id": 2, "capacity": 20, "available_slots": [wrong_date]},
            {"space_id": 3, "building_id": 2, "capacity": 16, "available_slots": [wrong_date, self.slot]},
            {"space_id": 4, "building_id": 2, "capacity": None, "available_slots": [self.slot]},
        ]
        recommendations = self.post(items=items, date=self.day, srNoPeople=16)["metadata"]["recommendations"]
        self.assertEqual([option["space_id"] for option in recommendations], [3, 4])
        self.assertTrue(all(option["start_at"] == self.slot["start_at"] for option in recommendations))

    def test_no_availability_or_eligibility_never_creates_a_recommendation(self):
        item = {"space_id": 1, "building_id": 2, **self.slot}
        for slots in ({"items": []}, {"items": [item], "no_active_contract": True},
                      {"items": [item], "auth_required": True},
                      {"items": [{**item, "available_slots": []}]}):
            with self.subTest(slots=slots):
                self.assertEqual(self.post(**slots)["metadata"]["recommendations"], [])

    def test_invalid_or_short_windows_are_skipped_and_offset_slots_show_seoul_time(self):
        valid = {"start_at": self.day + "T01:00:00Z", "end_at": self.day + "T03:00:00+00:00"}
        times = [
            {**self.slot, "end_at": "invalid"},
            {**self.slot, "end_at": self.day + "T09:00"},
            {**self.slot, "end_at": self.slot["start_at"]},
            {**self.slot, "end_at": self.day + "T11:00"},
            valid,
        ]
        result = self.post(date=self.day, srStartAt=self.slot["start_at"], srEndAt=self.slot["end_at"],
                           items=[{"space_id": 1, "building_id": 2, "available_slots": times}])
        self.assertEqual(len(result["metadata"]["recommendations"]), 1)
        option = result["metadata"]["recommendations"][0]
        self.assertEqual({k: option[k] for k in valid}, valid)
        self.assertIn(f"{self.day} 10:00 ~ {self.day} 12:00", result["answer"])

    def test_top_level_date_headcount_and_items_use_the_same_contract(self):
        candidates = [
            {"spaceId": 1, "buildingId": 2, "spaceCapacity": 8, **self.slot},
            {"spaceId": 2, "buildingId": 2, "spaceCapacity": 10, **self.slot},
            {"spaceId": 3, "buildingId": 2, "spaceCapacity": 10,
             "startAt": "2099-01-01T10:00", "endAt": "2099-01-01T12:00"},
        ]
        response = self.client.post(self.path, json={"date": self.day, "srNoPeople": 10, "items": candidates})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["space_id"] for item in response.json()["metadata"]["recommendations"]], [2])
