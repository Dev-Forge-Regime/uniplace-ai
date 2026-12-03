import json
import re
import unittest
from time import sleep
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config.settings import settings
from app.core.request_trace import REQUEST_ID_HEADER, RequestTraceMiddleware, time_model_call
from app.main import app
from app.services.orchestrator import tool_orchestrator
from app.services.tools import tool_executor


class RequestTracingTest(unittest.TestCase):
    def test_echoes_a_valid_id_and_logs_the_route_without_query_data(self):
        with self.assertLogs("app.core.request_trace", level="INFO") as logs:
            response = TestClient(app).get(
                "/health", params={"note": "private-test-value"}, headers={REQUEST_ID_HEADER: "test-trace_1"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers[REQUEST_ID_HEADER], "test-trace_1")
        self.assertIn("request_id=test-trace_1", logs.output[0])
        self.assertIn("route=/health", logs.output[0])
        self.assertNotIn("private-test-value", logs.output[0])

    def test_generates_an_id_for_invalid_or_duplicate_headers(self):
        client = TestClient(app)
        for headers in (
            [],
            [(REQUEST_ID_HEADER, "invalid id")],
            [(REQUEST_ID_HEADER, "first"), (REQUEST_ID_HEADER, "second")],
        ):
            with self.subTest(headers=headers):
                response = client.get("/unknown-route", headers=headers)
                self.assertEqual(response.status_code, 404)
                self.assertRegex(response.headers[REQUEST_ID_HEADER], r"^[a-f0-9-]{36}$")

    def test_tracks_model_time_in_worker_thread_and_keeps_id_on_unhandled_failure(self):
        fixture = FastAPI()
        fixture.add_middleware(RequestTraceMiddleware)

        def failed_model():
            sleep(0.01)
            raise ValueError("private model error")

        @fixture.get("/model")
        def model():
            time_model_call(failed_model)

        @fixture.get("/plain")
        def plain():
            return {"ok": True}

        client = TestClient(fixture)
        with self.assertLogs("app.core.request_trace", level="INFO") as logs:
            failed = client.get("/model", headers={REQUEST_ID_HEADER: "model-trace"})
            normal = client.get("/plain")
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.headers[REQUEST_ID_HEADER], "model-trace")
        self.assertEqual(normal.status_code, 200)
        failure, success = logs.output
        self.assertIn("status=500", failure)
        self.assertIn("model_calls=1", failure)
        self.assertIn("error_type=ValueError", failure)
        self.assertGreater(float(re.search(r"\bmodel_ms=([\d.]+)", failure)[1]), 0)
        self.assertIn("model_ms=0.0", success)
        self.assertIn("model_calls=0", success)
        self.assertNotIn("private model error", failure)
        self.assertNotIn("private model error", failed.text)

    def test_chat_passes_request_id_to_spring_without_logging_input_or_output(self):
        actor = "synthetic-private-account"
        prompt = "합성 비공개 질문"
        query = "SELECT building_nm FROM building WHERE building_nm = 'synthetic-sql-data'"
        record = "synthetic-private-db-result"
        answer = "합성 비공개 답변"
        tool = SimpleNamespace(
            id="sample-tool", function=SimpleNamespace(name="query_my_data", arguments=json.dumps({"sql": query})),
        )
        tool_choice = SimpleNamespace(finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[tool]))
        final_choice = SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=answer, tool_calls=[]))
        completions = [(SimpleNamespace(choices=[choice]), "sample-model") for choice in (tool_choice, final_choice)]
        spring_requests = []

        def spring(request):
            spring_requests.append(request)
            return httpx.Response(200, json={"success": True, "data": [{"building_nm": record}]})

        spring_client = httpx.Client(transport=httpx.MockTransport(spring))
        client = TestClient(app)
        with (
            patch.object(settings, "spring_base_url", "http://spring.invalid"),
            patch.object(settings, "ai_internal_token", "sample-internal-token"),
            patch.object(tool_executor.httpx, "Client", return_value=spring_client),
            patch.object(tool_orchestrator, "_get_chat_endpoint", return_value=object()),
            patch.object(tool_orchestrator, "_call_with_fallback", side_effect=completions),
            self.assertLogs(level="DEBUG") as logs,
        ):
            response = client.post(
                "/api/v1/ai/chat/agent-chatbot", json={"userId": actor, "prompt": prompt},
                headers={REQUEST_ID_HEADER: "sample-chat-trace"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], answer)
        self.assertEqual(len(spring_requests), 1)
        request = spring_requests[0]
        self.assertEqual(request.headers[REQUEST_ID_HEADER], "sample-chat-trace")
        payload = json.loads(request.content)
        self.assertEqual(payload["userId"], actor)
        self.assertEqual(payload["args"]["sql"], query)
        output = "\n".join(logs.output)
        self.assertIn("request_id=sample-chat-trace tool=query_my_data success=True rows=1", output)
        for value in (actor, prompt, query, record, answer, "sample-internal-token"):
            self.assertNotIn(value, output)
