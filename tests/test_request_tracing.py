import re
import unittest
from time import sleep

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.request_trace import REQUEST_ID_HEADER, RequestTraceMiddleware, time_model_call
from app.main import app, unexpected_error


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
        fixture.add_exception_handler(Exception, unexpected_error)

        def failed_model():
            sleep(0.01)
            raise ValueError("private model error")

        @fixture.get("/model")
        def model():
            time_model_call(failed_model)

        @fixture.get("/plain")
        def plain():
            return {"ok": True}

        client = TestClient(fixture, raise_server_exceptions=False)
        with self.assertLogs("app.core.request_trace", level="INFO") as logs:
            failed = client.get("/model", headers={REQUEST_ID_HEADER: "model-trace"})
            normal = client.get("/plain")
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.headers[REQUEST_ID_HEADER], "model-trace")
        self.assertEqual(normal.status_code, 200)
        failure, success = logs.output
        self.assertIn("status=500", failure)
        self.assertIn("model_calls=1", failure)
        self.assertGreater(float(re.search(r"\bmodel_ms=([\d.]+)", failure)[1]), 0)
        self.assertIn("model_ms=0.0", success)
        self.assertIn("model_calls=0", success)
        self.assertNotIn("private model error", failure)
