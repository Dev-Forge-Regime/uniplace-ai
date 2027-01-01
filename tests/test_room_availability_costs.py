import unittest

from fastapi.testclient import TestClient

from app.main import app


class RoomAvailabilityCostsTest(unittest.TestCase):
    client = TestClient(app)
    path = "/api/v1/ai/rooms/availability-searches"

    def test_returns_supplied_costs_and_preserves_missing_deposit(self):
        costs = {"currency": "KRW", "unit": "major", "rent": 2147483648,
                 "managementFee": 0, "refundableDeposit": None}
        source = {"source": "rooms", "as_of": "2026-12-01T01:02:03Z"}
        room = {"room_id": 12, "building_nm": "테스트", "room_no": 101,
                "room_type": "one_room", "rental_costs": costs, "rent_price": 20}
        result = self.client.post(self.path, json={"slots": {
            "items": [room], "building_nm": "테스트", "room_type": "one_room",
            "rental_costs_source": source,
        }})
        self.assertEqual(result.status_code, 200)
        answer = result.json()
        self.assertIn("월세 2,147,483,648원 | 관리비 0원 | 보증금 미정", answer["answer"])
        self.assertEqual(answer["metadata"]["recommendations"], [{"room_id": 12, "rental_costs": costs}])
        self.assertEqual(answer["metadata"]["rental_costs_source"], source)

    def test_short_stay_budget_and_room_show_the_supplied_fee_without_monthly_conversion(self):
        costs = {"currency": "KRW", "unit": "major", "rent": "235000.25",
                 "managementFee": 0, "refundableDeposit": None}
        room = {"roomId": 3, "rentType": "STAY", "rentalCosts": costs}
        result = self.client.post(self.path, json={"slots": {
            "rent_type": "stay", "maxRentPrice": "235000.25", "items": [room],
        }}).json()
        self.assertIn("단기 이용료 235,000.25원 이하", result["answer"])
        self.assertIn("단기 이용료 235,000.25원 | 관리비 0원 | 보증금 미정", result["answer"])
        self.assertNotIn("월세", result["answer"])
        self.assertEqual(result["metadata"]["recommendations"], [{"room_id": 3, "rental_costs": costs}])

    def test_mixed_lease_types_label_each_price_and_use_a_neutral_budget(self):
        rooms = [{"room_id": 1, "rent_type": "stay", "rent_price": 0},
                 {"room_id": 2, "rentType": "monthly_rent", "rent_price": 500000}]
        result = self.client.post(self.path, json={"slots": {
            "max_rent_price": 500000, "items": rooms,
        }}).json()
        self.assertIn("임대료 500,000원 이하", result["answer"])
        self.assertIn("단기 이용료 0원", result["answer"])
        self.assertIn("월세 500,000원", result["answer"])
        self.assertEqual([room["room_id"] for room in result["metadata"]["recommendations"]], [2, 1])

    def test_short_stay_budget_error_and_unknown_fee_do_not_claim_monthly_rent(self):
        for slots, expected in (
            ({"minRentPrice": 2, "maxRentPrice": 1}, "단기 이용료 최솟값"),
            ({"items": [{"roomId": 3, "rent_type": "stay"}]}, "단기 이용료 미정"),
        ):
            with self.subTest(slots=slots):
                result = self.client.post(self.path, json={"slots": {"rentType": "stay", **slots}}).json()
                self.assertIn(expected, result["answer"])
                self.assertNotIn("월세", result["answer"])

    def test_zero_budget_matches_known_zero_from_a_legacy_candidate(self):
        rooms = [{"room_id": 12, "rent_price": 0, "deposit": None},
                 {"room_id": 13, "rent_price": None}, {"room_id": 14, "rent_price": 1}]
        result = self.client.post(self.path, json={"slots": {"items": rooms, "rentPrice": 0}})
        self.assertEqual(result.status_code, 200)
        self.assertEqual([room["room_id"] for room in result.json()["metadata"]["recommendations"]], [12])

    def test_requires_confirmed_availability_parking_size_and_capacity(self):
        matching = {"roomId": 1, "roomType": "one_room", "roomSize": "22.10", "floor": 2,
                    "roomCapacity": 2, "parkingCapacity": 3, "rentPrice": 0, "roomSt": "available"}
        rejected = [{**matching, "roomId": number, **override} for number, override in enumerate((
            {"roomSt": "contracted"}, {"parkingCapacity": 1}, {"parkingCapacity": None, "parking": True},
            {"roomSize": "22.09"}, {"roomCapacity": None}, {"floor": 3}, {"rentPrice": None},
        ), 2)]
        response = self.client.post(self.path, json={
            "roomType": "원룸", "minRoomSize": "22.10", "minParkingCapacity": 2, "roomCapacity": 2,
            "maxRentPrice": None, "rentPrice": 0, "floor": 2, "matchedRoomCount": 50,
            "items": [matching, *rejected],
        })
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual([room["room_id"] for room in result["metadata"]["recommendations"]], [1])
        self.assertIn("총 1개", result["answer"])
        self.assertIn("원룸 | 2층 | 22.1㎡", result["answer"])

    def test_combines_location_lease_orientation_and_costs_before_counting_rooms(self):
        room = {"room_id": 1, "building_id": 5, "building_nm": "가람", "room_no": 302,
                "room_st": "available", "floor": 3, "room_type": "one_room", "rent_type": "monthly_rent",
                "sun_direction": "s", "room_capacity": 2, "parking_capacity": 3,
                "room_size": "22.01", "pet_allowed_yn": "Y", "deposit": 0, "manage_fee": 100}
        mismatches = {"building_id": 6, "building_nm": "나래", "room_no": 301, "room_st": "reserved",
                      "floor": 2, "room_type": "two_room", "rent_type": "stay", "sun_direction": "n",
                      "room_capacity": 3, "parking_capacity": 2, "room_size": "22.011",
                      "pet_allowed_yn": "N", "deposit": 1, "manage_fee": 101}
        items = [room]
        for key, mismatch in mismatches.items():
            for value in (mismatch, None):
                items.append({**room, "room_id": len(items) + 1, key: value})
        response = self.client.post(self.path, json={"slots": {
            "buildingId": "5", "buildingNm": "가람", "roomNo": 302, "floor": 3, "roomType": "원룸",
            "rentType": "monthly_rent", "sunDirection": "S", "minRoomCapacity": 2, "maxRoomCapacity": 2,
            "minRoomSize": "22.01", "maxRoomSize": "22.01", "petAllowedYn": "Y", "minParkingCapacity": 3,
            "maxDeposit": 0, "maxManageFee": 100, "matchedRoomCount": 78, "items": items,
        }})
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual([r["room_id"] for r in result["metadata"]["recommendations"]], [1])
        self.assertIn("총 1개", result["answer"])
        self.assertIn("남향", result["answer"])

    def test_snake_case_slots_and_legacy_capacity_work_with_camel_case_candidates(self):
        room = {"buildingId": 3, "roomNo": "101", "roomSt": "AVAILABLE", "rentType": "stay",
                "sunDirection": "W", "petAllowedYn": "N", "floor": 0}
        items = [{**room, "roomId": n, "roomCapacity": n} for n in (1, 2, 3, 4)]
        items.append({**room, "roomId": 5})
        for alias in ("min_room_capacity", "roomCapacity", "room_capacity"):
            with self.subTest(alias=alias):
                result = self.client.post(self.path, json={"slots": {
                    "building_id": 3, "room_no": 101, "rent_type": "stay", "sun_direction": "w",
                    "floor": "0", "pet_allowed_yn": "N", alias: 2, "max_room_capacity": "3", "items": items,
                }}).json()
                self.assertEqual([r["room_id"] for r in result["metadata"]["recommendations"]], [2, 3])

    def test_explicit_zero_parking_requires_a_known_capacity_but_omission_does_not(self):
        items = [{"roomId": 1}, {"roomId": 2, "parkingCapacity": None, "parking": True},
                 {"roomId": 3, "parkingCapacity": 0}, {"roomId": 4, "parking": True},
                 {"roomId": 5, "roomSt": None}, {"roomId": 6, "room_st": "contracted"}]
        for minimum, expected in ((None, [1, 2, 3, 4]), (0, [3, 4]), (1, [4]), (2, [])):
            with self.subTest(minimum=minimum):
                result = self.client.post(self.path, json={"slots": {
                    "items": items, "minParkingCapacity": minimum,
                }}).json()
                self.assertEqual([r["room_id"] for r in result["metadata"]["recommendations"]], expected)

    def test_malformed_filters_request_correction_instead_of_relaxing_the_search(self):
        for key in ("buildingId", "roomNo", "floor", "roomCapacity", "minRoomCapacity",
                    "maxRoomCapacity", "minParkingCapacity"):
            for value in (1.5, "2.5", True, "1_0", "2147483648"):
                with self.subTest(key=key, value=value):
                    result = self.client.post(self.path, json={"slots": {key: value, "items": [{"roomId": 1}]}}).json()
                    self.assertEqual(result["metadata"]["recommendations"], [])
                    self.assertIn("정수", result["answer"])
        for filters, field in (
            ({"roomNo": 0}, "호수"), ({"buildingId": 0}, "건물"), ({"minParkingCapacity": -1}, "주차"),
            ({"roomCapacity": 3, "maxRoomCapacity": 2}, "정원"),
            ({"minRoomCapacity": 2, "maxRoomCapacity": 1}, "정원"),
            ({"minRoomSize": "20.01", "maxRoomSize": 20}, "면적"),
            ({"minRoomSize": -1}, "면적"), ({"maxRoomSize": "NaN"}, "면적"),
            ({"sunDirection": "nw"}, "방향"), ({"rentType": "other"}, "임대"),
            ({"petAllowedYn": "?"}, "반려동물"), ({"roomType": "other"}, "방 유형"),
        ):
            with self.subTest(filters=filters):
                result = self.client.post(self.path, json={"slots": {**filters, "items": [{"roomId": 1}]}}).json()
                self.assertEqual(result["metadata"]["recommendations"], [])
                self.assertIn(field, result["answer"])

    def test_compares_floor_and_exact_area_without_guessing_missing_terms(self):
        rooms = [
            {"room_id": 1, "floor": -1, "room_size": "22.105000000000000001"},
            {"roomId": 2, "floor": 0, "roomSize": "0.00"},
            {"roomId": 3, "floor": False, "roomSize": "NaN"},
            {"roomId": 4, "floor": 1.5, "roomSize": -12},
            {"roomId": 5},
        ]
        response = self.client.post(self.path, json={"items": rooms})
        self.assertEqual(response.status_code, 200)
        answer = response.json()["answer"]
        self.assertIn("-1층 | 22.105000000000000001㎡", answer)
        self.assertIn("0층 | 0㎡", answer)
        self.assertEqual(answer.count("층수 미정 | 면적 미정"), 3)

    def test_fractional_costs_are_checked_against_the_exact_rent_limit(self):
        costs = {"currency": "KRW", "unit": "major", "rent": "500000.25",
                 "managementFee": "10000.50", "refundableDeposit": "9007199254740993.01"}
        rooms = [{"roomId": 1, "rentPrice": 500000.26},
                 {"roomId": 2, "rentalCosts": costs},
                 {"roomId": 3, "rentPrice": 400000}]
        response = self.client.post(self.path, json={"items": rooms, "maxRentPrice": "500000.25"})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("월세 500,000.25원 이하", data["answer"])
        self.assertIn("월세 500,000.25원 | 관리비 10,000.5원 | 보증금 9,007,199,254,740,993.01원",
                      data["answer"])
        self.assertEqual([r["room_id"] for r in data["metadata"]["recommendations"]], [2, 3])
        self.assertEqual(data["metadata"]["recommendations"][0]["rental_costs"], costs)

    def test_large_ceiling_preserves_fractional_rent_order_before_the_five_room_cutoff(self):
        rooms = [{"roomId": n, "rentPrice": f"500000.{n:020d}", "popularity": 10 - n}
                 for n in range(1, 7)]
        result = self.client.post(self.path, json={"items": rooms, "maxRentPrice": 1000000000}).json()
        recommendations = result["metadata"]["recommendations"]
        self.assertEqual([room["room_id"] for room in recommendations], [6, 5, 4, 3, 2])
        self.assertEqual(recommendations[0]["rental_costs"]["rent"], rooms[-1]["rentPrice"])
        self.assertIn("총 6개", result["answer"])

    def test_popularity_breaks_rent_ties_and_orders_known_rents_without_a_ceiling(self):
        rooms = [{"roomId": 1, "rentPrice": None, "popularity": 100},
                 {"roomId": 2, "rentPrice": 0, "popularity": 50},
                 {"roomId": 3, "rentPrice": "500000.00", "popularity": 5},
                 {"roomId": 4, "rentPrice": 500000, "popularity": 10},
                 {"roomId": 5, "rentPrice": 500000, "popularity": 10}]
        for limits, expected in (({}, [2, 4, 5, 3, 1]), ({"minRentPrice": 0}, [2, 4, 5, 3]),
                                 ({"rentPrice": 500000}, [4, 5, 3, 2])):
            with self.subTest(limits=limits):
                result = self.client.post(self.path, json={"items": rooms, **limits}).json()
                self.assertEqual([r["room_id"] for r in result["metadata"]["recommendations"]], expected)

    def test_all_three_cost_ranges_are_inclusive_and_count_only_verified_matches(self):
        first = {"currency": "KRW", "unit": "major", "rent": 500000,
                 "managementFee": "10000.01", "refundableDeposit": "9007199254740993.02"}
        second = {**first, "managementFee": "10000.02", "refundableDeposit": "9007199254740993.01"}
        rooms = [{"roomId": 1, "rentalCosts": first, "deposit": 0, "manageFee": 0},
                 {"room_id": 2, "rental_costs": second}]
        for number, override in enumerate((
            {"rent": "500000.01"}, {"managementFee": 10000}, {"managementFee": "10000.021"},
            {"refundableDeposit": "9007199254740993.009"}, {"refundableDeposit": "9007199254740993.03"},
            {"refundableDeposit": None}, {"managementFee": None},
        ), 3):
            rooms.append({"roomId": number, "rentalCosts": {**first, **override},
                          "deposit": first["refundableDeposit"], "manageFee": first["managementFee"]})
        response = self.client.post(self.path, json={"slots": {
            "maxRentPrice": 500000, "minManageFee": "10000.01", "max_manage_fee": "10000.02",
            "min_deposit": "9007199254740993.01", "maxDeposit": "9007199254740993.02",
            "matchedRoomCount": 83, "items": rooms,
        }})
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["metadata"]["recommendations"], [
            {"room_id": 1, "rental_costs": first}, {"room_id": 2, "rental_costs": second},
        ])
        self.assertIn("총 2개", result["answer"])
        self.assertIn("관리비 10,000.01원 이상 10,000.02원 이하", result["answer"])
        self.assertIn("보증금 9,007,199,254,740,993.01원 이상 9,007,199,254,740,993.02원 이하",
                      result["answer"])

    def test_zero_limits_do_not_constrain_other_missing_costs(self):
        rooms = [{"roomId": 1, "deposit": 0}, {"roomId": 2, "manageFee": 0},
                 {"roomId": 3, "manage_fee": 0, "deposit": 0}, {"roomId": 4}]
        for limits, ids in (({"max_deposit": 0}, [1, 3]), ({"maxManageFee": 0}, [2, 3]),
                            ({"minDeposit": 0, "min_manage_fee": 0}, [3]), ({"minDeposit": None}, [1, 2, 3, 4])):
            with self.subTest(limits=limits):
                result = self.client.post(self.path, json={"slots": {**limits, "items": rooms}}).json()
                self.assertEqual([r["room_id"] for r in result["metadata"]["recommendations"]], ids)

    def test_won_limits_reject_mismatched_units_and_unverified_amounts(self):
        costs = {"currency": "KRW", "unit": "major", "managementFee": 0}
        rooms = [{"roomId": index, "rentalCosts": {**costs, **override}, "manageFee": 0}
                 for index, override in enumerate((
                     {"currency": "USD"}, {"unit": "minor"}, {"currency": None}, {"unit": None},
                     {"managementFee": "NaN"}, {"managementFee": -1}, {"managementFee": False},
                 ), 1)]
        result = self.client.post(self.path, json={"slots": {"items": rooms, "maxManageFee": 0}}).json()
        self.assertEqual(result["metadata"]["recommendations"], [])
        self.assertIn("관리비 0원 이하", result["answer"])
        self.assertIn("찾지 못했습니다", result["answer"])

    def test_invalid_costs_are_unknown_even_without_limits_and_keep_the_source_values(self):
        costs = {"currency": "KRW", "unit": "major", "rent": 500000,
                 "managementFee": -3000, "refundableDeposit": "-1"}
        result = self.client.post(self.path, json={"slots": {
            "maxRentPrice": 500000, "items": [{"roomId": 1, "rentalCosts": costs}],
        }}).json()
        self.assertIn("월세 500,000원 | 관리비 미정 | 보증금 미정", result["answer"])
        self.assertEqual(result["metadata"]["recommendations"], [{"room_id": 1, "rental_costs": costs}])

    def test_invalid_rents_never_outrank_a_known_zero(self):
        rooms = [{"roomId": 1, "rentType": "stay", "rentPrice": "-1", "popularity": 99},
                 {"roomId": 2, "rentPrice": "1_0", "popularity": 98},
                 {"roomId": 3, "rentPrice": 0}]
        result = self.client.post(self.path, json={"items": rooms}).json()
        self.assertEqual([r["room_id"] for r in result["metadata"]["recommendations"]], [3, 1, 2])
        self.assertIn("단기 이용료 미정", result["answer"])
        self.assertIn("월세 미정", result["answer"])
        self.assertIn("월세 0원", result["answer"])

    def test_rejects_python_digit_separators_in_room_prices_and_limits(self):
        rooms = [{"roomId": 1, "manageFee": "1_0"}, {"roomId": 2, "manageFee": 10}]
        result = self.client.post(self.path, json={"slots": {"items": rooms, "maxManageFee": 10}}).json()
        self.assertEqual([r["room_id"] for r in result["metadata"]["recommendations"]], [2])
        invalid = self.client.post(self.path, json={"slots": {"items": rooms, "maxManageFee": "1_0"}}).json()
        self.assertIn("관리비 조건을 0원 이상", invalid["answer"])
        self.assertEqual(invalid["metadata"]["recommendations"], [])

    def test_invalid_limits_request_correction_even_without_candidates(self):
        for limits, message in (
            ({"minDeposit": "0.01", "max_deposit": 0}, "보증금 최솟값이 최댓값보다 큽니다"),
            ({"min_manage_fee": 5, "maxManageFee": 4}, "관리비 최솟값이 최댓값보다 큽니다"),
            ({"minRentPrice": "1.1", "rentPrice": 1}, "월세 최솟값이 최댓값보다 큽니다"),
            ({"minDeposit": -1}, "보증금 조건을 0원 이상"),
            ({"max_manage_fee": "NaN"}, "관리비 조건을 0원 이상"),
        ):
            with self.subTest(limits=limits):
                result = self.client.post(self.path, json={"slots": {**limits, "items": []}}).json()
                self.assertEqual(result["metadata"]["recommendations"], [])
                self.assertIn(message, result["answer"])

    def test_unknown_terms_are_distinct_from_explicit_restrictions(self):
        rooms = [{"roomId": 1, "parkingCapacity": None, "parking": False},
                 {"roomId": 2, "parkingCapacity": 0, "petAllowedYn": "N", "roomCapacity": 2},
                 {"roomId": 3, "parking": True, "petAllowedYn": "Y"}]
        answer = self.client.post(self.path, json={"items": rooms}).json()["answer"]
        self.assertIn("정원 미정 | 반려동물 미정 | 주차 미정", answer)
        self.assertIn("2인 | 반려동물 불가 | 주차 불가", answer)
        filtered = self.client.post(self.path, json={"items": rooms, "minParkingCapacity": 1}).json()
        self.assertEqual([r["room_id"] for r in filtered["metadata"]["recommendations"]], [3])
