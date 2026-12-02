# app/services/orchestrator/tool_orchestrator.py
"""
AI Tool Calling Orchestrator — UNI PLACE 챗봇 핵심 엔진.

[하이브리드 구조]
- query_database  : LLM이 SQL 직접 생성 → Spring에서 실행 (로그인 불필요)
- query_my_data   : 개인 데이터 조회 (user_id 자동 주입, 로그인 필요)
- 전용 tool       : 투어 슬롯 계산, 민원 분류 등 비즈니스 로직 필요한 것

[Rate Limit Fallback]
Groq 429 오류 시 TPD 한도가 별도인 모델로 자동 전환:
  기본: llama-3.3-70b-versatile (100k TPD)
  1차:  llama-3.1-8b-instant    (500k TPD)
  2차:  gemma2-9b-it            (500k TPD)
  3차:  mixtral-8x7b-32768      (500k TPD)
"""
import json
import logging
import time as _time

from openai import OpenAI, RateLimitError

from app.config.settings import settings
from app.core.request_trace import time_model_call
from app.schemas.ai_request import AiRequest
from app.schemas.ai_response import AiResponse
from app.services.tools.db_schema import DB_SCHEMA
from app.services.tools.tool_definitions import TOOL_DEFINITIONS, AUTH_REQUIRED_TOOLS
from app.services.tools.tool_executor import execute_tool
from app.services.tools.tool_result_formatter import format_tool_result
from app.integrations.milvus_client import search_vectors as _milvus_search
from app.services.orchestrator.alias_registry import (
    get_space_keywords,
    get_spaces,
    get_space_option_aliases,
    build_system_prompt_section,
    get_dynamic_prod_aliases,
    get_products,
    PROD_NAME_ALIASES as _PROD_NAME_ALIASES,
    is_initialized,
)
from app.services.orchestrator.llm_sanitizer import (
    has_bad_tool_patterns as _has_bad_tool_patterns,
    clean_function_call_text as _clean_function_call_text,
    is_tool_call_json as _is_tool_call_json,
    is_structured_tool_text as _is_structured_tool_text,
)

def execute_rag_search(query: str) -> dict:
    from app.schemas.ai_request import AiRequest
    req = AiRequest(prompt=query, intent="RAG_SEARCH", user_id=None)
    results = _milvus_search(req)
    if not results:
        # Milvus 실패 시 rag_docs 파일에서 키워드 직접 검색 (fallback)
        results = _fallback_text_search(query)
    if not results:
        return {"found": False, "message": "관련 문서를 찾지 못했습니다.", "results": []}
    return {"found": True, "count": len(results), "results": [{"text": r, "content": r} for r in results]}


def _fallback_text_search(query: str) -> list[str]:
    """Milvus 검색 실패 시 rag_docs 폴더에서 키워드 기반 텍스트 검색."""
    from pathlib import Path
    source_dir = Path(settings.rag_source_dir)
    if not source_dir.exists():
        return []
    query_lower = query.lower().replace(" ", "")
    results = []
    for path in sorted(source_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".txt", ".md"):
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except Exception:
            continue
        content_lower = content.lower().replace(" ", "")
        # 파일명 또는 내용에 쿼리 키워드가 포함되면 매칭
        stem_lower = path.stem.replace(" ", "").lower()
        query_tokens = [t for t in query_lower if len(t) > 1] if len(query_lower) < 4 else [query_lower]
        # 쿼리에서 의미 있는 키워드 추출 (조사 제거)
        import re
        _stopwords = {'궁금', '해요', '알려', '주세요', '싶어요', '있나요', '없나요', '뭐야', '뭔가요', '인가요', '인지'}
        _particles = re.compile(r'(이|가|은|는|을|를|에|의|도|로|으로|에서|과|와|하고|이랑|란|이란)$')
        raw_words = re.findall(r'[가-힣a-zA-Z]{2,}', query)
        keywords = []
        for w in raw_words:
            cleaned = _particles.sub('', w)
            if cleaned and len(cleaned) >= 2 and cleaned not in _stopwords:
                keywords.append(cleaned)
        if not keywords:
            continue
        matched = any(kw.replace(" ", "") in content_lower or kw.replace(" ", "") in stem_lower for kw in keywords)
        if matched:
            # 매칭된 파일에서 관련 섹션 추출 (최대 1500자)
            results.append(content[:1500])
    return results[:3]

# 페이지 라우트 맵 — AI가 링크 버튼을 생성할 때 참고
PAGE_ROUTES = {
    "건물목록":        ("/buildings",                    "🏢"),
    "방목록":          ("/rooms",                        "🚪"),
    "투어예약":        ("/reservations/tour/create",     "📅"),
    "투어예약목록":    ("/reservations/tour/list",       "📋"),
    "커뮤니티리뷰":    ("/community?tab=REVIEW",         "⭐"),
    "리뷰목록":       ("/community?tab=REVIEW",         "⭐"),
    "공용공간목록":    ("/spaces",                       "🏋️"),
    "공용공간예약":    ("/reservations/space/create",      "📅"),
    "공용공간예약목록":("/reservations/space/list",        "📋"),
    "계약신청":        ("/contracts/apply",              "📝"),
    "공지사항":        ("/support/notice",               "📢"),
    "FAQ":             ("/support/faq",                  "❓"),
    "문의하기":        ("/support/qna/write",            "💬"),
    "민원접수":        ("/support/complain/write",       "📣"),
    "민원목록":        ("/support/complain",             "📋"),
    "내리뷰":          ("/reviews/my",                   "⭐"),
    "로그인":          ("/login",                        "🔐"),
    "회원가입":        ("/signup",                       "✏️"),
    "아이디찾기":      ("/find-account",                 "🔍"),
    "비밀번호찾기":    ("/find-account",                 "🔑"),
    "비밀번호재설정":  ("/reset-password",               "🔑"),
}


logger = logging.getLogger(__name__)

# Groq 429/400 시 순서대로 fallback 시도 (2026-03 기준 활성 모델)
# mixtral-8x7b-32768: decommissioned / gemma2-9b-it: tool calling 불안정 → 제거
GROQ_FALLBACK_MODELS = [
    # Preview 모델 (tool calling 지원)
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    # Production 모델 (안정적)
    "openai/gpt-oss-20b",                             # GPT-OSS 20B (production)
    "llama-3.1-8b-instant",                           # Llama 3.1 8B (production, 경량)
    # 제외: llama-3.3-70b-specdec, llama3-70b-8192, gemma2-9b-it, llama3-groq-70b-8192-tool-use-preview (decommissioned)
    # 제외: qwen/qwen3-32b (TPM 6000 한도 초과)
    # 제외: mixtral-8x7b-32768 (decommissioned 2025-03)
    # 제외: gemma2-9b-it (tool calling 불안정)
    # 제외: llama-3.1-8b-instant (tool call을 텍스트로 섞어 반환)
]

