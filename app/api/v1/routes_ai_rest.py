"""
AI 라우터 — UNI PLACE FastAPI
위치: AI/app/api/v1/routes_ai_rest.py
"""
import logging
import re
from base64 import b64decode
from contextlib import contextmanager
from hmac import compare_digest
from os import fstat
from threading import BoundedSemaphore, Lock
from typing import Any, BinaryIO, Dict, Literal, NoReturn, Optional
from pathlib import Path
import tempfile
from urllib.parse import quote

from anyio import create_task_group
from anyio.lowlevel import checkpoint
from fastapi import APIRouter, Body, Depends, File, Form, UploadFile, HTTPException, Header, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.config.settings import resolve_runtime_path, settings
from app.core.request_trace import time_model_call
from app.api.v1.contract import CONTRACT_VERSION, INTENT_CONTRACT
from app.api.v1.executor import ERROR_RESPONSES, error_response, execute_ai_request, parse_ai_request
from app.api.v1.speech import SpeechRoute
from app.schemas.ai_request import AiRequest
from app.schemas.ai_response import AiResponse
from app.services.building_status import BuildingStatusCounts
from app.services.document.order_form_retention import OrderFormRetentionUnavailable, order_form_retention_state
from app.services.orchestrator.admin_tool_orchestrator import run_admin_tool_orchestrator
from app.services.orchestrator.tool_orchestrator import run_tool_orchestrator
from app.services.rag.index_pipeline import get_rag_status
from app.services.rag.policy_access import allowed_policy_audiences
from app.services.rag.policy_document import read_policy_file
from app.services.rag.reindex_daemon import trigger_reindex
from app.voice import SpeechEngineUnavailable

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/ai", tags=["ai"])
compatibility_router = APIRouter(prefix="/api/v1/ai", tags=["ai"])

_voice_pipeline = None
_voice_pipeline_lock = Lock()
_stt_slots = BoundedSemaphore(1)
_tts_slots = BoundedSemaphore(1)
_inspection_slots = BoundedSemaphore(2)
_DOCUMENT_AUTH_RESPONSES = {
    401: {"description": "Internal authentication required"},
    403: {"description": "Document owner or role does not match"},
    503: {"description": "Internal document service unavailable"},
}


def _require_rag_admin_key(x_ai_admin_key: str | None) -> None:
    expected = (settings.ai_admin_api_key or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="RAG administration is unavailable")
    if not compare_digest(expected.encode(), (x_ai_admin_key or "").strip().encode()):
        raise HTTPException(status_code=401, detail="Invalid admin API key")

def get_voice_pipeline():
    global _voice_pipeline
    with _voice_pipeline_lock:
        if _voice_pipeline is None:
            try:
                from app.voice.pipeline.voice_pipeline import VoicePipeline
                _voice_pipeline = VoicePipeline()
            except Exception as e:
                logger.warning("VoicePipeline init failed type=%s", type(e).__name__)
    return _voice_pipeline

def _run(payload: Dict[str, Any], *, structured_intent: str | None = None) -> AiResponse | JSONResponse:
    if structured_intent is not None:
        payload = {**payload, "intent": structured_intent}
    parsed = parse_ai_request(payload)
    if isinstance(parsed, JSONResponse):
        return parsed
    return execute_ai_request(parsed, use_intent_router=structured_intent is not None)

def _set_intent(payload: Dict[str, Any], default_intent: str) -> None:
    if not payload.get("intent"):
        payload["intent"] = default_intent


@router.get("/contract")
def get_contract() -> dict:
    return {"version": CONTRACT_VERSION, "intents": INTENT_CONTRACT}

# ── fallback ──────────────────────────────────────────────────────────────────
@router.post("/execute", response_model=AiResponse, responses={**ERROR_RESPONSES, **_DOCUMENT_AUTH_RESPONSES})
def execute(
    payload: Dict[str, Any] = Body(...), x_internal_token: str | None = Header(default=None),
    x_order_owner: str | None = Header(default=None), x_document_owner: str | None = Header(default=None),
) -> AiResponse | JSONResponse:
    intent = payload.get("intent")
    normalized = intent.strip().upper() if isinstance(intent, str) else None
    if normalized == "PAYMENT_ORDER_SUGGESTION":
        return payment_order_suggest(payload, x_internal_token, x_order_owner)
    if normalized == "PAYMENT_ORDER_FORM_CREATE":
        return payment_order_form(payload, x_internal_token, x_order_owner)
    if normalized == "PAYMENT_SUMMARY_DOCUMENT":
        return payment_summary(payload, x_internal_token, x_document_owner)

    _set_intent(payload, "GENERAL_QA")
    if settings.legacy_execute_enabled:
        return run_tool_orchestrator(AiRequest.model_validate(payload))
    return _run(payload)

