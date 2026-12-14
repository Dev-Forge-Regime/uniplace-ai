import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import Request
from fastapi.testclient import TestClient

from app.config.settings import settings
from app.main import app
from app.voice.stt.whisper_stt import WhisperSTT
from app.voice.tts.melo_tts import MeloTTS


class SpeechProfileTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_missing_engines_do_not_parse_uploads_or_load_models(self):
        with (
            patch.object(settings, "voice_enabled", True),
            patch("app.api.v1.speech.find_spec", return_value=None),
            patch.object(Request, "form") as parse,
            patch("app.api.v1.routes_ai_rest.get_voice_pipeline") as load,
        ):
            for path in ("stt", "tts"):
                url = f"/api/v1/ai/voice/{path}"
                response = self.client.post(url, files={"file": ("private.wav", b"private")})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertNotIn("private", response.text)
                self.assertNotIn("retry-after", response.headers)
                self.assertIn("503", self.client.get("/openapi.json").json()["paths"][url]["post"]["responses"])
            parse.assert_not_called()
            load.assert_not_called()
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_disabled_voice_takes_precedence_over_installed_engines(self):
        with (
            patch.object(settings, "voice_enabled", False),
            patch("app.api.v1.speech.find_spec") as lookup,
        ):
            for path in ("stt", "tts"):
                response = self.client.post(f"/api/v1/ai/voice/{path}", data={"text": "안녕하세요"})
                self.assertEqual(response.status_code, 503)
            lookup.assert_not_called()

    def test_a_missing_synthesizer_does_not_turn_off_recognition(self):
        with (
            patch.object(settings, "voice_enabled", True),
            patch("app.api.v1.speech.find_spec", side_effect=lambda name: object() if name == "faster_whisper" else None),
        ):
            self.assertEqual(self.client.post("/api/v1/ai/voice/tts", data={"text": "한글 안내"}).status_code, 503)
            self.assertEqual(self.client.post("/api/v1/ai/voice/stt", files={"file": ("empty.wav", b"")}).status_code, 422)

    def test_unavailable_model_files_return_503_and_allow_the_next_attempt(self):
        failed = Mock(side_effect=OSError("private-model-directory"))
        modules = {"faster_whisper": SimpleNamespace(WhisperModel=failed), "melo.api": SimpleNamespace(TTS=failed)}
        pipeline = SimpleNamespace(stt_only=WhisperSTT().transcribe, tts_only=MeloTTS().synthesize)
        with (
            patch.dict(sys.modules, modules),
            patch.object(settings, "voice_enabled", True),
            patch("app.api.v1.speech.engine_installed", return_value=True),
            patch("app.api.v1.routes_ai_rest.get_voice_pipeline", return_value=pipeline),
            self.assertLogs("app.api.v1.routes_ai_rest", level="WARNING") as logs,
        ):
            for _ in range(2):
                speech = self.client.post("/api/v1/ai/voice/stt", files={"file": ("test.wav", b"fixture")})
                audio = self.client.post("/api/v1/ai/voice/tts", data={"text": "안녕하세요", "lang": "ko"})
                for response in (speech, audio):
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertNotIn("private-model-directory", response.text)
                    self.assertNotIn("retry-after", response.headers)
        self.assertEqual(failed.call_count, 4)
        self.assertNotIn("private-model-directory", "\n".join(logs.output))