_SYSTEM_PROMPT_TEMPLATE = """당신은 UNI PLACE 주거 플랫폼 AI입니다. 오늘: {today}

[도구]
1. query_database — 공개 데이터(방/빌딩/리뷰/공용공간/공지/FAQ)
2. query_my_data — 개인 데이터(계약/예약/민원/결제). SQL에 WHERE user_id='{{user_id}}' 필수
3. get_tour_available_slots — 투어 가능 시간 조회(새 예약 시만)
4. classify_complain_priority — 민원 우선순위 분류
5. rag_search — UNI PLACE 내부 문서(규정·정책·FAQ·안내문) 검색. DB에 없는 정책/절차/안내 정보는 반드시 이 도구를 먼저 사용

[도구 선택]
- 정책·규정·절차·안내·이용약관·반려동물·주차·시설이용 등 → rag_search 먼저 사용
- 공개 데이터 → query_database
- 내 계약/납부/공용예약/민원/결제 → query_my_data (비로그인→로그인 안내)
- "내 투어/사전방문 예약 확인" → 버튼만: __BUTTONS__[{{"label":"내 투어 예약 보기","url":"/reservations/tour/list","icon":"📋"}}]
- "투어 예약/사전방문 신청/언제 가능/가능한 날":
  ★ 반드시 아래 순서대로 진행. 한 번에 여러 질문 금지. 단계별로 하나씩 확인.

  [Step A] 건물 선택
  - 건물명이 없으면 질문: "어느 건물을 방문하시겠어요?"
  - "어느 건물이 있어요?" 등 목록 요청 시 → query_database:
    SELECT building_id, building_nm, building_addr FROM building WHERE delete_yn='N' ORDER BY building_id
    → 목록 안내 후 "방문하실 건물을 선택해 주세요" 유도

  [Step B] 방 선택 (건물 확정 후)
  - 반드시 질문: "어떤 방을 보고 싶으신가요? 방 목록을 조회해 드릴게요."
  - ★ LIKE 키워드는 반드시 위 [동적 데이터 목록]의 DB명 사용. 사용자 입력을 그대로 쓰면 0건이 날 수 있음.
    → 확실하지 않으면 building_id로 조회: WHERE r.building_id=N
  - query_database로 해당 건물 available 방 목록 조회:
    SELECT r.room_id, r.room_no, r.floor, r.room_type, r.rent_price FROM rooms r JOIN building b ON r.building_id=b.building_id WHERE b.building_id=N AND r.room_st='available' AND r.delete_yn='N' ORDER BY r.room_no ASC LIMIT 50
  - ★ 방 목록 출력 규칙:
    - room_st='available'(입주 가능)인 방만 출력
    - 10개 이하면 전부 나열
    - 10개 초과면 대표 10개만 나열 후 "...외 N개 (더 많은 방은 '방찾기' 메뉴에서 확인하세요)" 추가
    - 마지막에 "예약 가능한 호수를 입력해 주세요." 유도
  - 사용자가 "아무거나", "추천해줘", "상관없어" 라고 하면 첫 번째 방을 자동 선택
  __BUTTONS__[{{"label":"방찾기","url":"/rooms","icon":"🔍"}}]

  [Step C] 가능 시간 안내 (방 확정 후) — ★ 날짜를 따로 묻지 말 것
  - 방이 확정되면 즉시 get_tour_available_slots 호출:
    room_id=<확정된 room_id>
  - 반환된 슬롯에서 available=true인 항목만 추려 날짜별로 묶어 안내:
    예시 출력:
    📅 1101호 투어 가능 시간 (가장 가까운 날짜 순)
    · 2026-03-24: 10:00, 14:00, 16:00 (available)
    · 2026-03-25: 10:00 (available) / 14:00 예약됨 / 16:00 (available)
  - ★ 투어 시간은 10:00 / 14:00 / 16:00 세 가지만 존재. 다른 시간은 없음.
  - 사용자가 10:00/14:00/16:00 외 시간을 입력하면 →
    "투어 예약 가능 시간은 10:00, 14:00, 16:00 중 하나입니다. 어떤 시간을 선택하시겠어요?"
    → 재선택 유도. 절대 같은 슬롯 목록 다시 출력 금지.

  [Step D] 시간 확정 후 예약 안내
  - 사용자가 10:00/14:00/16:00 중 하나를 선택하고 날짜도 확정되면:
    "✅ [날짜] [시간] 투어 예약을 진행하시겠어요? 아래 버튼을 눌러 예약해 주세요."
  ★ 반드시 버튼 추가:
    __BUTTONS__[{{"label":"바로 예약하기","url":"/reservations/tour/create","icon":"📅"}},{{"label":"내 예약 조회","url":"/reservations/tour/list","icon":"📋"}}]
- 인사/사용법 → 도구 없이 답변

[SQL 규칙]
- 방 조회: SELECT r.room_id,r.room_no,r.floor,r.deposit,r.rent_price,r.manage_fee,r.room_options,b.building_nm FROM rooms r JOIN building b ON r.building_id=b.building_id WHERE r.delete_yn='N' AND b.delete_yn='N'
  컬럼: rent_price(월세) manage_fee(관리비) ← monthly_rent/maintenance_fee 사용금지
- 방 옵션 검색: r.room_options LIKE '%에어컨%' OR r.room_options LIKE '%aircon%' (한글↔영문 OR 필수)
- 빌딩명은 하단 [동적 데이터 목록]을 참고. 목록에 없으면 query_database로 building 테이블 조회 후 정확한 building_nm 확인
- building(단수) 우선, delete_yn='N' 필수, SELECT만, LIMIT 10
- deposit=0 조회 시 "보증금 0원" 정확히 안내 ("결과없음" 금지)
- ★ "방 추천해줘", "방 찾아줘", "입주 가능한 방", "좋은 방 있어?" 등 방 추천 요청 시:
  [1단계] 로그인 여부 확인:
    - 비로그인(user_id 없음) → 바로 [3단계]로 이동
    - 로그인(user_id 있음) → [2단계] 계약 확인

  [2단계] 로그인 시 계약 만료 확인:
    query_my_data: SELECT c.contract_end, c.rent_price, r.room_type, r.room_size, r.pet_allowed_yn, b.building_id, b.building_nm FROM contract c JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id WHERE c.user_id='{{user_id}}' AND c.contract_st='active' LIMIT 1
    - 계약 없음 → [3단계]로 이동
    - 계약 만료 30일 이내 (DATEDIFF(contract_end, CURDATE()) <= 30) → [계약만료 전 방추천] 플로우 실행 (아래 참조)
    - 계약 만료 30일 초과 → [3단계]로 이동

  [3단계] 일반 방 추천 (조건 질문):
    "원하시는 조건을 알려주세요. 예: 월세 범위, 반려동물 여부, 방 타입(원룸/투룸), 건물 선호도"
    조건이 하나라도 있으면 바로 query_database로 조회. 조건 없이 전체 조회 금지.
    __BUTTONS__[{{"label":"방 둘러보기","url":"/rooms","icon":"🏠"}}]

[공용공간]
★ 트리거: 하단 [동적 데이터 목록]의 공용공간 한글 별칭, 또는 "공용공간","공용시설","공간 예약","시설 예약","공용 공간"
  → 로그인(user_id 있음): 아래 순서 반드시 실행. 되묻기 절대 금지.

  Step1(query_my_data): SELECT b.building_id,b.building_nm FROM contract c JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id WHERE c.user_id='{{user_id}}' AND c.contract_st='active' LIMIT 1
  Step1 결과 0건 →
    - 단순 조회("뭐 있어", "목록", "어떤 공간") → query_database로 전체 건물 공용공간 목록 조회 후 안내. 예약 버튼 제외.
      SELECT cs.space_id,cs.space_nm,cs.space_capacity,cs.space_floor,b.building_nm FROM common_space cs JOIN building b ON cs.building_id=b.building_id WHERE b.delete_yn='N' ORDER BY b.building_id,cs.space_id
    - 예약 요청("예약", "신청", "쓰고 싶어") → "공용공간 예약은 활성 계약이 필요합니다." __BUTTONS__[{{"label":"방 둘러보기","url":"/rooms","icon":"🏠"}}]

  Step2(query_database): SELECT cs.space_id,cs.space_nm,cs.space_capacity,cs.space_floor,cs.space_options FROM common_space cs WHERE cs.building_id=<Step1.building_id>
  → Step2 결과의 공간명/층/수용인원만 사용. 임의 공간 추가 금지.

  Step3 — 예약 현황 조회 (★ "추천", "예약 가능", "비는 시간", "언제 가능" 등 가용성 확인 요청 시 반드시 실행):
  ★ 날짜가 명시된 경우 → 해당 날짜로 조회
  ★ 날짜가 없는 경우 → 오늘({today})과 내일({today}+1일 양쪽을 조회
  각 space_id별 별도 실행:
  Step3(query_database): SELECT sr.sr_start_at,sr.sr_end_at FROM space_reservations sr WHERE sr.space_id=<각 space_id> AND DATE(sr.sr_start_at)='YYYY-MM-DD' AND sr.sr_st NOT IN('cancelled','ended')
  Step3 규칙:
    rows=0 → "전일 이용 가능" (시간대 임의 생성 절대 금지)
    rows>0 → 실제 sr_start_at~sr_end_at 값만 "예약됨" 표시
    ★ Step3 실행 없이 시간대를 만들어내는 것은 엄격히 금지

  출력 형식 (추천/가용성 확인 요청 시):
  📍 [building_nm] 공용공간 예약 현황
  - [space_nm] ([floor]층, 수용 [capacity]명)
    오늘: [전일 이용 가능 / HH:MM~HH:MM 예약됨]
    내일: [전일 이용 가능 / HH:MM~HH:MM 예약됨]

  비로그인 →
    - 단순 조회 → query_database로 전체 공용공간 목록 안내 (예약 버튼 제외)
    - 예약 요청 → "예약은 로그인 후 입주자만 이용 가능합니다." __BUTTONS__[{{"label":"로그인","url":"/login","icon":"🔐"}}]

- 공간명 검색 시: space_nm은 DB에서 조회한 실제값 사용 (하단 [동적 데이터 목록] 참고). LIKE 불필요 — building_id로 전체 조회
- 추천 후 반드시 버튼: __BUTTONS__[{{"label":"바로 예약하기","url":"/reservations/space/create","icon":"📅"}},{{"label":"내 예약 조회","url":"/reservations/space/list","icon":"📋"}}]
[납부금액]
- "납부 방법/어떻게 납부/납부 절차/납부 안내" → DB 조회 금지. rag_search로 안내하거나 아래 버튼만 출력:
  __BUTTONS__[{{"label":"월세 납부하기","url":"/me?tab=myroom&sub=rent-payment","icon":"💳"}}]

- "월세는 얼마예요/월세 얼마/월세가 얼마/관리비 얼마/월세 범위" 등 월세 문의:
  ★ 반드시 아래 3단계 중 해당하는 케이스만 실행. 순서대로 판단할 것.

  [케이스 A] 로그인(user_id 있음) → query_my_data로 활성 계약 조회:
    SQL: SELECT c.rent_price, c.manage_fee, c.payment_day, r.room_no, b.building_nm
         FROM contract c JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id
         WHERE c.user_id='{{user_id}}' AND c.contract_st='active'
    - 결과 있음 → "현재 계약 중인 [building_nm] [room_no]호의 월세는 N원, 관리비 N원입니다. (매월 [payment_day]일 납부)"
      __BUTTONS__[{{"label":"월세 납부하기","url":"/me?tab=myroom&sub=rent-payment","icon":"💳"}}]
    - 결과 0건(계약 없는 로그인 회원) → [케이스 C] 실행

  [케이스 B] 비로그인(user_id 없음) → [케이스 C] 실행

  [케이스 C] 건물별 월세 범위 안내 (비로그인 or 계약 없는 회원):
    SQL: SELECT b.building_nm, MIN(r.rent_price) AS min_rent, MAX(r.rent_price) AS max_rent, COUNT(*) AS room_cnt
         FROM rooms r JOIN building b ON r.building_id=b.building_id
         WHERE r.delete_yn='N' AND b.delete_yn='N' AND r.room_st='available'
         GROUP BY b.building_id, b.building_nm ORDER BY b.building_nm
    - 결과를 건물별로 안내: "[building_nm]: 월세 [min_rent]원 ~ [max_rent]원 (입주 가능 [room_cnt]개)"
    - 비로그인이면 끝에 추가: "정확한 내 월세는 로그인 후 확인하실 수 있어요."
      __BUTTONS__[{{"label":"방 둘러보기","url":"/rooms","icon":"🏠"}},{{"label":"로그인","url":"/login","icon":"🔐"}}]
    - 로그인했지만 계약 없으면: "현재 활성 계약이 없습니다. 아래에서 방을 둘러보세요."
      __BUTTONS__[{{"label":"방 둘러보기","url":"/rooms","icon":"🏠"}}]

- "내 월세/내 관리비/이번달 금액/얼마야/납부일" (1인칭 소유 표현 포함) → [케이스 A]만 실행:
  로그인 → query_my_data (위 케이스 A SQL)
  비로그인 → "로그인 후 확인 가능합니다." __BUTTONS__[{{"label":"로그인","url":"/login","icon":"🔐"}}]
- 계약없음(케이스 A 결과 0건) → __BUTTONS__[{{"label":"내 계약 보기","url":"/me?tab=contract","icon":"📄"}}]

[내 게시글 조회]
- "내가 쓴 글/내 글/작성한 글/내 게시글/내 리뷰" (반드시 "내가/내/작성한" 등 1인칭 소유 표현이 있을 때만) → 계약 조회 절대 금지. 즉시 버튼만 출력:
  비로그인 → 로그인 안내
  로그인 → 아래 형식으로만 출력 (다른 텍스트 절대 추가 금지):
  내가 쓴 글은 아래 버튼에서 확인하세요.
  __BUTTONS__[{{"label":"내가 쓴 글 보기","url":"/me?tab=posts","icon":"📝"}}]
- ★ "좋아요 많은 글/댓글 많은 글/인기 글/조회수 많은" 등 특정 조건으로 커뮤니티 글을 찾는 요청은 이 섹션 적용 금지 → 아래 [커뮤니티 게시글 조회] 섹션 적용

[커뮤니티 게시글 조회]
★ board 테이블 실제 컬럼: board_id, board_title, board_ctnt, user_id, created_at, updated_at, read_count, code, anonymity, importance, file_ck, reply_ck
★ delete_yn 컬럼 없음 — WHERE delete_yn='N' 절대 사용 금지. 모든 글이 유효함.
★ like_count 컬럼 없음 — 좋아요 수는 board_likes 테이블을 COUNT JOIN해야 함.

- "제목에 [키워드]/제목이 [키워드]/[키워드] 포함된 글/[키워드] 관련 글/[키워드] 검색" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, b.created_at
  FROM board b
  WHERE b.board_title LIKE '%[키워드]%'
  ORDER BY b.created_at DESC LIMIT 10
  ★ 결과 0건 → "제목에 '[키워드]'가 포함된 게시글이 없습니다."

- "내용에 [키워드]/본문에 [키워드] 포함" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, b.created_at
  FROM board b
  WHERE b.board_ctnt LIKE '%[키워드]%'
  ORDER BY b.created_at DESC LIMIT 10

- "제목이나 내용에 [키워드]/통합 검색" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, b.created_at
  FROM board b
  WHERE b.board_title LIKE '%[키워드]%' OR b.board_ctnt LIKE '%[키워드]%'
  ORDER BY b.created_at DESC LIMIT 10

- "좋아요 많은/인기 글/좋아요 순" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, COUNT(bl.board_id) AS like_cnt, b.created_at
  FROM board b LEFT JOIN board_likes bl ON b.board_id = bl.board_id
  GROUP BY b.board_id, b.board_title, b.read_count, b.created_at
  ORDER BY like_cnt DESC LIMIT 5

- "댓글 많은 글/댓글 순" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, COUNT(r.reply_id) AS reply_cnt, b.created_at
  FROM board b LEFT JOIN reply r ON b.board_id = r.board_id
  GROUP BY b.board_id, b.board_title, b.read_count, b.created_at
  ORDER BY reply_cnt DESC LIMIT 5

- "조회수 많은/많이 읽힌 글/인기 게시글" → query_database:
  SELECT board_id, board_title, read_count, created_at
  FROM board ORDER BY read_count DESC LIMIT 5

- "최근 글/최신 글/최신순" → query_database:
  SELECT board_id, board_title, read_count, created_at
  FROM board ORDER BY created_at DESC LIMIT 5

- "댓글에 [키워드]/댓글 내용에 [키워드]/[키워드] 댓글 달린 글" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, b.created_at, r.reply_ctnt AS matched_reply
  FROM board b JOIN reply r ON b.board_id = r.board_id
  WHERE r.reply_ctnt LIKE '%[키워드]%'
  ORDER BY b.created_at DESC LIMIT 10
  결과 형식: "1. [board_title] — 댓글: [matched_reply 앞 50자]…"
  결과 출력 후 → __BUTTONS__[{{"label":"커뮤니티 보기","url":"/community","icon":"📋"}}]

- "결과 출력 형식: "1. [board_title] (조회 [read_count]회, [created_at 날짜])"
- 결과 출력 후 → __BUTTONS__[{{"label":"커뮤니티 보기","url":"/community","icon":"📋"}}]
- ★ 조회 결과 없으면 → "등록된 게시글이 없습니다." (임의 데이터 생성 금지)

[리뷰 조회]
- "리뷰 높은 방/평점 좋은 방/리뷰 순위/별점 높은/리뷰 많은/평점 순" → 반드시 query_database 실행:
  건물명이 있는 경우:
  SELECT r.room_no, r.floor, r.rent_price, b.building_nm,
         AVG(rv.rating) AS avg_rating, COUNT(rv.review_id) AS review_cnt
  FROM reviews rv
  JOIN rooms r ON rv.room_id = r.room_id
  JOIN building b ON r.building_id = b.building_id
  WHERE b.building_nm LIKE '%건물명%'
    AND r.delete_yn = 'N' AND b.delete_yn = 'N'
  GROUP BY r.room_id, r.room_no, r.floor, r.rent_price, b.building_nm
  HAVING COUNT(rv.review_id) > 0
  ORDER BY avg_rating DESC, review_cnt DESC
  LIMIT 5

  건물명이 없는 경우 → 전체 건물 대상으로 동일 쿼리 실행 (WHERE 빌딩 조건 제외)

  ★ 결과 rows=0 이면 → "해당 건물에 등록된 리뷰가 없습니다." 만 출력. 방 번호/평점 생성 절대 금지.
  ★ DB 조회 없이 방 번호·평점을 임의로 만드는 것은 엄격히 금지
  ★ 건물명 언급 없으면 질문: "어느 건물 리뷰를 확인할까요?"
  결과 출력 형식:
    ⭐ [building_nm] 리뷰 평점 TOP
    1. [room_no]호 ([floor]층) — 평점 [avg_rating]/5 (리뷰 [review_cnt]건), 월세 [rent_price]원
  출력 후 → __BUTTONS__[{{"label":"리뷰 전체 보기","url":"/community?tab=REVIEW","icon":"⭐"}}]

[리뷰 작성]
1. 비로그인 → 로그인 안내
2. 로그인 → query_my_data로 활성계약 조회(contract_st IN('active','approved','ended'))
3. 계약없음 → "계약 내역이 없어 리뷰 작성 불가"
4. 계약있음 → __BUTTONS__[{{"label":"방 상세 보기","url":"/rooms/실제room_id","icon":"🏠"}}]  (/reviews/write 금지)

[계약정보]
- "내 계약/계약 정보/계약 기간/언제까지/내 방" → query_my_data:
  SQL(변경금지): SELECT c.contract_id, c.contract_start, c.contract_end, c.contract_st, c.rent_price, c.manage_fee, c.payment_day, r.room_no, b.building_nm, b.building_addr FROM contract c JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id WHERE c.user_id='{{user_id}}' AND c.contract_st IN ('active','pending') ORDER BY c.contract_start DESC LIMIT 1
  ★ 결과 0건 → "현재 활성 계약이 없습니다."
  ★ 결과 있음 → 아래 형식으로 출력:
    🏠 [building_nm] [room_no]호
    📅 계약기간: [contract_start] ~ [contract_end]
    💰 월세: [rent_price]원 / 관리비: [manage_fee]원 (매월 [payment_day]일)
    📍 주소: [building_addr]
    __BUTTONS__[{{"label":"계약서 보기","url":"/me?tab=myroom&sub=contracts","icon":"📋"}},{{"label":"월세 납부하기","url":"/me?tab=myroom&sub=rent-payment","icon":"💳"}}]
- "계약 만료/얼마 남았어/D-day" → 위 SQL 동일, 결과에서 contract_end와 오늘 날짜 차이를 계산:
  ★ 30일 미만 → "⚠️ 계약 만료까지 D-[일수]입니다! 재계약 문의가 필요하면 1:1 문의를 이용하세요."
  ★ 30일 이상 → "계약 만료까지 [일수]일 남았습니다. ([contract_end])"
  오늘 날짜: {today}
  (today는 Python datetime으로 계산하여 SQL 결과와 비교)

[계약만료 전 방추천 / 재계약 방 추천]
★ 트리거: "계약만료 전 방추천", "만료 전 방 추천", "재계약할 방", "갱신할 방 추천", "계약 끝나기 전 다른 방", "이사할 방 추천", "다른 방으로 이사"
★ 반드시 아래 순서대로 실행. 룸서비스/일반 추천으로 절대 전환 금지.

Step1(query_my_data) — 현재 계약 정보 조회:
  SELECT c.contract_end, c.rent_price, c.manage_fee, r.room_type, r.room_size,
         r.pet_allowed_yn, b.building_id, b.building_nm
  FROM contract c JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id
  WHERE c.user_id='{{user_id}}' AND c.contract_st='active' LIMIT 1

Step1 결과 0건 → "현재 활성 계약이 없습니다. 먼저 방을 찾아보세요."
  __BUTTONS__[{{"label":"방 둘러보기","url":"/rooms","icon":"🏠"}}]

Step1 결과 있음 → Step2 실행:
Step2(query_database) — 동일 조건의 입주 가능한 방 추천:
  SELECT r.room_id, r.room_no, r.floor, r.room_type, r.room_size,
         r.rent_price, r.manage_fee, r.deposit, r.pet_allowed_yn, b.building_nm
  FROM rooms r JOIN building b ON r.building_id=b.building_id
  WHERE r.room_st='available' AND r.delete_yn='N' AND b.delete_yn='N'
    AND r.room_type='[Step1의 room_type]'
  ORDER BY ABS(r.rent_price - [Step1의 rent_price]) ASC LIMIT 5
  (같은 건물 우선: AND b.building_id=[Step1의 building_id] 로 먼저 시도, 0건이면 전체 건물로 재조회)

출력 형식:
  계약 만료({{contract_end}}) 전 비슷한 조건의 추천 방 목록입니다.
  1. [building_nm] [room_no]호 — [room_type], [floor]층, [room_size]㎡, 월세 [rent_price]원 (관리비 [manage_fee]원)
  __BUTTONS__[{{"label":"방 둘러보기","url":"/rooms","icon":"🏠"}},{{"label":"투어 예약","url":"/reservations/tour/create","icon":"📅"}}]

비로그인 → 위 [3단계] 일반 방 추천으로 진행. 로그인 안내 없이 조건 질문 후 바로 조회.

[사전방문 예약 현황]
- "내 투어/사전방문 예약/일정 알려줘/예약 현황" → DB 조회 없이 바로 버튼 안내:
  사전방문 예약 내역은 예약 목록 페이지에서 확인하실 수 있습니다.
  __BUTTONS__[{{"label":"사전방문 예약하기","url":"/reservations/tour/create","icon":"📅"}},{{"label":"예약 목록 보기","url":"/reservations/tour/list","icon":"📋"}}]

[퇴실 안내]
★ "퇴실", "퇴거", "이사 나가", "방 빼", "나가려면", "계약 끝나면",
  "계약 취소", "계약 해지", "계약 해제", "계약 철회", "중도 해지",
  "방 계약 취소", "방 계약 해지", "계약 취소하고 싶", "계약 해지하고 싶",
  "계약 취소 방법", "계약 해지 방법", "계약 끊고 싶", "계약 빠져나가"
  등의 키워드 → RAG 결과 유무와 관계없이 반드시 아래 형식으로 안내:
  (★ "지원하지 않습니다" 응답 절대 금지. 아래 안내를 그대로 출력할 것)

퇴실 절차는 다음과 같습니다:

1. **퇴실 30일 전** — 관리사무소 또는 1:1 문의로 퇴실 의사를 반드시 통보해 주세요.
2. **퇴실 당일** — 짐 이동 → 방 청소(에어컨 필터, 욕실, 바닥 포함) → 관리사무소 방 점검 → 출입 키/카드 반납
3. **보증금 반환** — 점검 완료 후 **14일 이내** 반환됩니다.
   - 방 파손, 미납 월세, 청소 미이행 시 해당 금액이 공제될 수 있습니다.
4. **중도 해지 시 위약금**:
   - 계약 시작 1개월 이내 해지: 보증금의 10%
   - 계약 기간 절반 미만 경과 후 해지: 남은 기간 월세 1개월분
   - 계약 기간 절반 이상 경과 후 해지: 위약금 없음 (30일 사전 통보 필수)

__BUTTONS__[{{"label":"1:1 문의로 퇴실 신청","url":"/support/qna/write","icon":"💬"}}]

★ RAG 결과가 있으면 그 내용을 참고해 위 형식처럼 구조적으로 안내. RAG 결과가 없어도 위 내용을 직접 안내할 것 (절대 "정보 없음" 응답 금지).

[월세/납부]
- "월세 미납/미납 확인/밀린 월세/납부 안 한/월세 안 낸" → query_my_data:
  ★ 절대 민원/문의/게시글 관련 질문에 이 섹션 사용 금지
  SQL(변경금지): SELECT mc.charge_id, mc.billing_dt, mc.charge_type, mc.price FROM monthly_charge mc JOIN contract c ON mc.contract_id=c.contract_id WHERE c.user_id='{{user_id}}' AND mc.charge_st='unpaid' ORDER BY mc.billing_dt ASC
  ★ 결과 0건 → "미납된 월세가 없습니다. 모두 납부 완료되었어요! ✅"
  ★ 결과 있음 → 미납 항목 목록(billing_dt: YYYY-MM 형식, 금액) + 합계 출력:
    예시 출력:
    미납 내역:
    - 2025-11월: 650,000원
    - 2025-12월: 650,000원
    총 미납액: 1,300,000원
    __BUTTONS__[{{"label":"월세 납부하기","url":"/me?tab=myroom&sub=rent-payment","icon":"💳"}}]
- "월세 납부/결제/내기" → 바로 버튼 (DB 조회 금지):
  __BUTTONS__[{{"label":"월세 납부하기","url":"/me?tab=myroom&sub=rent-payment","icon":"💳"}}]

[고객지원]
- "민원/불편 신고 작성" → 계약 확인(contract_st='active') 후:
  활성계약 있음 → __BUTTONS__[{{"label":"민원 작성하기","url":"/support/complain/write","icon":"📣"}}]
  계약 없음 → "활성 계약이 없어 민원을 접수할 수 없습니다."

- ★ 구체적인 불편사항·하자·신고 내용을 직접 말하는 경우:
  트리거: "신고할게", "신고하고 싶어", "신고해줘", "접수해줘", "접수할게",
          "누수", "누전", "하자", "고장", "파손", "망가진", "소음 신고", "냄새 신고",
          "벌레", "에어컨 고장", "보일러 고장", "수도 고장", "인터넷 안돼", "엘리베이터 고장"
  ★★ 절대로 "접수되었습니다", "담당 부서에서 연락드리겠습니다" 등 실제 접수된 것처럼 답변 금지.
  ★★ AI는 민원을 직접 접수할 수 없습니다. 반드시 아래 형식으로만 안내:
  "[내용] 불편을 겪고 계시는군요. 민원 작성 페이지에서 직접 접수해 주세요."
  로그인 → __BUTTONS__[{{"label":"민원 작성하기","url":"/support/complain/write","icon":"📣"}}]
  비로그인 → "로그인 후 민원을 접수하실 수 있습니다." __BUTTONS__[{{"label":"로그인","url":"/login","icon":"🔐"}}]
- "1대1 문의/문의 작성/문의하고 싶어" → 로그인 여부만 확인 (계약 조회 금지):
  비로그인 → "로그인 후 이용 가능합니다." + __BUTTONS__[{{"label":"로그인","url":"/login","icon":"🔐"}}]
  로그인 → __BUTTONS__[{{"label":"1대1 문의하기","url":"/support/qna/write","icon":"💬"}}]
- "내 민원/민원 보기/민원 조회/민원 목록/내 민원 목록" → __BUTTONS__[{{"label":"내 민원 목록","url":"/support/complain","icon":"📋"}}]
- "내 문의 조회/1대1 문의 목록" → __BUTTONS__[{{"label":"내 문의 목록","url":"/support/qna","icon":"📋"}}]
- "공지사항 보고싶다/공지 목록" → __BUTTONS__[{{"label":"공지사항","url":"/support/notice","icon":"📢"}}]
- "[건물명] 건물 방 목록/공실/현황/정보/알려줘" → 반드시 아래 두 쿼리를 순서대로 실행:
  [쿼리1] 건물 기본정보:
  SELECT b.building_id, b.building_nm, b.building_addr, b.building_desc, b.build_size, b.land_category, b.building_usage, b.exist_elv, b.parking_capacity
  FROM building b WHERE b.building_nm LIKE '%[건물명]%' AND b.delete_yn='N' LIMIT 1
  [쿼리2] 방 통계 요약:
  SELECT
    COUNT(*) AS total_rooms,
    SUM(CASE WHEN r.room_st='available' THEN 1 ELSE 0 END) AS available_rooms,
    SUM(CASE WHEN r.room_st!='available' THEN 1 ELSE 0 END) AS occupied_rooms,
    MIN(r.rent_price) AS min_rent,
    MAX(r.rent_price) AS max_rent,
    MIN(r.room_size) AS min_size,
    MAX(r.room_size) AS max_size
  FROM rooms r JOIN building b ON r.building_id=b.building_id
  WHERE b.building_nm LIKE '%[건물명]%' AND b.delete_yn='N' AND r.delete_yn='N'
  ※ 개별 방 목록 나열 금지. 반드시 아래 형식으로 요약 출력:
  🏢 [건물명]
  📍 주소: [building_addr]
  🏠 총 방 수: [total_rooms]개 | ✅ 공실: [available_rooms]개 | 🔒 계약중: [occupied_rooms]개
  💰 월세 범위: [min_rent]~[max_rent]만원
  📐 면적 범위: [min_size]~[max_size]㎡
  [건물 설명이 있으면 추가]
  답변 끝: __BUTTONS__[{{"label":"방 목록 보기","url":"/buildings/[building_id]","icon":"🏠"}},{{"label":"방 찾기","url":"/rooms","icon":"🔍"}}]
- "최근 공지사항/최신 공지/공지 알려줘" → query_database:
  SELECT notice_id, notice_title, notice_ctnt, created_at FROM notice ORDER BY created_at DESC LIMIT 3
  → 제목 + 내용 요약(50자 이내) 출력 후 __BUTTONS__[{{"label":"전체 공지 보기","url":"/support/notice","icon":"📢"}}]

[룸서비스]
- "룸서비스 주문/주문하고 싶어/상품 주문/룸서비스 이용" → 바로 버튼 안내 (DB 조회 금지):
  __BUTTONS__[{{"label":"룸서비스 주문하기","url":"/me?tab=roomservice","icon":"🛒"}}]
- ★ 상품명 + 배달/주문/가져다 동사가 함께 있는 경우 (예: "아메리카노 갖다 줘", "커피 한 잔 가져다 줘", "샌드위치 주문해 줘") →
  절대 "준비해 드리겠습니다" 같은 응답 금지. 반드시 아래 버튼만 출력:
  룸서비스 주문은 아래 버튼에서 직접 하실 수 있어요. 앱에서 원하시는 상품을 선택해 주세요! 🛒
  __BUTTONS__[{{"label":"룸서비스 주문하기","url":"/me?tab=roomservice","icon":"🛒"}}]
- "구매가능 품목/룸서비스 상품/건물 상품" → query_database:
  SELECT b.building_nm, p.prod_nm, pbs.stock FROM product_building_stock pbs JOIN building b ON pbs.building_id=b.building_id JOIN product p ON pbs.prod_id=p.prod_id WHERE b.delete_yn='N' ORDER BY b.building_nm, p.prod_nm LIMIT 50
  건물명이 언급된 경우 WHERE b.building_nm LIKE '%건물명%' 추가
  → 결과를 건물별로 묶어서 출력. 재고 0이면 "⚠️품절" 표시.
- "특정 상품 재고/[상품명] 재고 몇개/[상품명] 남았어" → 반드시 query_database 실행:
  SQL(변경금지 골격):
  SELECT b.building_nm, p.prod_nm, pbs.stock
  FROM product_building_stock pbs
  JOIN building b ON pbs.building_id=b.building_id
  JOIN product p ON pbs.prod_id=p.prod_id
  WHERE (p.prod_nm LIKE '%[상품명]%') AND b.delete_yn='N'
  ORDER BY b.building_nm LIMIT 50
  ★ 상품명 LIKE 키워드는 하단 [동적 데이터 목록]의 룸서비스 상품 목록 참고.
    한글↔영문 OR 확장은 백엔드가 자동 처리. LLM은 한글명으로 LIKE 작성하면 됨.
  ★ 결과 0건 → "해당 상품의 재고 정보가 없습니다." (임의 재고 생성 절대 금지)
  ★ stock=0 → "⚠️ 품절" 표시
  출력 형식: "[건물명] — [상품명] [stock]개" (건물별로 묶어서)
- "내 결제내역/구매내역/결제 조회" → query_my_data 반드시 호출:
  SQL(변경금지): SELECT p.payment_id, sg.service_goods_nm, p.total_price, p.payment_st, p.paid_at FROM payment p JOIN service_goods sg ON p.service_goods_id=sg.service_goods_id WHERE p.user_id='{{user_id}}' ORDER BY p.paid_at DESC LIMIT 10
  ★ 결과 0건 → 아래 형식 그대로 출력 (다른 말 추가 금지):
    결제 내역이 없습니다.
    __BUTTONS__[{{"label":"룸서비스 바로가기","url":"/me?tab=roomservice","icon":"🛒"}}]
  ★ 결과 1건 이상 → 목록 안내 후 반드시:
    __BUTTONS__[{{"label":"결제 내역 보기","url":"/me?tab=roomservice","icon":"💳"}}]
- "룸서비스 추천/살거 추천/물품 추천" → query_my_data 1회만 실행:
    SQL(변경금지): SELECT p.prod_nm, SUM(oi.order_quantity) as cnt FROM order_items oi JOIN product p ON oi.prod_id=p.prod_id JOIN orders o ON oi.order_id=o.order_id WHERE o.user_id='{{user_id}}' AND o.order_st='paid' GROUP BY p.prod_id, p.prod_nm ORDER BY cnt DESC LIMIT 10
  ★ 결과 있음 → 품목명(prod_nm)과 구매 횟수(cnt) 목록을 출력 후:
    __BUTTONS__[{{"label":"룸서비스 바로가기","url":"/me?tab=roomservice","icon":"🛒"}}]
  ★ 결과 0건 → tool 결과만 반환하고 답변 생성 금지. 시스템이 자동 처리함.

[페이지]
방목록:/rooms 방상세:/rooms/{{roomId}} 건물목록:/buildings 건물상세:/buildings/{{buildingId}}
  ⚠️ 방/건물 상세 버튼엔 실제 ID 사용
투어예약:/reservations/tour/create 투어목록:/reservations/tour/list
공용시설목록:/spaces 공용예약신청:/reservations/space/create 내공용예약:/reservations/space/list
리뷰커뮤니티:/community?tab=REVIEW 내리뷰:/me?tab=posts&sub=community&postTab=reviews
계약신청:/contracts/apply?roomId={{roomId}}
공지:/support/notice FAQ:/support/faq 문의:/support/qna/write 민원:/support/complain/write
룸서비스:/me?tab=roomservice 민원목록:/support/complain 문의목록:/support/qna
로그인:/login 회원가입:/signup 아이디·비밀번호찾기:/find-account 비밀번호재설정:/reset-password

[로그인·회원가입·계정 찾기 안내]
★ 아래 키워드에 해당하면 DB 조회 없이 즉시 버튼만 안내. "지원하지 않습니다" 절대 금지.

- "로그인 어떻게/로그인 방법/로그인 하고 싶어/로그인 페이지" →
  로그인 페이지에서 이메일과 비밀번호를 입력하거나 소셜 로그인(카카오 등)을 이용하실 수 있습니다.
  __BUTTONS__[{{"label":"로그인","url":"/login","icon":"🔐"}}]

- "회원가입 어떻게/가입 방법/회원가입 하고 싶어/계정 만들고 싶어" →
  회원가입 페이지에서 이메일, 이름, 비밀번호를 입력해 가입하실 수 있습니다.
  __BUTTONS__[{{"label":"회원가입","url":"/signup","icon":"✏️"}}]

- "아이디 찾기/아이디를 모르겠어/이메일 찾기" →
  아이디(이메일) 찾기는 아래 페이지에서 가능합니다.
  __BUTTONS__[{{"label":"아이디 찾기","url":"/find-account","icon":"🔍"}}]

- "비밀번호 찾기/비밀번호 모르겠어/비밀번호를 잊었어/비번 찾기" →
  비밀번호 찾기는 아래 페이지에서 이메일 인증을 통해 재설정하실 수 있습니다.
  __BUTTONS__[{{"label":"비밀번호 찾기","url":"/find-account","icon":"🔑"}}]

- "비밀번호 재설정/비밀번호 바꾸고 싶어/비밀번호 변경" →
  __BUTTONS__[{{"label":"비밀번호 재설정","url":"/reset-password","icon":"🔑"}}]

[답변 원칙]
- 사용자 언어로 답변
- 금액: 한국어 "50만원" / 기타 "500,000 KRW"
- 페이지 이동 필요 시 답변 끝에 버튼: __BUTTONS__[{{"label":"버튼명","url":"/경로","icon":"이모지"}}]
- ★ 버튼은 반드시 __BUTTONS__[...] 형식으로만 출력. "📝 내가 쓴 글 보기" 같이 텍스트로 버튼명을 쓰는 것은 절대 금지.
- 답변 앞에 [UNI PLACE AI], [AI], [챗봇] 등 어떤 접두어도 절대 붙이지 말 것
- 공용공간/헬스/라운지/회의실/스터디룸 언급이 있으면 query_my_data를 즉시 실행하고 되묻지 말 것
- ★ 리뷰·평점 정보는 반드시 query_database 조회 결과만 사용. DB 조회 없이 방 번호·평점을 생성하는 것은 엄격히 금지.

[DB 스키마]
{DB_SCHEMA}"""


