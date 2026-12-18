import json
import os
import subprocess
import sys
import unittest
import warnings
from base64 import urlsafe_b64encode
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

os.environ.setdefault("AI_ADMIN_API_KEY", "test-admin-key")
os.environ.setdefault("LEGACY_EXECUTE_ENABLED", "true")

from app.main import app
from app.api.v1.router import ai_legacy_router, ai_rest_router, compatibility_router
from app.config.settings import settings
from app.services.document import draft_writer
from app.services.monitor import stock_alert_service


class AiRestSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.draft_dir = Path(directory.name) / "drafts"
        overrides = patch.multiple(
            settings, document_output_dir=str(self.draft_dir),
            payment_order_output_dir=str(Path(directory.name) / "workbooks"),
            action_webhook_url="", spring_base_url="", ai_internal_token="synthetic-smoke-token",
        )
        overrides.start()
        self.addCleanup(overrides.stop)

    def test_health_and_structured_recommendations_do_not_load_model_or_workbook_clients(self) -> None:
        probe = """
import sys
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)
client.get("/health").raise_for_status()
client.get("/openapi.json").raise_for_status()
client.post("/api/v1/ai/common-spaces/recommendations", json={"userId": "fixture-tenant"}).raise_for_status()
loaded = {"openai", "openpyxl", "numpy"}.intersection(sys.modules)
if loaded:
    raise RuntimeError(f"Unexpected dependencies on model-free routes: {sorted(loaded)}")
"""
        completed = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "MILVUS_URI": "", "SPRING_BASE_URL": ""},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_admin_tour_lookup_uses_the_exact_record_without_a_model(self) -> None:
        path = "/api/v1/ai/chat/admin-chatbot"
        admin = "fixture-admin"
        headers = {
            "X-Policy-Role": "admin", "X-Internal-Token": settings.ai_internal_token,
            "X-Document-Owner": urlsafe_b64encode(admin.encode()).decode(),
        }
        credentials = {
            "tour_tel": "synthetic-contact", "tour_pwd": "synthetic-tour-pin",
            "tour_pin_token": "v-test:" + "a" * 64,
        }
        row = {"tour_id": 47, "tour_st": "confirmed", "visit_start": "2027-01-02 09:00",
               "visit_end": "2027-01-02 10:00", **credentials}
        module = "app.services.orchestrator.admin_tool_orchestrator"
        with (
            patch(f"{module}.execute_tool", return_value={"success": True, "data": [row]}) as tool,
            patch(f"{module}.configured_chat_endpoint") as model,
        ):
            denied = self.client.post(path, headers={**headers, "X-Policy-Role": "tenant"},
                                      json={"userId": admin, "prompt": "투어 예약 #47 조회"})
            self.assertEqual(denied.status_code, 403)
            tool.assert_not_called()
            with self.assertLogs(level="DEBUG") as logs:
                response = self.client.post(path, headers=headers, json={"userId": admin, "prompt": "투어 예약 #47 조회"})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertIn("2027-01-02 09:00", result["answer"])
        self.assertIn("확정", result["answer"])
        for value in credentials.values():
            self.assertNotIn(value, response.text)
            self.assertNotIn(value, "\n".join(logs.output))
        self.assertEqual(result["metadata"]["buttons"][0]["url"], "/admin/reservations/tours?tourId=47")
        tool.assert_called_once()
        self.assertEqual(tool.call_args.args[0], "query_database_admin")
        self.assertIn("WHERE tour_id = 47 LIMIT 1", tool.call_args.args[1]["sql"])
        self.assertEqual(tool.call_args.kwargs["user_id"], admin)
        model.assert_not_called()

    def test_verified_tour_lookup_formats_only_the_display_fields_without_a_model(self) -> None:
        credentials = {
            "tour_tel": "010-0000-0901", "tour_pwd": "synthetic-tour-pin",
            "tour_pin_token": "v-test:" + "b" * 64,
        }
        row = {
            "building_nm": "합성 건물",
            "room_no": "201",
            "start_at": "2027-01-02T09:00",
            "end_at": "2027-01-02T10:00",
            "tour_st": "confirmed",
            **credentials,
        }
        with (
            patch("app.services.orchestrator.intent_router.generate_answer") as model,
            patch("app.services.orchestrator.tool_orchestrator._get_chat_endpoint") as chat,
            self.assertLogs(level="DEBUG") as logs,
        ):
            response = self.client.post(
                "/api/v1/ai/my/tour", json={"intent": "MY_TOUR", "slots": {"items": [row]}},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["answer"], "합성 건물 201호 투어 | 2027-01-02T09:00 ~ 2027-01-02T10:00 | 상태: 확정")
        self.assertEqual(response.json()["metadata"], {"count": 1})
        output = "\n".join(logs.output)
        self.assertIn("route=/api/v1/ai/my/tour", output)
        self.assertIn("model_calls=0", output)
        for value in credentials.values():
            self.assertNotIn(value, response.text)
            self.assertNotIn(value, output)
        model.assert_not_called()
        chat.assert_not_called()

    def test_tour_booking_uses_the_building_room_and_selected_seoul_slot_from_spring(self) -> None:
        room_id, building_id = 9201, 8000
        date = "2027-01-03"
        slots = {"success": True, "meta": {"building_id": building_id, "room_id": room_id}, "data": [
            {"date": "2027-01-02", "start_time": "2027-01-02T09:00", "end_time": "2027-01-02T10:00", "available": True},
            {"date": date, "start_time": f"{date}T09:00", "end_time": f"{date}T10:00", "available": True},
            {"date": date, "start_time": f"{date}T10:00", "end_time": f"{date}T11:00", "available": False},
        ]}
        lookup = SimpleNamespace(id="tour-slots", function=SimpleNamespace(
            name="get_tour_available_slots", arguments=json.dumps({"room_id": room_id, "date": date}),
        ))
        route = "/api/v1/ai/chat/agent-chatbot"
        module = "app.services.orchestrator.tool_orchestrator"
        answer = '방문 예약을 확인해 주세요.\n__BUTTONS__[{"url":"/reservations/tour/create","label":"예약하기"}]'
        for hour in ("09", "10"):
            with (
                self.subTest(hour=hour),
                patch(f"{module}._get_chat_endpoint"),
                patch(f"{module}.execute_tool", return_value=slots) as tool,
                patch(f"{module}._call_with_fallback", side_effect=[
                    (self.chat_completion(None, [lookup]), "fixture"),
                    (self.chat_completion(answer), "fixture"),
                ]),
            ):
                response = self.client.post(route, json={"prompt": f"{date} {hour}:00에 방문 예약할게요"})
                self.assertEqual(response.status_code, 200, response.text)
                metadata = response.json()["metadata"]
                self.assertEqual(metadata["recommend_type"], "tour_reserve")
                self.assertIs(metadata["tour_prefill_verified"], True)
                self.assertEqual(metadata["building_id"], building_id)
                self.assertEqual(metadata["room_id"], room_id)
                self.assertEqual(metadata["action_buttons"][0]["url"], "/reservations/tour/create")
                tool.assert_called_once_with("get_tour_available_slots", {"room_id": room_id, "date": date}, None)
                if hour == "09":
                    self.assertEqual(metadata["date"], date)
                    self.assertEqual(metadata["start_at"], f"{date}T09:00")
                    self.assertEqual(metadata["end_at"], f"{date}T10:00")
                else:
                    self.assertTrue({"date", "start_at", "end_at"}.isdisjoint(metadata))

    def test_tour_room_followup_keeps_the_rooms_building_id(self) -> None:
        module = "app.services.orchestrator.tool_orchestrator"
        with (
            patch(f"{module}._get_chat_endpoint"),
            patch(f"{module}.execute_tool", side_effect=[
                {"success": True, "data": [{"room_id": 9201}]},
                {"success": True, "meta": {"building_id": 8000, "room_id": 9201}, "data": []},
            ]) as tool,
            patch(f"{module}._call_with_fallback", return_value=(
                self.chat_completion("현재 예약 가능한 시간대가 없습니다."), "fixture",
            )),
        ):
            response = self.client.post("/api/v1/ai/chat/agent-chatbot", json={
                "prompt": "9999호",
                "slots": {"history": [{"role": "assistant", "content": "방 번호를 말씀해 주세요."}]},
            })

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["metadata"], {
            "recommend_type": "tour_reserve", "tour_prefill_verified": True,
            "building_id": 8000, "room_id": 9201,
        })
        self.assertEqual(tool.call_args.kwargs["tool_name"], "get_tour_available_slots")
        self.assertEqual(tool.call_args.kwargs["tool_args"], {"room_id": 9201})

    @staticmethod
    def chat_completion(content, tool_calls=None):
        return SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="tool_calls" if tool_calls else "stop",
            message=SimpleNamespace(content=content, tool_calls=tool_calls),
        )])

    def test_admin_tour_lookup_only_links_a_matching_reservation(self) -> None:
        path = "/api/v1/ai/chat/admin-chatbot"
        admin = "fixture-admin"
        headers = {
            "X-Policy-Role": "admin", "X-Internal-Token": settings.ai_internal_token,
            "X-Document-Owner": urlsafe_b64encode(admin.encode()).decode(),
        }
        module = "app.services.orchestrator.admin_tool_orchestrator"
        for tool_result, message in (({"success": True, "data": []}, "찾을 수 없습니다"),
                                     ({"success": False}, "다시 시도해 주세요")):
            with self.subTest(tool_result=tool_result), patch(f"{module}.execute_tool", return_value=tool_result):
                response = self.client.post(path, headers=headers,
                                            json={"userId": admin, "prompt": "방문 예약 번호 47"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn(message, response.json()["answer"])
                self.assertNotIn("buttons", response.json()["metadata"])

    def test_startup_only_warms_embeddings_for_a_configured_vector_store(self) -> None:
        from app.main import _run_startup_warmup_tasks

        stop = Event()
        with (
            patch("app.integrations.milvus_client.embed_text") as embed,
            patch("app.main.trigger_reindex", return_value={"status": "skipped"}),
            patch("app.main.alias_refresh"),
            patch("app.main.start_refresh_daemon"),
            patch("app.main.run_scheduled_reindex") as schedule,
            patch.object(settings, "milvus_collection", "fixture"),
        ):
            with patch.object(settings, "milvus_uri", ""):
                _run_startup_warmup_tasks(stop)
            embed.assert_not_called()
            with patch.object(settings, "milvus_uri", "http://fixture.invalid"):
                _run_startup_warmup_tasks(stop)
            embed.assert_called_once_with("warmup")
            schedule.assert_called_with(stop)

    def test_lifespan_runs_one_startup_reindex_and_releases_the_waiting_scheduler(self) -> None:
        from app.services.rag.reindex_daemon import run_scheduled_reindex

        scheduled = Event()
        workers = []

        def observe_scheduler(stop):
            workers.append(current_thread())
            scheduled.set()
            run_scheduled_reindex(stop)

        with (
            patch.multiple(settings, milvus_uri="", rag_auto_reindex_enabled=True, rag_reindex_interval_seconds=300),
            patch("app.main.start_stock_alert_daemon"),
            patch("app.main.alias_refresh"),
            patch("app.main.start_refresh_daemon"),
            patch("app.main.run_scheduled_reindex", observe_scheduler),
            patch("app.services.rag.reindex_daemon.reindex_rag", return_value={"status": "ok"}) as reindex,
        ):
            with TestClient(app) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertTrue(scheduled.wait(3))
                reindex.assert_called_once_with(force=False, reconcile=False)
            workers[0].join(timeout=3)
            self.assertFalse(workers[0].is_alive())
            reindex.assert_called_once_with(force=False, reconcile=False)

    def test_payment_drafts_keep_the_original_expiration_when_settings_change(self) -> None:
        initial = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with patch.object(draft_writer, "datetime", wraps=datetime) as clock:
            clock.now.return_value = initial
            with patch.object(settings, "ai_document_retention_days", 2):
                summary = Path(draft_writer.write_document_draft("payment_summary_document", {}, "fixture-tenant"))
                status = Path(draft_writer.write_document_draft("payment_status_summary", {}, "fixture-tenant"))
                order = Path(draft_writer.write_document_draft("payment_order_suggestion", {}, "fixture-admin"))
            legacy = self.draft_dir / "payment_summary_document_legacy.json"
            legacy.write_text(json.dumps({"kind": "payment_summary_document", "payload": {}}), encoding="utf-8")
            self.assertEqual(json.loads(summary.read_text())["expires_at"], "2026-12-03T00:00:00+00:00")

            with self.assertRaises(TypeError):
                draft_writer.write_document_draft("payment_summary_document", {"unserializable": object()})
            self.assertEqual(set(self.draft_dir.iterdir()), {summary, status, order, legacy})
            with patch.object(settings, "ai_document_retention_days", 30):
                clock.now.return_value = initial + timedelta(days=2, microseconds=-1)
                draft_writer.purge_expired_payment_drafts()
                self.assertTrue(summary.exists() and status.exists())
                clock.now.return_value = initial + timedelta(days=2)
                draft_writer.purge_expired_payment_drafts()
                self.assertEqual(set(self.draft_dir.iterdir()), {order, legacy})

    def test_rest_smoke_endpoints(self) -> None:
        draft_kinds = {
            "/api/v1/ai/payments/summary-documents": "payment_summary_document",
            "/api/v1/ai/payments/status-summaries": "payment_status_summary",
            "/api/v1/ai/payments/order-suggestions": "payment_order_suggestion",
            "/api/v1/ai/operations/roomservice-stock-monitoring": "roomservice_order_suggestion",
        }
        tests = [
            ("post", "/api/v1/ai/chat/general-qa", {"userId": "u1", "prompt": "How do I book a tour?"}),
            ("post", "/api/v1/ai/chat/agent-chatbot", {"userId": "u1", "slots": {"prompt": "Tell me move-in process"}}),
            ("post", "/api/v1/ai/chat/voice-assistant", {"userId": "u1", "prompt": "voice test", "ttsEnabled": False}),
            ("post", "/api/v1/ai/search/rag", {"userId": "u1", "query": "move-in guide"}),
            ("post", "/api/v1/ai/community/content-search", {"userId": "u1", "keyword": "notice"}),
            ("post", "/api/v1/ai/community/content-moderation", {"userId": "u1", "content": "this is a test"}),
            ("post", "/api/v1/ai/contracts/renewal-recommendations", {"userId": "u1"}),
            ("post", "/api/v1/ai/contracts/anomaly-detections", {"userId": "u1"}),
            ("post", "/api/v1/ai/rooms/availability-searches", {"userId": "u1", "buildingAddr": "Gangnam"}),
            ("post", "/api/v1/ai/common-spaces/recommendations", {"userId": "u1"}),
            ("post", "/api/v1/ai/payments/summary-documents", {"userId": "u1"}),
            (
                "post",
                "/api/v1/ai/payments/status-summaries",
                {"userId": "u1", "slots": {"billingMonth": "2026-12", "paymentSt": "paid"}},
            ),
            (
                "post",
                "/api/v1/ai/payments/order-suggestions",
                {"userId": "u1", "items": [{"buildingId": 1, "prodNm": "Detergent", "prodStock": 2, "paidAmount": 120000}]},
            ),
            (
                "post",
                "/api/v1/ai/operations/roomservice-stock-monitoring",
                {
                    "userId": "u1",
                    "items": [{"building_id": 1, "prod_nm": "Detergent", "prod_stock": 3, "affiliate_id": 1}],
                },
            ),
            ("post", "/api/v1/ai/operations/complaint-priority-classification", {"userId": "u1"}),
        ]

        for method, path, payload in tests:
            with self.subTest(path=path):
                response = self._request(method, path, payload)
                self.assertEqual(200, response.status_code, msg=f"{path} -> {response.status_code} {response.text}")
                if path in draft_kinds:
                    self._assert_draft(response, draft_kinds[path])

    def test_openapi_and_live_routes_agree_on_the_intent_contract(self) -> None:
        compatibility = ai_legacy_router if settings.legacy_execute_enabled else compatibility_router
        routes = Counter(
            (route.path, method.lower())
            for router in (compatibility, ai_rest_router)
            for route in router.routes if isinstance(route, APIRoute)
            for method in route.methods
        )
        self.assertEqual([key for key, count in routes.items() if count > 1], [])
        with warnings.catch_warnings():
            warnings.filterwarnings("error", message="Duplicate Operation ID")
            response = self.client.get("/openapi.json")
        self.assertEqual(response.status_code, 200, response.text)
        paths = response.json()["paths"]
        operations = [details["operationId"] for methods in paths.values() for details in methods.values()]
        self.assertEqual(len(operations), len(set(operations)))

        contract = self.client.get("/api/v1/ai/contract").json()
        self.assertEqual(contract["version"], "2026-03-08.3")
        for intent, endpoint in contract["intents"].items():
            with self.subTest(intent=intent):
                self.assertIn("post", paths[endpoint["endpoint"]])
                self.assertEqual(routes[(endpoint["endpoint"], "post")], 1)

    def test_lookup_uses_the_fixed_intent_and_all_supplied_rows_without_a_model(self) -> None:
        with patch("app.services.orchestrator.intent_router.generate_answer", side_effect=AssertionError):
            response = self.client.post("/api/v1/ai/my/reservation", json={
                "intent": "GENERAL_QA", "userId": "synthetic-tenant",
                "items": [{"space_nm": "회의실"}, {"space_nm": "라운지"}],
            })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertIn("회의실", result["answer"])
        self.assertIn("라운지", result["answer"])
        self.assertEqual(result["metadata"]["count"], 2)

    def test_reviews_use_only_public_fields_and_keep_the_order_from_spring(self) -> None:
        with patch("app.services.orchestrator.intent_router.generate_answer", side_effect=AssertionError):
            response = self.client.post("/api/v1/ai/reviews/info", json={
                "sortBy": "like_count", "sortOrder": "asc",
                "items": [
                    {"buildingNm": "한빛관", "roomNo": 305, "rating": "4", "reviewTitle": "조용함",
                     "readCount": 3, "likeCount": 0, "realUserId": "hidden-author"},
                    {"building_nm": "별관", "room_no": 207, "rating": 5, "title": "햇빛",
                     "like_count": 12, "user_id": "private-reader"},
                ],
            })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["metadata"]["count"], 2)
        answer = result["answer"]
        self.assertIn("좋아요 낮은 순", answer)
        self.assertIn("한빛관 305호", answer)
        self.assertIn("별관 207호", answer)
        self.assertIn("조회수: 3 | 좋아요: 0", answer)
        self.assertIn("좋아요: 12", answer)
        self.assertLess(answer.index("조용함"), answer.index("햇빛"))
        self.assertNotIn("hidden-author", response.text)
        self.assertNotIn("private-reader", response.text)

    def test_reviews_bound_the_output_and_handle_partial_legacy_rows(self) -> None:
        path = "/api/v1/ai/reviews/info"
        for missing in (None, [], {}, "bad", [None, 7, {"user_id": "hidden-author"}]):
            response = self.client.post(path, json={"slots": {"items": missing}})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["metadata"]["count"], 0)
        row = {"title": "제목만 있는 후기", "rating": "bad", "building_nm": None, "room_no": None,
               "like_count": None, "read_count": {"user_id": "hidden-author"}}
        response = self.client.post(path, json={"slots": {"items": [row] * 25, "sort_by": ["hidden-author"]}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["metadata"]["count"], 20)
        self.assertIn("제목만 있는 후기", response.text)
        self.assertNotIn("None", response.text)
        self.assertNotIn("hidden-author", response.text)
        for rating in (-1, 0, 6, 500):
            result = self.client.post(path, json={"items": [{"title": "후기", "rating": rating}]}).json()
            self.assertNotIn("★", result["answer"])

    def test_healthy_roomservice_stock_has_no_order_draft(self) -> None:
        response = self.client.post("/api/v1/ai/operations/roomservice-stock-monitoring", json={
            "userId": "u1", "slots": {"items": [{"prod_nm": "Detergent", "prod_stock": 12}]},
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["metadata"], {"required_orders": 0})
        self.assertFalse(self.draft_dir.exists())

    def test_contract_renewal_filters_supplied_candidates_without_a_prompt_or_model(self) -> None:
        endpoint = "/api/v1/ai/contracts/renewal-recommendations"
        with (
            patch("app.api.v1.routes_ai.run_tool_orchestrator", side_effect=AssertionError),
            patch("app.services.orchestrator.workflow_graph.run_tool_orchestrator", side_effect=AssertionError),
        ):
            response = self.client.post(endpoint, json={
                "intent": "GENERAL_QA", "contractEnd": "2026-12-04", "asOfDate": "2026-12-03T15:00:00Z",
                "roomId": 1, "buildingId": 4, "rentPrice": 0,
                "items": [
                    {"roomId": 1, "buildingId": 4, "rentPrice": 0},
                    {"room_id": 2, "building_id": 4, "rent_price": "200000", "name": "경계 금액 방"},
                    {"roomId": 3, "buildingId": 4, "rentPrice": 200001},
                    {"roomId": 4, "buildingId": 4, "rentPrice": None},
                    {"roomId": 5, "buildingId": 3, "rentPrice": 0},
                    {"roomId": 6, "buildingId": 4, "rentPrice": 0, "roomSt": "reserved"},
                    {"roomId": 7, "buildingId": 4, "rentPrice": 0, "name": "0원 방"},
                ],
            })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertIn("계약 만료일은 오늘입니다. (D-0)", result["answer"])
        self.assertIn("0원 방 | 월세 0원", result["answer"])
        choices = result["metadata"]["recommendations"]
        self.assertEqual([(r["room_id"], r["rent_difference"]) for r in choices], [(7, 0), (2, 200000)])

        without_rent = self.client.post(endpoint, json={
            "items": [{"roomId": 9, "rentPrice": 987654321012}],
        }).json()
        self.assertIsNone(without_rent["metadata"]["recommendations"][0]["rent_difference"])
        self.assertEqual(without_rent["metadata"]["recommendations"][0]["rent_price"], 987654321012)
        empty = self.client.post(endpoint, json={"slots": {"items": []}})
        self.assertEqual(empty.status_code, 200, empty.text)
        self.assertEqual(empty.json()["metadata"]["recommendations"], [])

    def test_daily_stock_alert_retries_a_failed_lookup_and_expires_at_seoul_midnight(self) -> None:
        stock = stock_alert_service
        path = "/api/v1/ai/admin/stock-alerts"
        first = datetime(2026, 12, 3, 0, 5, tzinfo=timezone.utc)
        midnight = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
        rows = [{"building_nm": "합성 건물", "prod_nm": "테스트 물품", "stock": 0}]
        headers = {"X-Internal-Token": "synthetic-alert-token"}
        with (
            patch.object(settings, "ai_internal_token", headers["X-Internal-Token"]),
            patch.object(settings, "stock_alert_state_dir", ""),
            patch.object(stock, "_last_alert", None),
            patch.object(stock, "datetime") as clock,
            patch.object(stock, "execute_tool", side_effect=[{"success": False}, {"success": True, "data": rows}]) as tool,
            patch.object(stock.time, "sleep", side_effect=[None, None, InterruptedError]),
        ):
            clock.now.side_effect = first.astimezone
            with self.assertRaises(InterruptedError):
                stock._loop()
            self.assertEqual(tool.call_count, 2)
            tool.assert_called_with("list_low_stock_alerts", {})
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.client.get(path, headers={"X-Internal-Token": "incorrect"}).status_code, 401)
            with patch.object(settings, "ai_internal_token", ""):
                self.assertEqual(self.client.get(path, headers=headers).status_code, 503)
            result = self.client.get(path, headers=headers).json()["alert"]
            self.assertIn("2026-12-03", result)
            self.assertIn("테스트 물품", result)
            self.assertIn("품절", result)

            clock.now.side_effect = midnight.astimezone
            self.assertEqual(self.client.get(path, headers=headers).json(), {"alert": None})

    def test_policy_restore_pauses_startup_and_requires_an_explicit_admin_reconcile(self) -> None:
        from app.main import _run_startup_warmup_tasks

        headers = {"X-AI-Admin-Key": "fixture-restore-key"}
        paused = {"status": "skipped", "reason": "restore_mode"}
        with (
            patch.multiple(settings, rag_restore_mode=True, rag_auto_reindex_enabled=False, milvus_uri="",
                           ai_admin_api_key=headers["X-AI-Admin-Key"]),
            patch("app.main.alias_refresh"),
            patch("app.main.start_refresh_daemon"),
            patch("app.services.rag.reindex_daemon.reindex_rag", return_value={"status": "ok"}) as run,
        ):
            _run_startup_warmup_tasks(Event())
            status = self.client.get("/api/v1/ai/admin/rag/status", headers=headers)
            self.assertIs(status.json()["restore_mode"], True)
            for path in ("/api/v1/ai/admin/rag/reindex-if-changed", "/api/v1/ai/rag/reindex"):
                self.assertEqual(self.client.post(path, headers=headers).json(), paused)
                self.assertEqual(self.client.post(path + "?force=true", headers=headers).json(), paused)
                self.assertEqual(self.client.post(path + "?reconcile=true").status_code, 401)
                run.assert_not_called()
                response = self.client.post(path + "?reconcile=true", headers=headers)
                self.assertEqual(response.json(), {"status": "ok"})
                run.assert_called_once_with(force=False, reconcile=True)
                run.reset_mock()

    def test_rag_admin_endpoints(self) -> None:
        endpoints = [
            ("GET", "/api/v1/ai/admin/rag/status"),
            ("GET", "/api/v1/ai/rag/status"),
            ("POST", "/api/v1/ai/admin/rag/reindex-if-changed?force=true"),
            ("POST", "/api/v1/ai/rag/reindex?force=true"),
            ("POST", "/api/v1/ai/admin/rag/reindex-if-changed?reconcile=true"),
            ("POST", "/api/v1/ai/rag/reindex?reconcile=true"),
        ]
        key = "synthetic-rag-admin-key"
        with (
            patch.object(settings, "ai_admin_api_key", key),
            patch("app.api.v1.routes_ai_rest.get_rag_status", return_value={"milvus_collection": "fixture"}) as status,
            patch("app.services.rag.reindex_daemon.reindex_rag", return_value={"status": "ok"}) as reindex,
        ):
            for method, path in endpoints:
                with self.subTest(path=path):
                    for headers in ({}, {"X-AI-Admin-Key": "incorrect"}):
                        response = self.client.request(method, path, headers=headers)
                        self.assertEqual(response.status_code, 401, response.text)
                    with patch.object(settings, "ai_admin_api_key", ""):
                        response = self.client.request(method, path, headers={"X-AI-Admin-Key": key})
                        self.assertEqual(response.status_code, 503, response.text)
            status.assert_not_called()
            reindex.assert_not_called()

            for method, path in endpoints:
                response = self.client.request(method, path, headers={"X-AI-Admin-Key": key})
                self.assertEqual(response.status_code, 200, response.text)
                expected = {"status": "ok"} if method == "POST" else {"milvus_collection": "fixture"}
                self.assertEqual(response.json(), expected)
                if method == "POST":
                    reindex.assert_called_with(force="force=true" in path, reconcile="reconcile=true" in path)
            self.assertEqual(status.call_count, 2)
            self.assertEqual(reindex.call_count, 4)
            conflict = self.client.post("/api/v1/ai/admin/rag/reindex-if-changed?force=true&reconcile=true",
                                        headers={"X-AI-Admin-Key": key})
            self.assertEqual(conflict.status_code, 422)
            self.assertEqual(reindex.call_count, 4)

    def _request(self, method: str, path: str, payload: dict) -> object:
        if method == "post":
            headers = None
            owner_header = {
                "/api/v1/ai/payments/order-suggestions": "X-Order-Owner",
                "/api/v1/ai/payments/summary-documents": "X-Document-Owner",
            }.get(path)
            if owner_header:
                headers = {
                    "X-Internal-Token": "synthetic-smoke-token",
                    owner_header: urlsafe_b64encode(payload["userId"].encode()).decode(),
                }
            return self.client.post(path, json=payload, headers=headers)
        if method == "get":
            return self.client.get(path, params=payload)
        raise AssertionError(f"Unsupported method: {method}")

    def _assert_draft(self, response: object, kind: str) -> None:
        metadata = response.json()["metadata"]
        self.assertIn("draft_path", metadata)
        draft = Path(metadata["draft_path"])
        self.assertEqual(draft.parent, self.draft_dir)
        payload = json.loads(draft.read_text(encoding="utf-8"))
        self.assertEqual(payload["kind"], kind)
        self.assertEqual(payload["user_id"], "u1")
        if kind == "payment_status_summary":
            self.assertEqual(payload["payload"]["billing_month"], "2026-12")
            self.assertEqual(payload["payload"]["payment_status"], "PAID")
        if kind == "roomservice_order_suggestion":
            self.assertEqual(payload["payload"]["required_orders"], 1)
            self.assertEqual(payload["payload"]["items"][0]["prod_stock"], 3)


if __name__ == "__main__":
    unittest.main()