# ── chat/general-qa ───────────────────────────────────────────────────────────
@compatibility_router.post("/chat/general-qa", response_model=AiResponse, responses=ERROR_RESPONSES)
def general_qa(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    _set_intent(payload, "GENERAL_QA")
    return _run(payload)

# ── chat/agent-chatbot ────────────────────────────────────────────────────────
@compatibility_router.post("/chat/agent-chatbot", response_model=AiResponse, responses=ERROR_RESPONSES)
def agent_chatbot(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    _set_intent(payload, "AI_AGENT_CHATBOT")
    return _run(payload)


@router.post("/chat/admin-chatbot", response_model=AiResponse, responses={**ERROR_RESPONSES, **_DOCUMENT_AUTH_RESPONSES})
def admin_chatbot(
    payload: Dict[str, Any] = Body(...), x_internal_token: str | None = Header(default=None),
    x_document_owner: str | None = Header(default=None),
) -> AiResponse | JSONResponse:
    parsed = _parse_owned_request(payload, "ADMIN_CHATBOT", x_internal_token, x_document_owner)
    if "admin" not in allowed_policy_audiences():
        raise HTTPException(403, "Administrator access is required")
    if isinstance(parsed, JSONResponse):
        return parsed
    return run_admin_tool_orchestrator(parsed)

# ── chat/voice-assistant ──────────────────────────────────────────────────────
@compatibility_router.post("/chat/voice-assistant", response_model=AiResponse, responses=ERROR_RESPONSES)
def voice_assistant(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    if not payload.get("prompt"):
        slots = payload.get("slots") or {}
        transcribed = slots.get("transcribed_text") or payload.get("transcribed_text", "")
        payload["prompt"] = transcribed
    _set_intent(payload, "GENERAL_QA")
    return _run(payload)

# ── search/rag ────────────────────────────────────────────────────────────────
@router.post("/search/rag", response_model=AiResponse, responses=ERROR_RESPONSES)
def rag_search(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="AI_AGENT_RAG_SEARCH")


class PolicySourceReference(BaseModel):
    path: str = Field(min_length=1, max_length=512)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    entry: int = Field(ge=0)


class PolicySourceRequest(BaseModel):
    slots: PolicySourceReference


@router.post("/policies/source", response_model=AiResponse, responses={
    404: {"description": "The source is unavailable to the caller"},
    409: {"description": "The source has been revised"},
    503: {"description": "An authorized source could not be read"},
})
def policy_source(request: PolicySourceRequest, response: Response) -> AiResponse:
    reference = request.slots
    result = read_policy_file(Path(reference.path), Path(settings.rag_source_dir))
    if result.source_unavailable:
        raise HTTPException(503, "Policy source temporarily unavailable", headers={"Cache-Control": "no-store"})
    excerpts = result.excerpts
    if not excerpts:
        raise HTTPException(404, "Policy source unavailable", headers={"Cache-Control": "no-store"})
    if excerpts[0].revision != reference.revision:
        raise HTTPException(409, "Policy source has been revised", headers={"Cache-Control": "no-store"})
    excerpt = next((item for item in excerpts if item.entry == reference.entry), None)
    if excerpt is None:
        raise HTTPException(404, "Policy source unavailable", headers={"Cache-Control": "no-store"})
    response.headers["Cache-Control"] = "no-store"
    return AiResponse(answer=excerpt.text, metadata={"title": excerpt.title, "version": excerpt.version})

# ── community ─────────────────────────────────────────────────────────────────
@compatibility_router.post("/community/content-search", response_model=AiResponse, responses=ERROR_RESPONSES)
def community_content_search(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    _set_intent(payload, "COMMUNITY_CONTENT_SEARCH")
    return _run(payload)

@compatibility_router.post("/community/content-moderation", response_model=AiResponse, responses=ERROR_RESPONSES)
def community_content_moderation(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    _set_intent(payload, "COMMUNITY_CONTENT_MODERATION")
    return _run(payload)

# ── contracts ─────────────────────────────────────────────────────────────────
@router.post("/contracts/renewal-recommendations", response_model=AiResponse, responses=ERROR_RESPONSES)
def contract_renewal(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="CONTRACT_RENEWAL_RECOMMEND")

@compatibility_router.post("/contracts/anomaly-detections", response_model=AiResponse, responses=ERROR_RESPONSES)
def contract_anomaly(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    _set_intent(payload, "CONTRACT_ANOMALY_DETECTION")
    return _run(payload)

# ── rooms ─────────────────────────────────────────────────────────────────────
@router.post("/rooms/availability-searches", response_model=AiResponse, responses=ERROR_RESPONSES)
def room_availability(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="ROOM_AVAILABILITY_SEARCH")


@router.post("/rooms/list", response_model=AiResponse, responses=ERROR_RESPONSES)
def building_list(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="BUILDING_LIST")


@router.post("/reviews/info", response_model=AiResponse, responses=ERROR_RESPONSES)
def review_info(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="REVIEW_INFO")


@router.post("/tours/info", response_model=AiResponse, responses=ERROR_RESPONSES)
def tour_info(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="TOUR_INFO")


@router.post("/company/info", response_model=AiResponse, responses=ERROR_RESPONSES)
def company_info(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="COMPANY_INFO")


@router.post("/my/contract", response_model=AiResponse, responses=ERROR_RESPONSES)
def my_contract(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="MY_CONTRACT")


@router.post("/my/reservation", response_model=AiResponse, responses=ERROR_RESPONSES)
def my_reservation(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="MY_RESERVATION")


@router.post("/my/tour", response_model=AiResponse, responses=ERROR_RESPONSES)
def my_tour(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="MY_TOUR")


@router.post("/my/complain", response_model=AiResponse, responses=ERROR_RESPONSES)
def my_complain(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="MY_COMPLAIN")

# ── common-spaces ─────────────────────────────────────────────────────────────
@router.post("/common-spaces/recommendations", response_model=AiResponse, responses=ERROR_RESPONSES)
def common_space_recommend(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="COMMON_SPACE_RECOMMEND")

# ── payments ──────────────────────────────────────────────────────────────────
@router.post("/payments/summary-documents", response_model=AiResponse, responses={**ERROR_RESPONSES, **_DOCUMENT_AUTH_RESPONSES})
def payment_summary(
    payload: Dict[str, Any] = Body(...), x_internal_token: str | None = Header(default=None),
    x_document_owner: str | None = Header(default=None),
) -> AiResponse | JSONResponse:
    parsed = _parse_owned_request(payload, "PAYMENT_SUMMARY_DOCUMENT", x_internal_token, x_document_owner)
    if isinstance(parsed, JSONResponse):
        return parsed
    return execute_ai_request(parsed, use_intent_router=True)


@router.post("/payments/monthly-statements", response_model=AiResponse,
             responses={**ERROR_RESPONSES, **_DOCUMENT_AUTH_RESPONSES})
def monthly_payment_statement(
    response: Response, payload: Dict[str, Any] = Body(...), x_internal_token: str | None = Header(default=None),
    x_document_owner: str | None = Header(default=None),
) -> AiResponse:
    _require_internal_token(x_internal_token, "Internal document service is unavailable")
    owner = _decode_document_owner(x_document_owner)
    if payload.get("userId") != owner:
        raise HTTPException(403, "Document owner does not match the request")

    from app.services.document.monthly_payment_statement import MonthlyStatement, export_statement

    try:
        statement = MonthlyStatement.model_validate(payload.get("slots"))
    except ValidationError:
        raise HTTPException(422, "Invalid monthly payment statement") from None
    try:
        download_url = export_statement(statement, owner)
    except Exception as exc:
        logger.warning("Monthly payment statement export failed type=%s", type(exc).__name__)
        raise HTTPException(503, "Monthly payment statement unavailable") from None
    response.headers["Cache-Control"] = "no-store"
    return AiResponse(answer="월별 결제 내역이 준비되었습니다.", metadata={
        "month": statement.month, "payment_count": len(statement.payments), "download_url": download_url,
    })


@router.post("/payments/status-summaries", response_model=AiResponse, responses=ERROR_RESPONSES)
def payment_status(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="PAYMENT_STATUS_SUMMARY")

@router.post("/payments/order-suggestions", response_model=AiResponse, responses={**ERROR_RESPONSES, **_DOCUMENT_AUTH_RESPONSES})
def payment_order_suggest(
    payload: Dict[str, Any] = Body(...), x_internal_token: str | None = Header(default=None),
    x_order_owner: str | None = Header(default=None),
) -> AiResponse | JSONResponse:
    from app.services.document.payment_order_suggestion import suggest_order_from_payment
    parsed = _parse_owned_request(payload, "PAYMENT_ORDER_SUGGESTION", x_internal_token, x_order_owner)
    if isinstance(parsed, JSONResponse):
        return parsed
    answer, metadata = suggest_order_from_payment(parsed)
    return AiResponse(answer=answer, confidence=0.85, metadata=metadata)


_ORDER_FORM_RESPONSES = {
    **ERROR_RESPONSES,
    **_DOCUMENT_AUTH_RESPONSES,
    410: {"description": "Order form has expired"},
}


@router.post("/payments/order-forms", response_model=AiResponse, responses=_ORDER_FORM_RESPONSES)
def payment_order_form(
    payload: Dict[str, Any] = Body(...), x_internal_token: str | None = Header(default=None),
    x_order_owner: str | None = Header(default=None),
) -> AiResponse | JSONResponse:
    from app.services.document.order_form_generator import OrderFormTemplateInvalid
    from app.services.document.order_form_requests import (
        OrderFormExpired, OrderFormFileUnavailable, OrderFormRequestConflict, OrderFormRequestInvalid, generate_order_form,
    )
    parsed = _parse_owned_request(payload, "PAYMENT_ORDER_FORM_CREATE", x_internal_token, x_order_owner)
    if isinstance(parsed, JSONResponse):
        return parsed
    try:
        answer, metadata = generate_order_form(parsed)
    except OrderFormRequestConflict:
        return error_response(409, "AI_ORDER_409", "The order request id already belongs to another form.", {})
    except OrderFormExpired:
        response = error_response(410, "FILE_AI_410", "The order form has expired.", {})
        response.headers["Cache-Control"] = "no-store"
        return response
    except OrderFormRequestInvalid as exc:
        return error_response(400, "AI_ORDER_REQUEST_INVALID", str(exc), {})
    except (OrderFormFileUnavailable, OrderFormRetentionUnavailable, OSError):
        response = error_response(503, "FILE_AI_503", "The stored order form is unavailable.", {})
        response.headers["Cache-Control"] = "no-store"
        return response
    except OrderFormTemplateInvalid as exc:
        return error_response(503, "FILE_AI_503", str(exc), {})
    return AiResponse(answer=answer, confidence=0.85, metadata=metadata)


def _require_internal_token(provided: str | None, unavailable: str) -> None:
    internal_token = (settings.ai_internal_token or "").strip()
    if not internal_token:
        raise HTTPException(503, unavailable)
    if not compare_digest(internal_token.encode(), (provided or "").encode()):
        raise HTTPException(401, "Unauthorized internal caller")


@router.post("/buildings/status-summary", response_model=dict[str, str], responses={
    401: {"description": "Internal authentication required"},
    413: {"description": "Request body exceeds 4096 bytes"},
    422: {"description": "Invalid building status counts"},
    503: {"description": "Building summaries unavailable"},
}, openapi_extra={"requestBody": {"required": True, "content": {
    "application/json": {"schema": BuildingStatusCounts.model_json_schema()},
}}})
async def building_status_summary(request: Request, x_internal_token: str | None = Header(default=None)):
    _require_internal_token(x_internal_token, "Building summaries unavailable")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 4096:
            raise HTTPException(413, "Building summary exceeds the allowed size")
        body.extend(chunk)
    try:
        counts = BuildingStatusCounts.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid building status counts") from None
    return JSONResponse({"answer": counts.summary()}, headers={"Cache-Control": "no-store"})


def _decode_document_owner(encoded_owner: str | None, headers: dict[str, str] | None = None) -> str:
    try:
        owner = b64decode(encoded_owner or "", altchars=b"-_", validate=True).decode("utf-8")
    except ValueError as exc:
        raise HTTPException(400, "Invalid document owner", headers=headers) from exc
    if not owner.strip():
        raise HTTPException(400, "Invalid document owner", headers=headers)
    return owner


def _parse_owned_request(
    payload: Dict[str, Any], intent: str, internal_token: str | None, encoded_owner: str | None,
) -> AiRequest | JSONResponse:
    _require_internal_token(internal_token, "Internal document service is unavailable")
    owner = _decode_document_owner(encoded_owner)
    parsed = parse_ai_request({**payload, "intent": intent})
    if isinstance(parsed, AiRequest) and parsed.user_id != owner:
        raise HTTPException(403, "Document owner does not match the request")
    return parsed


@router.get("/payments/order-forms/requests/{request_id}")
def payment_order_form_status(
    request_id: str, x_internal_token: str | None = Header(default=None),
    x_order_owner: str | None = Header(default=None),
) -> JSONResponse:
    return _order_form_request_state(request_id, x_internal_token, x_order_owner, retry=False)


@router.post("/payments/order-forms/requests/{request_id}/notification/retry")
def retry_payment_order_form_notification(
    request_id: str, x_internal_token: str | None = Header(default=None),
    x_order_owner: str | None = Header(default=None),
) -> JSONResponse:
    return _order_form_request_state(request_id, x_internal_token, x_order_owner, retry=True)


def _order_form_request_state(
    request_id: str, internal_token: str | None, encoded_owner: str | None, *, retry: bool,
) -> JSONResponse:
    from app.services.document.order_form_requests import (
        OrderFormFileUnavailable, OrderFormRequestInvalid, get_order_form_status, retry_order_form_notification,
    )

    _require_internal_token(internal_token, "Internal document access is unavailable")
    headers = {"Cache-Control": "no-store"}
    owner = _decode_document_owner(encoded_owner, headers)
    state = retry_order_form_notification if retry else get_order_form_status
    try:
        status = state(owner, request_id)
    except OrderFormRequestInvalid as exc:
        raise HTTPException(400, str(exc), headers=headers) from exc
    except (OrderFormFileUnavailable, OrderFormRetentionUnavailable, OSError):
        raise HTTPException(503, "The order form status could not be verified.", headers=headers) from None
    return JSONResponse(status, headers=headers)


def _require_active_order_form(form: Path) -> bool:
    try:
        state = order_form_retention_state(form)
    except OrderFormRetentionUnavailable:
        raise HTTPException(503, "The order form expiration could not be verified.", headers={"Cache-Control": "no-store"}) from None
    if state == "expired":
        raise HTTPException(410, "The order form has expired.", headers={"Cache-Control": "no-store"})
    return state == "active"


def _raise_missing_order_form(form: Path) -> NoReturn:
    tracked = _require_active_order_form(form)
    action = re.fullmatch(r"purchase_order_([0-9a-f]{64})\.xlsx", form.name)
    if tracked or (action and (form.parent / ".requests" / f"{action[1]}.json").is_file()):
        raise HTTPException(503, "The stored order form file is unavailable.", headers={"Cache-Control": "no-store"})
    raise HTTPException(404, "File not found")


def _open_order_form(safe_name: str) -> tuple[BinaryIO, int]:
    base_dir = resolve_runtime_path(settings.payment_order_output_dir)
    form = base_dir / safe_name
    _require_active_order_form(form)
    if form.is_symlink():
        raise HTTPException(404, "File not found")
    target = form.resolve()
    if target.parent != base_dir.resolve():
        raise HTTPException(404, "File not found")

    # 2. 없으면 백엔드 storage/order_forms에서 찾기
    if not target.exists():
        backend_dir = Path(__file__).resolve().parents[4] / "uni-place-backend" / "storage" / "order_forms"
        fallback = backend_dir / safe_name
        if fallback.is_symlink():
            raise HTTPException(404, "File not found")
        target = fallback.resolve()
        if target.parent != backend_dir.resolve():
            raise HTTPException(404, "File not found")

    _require_active_order_form(form)
    if not target.is_file():
        _raise_missing_order_form(form)

    try:
        stream = target.open("rb")
    except FileNotFoundError:
        _raise_missing_order_form(form)
    try:
        return stream, fstat(stream.fileno()).st_size
    except OSError:
        stream.close()
        raise


@router.get("/payments/order-forms/downloads/{file_name}", responses=_ORDER_FORM_RESPONSES)
def download_payment_order_form(
    file_name: str, x_internal_token: str | None = Header(default=None),
) -> StreamingResponse:
    try:
        _require_internal_token(x_internal_token, "Internal document access is unavailable")
        safe_name = Path(file_name).name
        if (safe_name != file_name or "\\" in file_name or any(ord(c) < 32 for c in file_name)
                or not safe_name.lower().startswith("purchase_order_") or not safe_name.lower().endswith(".xlsx")):
            raise HTTPException(400, "Invalid file name")
        stream, content_length = _open_order_form(safe_name)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except OSError:
        raise HTTPException(503, "The stored order form file is unavailable.", headers={"Cache-Control": "no-store"}) from None

    def chunks():
        with stream:
            yield from iter(lambda: stream.read(65536), b"")

    return StreamingResponse(
        chunks(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(safe_name),
            "Content-Length": str(content_length),
        },
    )

# ── admin stock alerts ───────────────────────────────────────────────────────
@router.get("/admin/stock-alerts", responses={
    401: {"description": "Internal authentication required"},
    503: {"description": "Stock alerts unavailable"},
})
def get_stock_alerts(response: Response, adminId: str = "", x_internal_token: str | None = Header(default=None)) -> dict:
    """
    챗봇 open 시 호출 — 오늘 재고 부족 알림 반환.
    부족 상품 없으면 {"alert": null} 반환.
    """
    response.headers["Cache-Control"] = "no-store"
    try:
        _require_internal_token(x_internal_token, "Internal stock alerts are unavailable")
        from app.services.monitor.stock_alert_service import get_pending_alert
        message = get_pending_alert(adminId)
        return {"alert": message}
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        raise
    except Exception as exc:
        logger.warning("[stock-alerts] Failed type=%s", type(exc).__name__)
        raise HTTPException(503, "Internal stock alerts are unavailable", headers={"Cache-Control": "no-store"}) from None


@router.get("/admin/rag/status")
@router.get("/rag/status")
def admin_rag_status(x_ai_admin_key: Optional[str] = Header(default=None)) -> dict:
    _require_rag_admin_key(x_ai_admin_key)
    return get_rag_status()


@router.post("/admin/rag/reindex-if-changed")
@router.post("/rag/reindex")
def admin_rag_reindex_if_changed(
    x_ai_admin_key: Optional[str] = Header(default=None),
    force: bool = False,
    reconcile: bool = False,
) -> dict:
    _require_rag_admin_key(x_ai_admin_key)
    if force and reconcile:
        raise HTTPException(422, "Choose either force or reconcile")
    return trigger_reindex(force=force, reconcile=reconcile)

# ── operations ────────────────────────────────────────────────────────────────
@router.post("/operations/roomservice-stock-monitoring", response_model=AiResponse, responses=ERROR_RESPONSES)
def roomservice_stock(payload: Dict[str, Any] = Body(...)) -> AiResponse | JSONResponse:
    return _run(payload, structured_intent="ROOMSERVICE_STOCK_MONITOR")


@router.post("/operations/complaint-priority-classification")
def complaint_priority(payload: Dict[str, Any] = Body(...)) -> dict:
    """ComplainAiClient and the Spring gateway use the same route in both modes."""
    slots = payload.get("slots")

    def field(key: str, alias: str) -> str:
        for source in (payload, slots):
            if isinstance(source, dict):
                for name in (key, alias):
                    value = source.get(name)
                    if isinstance(value, str) and value.strip():
                        return value
        return ""

    try:
        from app.services.anomaly.complain_priority_classify import classify_complain

        return classify_complain(field("comp_title", "compTitle"), field("comp_ctnt", "compCtnt"))
    except Exception as e:
        logger.error("[COMPLAIN_CLASSIFY] Classification failed type=%s", type(e).__name__)
        return {"importance": "medium", "ai_reason": ""}


import hashlib, json, time as _time

_recommend_cache: Dict[str, Any] = {}   # { cache_key: (result, expire_ts) }
_RECOMMEND_TTL = 30                      # 30초 내 동일 요청은 캐시 반환

@router.post("/operations/room-recommendation")
def room_recommendation(payload: Dict[str, Any] = Body(...)):
    try:
        from app.ai.room_recommend_top3 import recommend_rooms

        rooms = payload.get("rooms") or []
        logger.info(f"[ROOM_RECOMMEND] 후보 방 수: {len(rooms)}")

        if not rooms:
            return []

        # 중복 요청 방어: room_id 목록 + user_query 로 캐시 키 생성
        cache_key = hashlib.md5(
            json.dumps(
                {"ids": sorted(r.get("room_id", 0) for r in rooms),
                 "q": payload.get("user_query", "")},
                sort_keys=True,
            ).encode()
        ).hexdigest()

        cached = _recommend_cache.get(cache_key)
        if cached and _time.time() < cached[1]:
            logger.info("[ROOM_RECOMMEND] 중복 요청 감지 → 캐시 결과 반환")
            return cached[0]

        result = recommend_rooms(payload)
        _recommend_cache[cache_key] = (result, _time.time() + _RECOMMEND_TTL)

        logger.info("[ROOM_RECOMMEND] Recommended rooms=%d", len(result))
        return result

    except Exception as e:
        logger.error("[ROOM_RECOMMEND] Recommendation failed type=%s", type(e).__name__)
        return []


# ── voice STT/TTS ─────────────────────────────────────────────────────────────
@contextmanager
def _voice_model(slots: BoundedSemaphore, service: str):
    if not slots.acquire(blocking=False):
        raise HTTPException(503, "음성 처리 중입니다. 잠시 후 다시 시도해 주세요.", headers={"Retry-After": "1"})
    try:
        pipeline = get_voice_pipeline()
        if pipeline is None:
            raise HTTPException(503, f"{service} 서비스 미준비")
        yield pipeline
    except SpeechEngineUnavailable as exc:
        logger.warning("Speech engine %s unavailable type=%s", service, type(exc.__cause__).__name__)
        raise HTTPException(503, f"{service} 서비스 미준비", headers={"Cache-Control": "no-store"}) from None
    finally:
        slots.release()


speech_router = APIRouter(route_class=SpeechRoute, responses={503: {"description": "Speech unavailable or busy"}})


@speech_router.post("/voice/stt")
def speech_to_text(
    response: Response,
    file: UploadFile = File(...),
    language: Optional[str] = Form(None),
):
    limit = settings.voice_max_upload_bytes
    if file.size is not None and file.size > limit:
        raise HTTPException(413, "음성 파일이 허용 용량을 초과했습니다.")
    if file.size == 0:
        raise HTTPException(422, "음성 파일을 선택해 주세요.")
    suffix = Path(file.filename or "audio.wav").suffix
    if len(suffix) > 16 or len(suffix) < 2 or not suffix[1:].isalnum():
        suffix = ".wav"
    try:
        with _voice_model(_stt_slots, "STT") as pipeline, tempfile.TemporaryDirectory() as directory:
            audio_path = Path(directory) / ("input" + suffix)
            total = 0
            with audio_path.open("wb") as output:
                while chunk := file.file.read(min(1024 * 1024, limit - total + 1)):
                    total += len(chunk)
                    if total > limit:
                        raise HTTPException(413, "음성 파일이 허용 용량을 초과했습니다.")
                    output.write(chunk)
            if not total:
                raise HTTPException(422, "음성 파일을 선택해 주세요.")
            result = time_model_call(pipeline.stt_only, audio_path, language=language)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Speech recognition failed type=%s", type(exc).__name__)
        raise HTTPException(500, "음성 인식 중 오류가 발생했습니다.") from None
    response.headers["Cache-Control"] = "no-store"
    return {"text": result.text, "language": result.language}

@speech_router.post("/voice/tts")
def text_to_speech(
    text: str = Form(...),
    lang: Optional[str] = Form(None),
    speed: float = Form(1.0, ge=0.5, le=2.0),
    output_format: Literal["wav", "mp3", "ogg"] = Form("wav"),
):
    if len(text) > settings.voice_max_text_chars:
        raise HTTPException(413, "읽을 문장이 허용 길이를 초과했습니다.")
    text = text.strip()
    if not text:
        raise HTTPException(422, "읽을 문장을 입력해 주세요.")
    try:
        with _voice_model(_tts_slots, "TTS") as pipeline:
            result = time_model_call(pipeline.tts_only, text, lang=lang, speed=speed, output_format=output_format)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Speech synthesis failed type=%s", type(exc).__name__)
        raise HTTPException(500, "음성 합성 중 오류가 발생했습니다.") from None
    media_types = {"wav": "audio/wav", "mp3": "audio/mpeg", "ogg": "audio/ogg"}
    return Response(content=result.audio_bytes, media_type=media_types[output_format], headers={"Cache-Control": "no-store"})


router.include_router(speech_router)


# ── inspections ───────────────────────────────────────────────────────────────

class InspectionImageRequest(BaseModel):
    """
    Spring Boot에서 전송하는 이미지 비교 요청 DTO

    before_image_b64: 이전 점검 이미지 (base64). 첫 점검이면 None.
    after_image_b64 : 금번 점검 이미지 (base64). 항상 필수.
    space_type      : 점검 공간 종류 (room / building / common_space)
    space_id        : 해당 공간의 ID
    """
    before_image_b64: Optional[str] = None
    after_image_b64: str
    space_type: str
    space_id: int


class DetectedIssueResponse(BaseModel):
    issue_type: str
    severity: str
    description: str


class InspectionImageResponse(BaseModel):
    """Python AI 서버가 Spring Boot로 반환하는 분석 결과"""
    change_percent: float
    has_significant_change: bool
    diff_image_b64: Optional[str] = None   # 차이 강조 이미지 (base64)
    detected_issues: list[DetectedIssueResponse] = Field(default_factory=list)
    ai_summary: str = ""
    is_first_inspection: bool = False       # 첫 점검(before 없음) 여부


def _inspection_error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": f"INSPECTION_{code}", "message": message})


async def _reserve_inspection_slot():
    if not _inspection_slots.acquire(blocking=False):
        raise _inspection_error(503, "ANALYSIS_UNAVAILABLE", "다른 점검 사진을 분석하고 있습니다. 잠시 후 다시 시도해 주세요.")
    try:
        yield
    finally:
        _inspection_slots.release()


def _read_inspection_photo(encoded: str, side: str, label: str):
    from app.services.inspection.image_diff import (
        InspectionImageTooLarge, InvalidInspectionImage, decode_inspection_image,
    )

    try:
        return decode_inspection_image(encoded)
    except InspectionImageTooLarge:
        raise _inspection_error(413, f"{side}_TOO_LARGE", f"{label} 사진이 허용 용량이나 해상도를 초과했습니다.") from None
    except InvalidInspectionImage:
        raise _inspection_error(400, f"{side}_INVALID", f"{label} 사진을 읽을 수 없습니다.") from None


@router.post(
    "/inspections/image-compare",
    response_model=InspectionImageResponse,
    dependencies=[Depends(_reserve_inspection_slot)],
    responses={
        400: {"description": "Invalid inspection request or image"},
        413: {"description": "Inspection request or image exceeds its limit"},
        503: {"description": "Inspection analysis unavailable"},
    },
    openapi_extra={"requestBody": {"required": True, "content": {
        "application/json": {"schema": InspectionImageRequest.model_json_schema()},
    }}},
)
async def inspection_image_compare(request: Request):
    from app.services.inspection.image_diff import MAX_ENCODED_IMAGE_BYTES

    limit = 2 * MAX_ENCODED_IMAGE_BYTES + 4096
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(chunk) > limit - len(body):
                raise _inspection_error(413, "REQUEST_TOO_LARGE", "점검 요청이 허용 용량을 초과했습니다.")
            body.extend(chunk)
    except ClientDisconnect:
        return Response(status_code=204)

    response: Response | InspectionImageResponse = Response(status_code=204)
    failure = None
    async with create_task_group() as tasks:
        async def cancel_on_disconnect():
            while (await request.receive())["type"] != "http.disconnect":
                pass
            tasks.cancel_scope.cancel()

        # The receive channel is now free because request.stream() consumed the full body.
        tasks.start_soon(cancel_on_disconnect)
        try:
            await checkpoint()
            req = await run_in_threadpool(InspectionImageRequest.model_validate_json, body)
            del body
            response = await _compare_inspection_images(req)
        except ValidationError:
            failure = _inspection_error(400, "REQUEST_INVALID", "점검 요청 형식이 올바르지 않습니다.")
        except Exception as exc:
            # Raise outside the task group so FastAPI receives the original HTTP exception.
            failure = exc
        finally:
            tasks.cancel_scope.cancel()

    if failure is not None:
        raise failure
    return response


async def _compare_inspection_images(req: InspectionImageRequest) -> InspectionImageResponse:
    from app.services.inspection.damage_analyzer import analyze_damage
    from app.services.inspection.image_diff import compare_images

    try:
        after = await run_in_threadpool(_read_inspection_photo, req.after_image_b64, "AFTER", "현재")
        if req.before_image_b64 is None:
            return InspectionImageResponse(
                change_percent=0.0,
                has_significant_change=False,
                ai_summary="첫 번째 점검입니다. 이 이미지가 다음 점검의 기준(Before)으로 사용됩니다.",
                is_first_inspection=True,
            )

        before = await run_in_threadpool(_read_inspection_photo, req.before_image_b64, "BEFORE", "이전")
        diff_result = await run_in_threadpool(compare_images, before, after)
        if not diff_result.has_significant_change:
            return InspectionImageResponse(
                change_percent=diff_result.change_percent,
                has_significant_change=False,
                diff_image_b64=diff_result.diff_image_b64,
                ai_summary="이전 점검 대비 유의미한 변화가 감지되지 않았습니다.",
            )

        # Let a queued disconnect cancel the request before invoking the model.
        await checkpoint()
        analysis = await analyze_damage(
            after_image_b64=req.after_image_b64,
            diff_image_b64=diff_result.diff_image_b64,
            change_percent=diff_result.change_percent,
        )

        issues = [
            DetectedIssueResponse(
                issue_type=issue.issue_type,
                severity=issue.severity,
                description=issue.description,
            )
            for issue in analysis.detected_issues
        ]

        return InspectionImageResponse(
            change_percent=diff_result.change_percent,
            has_significant_change=diff_result.has_significant_change,
            diff_image_b64=diff_result.diff_image_b64,
            detected_issues=issues,
            ai_summary=analysis.ai_summary,
        )

    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Inspection analysis failed type=%s", type(exc).__name__)
        raise _inspection_error(503, "ANALYSIS_UNAVAILABLE", "사진 분석이 일시적으로 지연되고 있습니다.") from None