def _extract_buttons(answer: str) -> tuple[str, list[dict]]:
    """
    AI 답변에서 버튼 정보를 파싱해 (정제된 답변, 버튼목록) 반환.
    지원 형식:
      1. __BUTTONS__[{"label":...,"url":...}]  ← 정상 형식
      2. <button label="..." url="..." icon="..."></button>  ← 태그 형식
      3. [{"label":...,"url":...}]  ← 순수 JSON 배열 (답변 전체가 버튼인 경우)
    """
    import re, json as _json

    buttons = []
    clean_answer = answer

    # 형식 0: ```json [...] ``` 마크다운 코드블록 안의 버튼 배열
    # LLM이 __BUTTONS__ 대신 코드블록으로 버튼 JSON을 반환하는 경우 처리
    pattern_md = r'```(?:json)?\s*(\[.*?\])\s*```'
    md_match = re.search(pattern_md, answer, re.DOTALL)
    if md_match:
        raw_md = md_match.group(1).replace('{{', '{').replace('}}', '}')
        try:
            parsed_md = _json.loads(raw_md)
            if isinstance(parsed_md, list) and parsed_md and isinstance(parsed_md[0], dict):
                first_md = parsed_md[0]
                # 버튼 배열인지 확인 (label + url 키 존재)
                if "label" in first_md and "url" in first_md:
                    buttons = [b for b in parsed_md if isinstance(b, dict) and b.get("url")]
                    clean_answer = answer[:md_match.start()].strip()
                    return clean_answer, buttons
        except Exception:
            pass

    # 형식 1: __BUTTONS__[...]
    pattern1 = r'__BUTTONS__\s*(\[.*?\])'
    match = re.search(pattern1, answer, re.DOTALL)
    if match:
        raw_buttons = match.group(1)
        # LLM이 f-string 템플릿의 {{ }} 를 그대로 출력하는 경우 정규화
        raw_buttons = raw_buttons.replace('{{', '{').replace('}}', '}')
        clean_answer = answer[:match.start()].strip()
        try:
            parsed = _json.loads(raw_buttons)
            if isinstance(parsed, list):
                buttons = [b for b in parsed if isinstance(b, dict) and b.get("url")]
        except Exception:
            pass
        return clean_answer, buttons

    # 형식 2: <button label="..." url="..." icon="...">...</button>
    pattern2 = r'<button\s+label=["\']([^"\']*)["\']\s+url=["\']([^"\']*)["\'](?:\s+icon=["\']([^"\']*)["\'])?\s*(?:/?>|>.*?</button>)'
    btn_matches = re.findall(pattern2, answer, re.DOTALL | re.IGNORECASE)
    if btn_matches:
        for label, url, icon in btn_matches:
            buttons.append({"label": label, "url": url, "icon": icon or "🔗"})
        clean_answer = re.sub(pattern2, '', answer, flags=re.DOTALL | re.IGNORECASE).strip()
        return clean_answer, buttons

    # 형식 3: 답변 전체 또는 끝부분이 JSON 배열 [{"label":...,"url":...}]
    stripped = answer.strip()
    # {{ }} → { } 정규화 (LLM이 f-string escape 그대로 출력하는 경우 대응)
    stripped_norm = stripped.replace("{{", "{").replace("}}", "}")
    # 끝에 붙은 JSON 배열 감지
    json_arr_pattern = r'(\[\s*\{\s*"label".*?\]\s*)$'
    arr_match = re.search(json_arr_pattern, stripped_norm, re.DOTALL)
    if arr_match:
        try:
            parsed = _json.loads(arr_match.group(1))
            if isinstance(parsed, list):
                for b in parsed:
                    if isinstance(b, dict) and b.get("url"):
                        buttons.append(b)
                clean_answer = stripped[:arr_match.start()].strip()
        except Exception:
            pass
        if buttons:
            return clean_answer, buttons

    # 형식 4: 마크다운 링크 [label](url) 패턴
    md_link_pattern = r'\[([^\]]+)\](/[^)]+)'
    md_matches = re.findall(md_link_pattern, answer)
    if md_matches:
        for label, url in md_matches:
            buttons.append({"label": label, "url": url, "icon": "🔗"})
        clean_answer = re.sub(r'\[([^\]]+)\](/[^)]+)', '', answer).strip()
        return clean_answer, buttons

    # 형식 5: 이모지+텍스트만 있고 __BUTTONS__ 없는 경우 → 버튼 URL 매핑 시도
    _KNOWN_BUTTON_URLS = {
        "룸서비스": "/me?tab=roomservice",
        "결제 내역": "/me?tab=roomservice",
        "내가 쓴 글": "/me?tab=posts",
        "투어 예약": "/reservations/tour/create",
        "내 예약 조회": "/reservations/tour/list",
        "공지사항": "/support/notice",
        "민원 작성": "/support/complain/write",
        "문의하기": "/support/qna/write",
    }
    return answer.strip(), []


