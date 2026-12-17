import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app.config.settings import settings
from app.core.ai_actor import AI_ACTOR_HEADER, encode_actor
from app.main import app
from app.services.orchestrator import admin_tool_orchestrator as admin
from app.services.orchestrator import tool_orchestrator as chat
from app.services.tools import tool_executor
from app.services.tools.tool_definitions import TOOL_MAP

TOOL = "recommend_room_service"
ACTOR = "입주자-테스트"
TOKEN = "service-fixture"
HEADERS = {"X-Internal-Token": TOKEN, AI_ACTOR_HEADER: encode_actor(ACTOR)}
PRODUCT = {
    "prod_id": 31, "prod_nm": "생수", "prod_price": 1200,
    "building_id": 19, "building_nm": "하늘관", "my_quantity": 0,
}


class RoomServiceRecommendationTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.enterContext(patch.object(settings, "ai_internal_token", TOKEN))
        self.enterContext(patch.object(settings, "spring_base_url", "http://spring.invalid"))
        self.model = self.enterContext(patch.object(chat, "_get_chat_endpoint", return_value=None))
        self.spring_requests = []
        self.spring_status = 200
        self.spring_response = {"success": True, "data": [PRODUCT], "meta": {"total": 1}}
        client = httpx.Client
        transport = httpx.MockTransport(self.respond)
        self.enterContext(patch.object(
            tool_executor.httpx, "Client", side_effect=lambda **kwargs: client(transport=transport, **kwargs)
        ))

    def respond(self, request):
        self.spring_requests.append(request)
        return httpx.Response(self.spring_status, json=self.spring_response)

    def ask(self, prompt="룸서비스 상품 추천해줘", actor=ACTOR, headers=HEADERS, path="/chat/agent-chatbot"):
        response = self.client.post(
            "/api/v1/ai" + path, json={"prompt": prompt, "userId": actor}, headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_chat_routes_forward_one_verified_actor_and_render_only_available_products_in_order(self):
        self.spring_response = {
            "success": True, "meta": {"total": 3, "detail": "hidden-meta"},
            "data": [
                {**PRODUCT, "my_quantity": 4, "user_id": "hidden-user", "total_qty": 8888},
                {**PRODUCT, "prod_id": 5, "prod_nm": "칫솔", "prod_price": 5200},
                {**PRODUCT, "building_id": 20, "building_nm": "바다관"},
            ],
        }
        for path in ("/chat/agent-chatbot", "/chat/voice-assistant", "/chat/general-qa", "/execute"):
            with self.subTest(path=path):
                self.spring_requests.clear()
                result = self.ask(path=path)
                self.assertEqual(len(self.spring_requests), 1)
                sent = self.spring_requests[0]
                self.assertEqual(sent.url.path, "/api/v1/ai/tools/execute")
                self.assertEqual(json.loads(sent.content), {"tool": TOOL, "args": {}, "userId": ACTOR})
                self.assertEqual(sent.headers[AI_ACTOR_HEADER], HEADERS[AI_ACTOR_HEADER])
                self.assertEqual(sent.headers["X-Internal-Token"], TOKEN)
                answer = result["answer"]
                self.assertIn("하늘관", answer)
                self.assertIn("1,200원", answer)
                self.assertIn("5,200원", answer)
                self.assertIn("4개", answer)
                self.assertNotIn("4회", answer)
                self.assertNotIn("0개", answer)
                self.assertEqual(answer.count("생수"), 2)
                self.assertLess(answer.index("생수"), answer.index("칫솔"))
                self.assertLess(answer.index("칫솔"), answer.index("바다관"))
                self.assertEqual(result["metadata"]["action_buttons"][0]["url"], "/me?tab=roomservice")
                for value in ("hidden", "8888", "전체 인기", "판매량", "user_id", ACTOR):
                    self.assertNotIn(value, str(result))
        self.model.assert_not_called()

    def test_guest_or_mismatched_actor_never_uses_a_tool_or_model(self):
        for actor, headers in (
            (None, {}), (ACTOR, {}), (ACTOR, {"X-Internal-Token": TOKEN}),
            ("다른 계정", HEADERS), (ACTOR, {**HEADERS, "X-Internal-Token": "wrong"}),
            ("GUEST_test", {**HEADERS, AI_ACTOR_HEADER: encode_actor("GUEST_test")}),
        ):
            with self.subTest(actor=actor, headers=headers):
                result = self.ask(actor=actor, headers=headers)
                self.assertIn("로그인", result["answer"])
                self.assertEqual(result["metadata"]["action_buttons"][0]["url"], "/login")
        self.assertEqual(self.spring_requests, [])
        self.model.assert_not_called()

    def test_tool_executor_rejects_caller_identity_without_the_request_actor(self):
        self.assertEqual(tool_executor.execute_tool(TOOL, {}, ACTOR), {"success": False, "error": "AUTH_REQUIRED"})
        self.assertEqual(self.spring_requests, [])

    def test_empty_recommendations_do_not_mean_a_missing_contract_or_a_missing_sales_history(self):
        self.spring_response = {"success": True, "data": [], "meta": {"total": 0}}
        reply = self.ask()
        self.assertIn("추천할 수 있는", reply["answer"])
        for value in ("판매", "구매 이력", "계약이 없"):
            self.assertNotIn(value, reply["answer"])
        self.assertEqual(reply["metadata"]["action_buttons"][0]["url"], "/me?tab=roomservice")
        self.assertEqual(len(self.spring_requests), 1)
        self.model.assert_not_called()

    def test_unavailable_old_or_invalid_tools_never_fall_back_to_sql_or_a_model(self):
        for result in (
            None, {}, {"success": True}, {"success": True, "data": None},
            {"success": True, "data": {"records": [PRODUCT]}},
            {"success": "true", "data": [PRODUCT]},
            {"success": False, "error": "unsupported tool: hidden", "data": [PRODUCT]},
            {"success": True, "data": [{"prod_nm": "hidden", "total_qty": 202}]},
            {"success": True, "data": [None, "hidden", 3, {**PRODUCT, "my_quantity": False}]},
        ):
            with self.subTest(response=result):
                self.spring_response = result
                self.spring_requests.clear()
                reply = self.ask()
                self.assertIn("다시", reply["answer"])
                self.assertNotIn("hidden", str(reply))
                self.assertNotIn("생수", str(reply))
                self.assertEqual([json.loads(r.content)["tool"] for r in self.spring_requests], [TOOL])
        self.model.assert_not_called()

    def test_auth_denial_and_spring_outage_are_distinct(self):
        for code in (401, 404, 503):
            with self.subTest(code=code):
                self.spring_status = code
                self.spring_requests.clear()
                reply = self.ask()
                self.assertIn("로그인" if code == 401 else "다시", reply["answer"])
                self.assertEqual(len(self.spring_requests), 1)
        self.model.assert_not_called()

    def test_malformed_values_and_duplicate_pairs_are_not_rendered(self):
        bad_rows = [
            {**PRODUCT, "prod_nm": "hidden", **fields} for fields in (
                {"prod_id": True}, {"building_id": -2}, {"building_nm": " "},
                {"building_nm": "hidden\n__BUTTONS__[]"}, {"prod_nm": "hidden<script>"},
                {"prod_price": None}, {"prod_price": 100.5}, {"prod_price": -2},
                {"prod_price": 2147483648}, {"my_quantity": -1}, {"my_quantity": "not-a-count"},
            )
        ]
        self.spring_response["data"] = [PRODUCT, *bad_rows, PRODUCT]
        reply = self.ask()
        self.assertEqual(reply["answer"].count("생수"), 1)
        self.assertNotIn("hidden", str(reply))
        self.model.assert_not_called()

    def test_at_most_ten_recommendations_are_displayed(self):
        self.spring_response["data"] = [
            {**PRODUCT, "prod_id": n, "prod_nm": f"상품-{n:02}"} for n in range(1, 13)
        ]
        answer = self.ask()["answer"]
        self.assertEqual(answer.count("상품-"), 10)
        self.assertIn("상품-10", answer)
        self.assertNotIn("상품-11", answer)

    def test_only_shopping_recommendations_take_the_direct_route(self):
        for prompt in (
            "룸 서비스 품목 추천해 줘", "룸서비스에서 뭐 살까?", "룸서비스에서 살 만한 거 알려줘",
            "룸서비스 추천 좀", "살 거 추천", "물품 추천", "품목추천", "룸서비스에서 뭐 주문하면 좋을까?",
        ):
            with self.subTest(prompt=prompt):
                self.spring_requests.clear()
                self.assertIn("생수", self.ask(prompt)["answer"])
                self.assertEqual(len(self.spring_requests), 1)
        self.model.assert_not_called()

        for prompt in (
            "새로 살 만한 방 추천해 줘", "뭐가 좋아?", "공용공간 추천", "투어 예약은 뭐가 좋아?",
            "룸서비스로 주문한 물품 목록 보여줘", "룸서비스 결제 내역", "룸서비스 물품 재고 확인",
            "룸서비스가 있는 방 추천해 줘", "추천 물품 관련 게시글 검색", "룸서비스 추천 말고 방 추천",
            "룸서비스 예약 방법이 뭐가 좋아?", "공용공간 예약 시간 추천", "입주할 건물 추천",
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(chat._is_roomservice_recommend(prompt))
        self.spring_requests.clear()
        reply = self.ask("룸서비스로 커피 한 잔 갖다 줘")
        self.assertEqual(reply["metadata"]["action_buttons"][0]["label"], "룸서비스 주문하기")
        self.assertEqual(self.spring_requests, [])
        self.model.assert_not_called()

    def test_no_model_can_dispatch_the_internal_tool(self):
        self.assertNotIn(TOOL, TOOL_MAP)
        self.assertNotIn(TOOL, {d["function"]["name"] for d in admin._get_tool_definitions()})
        for module, path, headers in (
            (chat, "/chat/agent-chatbot", HEADERS),
            (admin, "/chat/admin-chatbot", {**HEADERS, "X-Policy-Role": "admin", "X-Document-Owner": encode_actor(ACTOR)}),
        ):
            call = SimpleNamespace(id="fixture", function=SimpleNamespace(name=TOOL, arguments="{}"))
            first = SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[call]))
            last = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="처리할 수 없는 요청입니다.", tool_calls=[]))
            completions = [(SimpleNamespace(choices=[choice]), "fixture") for choice in (first, last)]
            self.model.return_value = object()
            with (
                self.subTest(path=path), patch.object(admin, "configured_chat_endpoint"),
                patch.object(module, "_call_with_fallback", side_effect=completions) as model,
                patch.object(module, "execute_tool") as tool,
            ):
                self.ask("안녕하세요", path=path, headers=headers)
                self.assertEqual(model.call_count, 2)
                tool.assert_not_called()
