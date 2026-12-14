import asyncio
import json
import logging
import os
import re
import unittest
from pathlib import Path
from threading import Event
from time import sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config.settings import settings
from app.core.ai_actor import AI_ACTOR_HEADER, encode_actor
from app.core.request_trace import REQUEST_ID_HEADER, RequestTraceMiddleware, time_model_call
from app.main import app
from app.services.orchestrator import tool_orchestrator
from app.services.tools import tool_executor
from app.voice.stt.whisper_stt import WhisperSTT
from app.voice.tts.melo_tts import MeloTTS


class RequestTracingTest(unittest.TestCase):
    def setUp(self):
        # These tests provide the inference functions, even in a search-only install.
        self.enterContext(patch.object(settings, "voice_enabled", True))
        self.enterContext(patch("app.api.v1.speech.engine_installed", return_value=True))

    def test_httpx2_transport_does_not_log_request_urls(self):
        transport_logger = logging.getLogger("httpx2")
        with patch.object(transport_logger, "handle", wraps=transport_logger.handle) as write_log:
            response = TestClient(app).get("/health", params={"query": "synthetic-private-marker"})
        self.assertEqual(response.status_code, 200)
        write_log.assert_not_called()

    def test_property_provider_health_only_exposes_configuration_flags(self):
        client = TestClient(app)
        with (
            patch.object(settings, "molit_api_key", ""),
            patch.object(settings, "kakao_map_api_key", "synthetic-kakao-key"),
            patch.dict(os.environ, {"MOLIT_API_KEY": "synthetic-molit-key"}),
        ):
            result = client.get("/health/molit")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"molit_key_loaded": True, "kakao_key_loaded": True})
        with (
            patch.object(settings, "molit_api_key", ""),
            patch.object(settings, "kakao_map_api_key", ""),
            patch.dict(os.environ, {"MOLIT_API_KEY": ""}),
        ):
            self.assertEqual(client.get("/health/molit").json(), {
                "molit_key_loaded": False, "kakao_key_loaded": False,
            })

    def test_voice_responses_keep_audio_and_transcripts_out_of_logs(self):
        transcript = "합성 비공개 음성 전사"
        segment = SimpleNamespace(start=0, end=1, text=transcript)
        info = SimpleNamespace(language="ko", language_probability=0.9, duration=1)
        whisper = WhisperSTT()
        whisper._model = SimpleNamespace(transcribe=lambda *args, **kwargs: ([segment], info))
        pipeline = SimpleNamespace(
            stt_only=whisper.transcribe,
            tts_only=lambda *args, **kwargs: SimpleNamespace(audio_bytes=b"synthetic-waveform"),
        )
        client = TestClient(app)
        with (
            patch("app.api.v1.routes_ai_rest.get_voice_pipeline", return_value=pipeline),
            self.assertLogs(level="INFO") as logs,
        ):
            speech = client.post("/api/v1/ai/voice/stt", files={"file": ("sample.wav", b"sample")})
            audio = client.post("/api/v1/ai/voice/tts", data={"text": transcript})
        self.assertEqual(speech.status_code, 200)
        self.assertEqual(speech.json(), {"text": transcript, "language": "ko"})
        self.assertEqual(speech.headers["cache-control"], "no-store")
        self.assertEqual(audio.status_code, 200)
        self.assertEqual(audio.headers["content-type"], "audio/wav")
        self.assertEqual(audio.content, b"synthetic-waveform")
        self.assertEqual(audio.headers["cache-control"], "no-store")
        self.assertIn("STT completed language=ko", "\n".join(logs.output))
        self.assertNotIn(transcript, "\n".join(logs.output))

    def test_failed_voice_requests_return_generic_errors_and_remove_temporary_files(self):
        private_error = "synthetic voice provider diagnostic"
        temporary_files = []

        def fail_stt(path, **kwargs):
            temporary_files.append(path)
            raise OSError(private_error)

        def fail_tts(*args, **kwargs):
            raise ValueError(private_error)

        client = TestClient(app)
        pipeline = SimpleNamespace(stt_only=fail_stt, tts_only=fail_tts)
        with (
            patch("app.api.v1.routes_ai_rest.get_voice_pipeline", return_value=pipeline),
            self.assertLogs(level="INFO") as logs,
        ):
            speech = client.post("/api/v1/ai/voice/stt", files={"file": ("sample.wav", b"sample")})
            audio = client.post("/api/v1/ai/voice/tts", data={"text": "fixture"})
        self.assertEqual(speech.status_code, 500)
        self.assertEqual(audio.status_code, 500)
        self.assertEqual(speech.json(), {"detail": "음성 인식 중 오류가 발생했습니다."})
        self.assertEqual(audio.json(), {"detail": "음성 합성 중 오류가 발생했습니다."})
        self.assertEqual(len(temporary_files), 1)
        self.assertFalse(temporary_files[0].exists())
        self.assertNotIn(private_error, "\n".join(logs.output))

    def test_voice_limits_reject_invalid_inputs_before_loading_the_pipeline(self):
        client = TestClient(app)
        with (
            patch.multiple(settings, voice_max_upload_bytes=4, voice_max_text_chars=4),
            patch("app.api.v1.routes_ai_rest.get_voice_pipeline") as load,
        ):
            self.assertEqual(client.post("/api/v1/ai/voice/stt", files={"file": ("speech.wav", b"12345")}).status_code, 413)
            self.assertEqual(client.post("/api/v1/ai/voice/stt", files={"file": ("empty.wav", b"")}).status_code, 422)
            self.assertEqual(client.post("/api/v1/ai/voice/tts", data={"text": "12345"}).status_code, 413)
            for fields in ({"text": "   "}, {"text": "한글", "speed": 0}, {"text": "한글", "output_format": "pdf"}):
                with self.subTest(fields=fields):
                    self.assertEqual(client.post("/api/v1/ai/voice/tts", data=fields).status_code, 422)
            load.assert_not_called()

    def test_busy_voice_inference_leaves_health_and_the_other_engine_available(self):
        async def exercise():
            started = asyncio.Event()
            release = Event()
            loop = asyncio.get_running_loop()

            def transcribe(path, *, language):
                self.assertEqual(path.read_bytes(), b"sample")
                loop.call_soon_threadsafe(started.set)
                if not release.wait(3):
                    raise TimeoutError("fixture did not release voice processing")
                return SimpleNamespace(text="합성 전사", language=language)

            pipeline = SimpleNamespace(stt_only=transcribe, tts_only=Mock(return_value=SimpleNamespace(audio_bytes=b"audio")))
            with patch("app.api.v1.routes_ai_rest.get_voice_pipeline", return_value=pipeline):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                    async def record():
                        return await client.post("/api/v1/ai/voice/stt", files={"file": ("sample.wav", b"sample")},
                                                 data={"language": "ko"})

                    first = asyncio.create_task(record())
                    try:
                        await asyncio.wait_for(started.wait(), timeout=1)
                        busy = await asyncio.wait_for(record(), timeout=1)
                        self.assertEqual(busy.status_code, 503)
                        self.assertEqual(busy.headers["retry-after"], "1")
                        self.assertEqual((await asyncio.wait_for(client.get("/health"), timeout=1)).status_code, 200)
                        audio = await client.post("/api/v1/ai/voice/tts", data={"text": "한글 안내", "output_format": "mp3"})
                        self.assertEqual(audio.headers["content-type"], "audio/mpeg")
                    finally:
                        release.set()
                        response = await first
                    self.assertEqual(response.json(), {"text": "합성 전사", "language": "ko"})
                    self.assertEqual((await record()).status_code, 200)

        asyncio.run(exercise())

    def test_melo_removes_partial_audio_if_the_model_fails(self):
        attempted = []

        def fail(text, speaker, filename, *, speed):
            path = Path(filename)
            path.write_bytes(b"partial audio")
            attempted.append(path)
            raise OSError("synthetic model failure")

        engine = MeloTTS()
        model = SimpleNamespace(hps=SimpleNamespace(data=SimpleNamespace(spk2id={"KR": 0})), tts_to_file=fail)
        with patch.object(engine, "_get_model", return_value=model), self.assertRaises(OSError):
            engine.synthesize("음성 시험", lang="ko")
        self.assertEqual(len(attempted), 1)
        self.assertFalse(attempted[0].parent.exists())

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
                headers={
                    REQUEST_ID_HEADER: "sample-chat-trace",
                    "X-Internal-Token": "sample-internal-token",
                    AI_ACTOR_HEADER: encode_actor(actor),
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["answer"], answer)
        self.assertEqual(len(spring_requests), 1)
        request = spring_requests[0]
        self.assertEqual(request.headers[REQUEST_ID_HEADER], "sample-chat-trace")
        self.assertEqual(request.headers[AI_ACTOR_HEADER], encode_actor(actor))
        payload = json.loads(request.content)
        self.assertEqual(payload["userId"], actor)
        self.assertEqual(payload["args"]["sql"], query)
        output = "\n".join(logs.output)
        self.assertIn("request_id=sample-chat-trace tool=query_my_data success=True rows=1", output)
        for value in (actor, encode_actor(actor), prompt, query, record, answer, "sample-internal-token"):
            self.assertNotIn(value, output)