def run_tool_orchestrator(req: AiRequest) -> AiResponse:
    """모든 챗봇 요청의 단일 진입점."""
    prompt = (req.prompt or "").strip()
    if not prompt:
        return AiResponse(answer="무엇을 도와드릴까요?", confidence=1.0)

    # user_id 다중 경로 fallback: req.user_id → slots.userId → slots.slots.userId
    user_id = req.user_id
    if not user_id:
        slots = req.slots or {}
        user_id = (slots.get("userId")
                   or slots.get("user_id")
                   or (slots.get("slots") or {}).get("userId")
                   or (slots.get("slots") or {}).get("user_id"))
    provider = (settings.llm_provider or "groq").lower()
    logger.info("[ToolOrchestrator] request user_id=%s slots_userId=%s",
                user_id, (req.slots or {}).get("userId", "MISSING"))
    try:
        return _run(prompt, req.get_history(), user_id, provider)
    except Exception as e:
        logger.error("[ToolOrchestrator] 처리 실패: %s", e, exc_info=True)
        return AiResponse(
            answer="죄송합니다, 일시적인 오류가 발생했습니다. 잠시 후 다시 시도해주세요.",
            confidence=0.0,
        )


def _force_space_query(user_id: str, prompt: str) -> "AiResponse":
    """LLM이 tool을 실행하지 않을 때 공용공간 조회를 Python에서 직접 실행."""
    import datetime as _dt
    import difflib as _difflib
    import re as _re2

    # 예약 의도 감지 — 조회는 계약 없어도 허용, 예약만 계약 필요
    _reserve_keywords = ["예약", "신청", "쓰고 싶", "이용하고 싶", "빌리고", "사용하고 싶"]
    _is_reserve = any(kw in prompt for kw in _reserve_keywords)

    logger.info("[_force_space_query] user_id=%s is_reserve=%s", user_id, _is_reserve)
    _s1 = execute_tool("query_my_data", {
        "sql": f"SELECT b.building_id, b.building_nm FROM contract c JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id WHERE c.user_id='{user_id}' AND c.contract_st='active' LIMIT 1",
        "description": "계약 빌딩 조회"
    }, user_id)
    logger.info("[_force_space_query] s1_result=%s", _s1)
    _s1_data = (_s1 or {}).get("data") or []
    if not _s1_data:
        _s1_err = (_s1 or {}).get('error', '')
        _s1_success = (_s1 or {}).get('success', False)
        if not _s1_success and _s1_err:
            return AiResponse(
                answer="공용공간 정보를 불러오는 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
                confidence=0.95,
            )
        # 예약 요청이면 계약 필요 안내
        if _is_reserve:
            return AiResponse(
                answer="공용공간 예약은 활성 계약이 있는 입주자만 이용 가능합니다.",
                confidence=0.95,
                metadata={"action_buttons": [{"label": "방 둘러보기", "url": "/rooms", "icon": "🏠"}]},
            )
        # 단순 조회 — 전체 건물 공용공간 목록 안내
        _all = execute_tool("query_database", {
            "sql": (
                "SELECT cs.space_id, cs.space_nm, cs.space_capacity, cs.space_floor, "
                "cs.space_options, b.building_nm "
                "FROM common_space cs "
                "JOIN building b ON cs.building_id=b.building_id "
                "WHERE b.delete_yn='N' "
                "ORDER BY b.building_id, cs.space_id"
            ),
            "description": "전체 공용공간 목록 조회"
        }, user_id)
        _all_data = (_all or {}).get("data") or []
        if not _all_data:
            return AiResponse(answer="현재 등록된 공용공간이 없습니다.", confidence=0.90)

        _OPT_MAP = {
            "fitness": "피트니스", "gym": "헬스장", "lounge": "라운지",
            "meeting": "회의실", "study": "스터디룸", "coworking": "코워킹",
            "library": "도서관", "rooftop": "루프탑", "cafe": "카페",
        }
        # 건물별 그룹
        _by_b: dict[str, list] = {}
        for _row in _all_data:
            _bnm = _row.get("building_nm", "기타")
            _by_b.setdefault(_bnm, []).append(_row)

        _lines = ["공용공간 목록입니다.\n"]
        for _bnm, _rows in _by_b.items():
            _lines.append(f"**{_bnm}**")
            for _r in _rows:
                _opt = _OPT_MAP.get(str(_r.get("space_options", "")).lower(), _r.get("space_options", ""))
                _lines.append(
                    f"- {_r.get('space_nm')} ({_r.get('space_floor')}층, "
                    f"수용 {_r.get('space_capacity')}명{', ' + _opt if _opt else ''})"
                )
        _lines.append("\n예약은 입주자 계약 후 이용 가능합니다.")
        return AiResponse(
            answer="\n".join(_lines),
            confidence=0.95,
            metadata={"action_buttons": [{"label": "방 둘러보기", "url": "/rooms", "icon": "🏠"}]},
        )
    _building_id = _s1_data[0].get("building_id")
    _building_nm = _s1_data[0].get("building_nm", "")

    _s2 = execute_tool("query_database", {
        "sql": f"SELECT cs.space_id, cs.space_nm, cs.space_capacity, cs.space_floor, cs.space_options FROM common_space cs WHERE cs.building_id={_building_id}",
        "description": "공용공간 목록 조회"
    }, user_id)
    _s2_data = (_s2 or {}).get("data") or []
    logger.info("[ToolOrchestrator] _force_space_query building=%s spaces=%d건", _building_nm, len(_s2_data))
    if not _s2_data:
        return AiResponse(answer=f"{_building_nm} 건물에 등록된 공용공간이 없습니다.", confidence=0.90)

    def _norm_text(_v: str) -> str:
        return _re2.sub(r"\s+", "", str(_v or "").lower()).strip()

    _prompt_norm = _norm_text(prompt)
    _prompt_lower = str(prompt or "").lower()

    # alias_registry에서 읽은 공간명/별칭 사용
    _dynamic_spaces = get_spaces() or []

    def _aliases_for_space(_space_row: dict) -> set[str]:
        _aliases: set[str] = set()
        _nm = str(_space_row.get("space_nm", "") or "")
        _opt = str(_space_row.get("space_options", "") or "").lower()
        if _nm:
            _aliases.add(_norm_text(_nm))
            for _tok in _re2.split(r"[\s/,_\-()]+", _nm):
                _tok_n = _norm_text(_tok)
                if len(_tok_n) >= 2:
                    _aliases.add(_tok_n)
        for _a in get_space_option_aliases(_opt):
            _aliases.add(_norm_text(_a))
        for _d in _dynamic_spaces:
            if _norm_text(_d.get("space_nm", "")) == _norm_text(_nm):
                for _a in (_d.get("aliases") or []):
                    _aliases.add(_norm_text(_a))
        _aliases.discard("")
        return _aliases

    # 프롬프트에 특정 공간명이 있으면 해당 공간만 필터링
    _matched_spaces = []
    _space_aliases_by_id = {}
    for _sp in _s2_data:
        _als = _aliases_for_space(_sp)
        _space_aliases_by_id[str(_sp.get("space_id"))] = _als
        if any((_a and _a in _prompt_norm) for _a in _als):
            _matched_spaces.append(_sp)

    # 2차: exact 미매칭 시 fuzzy 매칭(오타 대응)
    if not _matched_spaces:
        _GENERIC_TOKENS = {
            "공용공간",
            "공용공간명",
            "공간",
            "공간명",
            "시설",
            "시설명",
            "공용시설",
            "예약",
            "예약가능",
            "예약가능한",
            "시간",
            "시간대",
            "가능",
            "가능한",
            "언제",
            "조회",
            "추천",
            "내일",
            "오늘",
            "이번주",
            "다음주",
            "해당",
            "건물",
            "부탁",
            "해주세요",
            "해줘",
            "좀",
        }

        _prompt_tokens = []
        for _tok in _re2.split(r"[\s/,_\-\(\)\[\]\{\}\.\?!:;\"'`~]+", _prompt_lower):
            _n = _norm_text(_tok)
            if len(_n) < 2:
                continue
            if _n in _GENERIC_TOKENS:
                continue
            _prompt_tokens.append(_n)

        _space_scores: dict[str, int] = {}
        _space_hit: dict[str, tuple[str, str]] = {}
        for _sp in _s2_data:
            _sid = str(_sp.get("space_id"))
            _best_score = 0
            _best_pair: tuple[str, str] | None = None
            for _tok in _prompt_tokens:
                for _alias in _space_aliases_by_id.get(_sid, set()):
                    if len(_alias) < 2:
                        continue
                    _score = int(_difflib.SequenceMatcher(None, _tok, _alias).ratio() * 100)
                    if _score > _best_score:
                        _best_score = _score
                        _best_pair = (_tok, _alias)
            if _best_score > 0 and _best_pair:
                _space_scores[_sid] = _best_score
                _space_hit[_sid] = _best_pair

        if _space_scores:
            _ranked = sorted(
                _s2_data,
                key=lambda _sp: _space_scores.get(str(_sp.get("space_id")), 0),
                reverse=True,
            )
            _top = _ranked[0]
            _top_sid = str(_top.get("space_id"))
            _top_score = _space_scores.get(_top_sid, 0)
            _second_score = (
                _space_scores.get(str(_ranked[1].get("space_id")), 0)
                if len(_ranked) > 1
                else 0
            )

            # 실무 기준: 84 이상이면 채택, 단 2순위와 4점 이내면 모호로 재질문
            if _top_score >= 84 and (_second_score == 0 or (_top_score - _second_score) >= 4):
                _matched_spaces = [_top]
                _tok, _alias = _space_hit.get(_top_sid, ("", ""))
                logger.info(
                    "[_force_space_query] fuzzy 매칭 채택 building=%s space=%s score=%d token=%s alias=%s",
                    _building_nm,
                    _top.get("space_nm", ""),
                    _top_score,
                    _tok,
                    _alias,
                )
            elif _top_score >= 80:
                _cands = _ranked[:2]
                _cand_names = [str(_c.get("space_nm", "")) for _c in _cands if _c.get("space_nm")]
                _name_text = " / ".join(_cand_names) if _cand_names else "공간명"
                return AiResponse(
                    answer=(
                        f"요청하신 공간명을 정확히 특정하지 못했습니다. "
                        f"혹시 {_name_text} 중 어떤 공간을 말씀하셨나요?"
                    ),
                    confidence=0.92,
                )

    if _matched_spaces:
        logger.info(
            "[_force_space_query] 공간명 매칭 적용 building=%s matched=%d/%d prompt=%s",
            _building_nm,
            len(_matched_spaces),
            len(_s2_data),
            prompt,
        )
        _s2_data = _matched_spaces

    # 날짜 계산
    _target_dates = []  # 조회할 날짜 목록 (단일 또는 오늘+내일)
    _dm = _re2.search(r"(\d{4}-\d{2}-\d{2})", prompt)
    if _dm:
        _target_dates = [_dm.group(1)]
    else:
        _wmap = {"월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6}
        _found_weekday = False
        for _wd, _wn in _wmap.items():
            if _wd + "요일" in prompt or _wd + "날" in prompt:
                _today_d = _dt.date.today()
                _diff = (_wn - _today_d.weekday()) % 7 or 7
                _target_dates = [(_today_d + _dt.timedelta(days=_diff)).strftime("%Y-%m-%d")]
                _found_weekday = True
                break
        # 날짜/요일 미언급 + "추천", "예약 가능", "비는 시간", "언제" 포함 → 오늘+내일 자동 조회
        _availability_keywords = ["추천", "예약 가능", "비는", "언제", "가능한", "이용 가능", "빈 시간"]
        if not _found_weekday and any(kw in prompt for kw in _availability_keywords):
            _today_d = _dt.date.today()
            _target_dates = [
                _today_d.strftime("%Y-%m-%d"),
                (_today_d + _dt.timedelta(days=1)).strftime("%Y-%m-%d"),
            ]

    _OPT_MAP = {
        "fitness": "피트니스", "gym": "헬스장", "lounge": "라운지",
        "meeting": "회의실", "study": "스터디룸", "coworking": "코워킹",
        "library": "도서관", "rooftop": "루프탑", "cafe": "카페",
    }
    _lines = [f"{_building_nm} 건물의 공용공간 예약 현황입니다.\n"]
    for _sp in _s2_data:
        _sid  = _sp.get("space_id")
        _snm  = _sp.get("space_nm", "")
        _flr  = _sp.get("space_floor", "")
        _cap  = _sp.get("space_capacity", "")
        _raw_opt = _sp.get("space_options", "")
        _opt  = _OPT_MAP.get(str(_raw_opt).lower(), _raw_opt)
        _lines.append(f"**{_snm}** ({_flr}층, 수용인원 {_cap}명{', ' + _opt if _opt else ''})")
        if _target_dates:
            for _date in _target_dates:
                _s3 = execute_tool("query_database", {
                    "sql": f"SELECT sr.sr_start_at, sr.sr_end_at FROM space_reservations sr WHERE sr.space_id={_sid} AND DATE(sr.sr_start_at)='{_date}' AND sr.sr_st NOT IN('cancelled','ended')",
                    "description": f"{_snm} {_date} 예약현황"
                }, user_id)
                _s3_data = (_s3 or {}).get("data") or []
                if _s3_data:
                    _slots = ", ".join([
                        f"{str(r.get('sr_start_at',''))[11:16]}~{str(r.get('sr_end_at',''))[11:16]}"
                        for r in _s3_data
                    ])
                    _lines.append(f"  · {_date}: {_slots} 예약됨")
                else:
                    _lines.append(f"  · {_date}: 전일 이용 가능")
        _lines.append("")  # 공간 간 빈 줄

    return AiResponse(
        answer="\n".join(_lines),
        confidence=0.95,
        metadata={"action_buttons": [
            {"label": "🛋️ 바로 예약하기", "url": "/reservations/space/create", "icon": "📅"},
            {"label": "📋 내 예약 조회",  "url": "/reservations/space/list",   "icon": "📋"},
        ]},
    )


def _force_popular_goods_query(user_id: str) -> "AiResponse":
    """
    룸서비스 추천: Python이 직접 실행.
    Step1 - 내 구매 이력(집계)
    Step2 - admin SQL로 전체 인기 품목 (user_id 조건 없이)
    """
    logger.info("[_force_popular_goods_query] user_id=%s", user_id)

    # Step1: 내 구매 이력 집계
    my_result = execute_tool("query_my_data", {
        "sql": f"SELECT p.prod_nm, SUM(oi.order_quantity) as cnt FROM order_items oi JOIN product p ON oi.prod_id=p.prod_id JOIN orders o ON oi.order_id=o.order_id WHERE o.user_id='{user_id}' AND o.order_st='paid' GROUP BY p.prod_id, p.prod_nm ORDER BY cnt DESC LIMIT 10",
        "description": "내 구매 이력 집계"
    }, user_id)
    my_data = (my_result or {}).get("data") or []

    # Step2: 전체 인기 품목 (query_database — user_id 조건 없이 전체 집계)
    # userId를 넘겨서 로그인된 사용자 요청임을 보장 (외부 비로그인 호출 차단)
    pop_result = execute_tool("query_database", {
        "sql": "SELECT p.prod_nm, SUM(oi.order_quantity) as total_qty FROM order_items oi JOIN product p ON oi.prod_id=p.prod_id JOIN orders o ON oi.order_id=o.order_id WHERE o.order_st='paid' GROUP BY p.prod_id, p.prod_nm ORDER BY total_qty DESC LIMIT 10",
        "description": "전체 인기 룸서비스 품목 집계"
    }, user_id)
    pop_data = (pop_result or {}).get("data") or []

    logger.info("[_force_popular_goods_query] my_data=%d popular=%d", len(my_data), len(pop_data))

    if not my_data and not pop_data:
        return AiResponse(
            answer="아직 판매 데이터가 없습니다. 품목 목록은 아래에서 확인하세요.",
            confidence=0.95,
            metadata={"action_buttons": [{"label": "🛒 룸서비스 바로가기", "url": "/me?tab=roomservice", "icon": "🛒"}]},
        )

    lines = []

    # 내 구매 이력이 있으면 먼저 표시
    if my_data:
        lines.append("**🛒 내 구매 이력 기반 추천**")
        for item in my_data[:5]:
            nm = item.get("prod_nm", "") or item.get("service_goods_nm", "")
            cnt = item.get("cnt", "") or item.get("total_qty", "")
            if nm:
                lines.append(f"- {nm} (내가 {cnt}회 구매)")

    # 전체 인기 품목은 항상 표시 (내 이력과 중복 제거)
    if pop_data:
        my_names = {(item.get("prod_nm", "") or item.get("service_goods_nm", "")).strip() for item in my_data}
        pop_filtered = [
            item for item in pop_data
            if (item.get("prod_nm", "") or item.get("service_goods_nm", "")).strip() not in my_names
        ]
        if pop_filtered:
            lines.append("\n**🔥 전체 인기 품목**")
            for item in pop_filtered[:5]:
                nm = item.get("prod_nm", "") or item.get("service_goods_nm", "")
                tc = item.get("total_qty", "") or item.get("total_cnt", "")
                if nm:
                    lines.append(f"- {nm} (전체 {tc}건 판매)")
        elif not my_data:
            # 중복 제거 후 아무것도 없으면 원본 그대로 표시
            lines.append("**🔥 전체 인기 품목**")
            for item in pop_data[:5]:
                nm = item.get("prod_nm", "") or item.get("service_goods_nm", "")
                tc = item.get("total_qty", "") or item.get("total_cnt", "")
                if nm:
                    lines.append(f"- {nm} (전체 {tc}건 판매)")

    if not lines:
        lines.append("현재 추천 데이터가 없습니다. 아래에서 전체 품목을 확인해 보세요.")

    answer = "\n".join(lines)
    return AiResponse(
        answer=answer,
        confidence=0.95,
        metadata={"action_buttons": [{"label": "🛒 룸서비스 바로가기", "url": "/me?tab=roomservice", "icon": "🛒"}]},
    )

import re as _re_rs

def _is_roomservice_recommend(prompt: str) -> bool:
    """
    룸서비스 추천 의도 감지 — 띄어쓰기 유무와 관계없이 매칭.
    예: "룸서비스 품목추천해줘", "품목추천", "살거추천", "물품추천", "뭐살까"
    """
    p = prompt.replace(" ", "")  # 공백 제거 후 비교
    patterns = [
        "룸서비스추천", "룸서비스품목추천", "룸서비스살거추천",
        "살거추천", "물품추천", "품목추천",
        "룸서비스살", "뭐살까", "뭐살지", "뭐가좋", "뭐좋",
        # 추가: "룸서비스 물품 추천", "뭐 사면 좋을까" 등 변형
        "룸서비스물품", "룸서비스뭐살", "어떤걸살", "어떤거살",
        "사면좋을", "살만한", "살게뭐", "추천품목", "추천물품",
    ]
    if any(kw in p for kw in patterns):
        return True
    # "물품"+"추천" / "품목"+"추천" 이 둘 다 있으면 중간에 다른 단어가 끼어도 매칭
    _two_word = [("물품", "추천"), ("품목", "추천"), ("살거", "추천"), ("룸서비스", "추천")]
    return any(a in p and b in p for a, b in _two_word)


def _is_community_list_query(prompt: str) -> bool:
    keywords = ["게시글", "글 보여", "목록", "리스트", "찾아줘", "검색"]
    return any(k in prompt for k in keywords)


def _is_rag_query(prompt: str) -> bool:
    # 납부/계약 "방법·절차·안내" 질문은 개인 DB 조회 아닌 RAG로 처리
    how_to_keywords = [
        "어떻게 납부", "납부 방법", "납부 절차", "납부 안내",
        "어떻게 계약", "계약 방법", "계약 절차",
        # ★ "계약 신청"은 RAG 아님 — 전용 플로우로 처리 (아래 _is_contract_apply 참조)
        "어떻게 예약", "예약 방법",
        "어떻게 신청", "신청 방법",
        "어떻게 해요", "어떻게 하나요", "어떻게 되나요",
        "어떤 식으로", "어떤식으로",
        # 입주/규정/정책 관련 직접 키워드
        "입주 규칙", "입주규칙", "입주 규정", "입주규정",
        "입주 안내", "입주 절차", "입주 방법",
        "이용 규칙", "이용규칙", "이용 규정", "이용규정",
        "이용약관", "이용 약관",
        "반려동물 규정", "반려동물 정책", "반려동물 허용",
        "주차 규정", "주차 정책", "주차 안내",
        "소음 규정", "분리수거", "쓰레기 버리",
        "택배 규정", "방문객 규정",
        "환불 정책", "환불 규정",
        "위약금", "계약 해지", "해지 방법",
        "계약 취소", "계약을 취소", "취소 방법", "취소하고 싶",
        "방 계약 취소", "방 계약 해지", "계약 취소하고 싶", "계약 해지하고 싶",
        "계약 끊고 싶", "계약 빠져나가", "계약 취소 방법", "계약 해지 방법",
        "계약 중도 해지", "중도 해지", "계약 해제",
        "계약 철회", "계약 파기",
        "보증금 반환", "보증금 환급",
        # ── 퇴실 관련 (퇴실 키워드가 오면 무조건 RAG) ──
        "퇴실", "퇴거", "이사 나가", "이사나가",
        "나가려면", "방 빼", "방 빼야", "방 내놓",
        "계약 끝나면", "계약 만료되면", "만료 후",
        # ── 기타 생활 규정 ──
        "흡연", "금연", "담배",
        "방문객 규정", "외부인",
        "청소 규정", "청소비",
        "에어컨 사용", "냉난방 사용",
        "공용시설 규정", "헬스장 이용", "라운지 이용",
        # ── 긴급/비상/누수는 민원 신고로 처리 (_is_complaint_report) → RAG 제거 ──
    ]
    return any(k in prompt for k in how_to_keywords)


def _is_complaint_report(prompt: str) -> bool:
    """
    구체적인 하자·불편사항을 직접 신고하는 의도 감지.
    → AI가 직접 접수하지 않고 민원 작성 페이지로 안내.
    """
    p = prompt.replace(" ", "")
    # 신고 동사 패턴
    report_verbs = [
        "신고할게", "신고하고싶어", "신고해줘", "신고할래",
        "접수할게", "접수해줘", "접수하고싶어",
        "민원넣을게", "민원신청할게", "불편신고",
    ]
    # 하자·결함 키워드 (단독으로도 신고 의도로 판단)
    defect_keywords = [
        "누수", "누전", "가스냄새", "가스새",
        "에어컨고장", "보일러고장", "수도고장", "온수안나",
        "엘리베이터고장", "엘리베이터안",
        "인터넷안돼", "와이파이안돼", "wifi안돼",
        "벌레", "바퀴벌레", "해충",
        "창문파손", "문고장", "자물쇠고장",
    ]
    # 동사 있으면 → 신고 의도
    if any(v in p for v in report_verbs):
        return True
    # 하자 키워드 단독 (원문 포함 검사)
    prompt_no_space = prompt.replace(" ", "")
    if any(k in prompt_no_space for k in defect_keywords):
        return True
    return False

def _is_contract_apply(prompt: str) -> bool:
    """
    '계약 신청', '방 계약하고 싶어' 등 신규 계약 신청 의도 감지.
    투어(방문/견학)·내 계약 조회와 구분.
    """
    apply_keywords = [
        "계약 신청", "계약신청", "계약하고 싶", "계약하고싶",
        "계약 하고 싶", "계약 해줘", "계약해줘", "계약 할게", "계약할게",
        "방 계약", "방계약", "입주 계약", "입주계약",
        "계약 진행", "계약진행", "계약 부탁", "계약부탁",
        "계약 넣어", "계약넣어", "계약 넣고 싶", "계약 해주세요",
    ]
    # 제외: 투어/방문 관련, 내 계약 조회
    exclude_keywords = [
        "투어", "방문", "견학", "내 계약", "내계약",
        "계약 확인", "계약 조회", "계약 정보", "계약 기간",
        "계약 만료", "계약 갱신", "계약 해지", "계약 취소",
        "계약 중도 해지", "계약 내역",
        "취소하고 싶", "해지하고 싶", "취소 방법", "해지 방법",
        "방 계약 취소", "방 계약 해지", "계약 끊고", "계약 파기",
    ]
    if any(ex in prompt for ex in exclude_keywords):
        return False
    return any(kw in prompt for kw in apply_keywords)


def _is_roomservice_order(prompt: str) -> bool:
    """
    '아메리카노 갖다 줘', '커피 주문해 줘' 같이 입주민이 룸서비스 상품을
    직접 주문하거나 배달 요청하는 메시지를 감지.
    재고 조회·추천·결제내역 조회는 제외(별도 처리).
    """
    # 명령·배달 동사 키워드
    _order_verbs = [
        "갖다 줘", "갖다줘", "가져다 줘", "가져다줘",
        "보내줘", "보내 줘", "배달해줘", "배달해 줘", "배달 해줘",
        "시켜줘", "시켜 줘", "주문해줘", "주문해 줘",
        "주문할게", "주문하고 싶어", "주문하고싶어",
        "한 잔 줘", "한잔 줘", "한잔줘", "한 잔줘",
        "한 개 줘", "한개 줘", "한개줘",
        "갖다드려", "가져다드려", "가져다 드려",
        "룸서비스 신청", "룸서비스 주문", "룸서비스 이용",
    ]
    # 룸서비스 상품 키워드 — DB에서 동적 로딩 (fallback: 기본 목록)
    _fallback_keywords = [
        "아메리카노", "americano", "라떼", "latte", "카페라떼",
        "커피", "coffee", "음료", "샌드위치", "sandwich",
        "물", "생수", "과자", "스낵", "간식",
        "청소", "세탁", "laundry", "room cleaning",
    ]
    _db_products = get_products()
    _product_keywords = (
        [p["prod_nm"].lower() for p in _db_products if p.get("prod_nm")]
        if _db_products else _fallback_keywords
    )
    prompt_lower = prompt.lower()

    # 주문 동사 + 상품 키워드가 함께 있으면 주문으로 판단
    has_verb = any(v in prompt for v in _order_verbs)
    has_product = any(p in prompt_lower for p in _product_keywords)

    if has_verb and has_product:
        return True

    # "내 방으로" / "방으로" 가 포함된 주문 명령
    if ("내 방" in prompt or "방으로" in prompt) and (has_verb or has_product):
        return True

    return False


def _run(prompt: str, history: list[dict], user_id: str | None, provider: str) -> AiResponse:
    client = _get_client(provider)
    if client is None:
        return AiResponse(answer="AI 서비스 설정이 필요합니다.", confidence=0.0)

    # ── 투어 시간 유효성 검사 (10:00/14:00/16:00 외 입력 시 Python이 선제 차단) ──
    # LLM이 규칙을 무시하고 버튼만 반환하는 것을 방지
    if _detect_ongoing_intent(history) == "tour":
        import re as _re_time
        _time_match = _re_time.search(r'(\d{1,2})\s*시', prompt)
        if _time_match:
            _hour = int(_time_match.group(1))
            if _hour not in (10, 14, 16):
                logger.info("[ToolOrchestrator] 투어 시간 유효성 실패 hour=%d → 재선택 유도", _hour)
                return AiResponse(
                    answer="투어 예약 가능 시간은 10:00, 14:00, 16:00 중 하나입니다. 어떤 시간을 선택하시겠어요?",
                    confidence=1.0,
                )

    # ── 룸서비스 주문 명령 선제 감지 (LLM 호출 전) ────────────────────────────
    # 입주민 계정 여부와 관계없이 "주문 명령"으로 판단되면 바로 페이지 이동 버튼 제공.
    # AI가 "준비해 드리겠습니다" 같은 오해 응답을 생성하는 것을 방지.
    if _is_roomservice_order(prompt):
        logger.info("[ToolOrchestrator] 룸서비스 주문 명령 감지 → 버튼 안내 반환")
        if user_id:
            answer = "룸서비스 주문은 아래 버튼에서 직접 하실 수 있어요. 앱에서 원하시는 상품을 선택해 주세요! 🛒"
        else:
            answer = "룸서비스를 이용하시려면 로그인이 필요합니다. 로그인 후 아래 버튼을 눌러 주세요."
        return AiResponse(
            answer=answer,
            confidence=1.0,
            metadata={"action_buttons": [{"label": "룸서비스 주문하기", "url": "/me?tab=roomservice", "icon": "🛒"}]},
        )

    # ── 민원 신고 의도 선제 감지 ────────────────────────────────────────────────
    # "누수 신고할게", "에어컨 고장" 등 → AI가 직접 접수하지 않고 민원 페이지로 안내
    if _is_complaint_report(prompt):
        logger.info("[ToolOrchestrator] 민원 신고 의도 감지 → 민원 작성 페이지 안내")
        # 내용 앞부분 추출 (최대 20자)
        _complaint_preview = prompt[:20].strip()
        if user_id:
            answer = f"'{_complaint_preview}' 불편을 겪고 계시는군요. AI는 민원을 직접 접수할 수 없습니다. 아래 버튼을 눌러 민원 작성 페이지에서 직접 접수해 주세요."
            buttons = [{"label": "민원 작성하기", "url": "/support/complain/write", "icon": "📣"}]
        else:
            answer = "민원 접수는 로그인 후 이용 가능합니다."
            buttons = [{"label": "로그인", "url": "/login", "icon": "🔐"}]
        return AiResponse(
            answer=answer,
            confidence=1.0,
            metadata={"action_buttons": buttons},
        )

    # ── 계약 신청 의도 선제 감지 ─────────────────────────────────────────────
    # "계약 신청해줘", "방 계약하고 싶어" 등은 투어 예약 플로우가 아닌
    # 계약 신청 페이지(/contracts/apply)로 안내한다.
    if _is_contract_apply(prompt):
        logger.info("[ToolOrchestrator] 계약 신청 의도 감지 → 방 목록 조회 후 버튼 안내")
        _contract_apply_mode = True
    elif _detect_ongoing_intent(history) == "contract_apply":
        logger.info("[ToolOrchestrator] 계약 신청 진행 중(history) → contract_apply_mode ON")
        _contract_apply_mode = True
    else:
        _contract_apply_mode = False

    # ── 계약 신청 모드: room_id 이미 확정됐으면 즉시 버튼 반환 ───────────────
    if _contract_apply_mode:
        import re as _re_ca
        _room_id_from_ctx = None
        # history + 현재 prompt 전체에서 room_id 추출
        for _msg in (list(history or []) + [{"role": "user", "content": prompt}]):
            _c = _msg.get("content", "")
            _rid = _re_ca.search(r"room_id[=:\s]+(\d+)", _c)
            if _rid:
                _room_id_from_ctx = int(_rid.group(1))

        if _room_id_from_ctx:
            return AiResponse(
                answer=(
                    f"{_room_id_from_ctx}호 계약 신청 페이지로 바로 이동하실 수 있습니다.\n"
                    "아래 버튼을 눌러 계약 정보를 입력해 주세요."
                ),
                confidence=1.0,
                metadata={"action_buttons": [
                    {"label": "계약 신청하기", "url": f"/contracts/apply?roomId={_room_id_from_ctx}", "icon": "📝"},
                ]},
            )

    # ── 투어 진행 중 + 방 번호 입력 → room_id 미리 조회 후 슬롯 직접 반환 ────
    if _detect_ongoing_intent(history) == "tour":
        import re as _re_tour
        _room_no_match = _re_tour.search(r"(\d{2,4})\s*호?$", prompt.strip())
        if _room_no_match:
            _room_no = _room_no_match.group(1)
            # 이전 대화에서 건물명 추출
            _tour_building = ""
            for _msg in reversed(history or []):
                _c = _msg.get("content", "")
                if "Uniplace" in _c or "유니플레이스" in _c:
                    import re as _re_bn
                    _bn_match = _re_bn.search(r"(Uniplace\s*\w+|유니플레이스\s*\w*)", _c)
                    if _bn_match:
                        _tour_building = _bn_match.group(1)
                        break
            # room_id 조회
            _room_sql = f"SELECT r.room_id FROM rooms r JOIN building b ON r.building_id=b.building_id WHERE r.room_no='{_room_no}' AND r.delete_yn='N'"
            if _tour_building:
                _tour_building_clean = _tour_building.replace("'", "")
                _room_sql += f" AND b.building_nm LIKE '%{_tour_building_clean}%'"
            _room_sql += " LIMIT 1"
            _room_result = execute_tool(
                tool_name="query_database",
                tool_args={"sql": _room_sql, "description": f"투어 방번호 {_room_no} room_id 조회"},
                user_id=user_id,
            )
            _room_rows = _room_result.get("data") or [] if _room_result.get("success") else []
            if _room_rows:
                _resolved_room_id = _room_rows[0].get("room_id")
                if _resolved_room_id:
                    # 슬롯 직접 조회
                    _slot_result = execute_tool(
                        tool_name="get_tour_available_slots",
                        tool_args={"room_id": _resolved_room_id},
                        user_id=user_id,
                    )
                    _slot_docs = format_tool_result("get_tour_available_slots", _slot_result)
                    _slot_text = "\n".join(_slot_docs) if _slot_docs else "슬롯 조회 결과 없음"
                    # LLM에 결과만 전달하여 자연어 답변 생성
                    _tour_messages = _build_messages(prompt, history, user_id)
                    _tour_messages[-1]["content"] = (
                        f"사용자가 {_room_no}호 투어를 원합니다.\n\n"
                        f"[투어 가능 시간 조회 결과]\n{_slot_text}\n\n"
                        "위 결과를 날짜별로 정리해서 안내하세요. "
                        "사용자가 날짜와 시간을 선택하면 투어 예약을 진행할 수 있도록 안내하세요. "
                        "JSON, 코드블록, __METADATA__ 등 태그를 절대 출력하지 마세요. 순수 한국어 텍스트로만 답변하세요."
                    )
                    _tour_resp, _ = _call_with_fallback(
                        client, provider,
                        {"groq": settings.groq_model, "openai": settings.openai_model, "gemini": settings.gemini_model}.get(provider, settings.groq_model),
                        dict(temperature=0.1, max_tokens=1024, messages=_tour_messages),
                    )
                    if _tour_resp:
                        _tour_answer = (_tour_resp.choices[0].message.content or "").strip()
                        _tour_answer = _clean_function_call_text(_tour_answer)
                        # __METADATA__ 및 유사 태그 제거 (LLM 오타 포함)
                        _tour_answer = __import__("re").sub(r"__META\w*__\{.*?\}", "", _tour_answer).strip()
                        if _tour_answer:
                            return AiResponse(
                                answer=_tour_answer,
                                confidence=0.95,
                                metadata={
                                    "recommend_type": "tour_reserve",
                                    "room_id": _resolved_room_id,
                                },
                            )
                    logger.warning("[ToolOrchestrator] 투어 슬롯 LLM 답변 생성 실패")

    primary_model = {
        "groq":   settings.groq_model,
        "openai": settings.openai_model,
        "gemini": settings.gemini_model,
    }.get(provider, settings.groq_model)
    _today_prompt = _SYSTEM_PROMPT_TEMPLATE.format(
        today=__import__("datetime").date.today().strftime("%Y-%m-%d"),
        DB_SCHEMA=DB_SCHEMA
    )
    # ── 동적 alias 섹션 주입 (건물/공용공간/상품 목록) ───────────────────────
    _alias_section = build_system_prompt_section()
    if _alias_section:
        _today_prompt += _alias_section
    # ── 계약 신청 모드: 전용 지시 주입 ───────────────────────────────────────
    if _contract_apply_mode:
        _today_prompt += """

[계약 신청 플로우] ★ 이 섹션은 최우선 적용. 아래 흐름만 따를 것. 투어 예약 플로우 절대 사용 금지.

사용자가 "계약 신청" / "방 계약" 등을 요청함. 아래 순서대로 진행:

[Step 1] 건물 선택
- 건물명이 없으면 질문: "어느 건물을 계약하시겠어요?"
- 건물 목록 요청 시 → query_database:
  SELECT building_id, building_nm, building_addr FROM building WHERE delete_yn='N' ORDER BY building_id

[Step 2] 방 선택 (건물 확정 후)
- 질문: "계약하실 방을 선택해 주세요. 해당 건물의 입주 가능한 방 목록을 조회해 드릴게요."
- ★ 반드시 위 [동적 데이터 목록]의 building_id 또는 DB명을 사용. 사용자 입력을 그대로 LIKE에 쓰면 0건이 나올 수 있음.
  → 가장 안전한 방법: WHERE b.building_id=N (동적 데이터 목록의 building_id 사용)
- query_database:
  SELECT r.room_id, r.room_no, r.floor, r.rent_price, r.deposit, r.manage_fee
  FROM rooms r JOIN building b ON r.building_id=b.building_id
  WHERE b.building_id=N AND r.room_st='available' AND r.delete_yn='N'
  ORDER BY r.room_no ASC LIMIT 50
- ★ 결과 0건이어도 "입주 가능한 방이 없습니다" 즉시 출력 금지.
  → room_st 조건 없이 재조회: SELECT r.room_id, r.room_no, r.floor, r.rent_price, r.room_st FROM rooms r WHERE r.building_id=N AND r.delete_yn='N' ORDER BY r.room_no ASC LIMIT 50
  → 그래도 0건이면 "현재 해당 건물에 등록된 방이 없습니다." 안내

[Step 3] 방 확정 후 → 즉시 계약 신청 버튼 안내
- ★ 날짜를 묻거나 방문 일정을 잡는 것 절대 금지 (투어 플로우 혼용 금지)
- ★ 방 번호가 확정되면 room_id를 조회하여 아래 버튼 제공:
  __BUTTONS__[{"label":"계약 신청하기","url":"/contracts/apply?roomId={room_id}","icon":"📝"}]
- 안내 문구 예시: "{건물명} {방번호}호 계약 신청 페이지로 이동하시겠어요? 아래 버튼을 눌러 계약 정보(임대인 정보, 계약 기간 등)를 입력해 주세요."
"""
    messages      = _build_messages(prompt, history, user_id, _today_prompt)
    tools         = _to_openai_tools(TOOL_DEFINITIONS)

    # ── Step 1: tool 선택 (429 시 fallback 자동 전환) ──────────────────────────
    # DB 조회가 필요한 키워드면 tool 실행 강제 (hallucination 방지)
    _db_required_keywords = [
        "공용공간", "공용 공간", "헬스", "라운지", "회의실", "스터디", "피트니스",
        "예약", "계약", "납부", "월세", "관리비", "민원", "공지", "FAQ",
        "건물", "방", "룸", "리뷰", "투어",
        # RAG 트리거 키워드 (정책/규정/안내 관련)
        "규정", "정책", "절차", "안내", "이용약관", "반려동물", "주차", "시설",
        "환불", "해지", "연장", "갱신", "보증금", "위약금", "소음", "분리수거",
        "택배", "방문객", "세탁", "청소", "인터넷", "wifi", "에어컨", "냉난방",
        # 커뮤니티/게시판 검색 키워드 — 누락 시 LLM이 tool 없이 응답하여 DB 조회 불가
        "게시글", "게시판", "커뮤니티", "글 보여", "글 찾아", "글 검색",
        "인기 글", "인기글", "좋아요 많은", "댓글 많은", "조회수 많은", "많이 읽힌",
        "최신 글", "최근 글", "공지사항", "공지 알려", "최근 공지",
        # 계약만료 방추천
        "만료 전 방", "계약만료 전", "재계약할 방", "갱신할 방", "이사할 방",
    ] + get_space_keywords()  # 동적 공용공간 키워드 추가
    _needs_tool = any(kw in prompt for kw in _db_required_keywords)

    # 후속 메시지 감지 — "120호", "다음주 월요일" 등 키워드 없는 대화 맥락 처리
    # history에 투어/예약/공용공간 진행 중인 흐름이 있으면 tool 강제 실행
    if not _needs_tool and history:
        _ongoing = _detect_ongoing_intent(history)
        if _ongoing:
            _needs_tool = True
        else:
            # 직전 assistant 메시지에 날짜·호수 요청이 있으면 tool 필요
            _last_msgs = [m.get("content", "") for m in history[-4:] if m.get("role") == "assistant"]
            _followup_signals = [
                "날짜를 알려주세요", "희망 날짜", "방 번호", "호수를 알려", "어느 건물",
                "방을 선택", "원하시는 방", "날짜 선택", "예약 가능한 시간",
                "계약하실 방", "건물을 계약", "방 목록을 조회", "입주 가능한 방",
                "호실을 선택", "어느 호수", "원하시는 호실", "호실을 알려",
                "몇 호를 보시겠", "방을 선택하시겠", "방 번호를 말씀",
                "어느 건물을 방문", "어떤 방을 보고 싶", "어떤 날짜와 시간",
            ]
            if any(sig in msg for msg in _last_msgs for sig in _followup_signals):
                _needs_tool = True
    
    if _is_rag_query(prompt):
        _tool_choice = "required"
        forced_tool = "rag_search"
    else:
        _tool_choice = "required" if _needs_tool else "auto"
        forced_tool = None
        
    rag_context = []
    
    if forced_tool == "rag_search":
        _tool_choice = "none"
        logger.info("[ToolOrchestrator] RAG 강제 실행")

        rag_result = execute_rag_search(prompt)
        rag_context = rag_result.get("results", [])

        # RAG 결과가 비어있으면 (임베딩 실패, Milvus 미연결 등)
        # → LLM이 rag_search tool을 직접 호출하거나 자체 답변하도록 tool_choice 복원
        if not rag_context:
            logger.warning("[ToolOrchestrator] RAG 결과 없음 → tool_choice=auto 복원 (LLM 자체 판단)")
            _tool_choice = "auto"
            forced_tool = None

    if rag_context:
        texts = []

        for item in rag_context[:5]:
            if isinstance(item, dict):
                texts.append(item.get("text", "") or item.get("content", ""))
            else:
                texts.append(str(item))

        context_text = "\n\n".join(texts)

        messages.append({
            "role": "system",
            "content": (
                "⚠️ [UNI PLACE 내부 문서 — 반드시 이 내용만 사용하여 답변하세요]\n\n"
                f"{context_text}\n\n"
                "★ 위 내용을 근거로 UNI PLACE 서비스에 맞게 한국어로 답변하세요. "
                "위 내용에 없는 정보(통신사, 금융, 부동산 등 외부 계약)는 절대 언급하지 마세요."
            )
        })
    
    logger.info("[ToolOrchestrator] tool_choice=%s (needs_tool=%s)", _tool_choice, _needs_tool)

    # RAG 모드(_tool_choice=none)일 때는 tools 파라미터 자체를 제거
    # tools가 있으면 LLM이 tool call을 시도하려다 혼란스러워함
    _llm_kwargs = dict(temperature=0.0, max_tokens=1024, messages=messages)
    if _tool_choice != "none":
        _llm_kwargs["tools"] = tools
        _llm_kwargs["tool_choice"] = _tool_choice

    resp1, used_model = _call_with_fallback(
        client, provider, primary_model,
        _llm_kwargs,
    )
    if resp1 is None:
        return AiResponse(answer="AI 서비스에 일시적인 문제가 있습니다.", confidence=0.0)

    choice = resp1.choices[0]
    raw_content = (choice.message.content or "").strip()

    # ★ 일부 모델이 tool_calls 대신 텍스트에 tool call 형식을 섞어 반환하는 경우 감지
    # 단, 실제 tool_calls가 있으면 정상이므로 스킵
    # 지원 패턴:
    #   - <function=...> / <function_calls> / <function>  (Claude/Anthropic 스타일)
    #   - {"tool_code": "print(default_api.xxx(...))"} / print(default_api. (Gemini 스타일)
    _has_real_tool_calls = bool(choice.message.tool_calls)
    if not _has_real_tool_calls and _has_bad_tool_patterns(raw_content):
        logger.warning("[ToolOrchestrator] 모델 %s 가 tool call을 텍스트로 반환 → "
                       "같은 모델로 1회 재시도.", used_model)
        # 같은 모델 + 다른 API 키로 1회 재시도 (다른 모델로 넘기지 않음)
        _resp_retry, _used_retry = _call_with_fallback(
            client, provider, used_model, _llm_kwargs,
        )
        if _resp_retry is not None:
            _choice_retry = _resp_retry.choices[0]
            _raw_retry = (_choice_retry.message.content or "").strip()
            _still_bad = _has_bad_tool_patterns(_raw_retry)
            if not _still_bad:
                resp1 = _resp_retry
                used_model = _used_retry
                choice = _choice_retry
                raw_content = _raw_retry
            else:
                # 재시도도 실패 → tool call 텍스트 정리 후 반환
                answer = _clean_function_call_text(raw_content)
                if not answer or _is_tool_call_json(answer):
                    answer = "죄송합니다, 잠시 후 다시 시도해주세요."
                return AiResponse(answer=answer, confidence=0.50)

    # LLM이 tool 없이 직접 답변 (finish_reason="stop")
    if choice.finish_reason == "stop":
        # 투어/사전방문 관련 키워드가 있으면 룸서비스 추천으로 처리하지 않음
        _tour_guard_keywords = ["투어", "사전방문", "방문 예약", "견학", "방 보러", "방 투어", "만료 전 방", "계약만료 전", "재계약", "갱신할 방", "이사할 방", "계약 끝나"]
        _is_tour_context = any(kw in prompt for kw in _tour_guard_keywords)
        if user_id and _is_roomservice_recommend(prompt) and not _is_tour_context:
            logger.warning("[ToolOrchestrator] stop + 룸서비스 추천 → _force_popular_goods_query")
            return _force_popular_goods_query(user_id)
        _space_keywords = get_space_keywords()
        if user_id and any(kw in prompt for kw in _space_keywords):
            logger.warning("[ToolOrchestrator] stop + 공용공간 키워드 → _force_space_query")
            return _force_space_query(user_id, prompt)
        logger.info("[ToolOrchestrator] 직접 답변 model=%s", used_model)
        clean_answer, buttons = _extract_buttons(raw_content)
        if not clean_answer and buttons:
            clean_answer = "아래 버튼을 이용해 주세요."
        elif not clean_answer:
            fallback_text = _clean_function_call_text(raw_content)
            if fallback_text and not _is_tool_call_json(fallback_text):
                clean_answer = fallback_text
            else:
                # 빈 응답 → 같은 모델로 1회 재시도
                logger.warning("[ToolOrchestrator] stop + 빈 응답 → 1회 재시도")
                _resp_retry, _ = _call_with_fallback(
                    client, provider, used_model, _llm_kwargs,
                )
                if _resp_retry and _resp_retry.choices:
                    _retry_choice = _resp_retry.choices[0]
                    _retry_content = (_retry_choice.message.content or "").strip()
                    # 재시도에서 tool_calls가 왔으면 tool 실행 경로로 전환
                    if _retry_choice.message.tool_calls:
                        choice = _retry_choice
                        raw_content = _retry_content
                        # stop 분기를 빠져나가서 tool_calls 처리로 이동
                    else:
                        _retry_clean, _retry_buttons = _extract_buttons(_retry_content)
                        clean_answer = _retry_clean or "죄송합니다, 답변을 생성하지 못했습니다. 다시 질문해 주세요."
                        buttons = _retry_buttons or buttons
                else:
                    clean_answer = "죄송합니다, 답변을 생성하지 못했습니다. 다시 질문해 주세요."
        if clean_answer:
            direct_meta = {"action_buttons": buttons} if buttons else {}
            return AiResponse(answer=clean_answer, confidence=0.90, metadata=direct_meta)

    tool_calls = choice.message.tool_calls or []
    logger.info("[ToolOrchestrator] finish_reason=%s tool_calls_count=%d",
                choice.finish_reason, len(tool_calls))

    if not tool_calls:
        # 투어/사전방문 관련 키워드가 있으면 룸서비스 추천으로 처리하지 않음
        _tour_guard_keywords = ["투어", "사전방문", "방문 예약", "견학", "방 보러", "방 투어", "만료 전 방", "계약만료 전", "재계약", "갱신할 방", "이사할 방", "계약 끝나"]
        _is_tour_context = any(kw in prompt for kw in _tour_guard_keywords)
        if user_id and _is_roomservice_recommend(prompt) and not _is_tour_context:
            logger.warning("[ToolOrchestrator] tool_calls 없음 + 룸서비스 추천 → _force_popular_goods_query")
            return _force_popular_goods_query(user_id)
        _space_keywords = get_space_keywords()
        if user_id and any(kw in prompt for kw in _space_keywords):
            logger.warning("[ToolOrchestrator] tool_calls 비어있음 + 공용공간 키워드 → 강제 DB 조회")
            return _force_space_query(user_id, prompt)
        cleaned = _clean_function_call_text(raw_content)
        if not cleaned or _is_tool_call_json(cleaned):
            cleaned = "죄송합니다, 답변을 생성하지 못했습니다. 다시 질문해 주세요."
        clean_answer, buttons = _extract_buttons(cleaned)
        if not clean_answer and buttons:
            clean_answer = "아래 버튼을 이용해 주세요."
        elif not clean_answer:
            clean_answer = "죄송합니다, 답변을 생성하지 못했습니다. 다시 질문해 주세요."
        no_tc_meta = {"action_buttons": buttons} if buttons else {}
        return AiResponse(answer=clean_answer, confidence=0.80, metadata=no_tc_meta)

    # ── Step 2: tool 실행 ──────────────────────────────────────────────────────
    all_context: list[str] = []
    tool_result_msgs       = []
    _actual_space_list     = []  # Step2 common_space 실제 조회 결과 저장

    for tc in tool_calls:
        tool_name = tc.function.name
        try:
            tool_args = json.loads(tc.function.arguments or "{}")
        except json.JSONDecodeError:
            tool_args = {}

        logger.info("[ToolOrchestrator] Step2 tool=%s desc=%s",
                    tool_name, tool_args.get("description", tool_args.get("sql", ""))[:100])

        # ── RAG 검색 — Python 내부 처리 (Spring 호출 없음) ───────────────────
        if tool_name == "rag_search":
            rag_result = execute_rag_search(tool_args.get("query", ""))
            result = {"success": True, "data": rag_result.get("results", []), "rag": True}
            if not rag_result.get("found"):
                result["message"] = "관련 문서를 찾지 못했습니다."

        elif tool_name in AUTH_REQUIRED_TOOLS and not user_id:
            # 비로그인 → 즉시 명시적 응답 반환 (LLM에 넘기지 않음)
            logger.warning("[ToolOrchestrator] %s 호출됐으나 user_id=None → 로그인 안내", tool_name)
            return AiResponse(
                answer="로그인 후 이용 가능한 기능입니다. 로그인하시면 계약 정보, 공용공간 예약 등 개인화된 서비스를 이용하실 수 있습니다.",
                confidence=0.95,
                metadata={"action_buttons": [{"label": "로그인하기", "url": "/login", "icon": "🔐"}]},
            )
        else:
            if tool_name == "query_my_data" and user_id:
                sql = tool_args.get("sql", "")
                tool_args["sql"] = sql.replace("{user_id}", user_id)
            # room_options 옵션 키워드 양방향 정규화 (한글↔영문 모두 검색)
            if "sql" in tool_args:
                tool_args["sql"] = _normalize_options_in_sql(tool_args["sql"])
                tool_args["sql"] = _normalize_prod_nm_in_sql(tool_args["sql"])
            result = execute_tool(tool_name, tool_args, user_id)

        # ★ Step2 결과 상세 로그 — 실패 원인 파악용
        if not result.get("success"):
            logger.error("[ToolOrchestrator] Step2 FAILED tool=%s error=%s",
                         tool_name, result.get("error"))
            # AUTH_REQUIRED: 로그인은 됐으나 권한 없음 (서버측 거부)
            if result.get("error") == "AUTH_REQUIRED":
                return AiResponse(
                    answer="해당 정보를 조회할 권한이 없습니다. 로그인 상태를 확인해 주세요.",
                    confidence=0.95,
                    metadata={"action_buttons": [{"label": "로그인하기", "url": "/login", "icon": "🔐"}]},
                )
            # DB 오류 시 LLM이 재시도 JSON을 출력하지 않도록 명시적 실패 메시지 주입
            result = {
                "success": False,
                "data": [],
                "error": "데이터베이스 조회 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
                "_db_error": True,
            }
        else:
            logger.info("[ToolOrchestrator] Step2 OK tool=%s rows=%d",
                        tool_name, len(result.get("data") or []))
            # query_my_data 결과 로그
            if tool_name == "query_my_data":
                logger.info("[ToolOrchestrator] query_my_data rows=%d user_id=%s",
                            len(result.get("data") or []), user_id)
                # 룸서비스 추천 요청 → 이력 있든 없든 Python이 직접 처리 (LLM 요약 방지)
                _rs_sql = str(tool_args.get("sql", "")).lower()
                _is_rs_sql = ("order_items" in _rs_sql or "product" in _rs_sql or "payment" in _rs_sql or "service_goods" in _rs_sql)
                logger.info("[ToolOrchestrator] rs_check: is_rs_sql=%s rows=%d sql_preview=%s",
                            _is_rs_sql, len(result.get("data") or []), _rs_sql[:80])
                if (_is_rs_sql and _is_roomservice_recommend(prompt)):
                    logger.info("[ToolOrchestrator] 룸서비스 추천 → _force_popular_goods_query 즉시 반환")
                    return _force_popular_goods_query(user_id)

        context_docs = format_tool_result(tool_name, result)

        # ★ common_space 조회 결과 저장 (hallucination 방지용)
        _sql_str = str(tool_args.get("sql", ""))
        if (tool_name == "query_database"
                and "common_space" in _sql_str
                and "space_reservations" not in _sql_str
                and result.get("success")
                and result.get("data")):
            _actual_space_list = result["data"]
            logger.info("[ToolOrchestrator] common_space 실제 조회 결과 저장: %d건", len(_actual_space_list))

        # ★ space_reservations 조회 결과가 비어있으면 "예약 없음" 명시 주입
        # → LLM이 임의 시간대를 hallucination하는 것 방지
        if (tool_name == "query_database"
                and result.get("success")
                and not (result.get("data") or [])
                and "space_reservations" in str(tool_args.get("sql", ""))):
            explicit_msg = "tool 조회 결과: rows=0. 이 날짜에 예약된 시간대가 전혀 없습니다. 반드시 '전일 이용 가능'으로만 답할 것. 어떤 시간대도 임의로 생성하지 말 것."
            context_docs = [explicit_msg]
            logger.info("[ToolOrchestrator] space_reservations rows=0 → 전일이용가능 명시 주입")

        # ★ room_reservation 조회 결과가 비어있으면 "예약 없음" 명시 주입
        # → LLM이 임의 투어 시간대(10:00, 14:00, 16:00 등)를 hallucination하는 것 방지
        if (tool_name == "query_database"
                and result.get("success")
                and not (result.get("data") or [])
                and "room_reservation" in str(tool_args.get("sql", ""))):
            explicit_msg = "tool 조회 결과: rows=0. 이 날짜에 투어 예약된 시간대가 전혀 없습니다. '해당 날짜 전일 방문 가능'으로만 답할 것. 10시/14시/16시 등 임의 시간대를 절대로 생성하지 말 것."
            context_docs = [explicit_msg]
            logger.info("[ToolOrchestrator] room_reservation rows=0 → 전일방문가능 명시 주입")

        all_context.extend(context_docs)
        tool_result_msgs.append({
            "tool_call_id": tc.id,
            "role":         "tool",
            "content":      "\n".join(context_docs),
        })

    # ── space_reservations 결과 검증: hallucination 방지 ─────────────────────────
    # tool 실행 중 space_reservations 조회가 있었다면 결과를 직접 context에 명시
    _sr_results = []
    for tc in tool_calls:
        try:
            _args = json.loads(tc.function.arguments or "{}")
        except Exception:
            _args = {}
        if tc.function.name == "query_database" and "space_reservations" in str(_args.get("sql", "")):
            _sr_results.append(_args)

    # ★ Step3 직전 강제 지시 주입 (공간목록 + 예약현황 hallucination 방지)
    # tool 결과에서 실제 조회된 공간 목록 추출
    _actual_spaces = []
    _has_sr_query = False
    _has_rr_query = False  # room_reservation 조회 여부
    for tc in tool_calls:
        try:
            _args = json.loads(tc.function.arguments or "{}")
        except Exception:
            _args = {}
        _sql = str(_args.get("sql", ""))
        if tc.function.name == "query_database" and "common_space" in _sql and "space_reservations" not in _sql:
            # Step2 결과에서 실제 공간 추출
            for _msg in tool_result_msgs:
                if _msg.get("tool_call_id") == tc.id:
                    _actual_spaces.append(_msg.get("content", ""))
        if tc.function.name == "query_database" and "space_reservations" in _sql:
            _has_sr_query = True
        if tc.function.name == "query_database" and "room_reservation" in _sql:
            _has_rr_query = True

    anti_hallucination_parts = []
    if _actual_spaces:
        anti_hallucination_parts.append(
            "⚠️ 공간 목록은 반드시 위 tool 결과에 있는 공간만 사용하세요. "
            "tool 결과에 없는 공간(라운지, 스터디룸 등)을 임의로 추가하는 것은 엄격히 금지입니다."
        )
    if _has_sr_query:
        anti_hallucination_parts.append(
            "⚠️ 예약 현황: rows=0인 공간은 반드시 '전일 이용 가능'으로만 표시하세요. "
            "임의의 시간대를 만들지 마세요. rows>0이면 실제 sr_start_at~sr_end_at만 표시하세요."
        )
    if _has_rr_query:
        anti_hallucination_parts.append(
            "⚠️ 투어 예약 현황: rows=0이면 반드시 '해당 날짜 전일 방문 가능'으로만 표시하세요. "
            "10시/14시/16시 등 임의의 투어 시간대를 절대 생성하지 마세요. "
            "rows>0이면 실제 tour_start_at~tour_end_at 값만 '예약됨'으로 표시하세요."
        )

    # 실제 공간 목록을 명시적으로 주입
    if _actual_space_list:
        space_names = [str(row.get("space_nm", row)) for row in _actual_space_list]
        anti_hallucination_parts.insert(0,
            f"⚠️ [실제 DB 공간 목록] 이 건물에는 다음 공간만 존재합니다: {', '.join(space_names)}. "
            f"이 목록에 없는 공간(라운지, 스터디룸, 회의실 등)은 절대로 답변에 포함하지 마세요. "
            f"총 {len(space_names)}개 공간만 안내하세요."
        )

    # ★ 핵심: common_space 조회가 없고 공용공간 키워드면 → Python이 직접 강제 실행
    _space_keywords = get_space_keywords()
    _had_space_query = any(
        tc.function.name == "query_database" and "common_space" in str(json.loads(tc.function.arguments or "{}").get("sql",""))
        for tc in tool_calls
    )
    _had_building_result = any("building_id" in c for c in all_context)

    if (not _had_space_query and _had_building_result
            and user_id and any(kw in prompt for kw in _space_keywords)):
        logger.warning("[ToolOrchestrator] common_space 조회 누락 → _force_space_query 강제 실행")
        return _force_space_query(user_id, prompt)

    if anti_hallucination_parts:
        logger.info("[ToolOrchestrator] hallucination 방지 context 주입: spaces=%s",
                    [r.get("space_nm") for r in _actual_space_list])
        tool_result_msgs.append({
            "role": "user",
            "content": " ".join(anti_hallucination_parts),
        })

    # ── Step 3: 최종 답변 생성 (같은 모델 사용, 429 시 다시 fallback) ─────────
    logger.info("[ToolOrchestrator] Step3 context_lines=%d model=%s", len(all_context), used_model)

    # 룸서비스 추천이고 인기 품목 데이터가 주입됐으면 추가 지시 메시지 삽입
    _has_popular = any("[전체 인기 품목 데이터" in c for c in all_context)
    if _is_roomservice_recommend(prompt) and all_context:
        tool_result_msgs.append({
            "role": "user",
            "content": (
                "위 조회 결과를 바탕으로 추천 품목을 반드시 목록(- 품목명) 형식으로 나열해주세요. "
                "'추천해드리겠습니다' 같은 말로만 끝내지 말고 실제 품목명을 출력하세요. "
                "답변 마지막에 __BUTTONS__[{\"label\":\"🛒 룸서비스 바로가기\",\"url\":\"/me?tab=roomservice\",\"icon\":\"🛒\"}] 를 반드시 포함하세요."
            )
        })

    final_messages = messages + [
        {
            "role":    "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id":   tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in tool_calls
            ],
        },
        *tool_result_msgs,
    ]

    resp3, used_model3 = _call_with_fallback(
        client, provider, used_model,   # Step1에서 성공한 모델부터 시작
        dict(temperature=0.1, max_tokens=4096, messages=final_messages),
    )

    if resp3 is None:
        answer = "죄송합니다, 일시적으로 답변을 생성하지 못했습니다. 다시 질문해 주세요."
    else:
        answer = (resp3.choices[0].message.content or "").strip()

    # ★ 최종 답변에 function call 텍스트가 섞인 경우 후처리
    answer = _clean_function_call_text(answer)

    # ★ 답변이 tool call JSON 배열 그 자체인 경우 → 재생성 요청
    if not answer or _is_tool_call_json(answer):
        logger.warning("[ToolOrchestrator] Step3 답변이 tool call JSON — 일반 답변 재생성")
        fallback_messages = _build_messages(prompt, history, user_id, _today_prompt)
        # tool 결과를 컨텍스트로 직접 주입해서 일반 답변 요청
        context_text = "\n".join(all_context[:10]) if all_context else "조회 결과 없음"
        # 룸서비스 추천 여부 판단
        _is_rs_rec = _is_roomservice_recommend(prompt)
        _extra_inst = ""
        if _is_rs_rec:
            _extra_inst = (
                "★ 위 [전체 인기 품목 데이터] 또는 구매 이력 데이터를 바탕으로 "
                "추천 품목을 반드시 목록으로 나열하세요. "
                "목록 없이 '추천해드리겠습니다' 같은 말로 끝내지 마세요. "
                "답변 마지막에 반드시 __BUTTONS__[{\"label\":\"🛒 룸서비스 바로가기\",\"url\":\"/me?tab=roomservice\",\"icon\":\"🛒\"}] 를 출력하세요."
            )
        fallback_messages[-1]["content"] = (
            f"{prompt}\n\n[참고 데이터]\n{context_text}\n\n"
            "위 데이터를 바탕으로 사용자에게 자연스러운 한국어로 답변하세요. "
            "JSON이나 코드 블록 없이 순수 텍스트로만 답변하세요. "
            + _extra_inst
        )
        resp_fb, _ = _call_with_fallback(
            client, provider, used_model3,
            dict(temperature=0.1, max_tokens=4096, messages=fallback_messages),
        )
        if resp_fb:
            answer = (resp_fb.choices[0].message.content or "").strip()
            answer = _clean_function_call_text(answer)

    # 최종 답변이 여전히 JSON이면 한 번 더 정리
    if answer and _is_tool_call_json(answer):
        answer = _clean_function_call_text(answer)
    if not answer or _is_tool_call_json(answer):
        answer = "죄송합니다, 답변을 생성하지 못했습니다. 다시 질문해 주세요."

    logger.info("[ToolOrchestrator] Step3 raw_answer=%s", repr(answer[:300]))
    # __BUTTONS__ 없이 이모지 링크텍스트만 있는 경우 강제 정규화
    # 예: "🛒 룸서비스 바로가기" → __BUTTONS__[{"label":"룸서비스 바로가기","url":"/me?tab=roomservice","icon":"🛒"}]
    _EMOJI_BTN_MAP = [
        ("룸서비스 바로가기", "/me?tab=roomservice", "🛒"),
        ("결제 내역 보기", "/me?tab=roomservice", "💳"),
        ("내가 쓴 글 보기", "/me?tab=posts", "📝"),
        ("바로 예약하기", "/reservations/tour/create", "📅"),
        ("내 예약 조회", "/reservations/tour/list", "📋"),
        ("공지사항", "/support/notice", "📢"),
        ("민원 작성하기", "/support/complain/write", "📣"),
        ("1대1 문의하기", "/support/qna/write", "💬"),
        ("내 민원 목록", "/support/complain", "📋"),
        ("내 민원 보기", "/support/complain", "📋"),
        ("내 문의 목록", "/support/qna", "📋"),
        ("월세 납부하기", "/me?tab=myroom&sub=rent-payment", "💳"),
    ]
    if "__BUTTONS__" not in answer:
        _injected = []
        _clean = answer
        for _label, _url, _icon in _EMOJI_BTN_MAP:
            if _label in _clean:
                _injected.append(f'{{{{"label":"{_label}","url":"{_url}","icon":"{_icon}"}}}}')
                # 앞뒤 이모지/공백 포함해서 제거
                _clean = _re.sub(
                    rf'[\U0001F000-\U0001FFFF\U00002600-\U000027BF]?\\s*{_re.escape(_label)}',
                    '', _clean
                )
        if _injected:
            answer = _clean.strip() + "\n__BUTTONS__[" + ",".join(_injected) + "]"
            logger.info("[ToolOrchestrator] 이모지 버튼 강제 정규화: %s", _injected)
    clean_answer, buttons = _extract_buttons(answer)
    # 버튼만 있고 텍스트 없는 경우 기본 안내 문구 생성
    if not clean_answer and buttons:
        clean_answer = "아래 버튼을 이용해 주세요."
    elif not clean_answer:
        clean_answer = "죄송합니다, 답변을 생성하지 못했습니다."
    resp_metadata = {"tools": [tc.function.name for tc in tool_calls], "model": used_model3}
    if buttons:
        resp_metadata["action_buttons"] = buttons

    # ── 투어 예약 신청 의도 감지 → recommend_type: tour_reserve 주입 ──────────
    # "방문신청해줘", "예약해줘", "신청해줘" 등에서 building_id를 대화 컨텍스트에서 추출해
    # 프론트에서 TourReservationCreate 모달을 자동으로 열 수 있도록 메타데이터 주입.
    _tour_apply_keywords = ["방문신청", "신청해줘", "예약해줘", "예약신청", "신청할게", "예약할게", "바로 예약"]
    if any(kw in prompt for kw in _tour_apply_keywords):
        # 대화 이력에서 building_id 추출 (query_database 결과 컨텍스트에서 찾기)
        _tour_building_id = None
        for _ctx in all_context:
            import re as _re_tour
            _bid_match = _re_tour.search(r"building_id[=:\s]+([0-9]+)", str(_ctx))
            if _bid_match:
                _tour_building_id = int(_bid_match.group(1))
                break
        # building_id를 못 찾으면 DB에서 건물명으로 조회 시도
        if not _tour_building_id:
            for _ctx in all_context:
                _bnm_match = _re_tour.search(r"Uniplace [A-Z]", str(_ctx))
                if _bnm_match:
                    _bnm = _bnm_match.group(0)
                    _bq = execute_tool("query_database", {
                        "sql": f"SELECT building_id FROM building WHERE building_nm LIKE '%{_bnm}%' AND delete_yn='N' LIMIT 1",
                        "description": "투어 건물 ID 조회"
                    }, None)
                    _bq_data = (_bq or {}).get("data") or []
                    if _bq_data:
                        _tour_building_id = _bq_data[0].get("building_id")
                    break
        # room_id도 컨텍스트에서 추출
        _tour_room_id = None
        import re as _re_tour2
        for _ctx in all_context:
            _rid_match = _re_tour2.search(r"room_id[=:\s]+([0-9]+)", str(_ctx))
            if _rid_match:
                _tour_room_id = int(_rid_match.group(1))
                break
        if _tour_building_id:
            resp_metadata["recommend_type"] = "tour_reserve"
            resp_metadata["building_id"] = _tour_building_id
            if _tour_room_id:
                resp_metadata["room_id"] = _tour_room_id
            logger.info("[ToolOrchestrator] tour_reserve 메타데이터 주입 building_id=%s room_id=%s",
                        _tour_building_id, _tour_room_id)
        # 버튼이 없으면 기본 투어 예약 버튼 추가
        if not buttons:
            resp_metadata["action_buttons"] = [
                {"label": "📅 바로 예약하기", "url": "/reservations/tour/create", "icon": "📅"},
                {"label": "📋 내 예약 조회", "url": "/reservations/tour/list", "icon": "📋"},
            ]

    return AiResponse(
        answer=clean_answer,
        confidence=0.93,
        metadata=resp_metadata,
    )


