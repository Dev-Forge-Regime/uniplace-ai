"""Keep audio uploads out of instances without the corresponding speech engine."""
from importlib.util import find_spec
from os import getenv

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from app.config.settings import settings


def engine_installed(path: str) -> bool:
    if path.endswith("/stt"):
        return find_spec("faster_whisper") is not None
    module = "kokoro" if getenv("TTS_ENGINE") == "kokoro" else "melo"
    return find_spec(module) is not None


class SpeechRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def check_audio(request: Request):
            # FastAPI parses multipart uploads before resolving ordinary dependencies.
            if not settings.voice_enabled or not engine_installed(self.path):
                raise HTTPException(503, "음성 서비스를 사용할 수 없습니다.", headers={"Cache-Control": "no-store"})
            return await handle(request)

        return check_audio
