import json
import unittest
from base64 import urlsafe_b64encode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config.settings import settings
from app.integrations.chat_model_client import ChatEndpoint, chat_model_session, complete_with_fallback
from app.main import app


class ChatModelLimitsTest(unittest.TestCase):
    options = {"messages": [{"role": "user", "content": "합성 질문"}]}

    def setUp(self):
        self.calls = []
        self.respond = lambda model, key: 200
        self.stop_stream = Event()
        suite = self

        class ProviderFixture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model = payload["model"]
                key = self.headers.get("Authorization", "").removeprefix("Bearer ")
                suite.calls.append((model, key))
                status = suite.respond(model, key)
                if status == "trickle":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    try:
                        for _ in range(100):
                            self.wfile.write(b" ")
                            self.wfile.flush()
                            if suite.stop_stream.wait(0.03):
                                return
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    return
                body = response_body(model) if status == 200 else {"error": {"message": "Synthetic failure"}}
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Retry-After", "4")
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), ProviderFixture)
        self.endpoint = ChatEndpoint("synthetic-key", f"http://127.0.0.1:{self.server.server_port}/v1")
        worker = Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.stop_stream.set)

    def test_rate_limits_do_not_trigger_hidden_sdk_retries(self):
        self.respond = lambda model, key: 429
        with patch.object(settings, "chat_model_max_attempts", 2), chat_model_session() as session:
            response, _ = complete_with_fallback(self.endpoint, "groq", ["first", "second", "third"], self.options)
            self.assertIsNone(response)
            self.assertEqual(session.failure, "attempt_limit")
        self.assertEqual(self.calls, [("first", "synthetic-key"), ("second", "synthetic-key")])

    def test_total_budget_interrupts_a_dripping_response(self):
        self.respond = lambda model, key: "trickle"
        with (
            patch.multiple(settings, chat_model_budget_seconds=0.7, chat_model_attempt_seconds=0.45),
            chat_model_session() as session,
        ):
            started = monotonic()
            response, _ = complete_with_fallback(self.endpoint, "groq", ["first", "second", "third"], self.options)
            self.assertIsNone(response)
            self.assertEqual(session.failure, "timeout")
            self.assertLess(monotonic() - started, 2.0)
        self.assertGreaterEqual(len(self.calls), 1)
        self.assertLessEqual(len(self.calls), 2)

    def test_successful_calls_and_later_rounds_share_the_attempt_limit(self):
        with patch.object(settings, "chat_model_max_attempts", 1):
            with chat_model_session() as session:
                answer, _ = complete_with_fallback(self.endpoint, "openai", ["first"], self.options)
                self.assertEqual(answer.choices[0].message.content, "확인했습니다.")
                answer, _ = complete_with_fallback(self.endpoint, "openai", ["second"], self.options)
                self.assertIsNone(answer)
                self.assertEqual(session.failure, "attempt_limit")
            with chat_model_session() as session:
                answer, _ = complete_with_fallback(self.endpoint, "openai", ["second"], self.options)
                self.assertIsNotNone(answer)
                self.assertIsNone(session.failure)
        self.assertEqual([model for model, _ in self.calls], ["first", "second"])

    def test_gemini_can_use_an_alternate_key_with_a_fallback_model(self):
        endpoint = ChatEndpoint("synthetic-primary", self.endpoint.base_url)
        self.respond = lambda model, key: 200 if (model, key) == ("second", "synthetic-alternate") else 429
        with (
            patch.multiple(
                settings, gemini_api_key="synthetic-primary", gemini_api_key_2="synthetic-alternate",
                gemini_api_key_3="", chat_model_max_attempts=4,
            ),
            chat_model_session() as session,
        ):
            answer, model = complete_with_fallback(endpoint, "gemini", ["first", "second"], self.options)
            self.assertIsNotNone(answer)
            self.assertEqual(model, "second")
            self.assertIsNone(session.failure)
        self.assertEqual(self.calls, [
            ("first", "synthetic-primary"), ("first", "synthetic-alternate"),
            ("second", "synthetic-primary"), ("second", "synthetic-alternate"),
        ])

    def test_chat_endpoints_distinguish_model_outage_from_rest_errors(self):
        self.respond = lambda model, key: 503
        client = TestClient(app)
        self.addCleanup(client.close)
        with patch.multiple(
            settings, llm_provider="groq", groq_api_key=self.endpoint.api_key,
            groq_base_url=self.endpoint.base_url, chat_model_max_attempts=1, ai_internal_token="synthetic-chat-token",
        ):
            for path in ("/chat/agent-chatbot", "/chat/admin-chatbot"):
                headers = None
                if path == "/chat/admin-chatbot":
                    headers = {"X-Policy-Role": "admin", "X-Internal-Token": "synthetic-chat-token",
                               "X-Document-Owner": urlsafe_b64encode(b"fixture-admin").decode()}
                response = client.post("/api/v1/ai" + path, json={"userId": "fixture-admin", "prompt": "오늘 어때요?"},
                                       headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["metadata"]["error_kind"], "AI_MODEL_UNAVAILABLE")
                self.assertEqual(response.json()["metadata"]["model_failure"], "attempt_limit")
        self.assertEqual(len(self.calls), 2)


def response_body(model):
    return {
        "id": "chatcmpl-fixture", "object": "chat.completion", "created": 1, "model": model,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "확인했습니다."}}],
    }