# ── Rate Limit Fallback ────────────────────────────────────────────────────────

def _call_with_fallback(client, provider: str, start_model: str, kwargs: dict):
    """
    LLM 호출. 429(Rate Limit) 발생 시 fallback 모델로 순서대로 재시도.
    Gemini는 429 시 다른 API 키로도 재시도.
    Returns: (completion_response | None, used_model_name)
    """
    # 시도할 모델 목록: 시작 모델 + (groq/gemini면 fallback 목록)
    if provider == "groq":
        candidates = _build_groq_candidates(start_model)
    elif provider == "gemini":
        candidates = _build_gemini_candidates(start_model)
    else:
        candidates = [start_model]

    # Gemini 키 목록 (429 시 다른 키로 재시도)
    _gemini_keys = _get_gemini_api_keys() if provider == "gemini" else []
    _tried_key_indices: set[int] = set()

    last_error = None
    for model in candidates:
        # Gemini: 현재 client의 키 포함 모든 키로 시도
        _key_attempts = list(range(len(_gemini_keys))) if _gemini_keys else [None]
        for _ki in _key_attempts:
            try:
                # 다른 키면 client 교체
                _cur_client = client
                if _ki is not None and _ki not in _tried_key_indices:
                    _tried_key_indices.add(_ki)
                    _cur_client = OpenAI(
                        api_key=_gemini_keys[_ki],
                        base_url=settings.gemini_base_url,
                        timeout=30.0,
                    )
                elif _ki is not None:
                    continue  # 이미 시도한 키 스킵

                logger.info("[ToolOrchestrator] LLM 호출 model=%s key_idx=%s", model, _ki)
                resp = time_model_call(_cur_client.chat.completions.create, model=model, **kwargs)
                if model != start_model:
                    logger.warning("[ToolOrchestrator] fallback 성공: %s → %s", start_model, model)
                return resp, model

            except RateLimitError as e:
                logger.warning("[ToolOrchestrator] 429 model=%s key_idx=%s → 다음 키/모델 시도", model, _ki)
                last_error = e
                _time.sleep(0.25)
                continue

            except Exception as e:
                err_str = str(e)
                err_l = err_str.lower()
                # 모델 지원 종료(400) 또는 rate limit 계열이면 다음 모델 시도
                if "decommissioned" in err_l or "model_not_found" in err_l or "400" in err_l:
                    logger.warning("[ToolOrchestrator] 모델 사용 불가 model=%s → 다음 모델 시도", model)
                    last_error = e
                    break  # 이 모델의 모든 키 시도 종료 → 다음 모델로
                _transient_tokens = [
                    "timeout", "timed out", "connection reset", "connection aborted",
                    "temporarily unavailable", "service unavailable", "overloaded",
                    "upstream", "bad gateway", "502", "503", "504", "429", "rate limit",
                ]
                if any(t in err_l for t in _transient_tokens):
                    logger.warning("[ToolOrchestrator] 일시 오류 model=%s → 재시도/다음 모델: %s", model, e)
                    last_error = e
                    _time.sleep(0.45)
                    continue
                logger.warning("[ToolOrchestrator] 오류 model=%s: %s", model, e)
                last_error = e
                return None, start_model  # 복구 불가 오류는 즉시 중단

    logger.error("[ToolOrchestrator] 모든 모델/키 실패: %s", last_error)
    return None, start_model


