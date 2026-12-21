import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app.config.settings import settings
from app.core.ai_actor import AI_ACTOR_HEADER, encode_actor
from app.main import app
from app.schemas.ai_response import AiResponse
from app.services.document import payment_summary_doc
from app.services.orchestrator import tool_orchestrator
from app.services.tools import tool_executor


class PersonalLookupIdentityTest(unittest.TestCase):
    token = "synthetic-service-token"
    actor = "합성-입주자"
    paths = ("/chat/general-qa", "/chat/agent-chatbot", "/chat/voice-assistant", "/execute")

    def setUp(self):
        self.client = TestClient(app)
        self.spring_requests = []

    def post(self, path, body, headers=()):
        return self.client.post("/api/v1/ai" + path, json=body, headers=headers)

    def forward_to_spring(self, request):
        self.spring_requests.append(request)
        return httpx.Response(200, json={"success": True, "data": [{"result": "fixture"}]})

    def intercept_spring(self):
        client = httpx.Client
        transport = httpx.MockTransport(self.forward_to_spring)
        return patch.object(tool_executor.httpx, "Client", side_effect=lambda **kwargs: client(transport=transport, **kwargs))

    def run_private_lookup(self, prompt, history, actor, provider):
        result = tool_executor.execute_tool("query_my_data", {"sql": "SELECT user_id FROM contract"}, actor)
        return AiResponse(answer="합성 결과" if result["success"] else "로그인이 필요합니다.")

    def test_all_chat_routes_require_verified_service_and_matching_account(self):
        actor_header = (AI_ACTOR_HEADER, encode_actor(self.actor))
        token_header = ("X-Internal-Token", self.token)
        allowed = [token_header, actor_header]
        body = {"userId": self.actor, "prompt": "내 계약 조회"}
        with (
            patch.object(settings, "ai_internal_token", self.token),
            patch.object(settings, "spring_base_url", "http://spring.invalid"),
            self.intercept_spring(),
            patch.object(tool_orchestrator, "_run", side_effect=self.run_private_lookup),
        ):
            for path in self.paths:
                for headers, subject in (
                    ([], body),
                    ([actor_header], body),
                    ([token_header], body),
                    ([("X-Internal-Token", "incorrect"), actor_header], body),
                    ([token_header, (AI_ACTOR_HEADER, "%%%")], body),
                    ([*allowed, actor_header], body),
                    ([*allowed, token_header], body),
                    (allowed, {**body, "userId": "another-fixture-account"}),
                    (allowed, {"userId": "GUEST_fixture", "prompt": body["prompt"]}),
                ):
                    with self.subTest(path=path, headers=headers, subject=subject):
                        response = self.post(path, subject, headers)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json()["answer"], "로그인이 필요합니다.")
            self.assertEqual(self.spring_requests, [])

            for path in self.paths:
                response = self.post(path, body, allowed)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["answer"], "합성 결과")
            legacy_body = {"prompt": body["prompt"], "slots": {"slots": {"userId": self.actor}}}
            self.assertEqual(self.post("/chat/agent-chatbot", legacy_body, allowed).json()["answer"], "합성 결과")
            self.assertEqual(self.post("/chat/agent-chatbot", body).json()["answer"], "로그인이 필요합니다.")

        self.assertEqual(len(self.spring_requests), len(self.paths) + 1)
        for request in self.spring_requests:
            self.assertEqual(request.headers[AI_ACTOR_HEADER], actor_header[1])
            self.assertEqual(json.loads(request.content)["userId"], self.actor)

    def test_public_tool_remains_available_for_guests(self):
        def public_lookup(prompt, history, actor, provider):
            self.assertIsNone(actor)
            result = tool_executor.execute_tool("query_database", {"sql": "SELECT building_nm FROM building"}, actor)
            return AiResponse(answer="공개 정보" if result["success"] else "조회 오류")

        with (
            patch.object(settings, "ai_internal_token", self.token),
            patch.object(settings, "spring_base_url", "http://spring.invalid"),
            self.intercept_spring(),
            patch.object(tool_orchestrator, "_run", side_effect=public_lookup),
        ):
            for subject in ({"userId": "GUEST_fixture"}, {}):
                response = self.post("/chat/agent-chatbot", {"prompt": "건물 목록", **subject})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["answer"], "공개 정보")

        self.assertEqual(len(self.spring_requests), 2)
        for request in self.spring_requests:
            self.assertNotIn(AI_ACTOR_HEADER, request.headers)
            self.assertIsNone(json.loads(request.content)["userId"])

    def test_structured_lookups_format_supplied_data_without_chat_tools(self):
        with (
            patch.object(tool_orchestrator, "_run") as run_chat,
            patch.object(payment_summary_doc, "_record_payment_draft", return_value=(None, {"status": "skipped"})),
        ):
            for path, slots, marker in (
                ("/my/contract", {"items": [{"building_nm": "합성 계약 건물"}]}, "합성 계약 건물"),
                ("/my/reservation", {"items": [{"space_nm": "합성 공용공간"}]}, "합성 공용공간"),
                ("/my/tour", {"items": [{"building_nm": "합성 투어 건물"}]}, "합성 투어 건물"),
                ("/my/complain", {"items": [{"title": "합성 민원"}]}, "합성 민원"),
                ("/payments/status-summaries", {"billing_month": "2026-02", "payment_st": "paid"}, "2026-02"),
            ):
                with self.subTest(path=path):
                    response = self.post(path, {"userId": self.actor, "slots": slots})
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(marker, response.json()["answer"])
            run_chat.assert_not_called()

    def test_complaint_summary_excludes_triage_and_only_formats_public_ticket_fields(self):
        body = {
            "userId": self.actor, "sortOrder": "asc",
            "items": [
                {"comp_id": 18, "title": "조명 수리", "created_at": "2026-12-01T11:00:00",
                 "status": "in_progress", "reply_ck": "N", "content": "private-body",
                 "importance": "high", "ai_reason": "private-reason"},
                {"compId": 21, "compTitle": "창문 수리", "compSt": "resolved", "replyCk": "Y",
                 "createdAt": "2026-12-02T12:00:00", "aiReason": "private-reason", "userId": "private-id"},
            ],
        }
        with patch("app.services.orchestrator.intent_router.generate_answer", side_effect=AssertionError):
            response = self.post("/my/complain", body)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["metadata"]["count"], 2)
        answer = result["answer"]
        for expected in ("오래된 순", "민원 #18", "조명 수리", "처리중", "민원 #21", "창문 수리",
                         "해결됨", "답변 등록", "2026-12-02"):
            self.assertIn(expected, answer)
        self.assertLess(answer.index("#18"), answer.index("#21"))
        for hidden in ("중요도", "높음", "private-", self.actor):
            self.assertNotIn(hidden, response.text)

    def test_complaint_summary_keeps_legacy_titles_and_ignores_bad_or_unauthorized_rows(self):
        path = "/my/complain"
        denied = self.post(path, {"authRequired": True, "items": [{"title": "private-ticket"}]})
        self.assertIn("로그인", denied.json()["answer"])
        self.assertNotIn("private-ticket", denied.text)
        for items in ([], {}, [None, 5, {"ai_reason": "private-note"}, {"title": {"user_id": "private-id"}}]):
            result = self.post(path, {"userId": self.actor, "slots": {"items": items}})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["metadata"]["count"], 0)
            self.assertNotIn("private-", result.text)
        result = self.post(path, {"userId": self.actor, "slots": {"items": [
            {"title": "예전 접수", "status": {}, "created_at": 0, "importance": "high"},
        ] * 25}})
        self.assertEqual(result.json()["metadata"]["count"], 20)
        self.assertIn("예전 접수", result.json()["answer"])
        self.assertNotIn("None", result.text)

    def test_chat_dispatches_only_user_tools(self):
        def call(name):
            return SimpleNamespace(id=name, function=SimpleNamespace(name=name, arguments="{}"))

        first = SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(
            content=None, tool_calls=[call("read_billing_report"), call("query_database")],
        ))
        last = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="합성 응답", tool_calls=[]))
        completions = [(SimpleNamespace(choices=[choice]), "fixture-model") for choice in (first, last)]
        with (
            patch.object(settings, "ai_internal_token", self.token),
            patch.object(tool_orchestrator, "_get_chat_endpoint", return_value=object()),
            patch.object(tool_orchestrator, "_call_with_fallback", side_effect=completions),
            patch.object(tool_orchestrator, "execute_tool", return_value={"success": True, "data": []}) as tool,
        ):
            response = self.post("/chat/agent-chatbot", {"userId": self.actor, "prompt": "안내해 주세요"}, [
                ("X-Internal-Token", self.token), (AI_ACTOR_HEADER, encode_actor(self.actor)),
            ])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["answer"], "합성 응답")
            tool.assert_called_once_with("query_database", {}, self.actor)

    def test_private_tool_does_not_use_a_caller_supplied_body_identity_in_isolation(self):
        with patch.object(tool_executor.httpx, "Client") as client:
            self.assertEqual(
                tool_executor.execute_tool("query_my_data", {}, self.actor),
                {"success": False, "error": "AUTH_REQUIRED"},
            )
            client.assert_not_called()
