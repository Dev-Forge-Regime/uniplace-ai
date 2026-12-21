"""Explicit smoke test for a host provisioned with Korean synthesis and recognition models."""
from io import BytesIO
import unittest
import wave

from fastapi.testclient import TestClient

from app.main import app


class KoreanVoiceTest(unittest.TestCase):
    def test_synthesize_and_transcribe_korean(self):
        client = TestClient(app)
        self.addCleanup(client.close)
        audio = client.post("/api/v1/ai/voice/tts", data={
            "text": "안녕하세요. 오늘은 날씨가 좋습니다.", "lang": "ko", "output_format": "wav",
        })
        self.assertEqual(audio.status_code, 200, "Korean speech synthesis failed")
        self.assertEqual(audio.headers["content-type"], "audio/wav")
        self.assertEqual(audio.headers["cache-control"], "no-store")
        with wave.open(BytesIO(audio.content)) as wav:
            self.assertGreater(wav.getnframes(), 0)
        transcript = client.post("/api/v1/ai/voice/stt", data={"language": "ko"},
                                 files={"file": ("sample.wav", audio.content, "audio/wav")})
        self.assertEqual(transcript.status_code, 200, "Korean speech recognition failed")
        self.assertEqual(transcript.headers["cache-control"], "no-store")
        self.assertEqual(transcript.json()["language"], "ko")
        self.assertIn("날씨", transcript.json()["text"].replace(" ", ""))