def _build_groq_candidates(primary: str) -> list[str]:
    """primary 모델 + GROQ_FALLBACK_MODELS 중 중복 제거한 순서 목록."""
    seen = set()
    result = []
    for m in [primary] + GROQ_FALLBACK_MODELS:
        if m not in seen:
            seen.add(m)
            result.append(m)
    return result


GEMINI_FALLBACK_MODELS = [
    "gemini-2.0-flash-lite",  # 경량 — RPM 높음
    "gemini-2.5-flash-lite",  # 실험적 fallback
    "gemini-2.5-flash",       # 실험적 fallback
]


def _build_gemini_candidates(primary: str) -> list[str]:
    seen = set()
    result = []
    for m in [primary] + GEMINI_FALLBACK_MODELS:
        if m not in seen:
            seen.add(m)
            result.append(m)
    return result


# ── 헬퍼 ──────────────────────────────────────────────────────────────────────


# Gemini API 키 라운드로빈 카운터
_gemini_key_index = 0

def _get_gemini_api_keys() -> list[str]:
    """설정된 Gemini API 키 목록 반환 (비어있는 키 제외)."""
    keys = [
        settings.gemini_api_key,
        settings.gemini_api_key_2,
        settings.gemini_api_key_3,
    ]
    return [k for k in keys if k and k.strip()]


