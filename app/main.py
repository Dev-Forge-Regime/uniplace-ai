import asyncio
import logging
import os
import sys
import threading
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import router as api_v1_router
from app.config.settings import settings
from app.core.ai_actor import AiActorMiddleware
from app.core.request_trace import REQUEST_ID_HEADER, RequestTraceMiddleware
from app.services.document.draft_writer import purge_expired_payment_drafts
from app.services.document.order_form_retention import purge_expired_order_forms
from app.services.monitor.stock_alert_service import start_stock_alert_daemon
from app.services.orchestrator.alias_registry import refresh as alias_refresh, start_refresh_daemon
from app.services.rag.policy_access import PolicyAccessMiddleware
from app.services.rag.reindex_daemon import run_scheduled_reindex, trigger_reindex

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger(__name__)
for transport_logger in ("httpx", "httpcore", "httpx2", "httpcore2", "openai"):
    logging.getLogger(transport_logger).setLevel(logging.WARNING)
# The request trace records matched routes without URL parameters or query strings.
logging.getLogger("uvicorn.access").disabled = True


def _run_startup_warmup_tasks(stop: threading.Event) -> None:
    """heavyweight 초기화 작업을 백그라운드에서 실행 — 서버 시작 지연 방지."""

    if settings.milvus_uri and settings.milvus_collection:
        try:
            from app.integrations.milvus_client import embed_text

            logger.info("[Warmup] embedding model warmup started")
            embed_text("warmup")
            logger.info("[Warmup] embedding model warmup finished")
        except Exception as e:
            logger.warning("[Warmup] Embedding warmup failed type=%s", type(e).__name__)

    if stop.is_set():
        return

    # RAG 인덱싱
    try:
        result = trigger_reindex()
        logger.info(
            "[RAG] reindex result: status=%s documents=%s indexed=%s",
            result.get("status"),
            result.get("documents"),
            result.get("indexed"),
        )
    except Exception as e:
        logger.warning("[RAG] Reindex failed type=%s", type(e).__name__)

    if stop.is_set():
        return

    # 건물/상품/공용공간 alias 캐시 초기화 (Spring 연결 필요 — 실패해도 무시)
    try:
        alias_refresh()
        start_refresh_daemon(interval_sec=600)  # 10분마다 갱신
        logger.info("[Startup] alias_registry initialized")
    except Exception as e:
        logger.debug("[Startup] Alias registry initialization failed type=%s", type(e).__name__)

    run_scheduled_reindex(stop)


async def _cleanup_documents() -> None:
    while True:
        for purge in (purge_expired_order_forms, purge_expired_payment_drafts):
            try:
                await asyncio.to_thread(purge)
            except OSError:
                logger.warning("Could not scan documents for expiration")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    start_stock_alert_daemon()

    stop = threading.Event()
    threading.Thread(
        target=_run_startup_warmup_tasks,
        args=(stop,),
        name="startup-warmup",
        daemon=True,
    ).start()

    cleanup = asyncio.create_task(_cleanup_documents())
    try:
        yield
    finally:
        stop.set()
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
app.add_middleware(PolicyAccessMiddleware)
app.add_middleware(AiActorMiddleware)
app.add_middleware(RequestTraceMiddleware)

app.include_router(api_v1_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/molit")
def health_molit() -> dict[str, bool]:
    return {
        "molit_key_loaded": bool(settings.molit_api_key or os.getenv("MOLIT_API_KEY")),
        "kakao_key_loaded": bool(settings.kakao_map_api_key),
    }
