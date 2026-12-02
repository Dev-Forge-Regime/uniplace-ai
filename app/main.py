import asyncio
import logging
import os
import sys
import threading
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

from app.api.v1.router import router as api_v1_router
from app.config.settings import settings
from app.core.request_trace import REQUEST_ID_HEADER, RequestTraceMiddleware
from app.services.document.order_form_retention import run_order_form_cleanup
from app.services.monitor.stock_alert_service import start_stock_alert_daemon
from app.services.orchestrator.alias_registry import refresh as alias_refresh, start_refresh_daemon
from app.services.rag.index_pipeline import ensure_rag_runtime
from app.services.rag.reindex_daemon import start_reindex_daemon

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger(__name__)


def _run_startup_warmup_tasks() -> None:
    """heavyweight 초기화 작업을 백그라운드에서 실행 — 서버 시작 지연 방지."""

    # 임베딩 모델 워밍업
    try:
        from app.integrations.milvus_client import embed_text
        logger.info("[Warmup] embedding model warmup started")
        embed_text("warmup")
        logger.info("[Warmup] embedding model warmup finished")
    except Exception as e:
        logger.warning("[Warmup] embedding model warmup failed (ignored): %s", e)

    # RAG 인덱싱
    try:
        from app.services.rag.index_pipeline import reindex_rag
        result = reindex_rag(force=False)
        logger.info(
            "[RAG] reindex result: status=%s documents=%s indexed=%s",
            result.get("status"),
            result.get("documents"),
            result.get("indexed"),
        )
    except Exception as e:
        logger.warning("[RAG] reindex failed (ignored): %s", e)

    # 건물/상품/공용공간 alias 캐시 초기화 (Spring 연결 필요 — 실패해도 무시)
    try:
        alias_refresh()
        start_refresh_daemon(interval_sec=600)  # 10분마다 갱신
        logger.info("[Startup] alias_registry initialized")
    except Exception as e:
        logger.debug("[Startup] alias_registry init failed (ignored): %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_rag_runtime()
    start_reindex_daemon()
    start_stock_alert_daemon()

    threading.Thread(
        target=_run_startup_warmup_tasks,
        name="startup-warmup",
        daemon=True,
    ).start()

    cleanup = asyncio.create_task(run_order_form_cleanup())
    try:
        yield
    finally:
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup


app = FastAPI(title="Uniplace AI Service", version="0.1.0", lifespan=lifespan)

_cors_origins = [
    origin.strip()
    for origin in (settings.cors_allowed_origins or "").split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[REQUEST_ID_HEADER],
    allow_credentials=True,
)
app.add_middleware(RequestTraceMiddleware)

app.include_router(api_v1_router)


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception) -> PlainTextResponse:
    request_id = request.state.request_id
    return PlainTextResponse("Internal Server Error", status_code=500, headers={REQUEST_ID_HEADER: request_id})


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/molit")
def health_molit() -> dict:
    settings_key = getattr(settings, "molit_api_key", "") or ""
    env_key = os.environ.get("MOLIT_API_KEY", "")
    final_key = settings_key or env_key

    def preview(key: str) -> str:
        if not key:
            return "not_set"
        if len(key) <= 8:
            return "set"
        return f"{key[:4]}****{key[-4:]}"

    return {
        "molit_key_loaded": bool(final_key),
        "molit_key_preview": preview(final_key),
        "source": "settings/.env" if settings_key else ("os.environ" if env_key else "none"),
        "env_file": str(settings.model_config.get("env_file", "unknown")),
        "kakao_key_loaded": bool(getattr(settings, "kakao_map_api_key", "")),
        "tip": ".env set MOLIT_API_KEY then restart uvicorn",
    }