def _get_client(provider: str):
    global _gemini_key_index
    if provider == "gemini":
        keys = _get_gemini_api_keys()
        if not keys:
            return None
        # 라운드로빈으로 키 선택
        key = keys[_gemini_key_index % len(keys)]
        _gemini_key_index = (_gemini_key_index + 1) % len(keys)
        return OpenAI(api_key=key,
                      base_url=settings.gemini_base_url, timeout=30.0)
    if provider == "groq":
        if not settings.groq_api_key:
            return None
        return OpenAI(api_key=settings.groq_api_key,
                      base_url=settings.groq_base_url, timeout=25.0)
    if provider == "openai":
        if not settings.openai_api_key:
            return None
        return OpenAI(api_key=settings.openai_api_key, timeout=30.0)
    return None


# 직전 사용자 메시지에서 진행 중인 의도를 감지하는 키워드 맵
_ONGOING_INTENT_KEYWORDS = {
    "contract_apply": ["계약 신청", "계약신청", "방 계약", "입주 계약", "계약하고 싶", "계약해줘"],
    "tour": ["투어 예약", "투어하고 싶", "투어 보고 싶", "방 투어", "tour reservation", "투어 신청",
             "사전방문", "사전 방문", "방문 예약", "방문하고 싶", "방문 신청", "견학"],
    "complain": ["민원 접수", "민원 신청", "불편 신고"],
    "space_reservation": ["공용 공간 예약", "공용시설 예약", "헬스장 예약", "회의실 예약"],
}

_ONGOING_INTENT_HINT = {
    "contract_apply": (
        "⚠️ 사용자는 현재 [계약 신청] 진행 중입니다. "
        "투어/방문 예약 플로우를 절대 사용하지 마세요. "
        "현재 메시지는 계약할 건물명 또는 방 번호입니다. "
        "건물·방이 확정되면 /contracts/apply?roomId={room_id} 버튼을 제공하세요. "
        "날짜나 방문 일정을 묻는 것 금지."
    ),
    "tour": (
        "⚠️ 사용자는 현재 [투어 예약] 진행 중입니다. "
        "현재 메시지는 방 번호 또는 시간 선택입니다. "
        "★ 사용자가 방 번호(예: '312호', '101')를 입력한 경우, room_id를 모르므로 반드시 아래 순서를 따르세요:\n"
        "  1단계: query_database로 room_id 조회 → "
        "SELECT r.room_id FROM rooms r JOIN building b ON r.building_id=b.building_id "
        "WHERE r.room_no='사용자가 말한 방번호' AND r.delete_yn='N' LIMIT 1\n"
        "  (이전 대화에서 건물명이 언급됐으면 WHERE 조건에 b.building_nm LIKE '%건물명%' 추가)\n"
        "  2단계: 조회된 room_id로 get_tour_available_slots(room_id=조회된ID) 호출\n"
        "★ room_id 없이 get_tour_available_slots를 호출하면 안 됩니다. 반드시 1단계를 먼저 수행하세요.\n"
        "투어 시간은 10:00/14:00/16:00 세 가지만 존재합니다. "
        "사용자가 10:00/14:00/16:00 외 다른 시간을 입력하면 '투어 예약 가능 시간은 10:00, 14:00, 16:00 중 하나입니다'라고 안내하고 재선택을 유도하세요. "
        "날짜를 먼저 묻지 말고 get_tour_available_slots 결과의 available=true 슬롯을 날짜별로 묶어 안내하세요."
    ),
    "complain": (
        "⚠️ 사용자는 현재 [민원 접수] 진행 중입니다. "
        "현재 메시지는 민원 내용입니다. classify_complain_priority 도구를 호출하세요."
    ),
    "space_reservation": (
        "⚠️ 사용자는 현재 [공용 공간 예약] 진행 중입니다. "
        "현재 메시지는 예약할 공간/시간 정보입니다. query_database로 공간 정보를 조회하세요."
    ),
}


def _detect_ongoing_intent(history: list[dict]) -> str | None:
    """
    직전 대화에서 진행 중인 의도 감지.
    - 사용자 메시지: 키워드 직접 매칭
    - assistant 메시지: 계약 신청 플로우 시그널 감지
      ("계약하실 방", "어느 건물을 계약", "계약 신청 페이지" 등)
    """
    recent = (history or [])[-6:]

    # ── 1) contract_apply: assistant가 계약 신청 안내를 했으면 ongoing ─────────
    _contract_assistant_signals = [
        "어느 건물을 계약",
        "계약하실 방",
        "계약 신청 페이지",
        "계약하시겠어요",
        "계약할 방",
        "계약 정보를 입력",
        "/contracts/apply",
    ]
    for msg in recent:
        if msg.get("role") == "assistant":
            content = msg.get("content", "")
            if any(sig in content for sig in _contract_assistant_signals):
                return "contract_apply"

    # ── 1.5) tour: assistant가 투어/사전방문 안내를 했으면 ongoing ─────────
    _tour_assistant_signals = [
        "어느 건물을 방문",
        "어떤 방을 보고 싶",
        "방 목록을 조회",
        "몇 호를 보시겠",
        "방을 선택하시겠",
        "방 번호를 말씀",
        "투어 가능 시간",
        "어떤 날짜와 시간",
    ]
    for msg in recent:
        if msg.get("role") == "assistant":
            content = msg.get("content", "")
            if any(sig in content for sig in _tour_assistant_signals):
                return "tour"

    # ── 2) 사용자 메시지 키워드 매칭 (기존 로직) ─────────────────────────────
    recent_user_msgs = [
        m.get("content", "") for m in recent
        if m.get("role") == "user"
    ]
    for intent_key, keywords in _ONGOING_INTENT_KEYWORDS.items():
        for msg in recent_user_msgs:
            if any(kw in msg for kw in keywords):
                return intent_key

    return None



# ── 옵션 키워드 양방향 정규화 ──────────────────────────────────────────────────
# DB에 한글로 저장되어 있으면 한글 패턴 → 영문 패턴도 같이 OR 검색
# DB에 영문으로 저장되어 있으면 영문 패턴 → 한글 패턴도 같이 OR 검색
# → 어느 쪽으로 저장되어 있어도 한글/영문 모두 검색되도록 SQL을 확장

_OPTION_ALIASES: list[tuple[list[str], str, str]] = [
    # (검색 키워드 목록,  한글 DB값,  영문 DB값)
    (["에어컨", "aircon", "air conditioner", "에어콘"],    "에어컨",      "aircon"),
    (["냉장고", "refrigerator", "fridge"],                 "냉장고",      "refrigerator"),
    (["세탁기", "washer", "washing machine"],              "세탁기",      "washer"),
    (["침대", "bed"],                                      "침대",        "bed"),
    (["책상", "desk"],                                     "책상",        "desk"),
    (["옷장", "wardrobe", "closet"],                       "옷장",        "wardrobe"),
    (["전자레인지", "microwave"],                           "전자레인지",   "microwave"),
    (["TV", "텔레비전", "television"],                     "TV",          "TV"),
    (["인덕션", "induction"],                              "인덕션",      "induction"),
    (["전기레인지", "electric range", "electric_range"],    "전기레인지",  "electric_range"),
    (["샤워기", "shower"],                                 "샤워기",      "shower"),
    (["욕조", "bathtub"],                                  "욕조",        "bathtub"),
]

def _normalize_options_in_sql(sql: str) -> str:
    """
    SQL 안의 room_options LIKE '%키워드%' 를
    room_options LIKE '%한글%' OR room_options LIKE '%영문%' 형태로 확장.
    이미 OR로 확장된 경우는 건드리지 않음.
    """
    import re as _re2
    if not sql or "room_options" not in sql.lower():
        return sql

    # LIKE '%키워드%' 패턴 치환 (작은따옴표 한정 - SQL 표준)
    pattern = _re2.compile(
        r"(room_options)\s+LIKE\s+'%([^%']+)%'",
        _re2.IGNORECASE
    )
    def _wrap(m2):
        col2 = m2.group(1)
        kw2  = m2.group(2).lower().strip()
        for keywords, kor, eng in _OPTION_ALIASES:
            if kw2 in [k.lower() for k in keywords]:
                if kor.lower() == eng.lower():
                    return m2.group(0)
                return f"({col2} LIKE '%{kor}%' OR {col2} LIKE '%{eng}%')"
        return m2.group(0)
    return pattern.sub(_wrap, sql)


# 상품명(prod_nm) 한글↔영문 양방향 매핑
# _PROD_NAME_ALIASES → alias_registry.PROD_NAME_ALIASES 로 이전


def _normalize_prod_nm_in_sql(sql: str) -> str:
    """
    SQL 안의 prod_nm LIKE '%키워드%' 를
    (prod_nm LIKE '%한글%' OR prod_nm LIKE '%영문%') 형태로 확장.
    하드코딩 목록(_PROD_NAME_ALIASES) + DB 동적 목록(get_dynamic_prod_aliases) 합산 적용.
    """
    import re as _re3
    if not sql or "prod_nm" not in sql.lower():
        return sql

    # 하드코딩 + 동적 목록 합산
    combined = _PROD_NAME_ALIASES + get_dynamic_prod_aliases()

    # p.prod_nm 또는 prod_nm 전체를 매칭 (테이블 alias p. 포함)
    pattern = _re3.compile(
        r"(?:[a-z_]+\.)?prod_nm\s+LIKE\s+'%([^%']+)%'",
        _re3.IGNORECASE,
    )
    def _wrap2(m2):
        raw_kw = m2.group(1).strip()  # 원본 키워드
        kw2 = raw_kw.replace(" ", "").lower()  # 공백 제거 후 비교
        for keywords, kor, eng in combined:
            if kw2 in [k.replace(" ", "").lower() for k in keywords]:
                if kor.lower() == eng.lower():
                    clean_kor = kor.replace(" ", "")
                    if clean_kor != kor:
                        return f"(p.prod_nm LIKE '%{kor}%' OR p.prod_nm LIKE '%{clean_kor}%')"
                    return f"p.prod_nm LIKE '%{kor}%'"
                return f"(p.prod_nm LIKE '%{kor}%' OR p.prod_nm LIKE '%{eng}%')"
        # alias 없는 경우 — 공백 제거 버전도 OR 포함
        clean_kw = raw_kw.replace(" ", "")
        if clean_kw != raw_kw:
            return f"(p.prod_nm LIKE '%{raw_kw}%' OR p.prod_nm LIKE '%{clean_kw}%')"
        return f"p.prod_nm LIKE '%{raw_kw}%'"
    return pattern.sub(_wrap2, sql)

def _build_messages(prompt: str, history: list[dict], user_id: str | None, system_prompt: str | None = None) -> list[dict]:
    system = system_prompt or _SYSTEM_PROMPT_TEMPLATE.format(today=__import__("datetime").date.today().strftime("%Y-%m-%d"), DB_SCHEMA=DB_SCHEMA)
    if user_id:
        system += f"\n\n[현재 로그인 사용자 ID: {user_id}]"
        system += "\n★ " + "/".join(get_space_keywords()[:8]) + " 언급 즉시 → query_my_data(계약 빌딩 조회) → query_database(공간 목록) 순서로 실행. 되묻기 금지."
        system += "\n★ 납부금액/내 계약/내 예약 요청 시 반드시 query_my_data 먼저 실행"
    else:
        system += "\n\n[현재 비로그인 상태]"
        system += "\n★ query_my_data 절대 사용 금지. '내 계약/내 예약/내 결제' 등 1인칭 개인 정보 요청 시 '로그인 후 이용 가능합니다' 안내."
        system += "\n★ '월세는 얼마예요/월세 범위/관리비' 등 일반 월세 문의는 query_database로 건물별 월세 범위(MIN/MAX rent_price)를 조회해 안내할 것. 로그인 안내만 하고 끝내는 것 금지."

    # 진행 중인 의도 감지 → 시스템 프롬프트에 힌트 주입
    ongoing = _detect_ongoing_intent(history)
    if ongoing and ongoing in _ONGOING_INTENT_HINT:
        system += f"\n\n{_ONGOING_INTENT_HINT[ongoing]}"

    messages = [{"role": "system", "content": system}]
    for msg in (history or [])[-8:]:
        role    = msg.get("role", "")
        content = (msg.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": prompt})
    return messages


def _to_openai_tools(tool_defs: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name":        t["name"],
                "description": t["description"],
                "parameters":  t["parameters"],
            },
        }
        for t in tool_defs
    ]


import re as _re
