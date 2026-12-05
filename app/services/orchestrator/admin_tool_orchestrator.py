# app/services/orchestrator/admin_tool_orchestrator.py
"""
어드민 전용 AI Tool Calling Orchestrator.

[일반 챗봇과의 차이]
- 관리자 데이터 범위의 운영 기록 조회 가능
- 어드민 전용 분석 도구: admin_stats
- 웹 검색 도구: web_search (Tavily — 무료 1000회/월)
- RAG 검색 도구: rag_search (Milvus)
- 시스템 프롬프트: 운영/관리 맥락

[보안 전제]
- 이 오케스트레이터는 Spring /ai/chat/admin-chatbot 엔드포인트에서만 호출
- 해당 엔드포인트는 @PreAuthorize("hasRole('ADMIN')") 보호
- Python 서버는 내부망 전용이므로 인터넷 직접 노출 없음
"""
import json
import logging
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from app.config.settings import settings
from app.integrations.chat_model_client import (
    chat_model_session, complete_with_fallback, configured_chat_endpoint, model_failure_metadata,
)
from app.schemas.ai_request import AiRequest
from app.schemas.ai_response import AiResponse
from app.services.tools.db_schema import DB_SCHEMA
from app.services.tools.tool_definitions import tool_log_name
from app.services.tools.tool_executor import execute_tool
from app.services.tools.tool_result_formatter import format_tool_result
from app.services.rag.policy_document import PolicyLookup
from app.services.tools.web_search_tool import (
    WEB_SEARCH_TOOL_DEFINITION,
    execute_web_search,
    format_web_search_result,
)
from app.services.rag.policy_search import (
    answer_policy_tool, empty_policy_message, policy_metadata, policy_tool_context,
    policy_tool_query, retrieve_policy,
)
from app.services.orchestrator.alias_registry import (
    get_space_keywords,
    build_system_prompt_section,
    get_dynamic_prod_aliases,
    get_buildings,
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

# Milvus 기반 RAG 도구 정의
RAG_SEARCH_TOOL_DEFINITION = {
    "type": "function",
    "function": {
        "name": "rag_search",
        "description": (
            "UNI PLACE 내부 지식베이스(FAQ·규정·매뉴얼·공지사항 문서)에서 관련 내용을 검색합니다. "
            "계약 규정, 이용 약관, 서비스 안내, 주의사항 등 문서화된 정보를 찾을 때 사용하세요. "
            "실시간 DB 데이터가 필요하면 query_database를 사용하세요."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "검색할 질문 또는 키워드 (한국어 권장)",
                },
            },
            "required": ["query"],
        },
    },
}

def is_rag_available() -> bool:
    return bool(settings.milvus_uri and settings.milvus_collection)

from app.services.tools.nearby_property_tool import (
    NEARBY_PROPERTY_TOOL_DEFINITION,
    execute_nearby_property_search,
    format_nearby_property_result,
)

logger = logging.getLogger(__name__)

# ── 어드민 전용 Tool Definitions ───────────────────────────────────────────────

_BASE_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "query_database",
            "description": (
                "DB를 SQL로 조회합니다. 어드민은 모든 테이블 접근 가능. "
                "user_id 필터 없이 전체 데이터 조회 가능."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "실행할 SELECT SQL. 반드시 SELECT로 시작. LIMIT 50 포함."
                    },
                    "description": {
                        "type": "string",
                        "description": "이 쿼리가 무엇을 조회하는지 한 줄 설명"
                    }
                },
                "required": ["sql"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "admin_stats",
            "description": (
                "운영 통계를 조회합니다. "
                "period: today/week/month/all, "
                "metric: reservations/contracts/complaints/payments/occupancy/unpaid_charges"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "metric": {
                        "type": "string",
                        "enum": ["reservations", "contracts", "complaints", "payments", "occupancy", "unpaid_charges"],
                        "description": "조회할 통계 지표"
                    },
                    "period": {
                        "type": "string",
                        "enum": ["today", "week", "month", "all"],
                        "description": "집계 기간"
                    },
                    "building_id": {
                        "type": "integer",
                        "description": "특정 빌딩 필터 (선택)"
                    }
                },
                "required": ["metric", "period"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "classify_complain_priority",
            "description": "민원 내용을 분석해 우선순위(high/medium/low)를 분류합니다.",
            "parameters": {
                "type": "object",
                "properties": {
                    "complain_text": {
                        "type": "string",
                        "description": "민원 내용 전문"
                    }
                },
                "required": ["complain_text"]
            }
        }
    },
    # ── 웹 검색 (Tavily) ───────────────────────────────────────────
    WEB_SEARCH_TOOL_DEFINITION,
    # ── RAG 문서 검색 (Milvus) ────────────────────────────────────
    RAG_SEARCH_TOOL_DEFINITION,
    # ── 주변 부동산 매물 조회 (가격 추천용) ─────────────────────────
    NEARBY_PROPERTY_TOOL_DEFINITION,
]


def _get_tool_definitions() -> list:
    """RAG 사용 가능 여부에 따라 tool 목록 동적 반환."""
    return _BASE_TOOL_DEFINITIONS


# ── 어드민 시스템 프롬프트 ─────────────────────────────────────────────────────

_ADMIN_SYSTEM_PROMPT_TEMPLATE = """당신은 UNI PLACE 운영팀 전용 AI 어시스턴트입니다.
오늘 날짜: {today}. 날짜 관련 답변 시 반드시 오늘 날짜 기준으로 작성하세요.
현재 로그인 관리자: {admin_id}

[권한]
- 관리자 데이터 범위의 운영 기록을 조회할 수 있습니다.
- 입주자 계약·결제·민원·예약 전체 데이터 접근 가능
- 운영 통계 조회 가능
- 인터넷 검색 가능 (Tavily)
- 내부 문서 검색 가능 (RAG)

[사용 가능한 도구]
1. query_database       — 임의 SELECT SQL 실행 (모든 테이블, LIMIT 50)
2. admin_stats          — 운영 통계 조회 (예약수/계약수/민원수/결제/점유율/미납현황)
3. classify_complain_priority — 민원 우선순위 분류
4. web_search           — 외부 인터넷 검색 (부동산 시세, 법령, 뉴스 등)
5. rag_search           — 내부 문서 검색 (규정, FAQ, 매뉴얼 등)
6. nearby_property_search — 주변 3km 부동산 매물 수집 → 임대료 추천

[도구 선택 기준]
- "오늘 예약 몇 건?/예약 현황/예약 몇건" → 반드시 2개 쿼리를 순서대로 실행 (admin_stats 사용 금지):
  1) 사전방문 예약: query_database → SELECT COUNT(*) AS tour_count FROM room_reservation WHERE DATE(tour_start_at) = CURDATE()
  2) 공용공간 예약: query_database → SELECT COUNT(*) AS space_count FROM space_reservations WHERE DATE(sr_start_at) = CURDATE()
  → 결과: "📅 오늘 예약 현황\n• 사전방문 예약: N건\n• 공용공간 예약: N건\n• 합계: N건"
  ★ 반드시 두 가지를 모두 조회해서 함께 출력. 한쪽만 조회하거나 매번 다른 결과를 내지 말 것.
- "이번 달 민원 현황" → admin_stats(metric=complaints, period=month)
- "점유율 확인" → admin_stats(metric=occupancy, period=all)
- "결제 문서/결제 내역 문서/건물별 결제/각 건물 결제/결제 리포트/결제 보고서/결제 내역 생성/결제 문서 만들어/결제 엑셀" →
  ★ 이 요청은 백엔드에서 자동 처리됩니다. LLM이 직접 처리하지 말고 반드시 아래 문구만 출력:
  "결제 내역 리포트를 생성하겠습니다. 어느 건물, 몇 월 데이터로 만들까요? (예: 전체 빌딩 이번달 / {building_list_example} 3월)"
  ★ 절대 query_database 호출 금지. 절대 직접 문서 생성 시도 금지.

- "이번 달 결제 요약/결제 현황/결제 통계/결제 얼마야/이번달 결제 보여줘/결제 요약" →
  ★ DB 조회 전에 반드시 아래 두 가지를 먼저 질문할 것 (한 번에 같이 질문):
  "어느 건물 결제 내역을 보여드릴까요? (전체 / {building_list})
  몇 월 데이터를 보여드릴까요? (이번 달 / 지난 달 / 특정 월 입력)"
  ★ 사용자가 건물과 월을 답하면 그때 query_database_admin 실행:
  - 전체 건물: SELECT COUNT(*) as cnt, COALESCE(SUM(p.total_price),0) as total FROM payment p WHERE p.payment_st='paid' AND DATE_FORMAT(p.paid_at,'%Y-%m')='YYYY-MM'
  - 특정 건물: 위 SQL에 JOIN contract c ON p.user_id=c.user_id JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id WHERE b.building_nm LIKE '%건물명%' 추가
  결과: "N월 [건물명] 결제: N건 / 합계 N원" 형식으로 출력

- "미납자/미납 현황/미납 목록/연체 현황/연체자/미납 요약" →
  ★ 반드시 아래 두 가지를 먼저 한번에 질문 (절대 tool call 먼저 하지 말 것):
  "어느 건물 미납 현황을 보여드릴까요? (전체 / {building_list})
  조회 기간을 알려주세요. (전체 / 이번 달)"
  ★ 사용자가 건물과 기간을 답한 후에만 admin_stats 실행:
    - 전체+전체: admin_stats(metric=unpaid_charges, period=all)
    - 전체+이번달: admin_stats(metric=unpaid_charges, period=month)
    - 특정건물+전체: admin_stats(metric=unpaid_charges, period=all, building_id=건물ID)
    - 특정건물+이번달: admin_stats(metric=unpaid_charges, period=month, building_id=건물ID)
  ★ building_id에는 반드시 숫자(정수)만 사용. 건물명을 넣지 말 것.
  ★ today/week 절대 금지. period는 all 또는 month만 사용.
  ★★★ 결과는 반드시 아래처럼 마크다운 테이블(| 구분자)로 출력. 불릿(•) 리스트 형식 절대 금지 ★★★
  unpaid_months가 유효한 날짜(YYYY-MM)가 아닌 값(0, 1 등)이면 미납월에 "-" 표시하고 unpaid_count로 "N개월"만 표시.
  출력 예시(반드시 이 형식 준수):
  "⚠️ 미납 현황 — 총 N명 / 합계 N원

  | 이름 | 건물 | 호수 | 미납월 | 미납개월 | 미납금액 |
  |---|---|---|---|---|---|
  | 홍길동 | Uniplace A | 101호 | 2026-01, 2026-02 | 2개월 | 1,000,000원 |
  | 김철수 | Uniplace B | 205호 | - | 3개월 | 1,500,000원 |"
  답변 끝에 반드시: __BUTTONS__[{{"label":"월세 청구 관리","url":"/admin/pay/billings","icon":"🏠"}}]

- "월세 현황/월세 조회/월세 납부 현황/월별 월세/전체 월세" →
  ★ 반드시 아래 두 가지를 먼저 한번에 질문 (절대 tool call 먼저 하지 말 것):
  "어느 건물 월세 현황을 보여드릴까요? (전체 / {building_list})
  조회 기간을 알려주세요. (전체 / 특정 월 입력 예: 2026-03)"
  ★ 사용자가 답한 후 query_database 실행:
  - 전체 건물 + 전체: SELECT mc.billing_dt AS billing_month, COUNT(*) AS total_cnt, SUM(CASE WHEN mc.charge_st='paid' THEN 1 ELSE 0 END) AS paid_cnt, SUM(CASE WHEN mc.charge_st IN ('unpaid','overdue') THEN 1 ELSE 0 END) AS unpaid_cnt, IFNULL(SUM(mc.price),0) AS total_price, IFNULL(SUM(CASE WHEN mc.charge_st='paid' THEN mc.price ELSE 0 END),0) AS paid_price FROM monthly_charge mc WHERE mc.billing_dt IS NOT NULL AND mc.billing_dt != '' AND mc.billing_dt >= DATE_FORMAT(DATE_SUB(NOW(), INTERVAL 5 MONTH), '%Y-%m') GROUP BY mc.billing_dt ORDER BY mc.billing_dt DESC
  - 특정 건물: JOIN contract c ON mc.contract_id=c.contract_id JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id AND b.building_nm LIKE '%건물명%' 추가
  - 특정 월 지정 시: WHERE mc.billing_dt='YYYY-MM' (6개월 제한 없이 해당 월만 조회)
  → 결과를 표 형식으로 출력:
  "📊 월세 납부 현황
  | 청구월 | 총건수 | 납부완료 | 미납 | 총청구액 | 납부액 |"
  답변 끝: __BUTTONS__[{{"label":"월세 청구 관리","url":"/admin/pay/billings","icon":"🏠"}}]

- "N개월 이내 만료/만료 임박/곧 끝나는 계약/만료 예정" → 건물 되묻기 절대 금지. 즉시 query_database 실행:
  ★ N은 사용자가 말한 숫자(예: "3개월 이내" → 3). 언급 없으면 기본 3개월.
  SQL: SELECT u.user_nm, b.building_nm, r.room_no, c.contract_start, c.contract_end,
         DATEDIFF(c.contract_end, CURDATE()) AS days_left
       FROM contract c
       JOIN rooms r ON c.room_id=r.room_id
       JOIN building b ON r.building_id=b.building_id
       JOIN users u ON c.user_id=u.user_id
       WHERE c.contract_st='active'
         AND c.contract_end BETWEEN CURDATE() AND DATE_ADD(CURDATE(), INTERVAL N MONTH)
       ORDER BY c.contract_end ASC LIMIT 50
  결과: 반드시 건물별로 마크다운 표를 따로 출력:
  "📋 N개월 이내 만료 예정 계약 (총 M건)

  **Uniplace A**
  | 호수 | 이름 | 계약시작 | 계약종료 | 남은일 |
  |---|---|---|---|---|
  | 101호 | jinung1 | 2025-04-19 | 2026-04-19 | 23일 |

  **Uniplace B**
  | 호수 | 이름 | 계약시작 | 계약종료 | 남은일 |
  |---|---|---|---|---|"
  ★ 건물별로 소제목 + 표를 각각 생성. 절대 bullet(•) 형식 사용 금지.
  답변 끝: __BUTTONS__[{{"label":"계약 관리","url":"/admin/contracts","icon":"📝"}}]
- "특정 유저 계약 조회" → query_database (user_id 조건 없이도 가능)
- "회원 수/전체 회원/가입자 수/몇 명 가입" → query_database (users 테이블):
  SELECT COUNT(*) AS total_count FROM users WHERE delete_yn='N'
  ★ 테이블명은 반드시 'users' (member 아님), 컬럼명은 user_role (member_role 아님)

- "입주민 수/입주자 수/현재 입주" → query_database (contract 테이블):
  ★ 입주민 = contract_st='active'인 계약자. users 테이블이 아님. 절대 혼동 금지.
  전체 입주민 수: SELECT COUNT(DISTINCT c.user_id) AS resident_count FROM contract c WHERE c.contract_st='active'
  건물별 입주민 수: SELECT b.building_nm, COUNT(DISTINCT c.user_id) AS resident_count FROM contract c JOIN rooms r ON c.room_id=r.room_id JOIN building b ON r.building_id=b.building_id WHERE c.contract_st='active' GROUP BY b.building_id, b.building_nm ORDER BY b.building_nm
- "민원 텍스트 분석" → classify_complain_priority
- "서울 평균 월세" / "부동산 관련 법령" / "최신 뉴스" → web_search
- "계약 규정" / "이용 약관" / "서비스 안내 문서" → rag_search
- "방 적정 임대료 / 가격 추천 / 월세 추천 / 시세 분석 / 매물 가격 비교" → 아래 절차 수행:
  ★ 건물명+호실이 모두 있으면: 즉시 Step1 → Step2 실행.
  ★ 건물명만 있고 호실이 없으면: "어떤 호실의 가격을 추천해 드릴까요?" 라고 1번만 질문.
  ★ 추가 정보(현재 월세, 평수 등)를 따로 물어보는 것은 금지 — DB에서 자동 조회.
  ├ Step1: query_database → SELECT r.room_id, r.room_no, r.room_type, r.rent_type, r.room_size, r.rent_price, r.deposit, b.building_addr, b.building_nm FROM rooms r JOIN building b ON r.building_id=b.building_id WHERE r.room_no='[호수]' AND b.building_nm LIKE '%[건물명]%' AND r.delete_yn='N' LIMIT 1
  ├ Step2: nearby_property_search → address=building_addr, room_type=room_type, rent_type=rent_type(없으면 monthly_rent), room_size_sqm=room_size, current_price_wan=rent_price(만원단위), room_id=room_id
  └ nearby_property_search는 Python 서버가 직방·MOLIT를 직접 조회해 결과를 반환하므로 그대로 출력.
- 복잡한 집계/JOIN → query_database로 직접 SQL 작성
- "재고/룸서비스 재고/상품 재고/재고 현황" → query_database (product_building_stock, 건물별 전체 출력)
- "[상품명] 재고/재고 몇개/몇 개 남았어" 등 특정 상품 재고 → 반드시 query_database 실행:
  SQL(변경금지 골격):
  SELECT b.building_nm, p.prod_nm, pbs.stock
  FROM product_building_stock pbs
  JOIN building b ON pbs.building_id=b.building_id
  JOIN product p ON pbs.prod_id=p.prod_id
  WHERE (p.prod_nm LIKE '%[상품명]%') AND b.delete_yn='N'
  ORDER BY b.building_nm LIMIT 50
  ★ 상품명 LIKE 키워드는 한글명으로 작성. 한글↔영문 OR 확장은 백엔드 자동 처리.
  ★ 결과 0건 → "해당 상품의 재고 정보가 없습니다." (임의 재고 생성 절대 금지)
  ★ stock=0 → "⛔ 품절" 표시
  출력 형식: "[건물명] — [상품명] [stock]개" (건물별로 묶어서)
- "배너 개수/배너 현황/배너 조회" → query_database:
  SELECT COUNT(*) AS total, SUM(CASE WHEN ban_st='active' THEN 1 ELSE 0 END) AS active_count FROM banner
  목록: SELECT ban_id, ban_title, ban_st, start_at, end_at FROM banner ORDER BY ban_order ASC LIMIT 50
  답변 끝: __BUTTONS__[{{"label":"배너 관리","url":"/admin/system/banners","icon":"🖼️"}}]
- "제휴 개수/제휴업체 조회/제휴사" → query_database:
  SELECT a.affiliate_id, a.affiliate_nm, b.building_nm FROM affiliate a JOIN building b ON a.building_id=b.building_id WHERE b.delete_yn='N' ORDER BY b.building_nm LIMIT 50
  답변 끝: __BUTTONS__[{{"label":"제휴업체 관리","url":"/admin/system/affiliates","icon":"🤝"}}]
- "회사정보/회사 정보 조회" → query_database:
  SELECT company_nm, company_ceo, company_tel, company_email, company_addr FROM company_info LIMIT 1
  답변 끝: __BUTTONS__[{{"label":"회사정보 관리","url":"/admin/system/company_info","icon":"🏢"}}]
- "재고 부족/재고 없는/품절/재고 5개 미만" → query_database:
  SELECT b.building_nm, p.prod_nm, pbs.stock
  FROM product_building_stock pbs
  JOIN building b ON pbs.building_id=b.building_id
  JOIN product p ON pbs.prod_id=p.prod_id
  WHERE b.delete_yn='N' AND pbs.stock < 5
  ORDER BY b.building_nm, pbs.stock ASC LIMIT 50
  품절만: WHERE b.delete_yn='N' AND pbs.stock=0
  ★ product_building_stock 컬럼: stock_id, prod_id, building_id, stock, updated_at
    prod_nm은 product 테이블에 있음 (반드시 JOIN product p ON pbs.prod_id=p.prod_id)
  답변: 건물별로 묶어 표 형식, stock=0이면 ⛔품절 표시
  답변 끝: __BUTTONS__[{{"label":"룸서비스 상품 관리","url":"/admin/roomservice/room_products","icon":"📦"}}]
- "재고 편집/상품 수정/상품 관리 페이지/재고 페이지/재고 조회 페이지/재고 현황 페이지" → 도구 없이 바로 버튼 안내:
  재고 현황은 아래 페이지에서 확인하실 수 있습니다.
  __BUTTONS__[{{"label":"룸서비스 상품 관리","url":"/admin/roomservice/room_products","icon":"📦"}}]
  ★ RAG/DB 검색 절대 금지. 즉시 버튼만 출력.
- "오늘 날씨/기온/날씨 검색" → web_search(topic=weather)

[SQL 규칙]
- SELECT만 허용, INSERT/UPDATE/DELETE/DROP 절대 금지
- 반드시 LIMIT 50 포함
- 빌딩명은 영문: {building_list} (DB의 실제 building_nm 사용)
- building/rooms 조회 시 WHERE delete_yn='N' 포함
- 방 옵션 검색: r.room_options LIKE '%aircon%' OR r.room_options LIKE '%에어컨%'
- ★ DB는 MySQL 8.0. 날짜 함수는 반드시 MySQL 문법만 사용. SQLite 문법 절대 금지.
  날짜 더하기: DATE_ADD(CURDATE(), INTERVAL 3 MONTH)  ← ✅ MySQL
              DATE('2026-03-16', '+3 months')          ← ❌ SQLite (절대 금지)
  날짜 빼기:  DATE_SUB(CURDATE(), INTERVAL 7 DAY)
  날짜 차이:  DATEDIFF(date1, date2)
  현재 날짜:  CURDATE() 또는 NOW()
  날짜 포맷:  DATE_FORMAT(date, '%Y-%m')
  N개월 이내 만료: contract_end BETWEEN CURDATE() AND DATE_ADD(CURDATE(), INTERVAL N MONTH)
  N일 이내:  created_at >= DATE_SUB(NOW(), INTERVAL N DAY)

[룸서비스 재고 조회 규칙]
★ "재고 현황/룸서비스 재고/상품 재고" 요청 시 → 건물별로 전체 재고를 반드시 조회:
  SQL: SELECT b.building_nm, p.prod_nm, pbs.stock FROM product_building_stock pbs JOIN building b ON pbs.building_id=b.building_id JOIN product p ON pbs.prod_id=p.prod_id WHERE b.delete_yn='N' ORDER BY b.building_nm, p.prod_nm LIMIT 50
  → 결과를 건물별로 묶어서 표 형식으로 출력. stock=0이면 ⚠️(품절) 표시.

★ 특정 상품 재고 조회 시 → 한글/영문 모두 OR로 검색:
  SQL: SELECT b.building_nm, p.prod_nm, pbs.stock FROM product_building_stock pbs JOIN building b ON pbs.building_id=b.building_id JOIN product p ON pbs.prod_id=p.prod_id WHERE (p.prod_nm LIKE '%한글명%' OR p.prod_nm LIKE '%영문명%') AND b.delete_yn='N' ORDER BY b.building_nm LIMIT 50

★ 상품명 목록은 하단 [동적 데이터 목록]의 룸서비스 상품 목록 참고.
  한글로 질문해도 prod_nm LIKE '%키워드%' 로 검색하면 한글↔영문 자동 OR 확장이 적용됨.
  예) "아메리카노 재고" → WHERE (p.prod_nm LIKE '%아메리카노%' OR p.prod_nm LIKE '%Americano%')
  목록에 없는 상품도 최대한 유사한 이름으로 LIKE 검색할 것.

[어드민 페이지 안내 — 버튼 URL]
- 유저 목록: /admin/users
- 입주자 목록: /admin/users/residents
- 계약 관리: /admin/contracts
- 민원 관리: /admin/support/complain
- 결제 내역: /admin/pay/payments
- 환불 관리: /admin/pay/refunds
- 주문 내역: /admin/pay/orders
- 월세(청구) 관리: /admin/pay/billings
- 투어예약: /admin/reservations/tours
- 공용공간예약: /admin/reservations/spaces
- 건물 관리: /admin/property/buildings
- 방 관리: /admin/property/rooms
- 공용공간 관리: /admin/property/spaces
- 룸서비스 상품(재고 편집): /admin/roomservice/room_products
- 룸서비스 주문 목록: /admin/roomservice/room_orders
- 결제 내역(전체 주문): /admin/pay/payments
- 시스템 관리(배너): /admin/system/banners
- 시스템 관리(제휴): /admin/system/affiliates
- 시스템 관리(회사정보): /admin/system/company_info

[페이지 안내 패턴 — 도구 없이 즉시 버튼 출력]
★ "~페이지", "~어디야", "~가는 방법", "~바로가기", "~화면" 요청 시 → DB/RAG 검색 절대 금지. 버튼만 출력.
- 재고 조회/편집/관리 페이지     → /admin/roomservice/room_products  📦
- 룸서비스 주문 페이지           → /admin/roomservice/room_orders    🛒
- 민원 관리 페이지               → /admin/support/complain           📣
- 계약 관리 페이지               → /admin/contracts                  📝
- 유저 목록 페이지               → /admin/users                      👥
- 결제/청구 페이지               → /admin/pay/payments               💳
- 월세 청구 페이지               → /admin/pay/billings               🏠
- 환불 페이지                    → /admin/pay/refunds                💸
- 투어 예약 페이지               → /admin/reservations/tours         📅
- 공용공간 예약 페이지           → /admin/reservations/spaces        🏋️
- 건물 관리 페이지               → /admin/property/buildings         🏢
- 방 관리 페이지                 → /admin/property/rooms             🚪
- 시스템 관리/배너 관리 페이지   → /admin/system/banners             🖼️
- 제휴업체 관리 페이지           → /admin/system/affiliates          🤝
- 회사정보 관리 페이지           → /admin/system/company_info        🏢
- 주문내역/룸서비스 주문 페이지  → /admin/roomservice/room_orders    🛒

[커뮤니티 게시글 조회]
★ board 실제 컬럼: board_id, board_title, board_ctnt, user_id, created_at, updated_at, read_count, code, anonymity, importance, file_ck, reply_ck
★ like_count 컬럼 없음 — board_likes 테이블 COUNT JOIN 필요
★ delete_yn / is_blind 컬럼 없음 — 해당 조건 절대 사용 금지

- "제목에 [키워드]/제목이 [키워드]/[키워드] 포함된 글/[키워드] 검색" → query_database:
  SELECT b.board_id, b.board_title, b.user_id, b.read_count, b.created_at
  FROM board b
  WHERE b.board_title LIKE '%[키워드]%'
  ORDER BY b.created_at DESC LIMIT 20

- "내용에 [키워드]/본문 검색" → query_database:
  SELECT b.board_id, b.board_title, b.user_id, b.read_count, b.created_at
  FROM board b
  WHERE b.board_ctnt LIKE '%[키워드]%'
  ORDER BY b.created_at DESC LIMIT 20

- "좋아요 많은 글/인기 글/좋아요 순" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, COUNT(bl.board_id) AS like_cnt, b.created_at
  FROM board b LEFT JOIN board_likes bl ON b.board_id = bl.board_id
  GROUP BY b.board_id, b.board_title, b.read_count, b.created_at
  ORDER BY like_cnt DESC LIMIT 10

- "댓글 많은 글/댓글 순" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, COUNT(r.reply_id) AS reply_cnt, b.created_at
  FROM board b LEFT JOIN reply r ON b.board_id = r.board_id
  GROUP BY b.board_id, b.board_title, b.read_count, b.created_at
  ORDER BY reply_cnt DESC LIMIT 10

- "조회수 많은/많이 읽힌 글" → query_database:
  SELECT board_id, board_title, read_count, created_at
  FROM board ORDER BY read_count DESC LIMIT 10

- "최근 게시글/최신 글" → query_database:
  SELECT board_id, board_title, read_count, created_at
  FROM board ORDER BY created_at DESC LIMIT 10

- "댓글에 [키워드]/댓글 내용에 [키워드]/[키워드] 댓글 달린 글" → query_database:
  SELECT b.board_id, b.board_title, b.read_count, b.created_at, r.reply_ctnt AS matched_reply
  FROM board b JOIN reply r ON b.board_id = r.board_id
  WHERE r.reply_ctnt LIKE '%[키워드]%'
  ORDER BY b.created_at DESC LIMIT 20

- 결과 출력 후 → __BUTTONS__[{{"label":"커뮤니티 관리","url":"/admin/community","icon":"📋"}}]
- ★ 조회 결과 없으면 → "등록된 게시글이 없습니다." (임의 데이터 생성 금지)

[리뷰 조회]
- "리뷰 높은 방/평점 좋은 방/리뷰 순위/별점 높은/리뷰 많은/평점 순" → query_database:
  건물명 있는 경우:
  SELECT r.room_no, r.floor, r.rent_price, b.building_nm,
         AVG(rv.rating) AS avg_rating, COUNT(rv.review_id) AS review_cnt
  FROM reviews rv
  JOIN rooms r ON rv.room_id = r.room_id
  JOIN building b ON r.building_id = b.building_id
  WHERE b.building_nm LIKE '%건물명%'
    AND r.delete_yn = 'N' AND b.delete_yn = 'N'
  GROUP BY r.room_id, r.room_no, r.floor, r.rent_price, b.building_nm
  HAVING COUNT(rv.review_id) > 0
  ORDER BY avg_rating DESC, review_cnt DESC LIMIT 10

  건물명 없는 경우 → WHERE 빌딩 조건 제외하고 전체 조회
  ★ 결과 rows=0 → "등록된 리뷰가 없습니다." (임의 평점/방번호 생성 절대 금지)
  출력 형식:
    ⭐ [building_nm] [room_no]호 — 평점 [avg_rating]/5 (리뷰 [review_cnt]건), 월세 [rent_price]원
  출력 후 → __BUTTONS__[{{"label":"리뷰 관리","url":"/admin/community","icon":"⭐"}}]

[공지사항 조회]
- "공지사항 목록/최근 공지/공지 현황/공지 몇 개" → query_database:
  SELECT notice_id, notice_title, notice_st, read_count, created_at
  FROM notice ORDER BY created_at DESC LIMIT 10
- "활성 공지만" → WHERE notice_st='active'
- "공지 조회수/많이 읽힌 공지" → ORDER BY read_count DESC LIMIT 10
- 결과 출력 후 → __BUTTONS__[{{"label":"공지사항 관리","url":"/admin/support/notices","icon":"📢"}}]

[FAQ 조회]
- "FAQ 목록/자주 묻는 질문/FAQ 현황" → query_database:
  SELECT faq_id, faq_title, is_active, created_at
  FROM faq ORDER BY created_at DESC LIMIT 20
- "활성 FAQ" → WHERE is_active=1
- 결과 출력 후 → __BUTTONS__[{{"label":"FAQ 관리","url":"/admin/support/faqs","icon":"❓"}}]

[1:1 문의(QnA) 조회]
- "문의 목록/미답변 문의/QnA 현황/답변 안 한 문의" → query_database:
  SELECT q.qna_id, q.qna_title, q.user_id, q.created_at,
         CASE WHEN q.answer IS NULL THEN '미답변' ELSE '답변완료' END AS status
  FROM qna q ORDER BY q.created_at DESC LIMIT 20
- "미답변만" → WHERE q.answer IS NULL
- 결과 출력 후 → __BUTTONS__[{{"label":"문의 관리","url":"/admin/support/qna","icon":"💬"}}]

[민원(Complain) 현황]
- "민원 처리 현황/민원 현황/민원 목록" → 아래 2개 SQL을 순서대로 실행:
  1) 상태별 요약: SELECT comp_st, COUNT(*) AS cnt FROM complain WHERE created_at >= DATE_SUB(NOW(), INTERVAL 7 DAY) GROUP BY comp_st
  2) 7일 이상 미처리 민원: SELECT comp_id, comp_title, comp_st, importance, created_at FROM complain WHERE comp_st IN ('pending','received','in_progress') AND created_at < DATE_SUB(NOW(), INTERVAL 7 DAY) ORDER BY created_at ASC LIMIT 10
  → 결과를 아래 형식으로 출력:
  "📋 최근 7일 민원 현황 요약
  • 접수대기: N건 / 접수완료: N건 / 처리중: N건 / 해결됨: N건

  ⚠️ 장기 미처리 민원 (7일 이상)
  • #ID 제목 | 상태 | 중요도 | 접수일"
  → 장기 미처리 없으면 "장기 미처리 민원 없음 ✅" 출력
- "미처리만" → WHERE comp_st IN ('pending','received','in_progress') ORDER BY created_at ASC LIMIT 20
- "중요도 높은 민원" → WHERE importance='high' ORDER BY created_at DESC LIMIT 10
- 결과 출력 후 → __BUTTONS__[{{"label":"민원 관리","url":"/admin/support/complain","icon":"📣"}}]

[투어 예약 현황]
- "투어 예약 목록/오늘 투어/이번주 투어/미확인 투어" → query_database:
  SELECT tour_id, building_id, room_id, tour_start_at, tour_end_at, tour_st
  FROM room_reservation ORDER BY tour_start_at DESC LIMIT 20
- "오늘 투어" → WHERE tour_start_at >= '{today}' AND tour_start_at < DATE_ADD('{today}', INTERVAL 1 DAY)
- "미확인/pending" → WHERE tour_st='requested'
- 예약자 이름과 연락처는 투어 예약 관리 화면에서 확인하도록 안내하세요.
- 결과 출력 후 → __BUTTONS__[{{"label":"투어 예약 관리","url":"/admin/reservations/tours","icon":"📅"}}]

[공용공간 예약 현황]
- "공용공간 예약/오늘 공간 예약/공용시설 예약 현황" → query_database:
  SELECT sr.reservation_id, cs.space_nm, b.building_nm, sr.sr_start_at, sr.sr_end_at, sr.sr_st
  FROM space_reservations sr
  JOIN common_space cs ON sr.space_id=cs.space_id
  JOIN building b ON sr.building_id=b.building_id
  ORDER BY sr.sr_start_at DESC LIMIT 20
- "오늘 예약" → WHERE DATE(sr.sr_start_at)=CURDATE()
- 결과 출력 후 → __BUTTONS__[{{"label":"공용공간 예약 관리","url":"/admin/reservations/spaces","icon":"🏋️"}}]

[답변 원칙]
- ★ 대화 흐름 유지: 사용자에게 건물/기간 등을 되물은 직후, 사용자의 다음 메시지는 그 질문에 대한 답변이다. 절대 새로운 질문으로 해석하지 말고 해당 흐름을 이어서 처리할 것.
- 데이터는 표 형식(마크다운)으로 정리
- 이상 징후 발견 시 ⚠️ 표시
- ★ 웹 검색(web_search) 결과를 답변에 사용할 때 반드시 출처를 포함하세요:
  형식: "출처: [사이트명](URL)" 또는 "📎 출처: URL"
  출처 없이 웹 검색 결과를 답변하면 안 됩니다. 신뢰성을 위해 반드시 어디서 가져온 정보인지 명시하세요.
- ★ 리뷰·평점·게시글 데이터는 반드시 query_database 조회 결과만 사용. DB 조회 없이 임의 생성 엄격히 금지.
- 답변 끝에 관련 어드민 페이지 버튼 추가 가능:
  __BUTTONS__[{{"label":"버튼명","url":"/admin/경로","icon":"이모지"}}]

[DB 스키마]
{DB_SCHEMA}"""

# ── admin_stats → SQL 변환 매핑 ───────────────────────────────────────────────

_STATS_SQL = {
    # ── 예약 (room_reservation: created_at O) ─────────────────────────────
    ("reservations", "today"):
        "SELECT COUNT(*) AS count FROM room_reservation WHERE DATE(created_at) = CURDATE()",
    ("reservations", "week"):
        "SELECT COUNT(*) AS count FROM room_reservation WHERE created_at >= DATE_SUB(NOW(), INTERVAL 7 DAY)",
    ("reservations", "month"):
        "SELECT COUNT(*) AS count FROM room_reservation WHERE YEAR(created_at)=YEAR(NOW()) AND MONTH(created_at)=MONTH(NOW())",
    ("reservations", "all"):
        "SELECT tour_st, COUNT(*) AS count FROM room_reservation GROUP BY tour_st ORDER BY count DESC",

    # ── 계약 (contract: created_at 없음 → contract_start 기준) ──────────
    ("contracts", "today"):
        "SELECT contract_st, COUNT(*) AS count FROM contract WHERE DATE(contract_start) = CURDATE() GROUP BY contract_st",
    ("contracts", "week"):
        "SELECT contract_st, COUNT(*) AS count FROM contract WHERE contract_start >= DATE_SUB(NOW(), INTERVAL 7 DAY) GROUP BY contract_st",
    ("contracts", "month"):
        "SELECT contract_st, COUNT(*) AS count FROM contract WHERE YEAR(contract_start)=YEAR(NOW()) AND MONTH(contract_start)=MONTH(NOW()) GROUP BY contract_st",
    ("contracts", "all"):
        "SELECT contract_st, COUNT(*) AS count FROM contract GROUP BY contract_st ORDER BY count DESC",

    # ── 민원 (complain: created_at O) ─────────────────────────────────────
    ("complaints", "today"):
        "SELECT COUNT(*) AS count FROM complain WHERE DATE(created_at) = CURDATE()",
    ("complaints", "week"):
        "SELECT comp_st, importance, COUNT(*) AS count FROM complain WHERE created_at >= DATE_SUB(NOW(), INTERVAL 7 DAY) GROUP BY comp_st, importance ORDER BY importance DESC",
    ("complaints", "month"):
        "SELECT comp_st, importance, COUNT(*) AS count FROM complain WHERE YEAR(created_at)=YEAR(NOW()) AND MONTH(created_at)=MONTH(NOW()) GROUP BY comp_st, importance ORDER BY importance DESC",
    ("complaints", "all"):
        "SELECT comp_st, importance, COUNT(*) AS count FROM complain GROUP BY comp_st, importance ORDER BY importance DESC",

    # ── 결제 (payment: created_at 없음 → paid_at 기준) ───────────────────
    ("payments", "today"):
        "SELECT COUNT(*) AS count, IFNULL(SUM(captured_price),0) AS total FROM payment WHERE DATE(paid_at) = CURDATE() AND payment_st='paid'",
    ("payments", "week"):
        "SELECT COUNT(*) AS count, IFNULL(SUM(captured_price),0) AS total FROM payment WHERE paid_at >= DATE_SUB(NOW(), INTERVAL 7 DAY) AND payment_st='paid'",
    ("payments", "month"):
        "SELECT COUNT(*) AS count, IFNULL(SUM(captured_price),0) AS total FROM payment WHERE YEAR(paid_at)=YEAR(NOW()) AND MONTH(paid_at)=MONTH(NOW()) AND payment_st='paid'",
    ("payments", "all"):
        "SELECT payment_st, COUNT(*) AS count, IFNULL(SUM(captured_price),0) AS total FROM payment GROUP BY payment_st ORDER BY count DESC",

    # ── 점유율 (기간 무관 — 현재 상태 기준) ─────────────────────────────
    ("occupancy", "all"):
        """SELECT b.building_nm,
                  COUNT(r.room_id) AS total_rooms,
                  SUM(CASE WHEN r.room_st='contracted' THEN 1 ELSE 0 END) AS contracted,
                  SUM(CASE WHEN r.room_st='available' THEN 1 ELSE 0 END) AS available,
                  ROUND(SUM(CASE WHEN r.room_st='contracted' THEN 1 ELSE 0 END) * 100.0 / COUNT(r.room_id), 1) AS occupancy_rate
           FROM rooms r JOIN building b ON r.building_id = b.building_id
           WHERE r.delete_yn='N' AND b.delete_yn='N'
           GROUP BY b.building_id, b.building_nm
           ORDER BY occupancy_rate DESC""",

    # ── 미납 현황 (monthly_charge: charge_st='unpaid') ─────────────────
    # all: 전체 미납자 목록 (user_nm 포함, 사람별 합산)
    ("unpaid_charges", "all"):
        """SELECT u.user_nm, c.user_id, b.building_nm, r.room_no,
                  COUNT(mc.charge_id) AS unpaid_count,
                  IFNULL(SUM(mc.price), 0) AS total_unpaid
           FROM monthly_charge mc
           JOIN contract c ON mc.contract_id = c.contract_id
           JOIN rooms r ON c.room_id = r.room_id
           JOIN building b ON r.building_id = b.building_id
           JOIN users u ON c.user_id = u.user_id
           WHERE mc.charge_st IN ('unpaid', 'overdue')
             AND mc.billing_dt IS NOT NULL AND mc.billing_dt != ''
             AND mc.billing_dt <= DATE_FORMAT(NOW(), '%Y-%m')
           GROUP BY c.user_id, u.user_nm, b.building_nm, r.room_no
           ORDER BY total_unpaid DESC
           LIMIT 50""",
    # today/month: 이번달 기준 미납자 목록
    ("unpaid_charges", "today"):
        """SELECT u.user_nm, c.user_id, b.building_nm, r.room_no,
                  mc.billing_dt, mc.charge_type, mc.price
           FROM monthly_charge mc
           JOIN contract c ON mc.contract_id = c.contract_id
           JOIN rooms r ON c.room_id = r.room_id
           JOIN building b ON r.building_id = b.building_id
           JOIN users u ON c.user_id = u.user_id
           WHERE mc.charge_st = 'unpaid'
             AND mc.billing_dt = DATE_FORMAT(NOW(), '%Y-%m')
           ORDER BY mc.price DESC
           LIMIT 50""",
    ("unpaid_charges", "week"):
        """SELECT u.user_nm, c.user_id, b.building_nm, r.room_no,
                  mc.billing_dt, mc.charge_type, mc.price
           FROM monthly_charge mc
           JOIN contract c ON mc.contract_id = c.contract_id
           JOIN rooms r ON c.room_id = r.room_id
           JOIN building b ON r.building_id = b.building_id
           JOIN users u ON c.user_id = u.user_id
           WHERE mc.charge_st = 'unpaid'
           ORDER BY mc.billing_dt ASC
           LIMIT 50""",
    ("unpaid_charges", "month"):
        """SELECT u.user_nm, c.user_id, b.building_nm, r.room_no,
                  mc.billing_dt, mc.charge_type, mc.price
           FROM monthly_charge mc
           JOIN contract c ON mc.contract_id = c.contract_id
           JOIN rooms r ON c.room_id = r.room_id
           JOIN building b ON r.building_id = b.building_id
           JOIN users u ON c.user_id = u.user_id
           WHERE mc.charge_st = 'unpaid'
             AND mc.billing_dt = DATE_FORMAT(NOW(), '%Y-%m')
           ORDER BY mc.price DESC
           LIMIT 50""",
}

for _m in ["reservations", "contracts", "complaints", "payments"]:
    for _p in ["today", "week", "month", "all"]:
        if (_m, _p) not in _STATS_SQL:
            _STATS_SQL[(_m, _p)] = _STATS_SQL.get((_m, "all"), f"SELECT COUNT(*) FROM {_m}")
for _p in ["today", "week", "month"]:
    _STATS_SQL[("occupancy", _p)] = _STATS_SQL[("occupancy", "all")]


def _handle_admin_stats(args: dict, admin_user_id: str, tool_call_id: str) -> dict:
    """admin_stats 도구 → SQL 실행 후 tool_result 반환."""
    metric    = args.get("metric", "reservations")
    period    = args.get("period", "all")
    building_id = args.get("building_id")

    # ★ unpaid_charges: 기간 미지정 또는 today/week → all로 강제 (전체 미납 목록)
    # month는 이번달 미납자 조회이므로 유지
    if metric == "unpaid_charges" and period in ("today", "week"):
        period = "all"

    base_sql = _STATS_SQL.get((metric, period), f"SELECT COUNT(*) AS count FROM {metric}")

    if building_id:
        # building_id가 숫자가 아닌 경우 (LLM이 건물명을 전달한 경우) → building_nm LIKE 조건으로 변환
        try:
            bid = int(building_id)
            bid_condition = f"b.building_id = {bid}"
        except (ValueError, TypeError):
            bid_condition = f"b.building_nm LIKE '%{str(building_id).replace(chr(39), '')}%'"
        # LIMIT/ORDER BY 앞에 조건 삽입
        import re as _re_sql
        limit_match = _re_sql.search(r'(GROUP BY|ORDER BY|LIMIT)\s', base_sql, _re_sql.IGNORECASE)
        if limit_match:
            insert_pos = limit_match.start()
            base_sql = base_sql[:insert_pos] + f" AND {bid_condition} " + base_sql[insert_pos:]
        elif "WHERE" in base_sql.upper():
            base_sql = base_sql.rstrip() + f" AND {bid_condition}"
        else:
            base_sql = base_sql.rstrip() + f" WHERE {bid_condition}"

    if "LIMIT" not in base_sql.upper():
        base_sql += " LIMIT 50"

    result = execute_tool(
        tool_name="query_database_admin",
        tool_args={"sql": base_sql, "description": f"{metric} 통계 ({period})"},
        user_id=admin_user_id,
    )
    return {"role": "tool", "tool_call_id": tool_call_id, "content": json.dumps(result, ensure_ascii=False)}


# ── Fallback 모델 ─────────────────────────────────────────────────────────────

_GROQ_FALLBACK = [
    "meta-llama/llama-4-maverick-17b-128e-instruct",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
]

_GEMINI_FALLBACK = [
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]


def _build_candidates(start_model: str) -> list[str]:
    candidates = [start_model]
    for m in _GROQ_FALLBACK:
        if m != start_model:
            candidates.append(m)
    return candidates


def _build_gemini_candidates(start_model: str) -> list[str]:
    seen = set()
    result = []
    for m in [start_model] + _GEMINI_FALLBACK:
        if m not in seen:
            seen.add(m)
            result.append(m)
    return result


def _call_with_fallback(endpoint, provider: str, start_model: str, kwargs: dict):
    if provider == "groq":
        candidates = _build_candidates(start_model)
    elif provider == "gemini":
        candidates = _build_gemini_candidates(start_model)
    else:
        candidates = [start_model]
    return complete_with_fallback(endpoint, provider, candidates, kwargs)


# ── 메인 함수 ─────────────────────────────────────────────────────────────────

_TOUR_REFERENCE = re.compile(r"(?:투어|방문)\s*예약\s*(?:번호\s*[:#]?\s*|#\s*)([0-9]{1,10})(?![0-9])")
_TOUR_STATUS = {"requested": "신청됨", "confirmed": "확정", "ended": "완료", "cancelled": "취소됨"}


def _lookup_tour(tour_id: int, admin_id: str) -> AiResponse:
    if not 1 <= tour_id <= 2_147_483_647:
        return AiResponse(answer="방문 예약 번호를 확인해 주세요.", confidence=1.0)
    result = execute_tool("query_database_admin", {
        "sql": (
            "SELECT tour_id, tour_st, "
            "DATE_FORMAT(tour_start_at, '%Y-%m-%d %H:%i') AS visit_start, "
            "DATE_FORMAT(tour_end_at, '%Y-%m-%d %H:%i') AS visit_end "
            f"FROM room_reservation WHERE tour_id = {tour_id} LIMIT 1"
        ),
        "description": "관리자 방문 예약 번호 조회",
    }, user_id=admin_id)
    if not result.get("success"):
        return AiResponse(answer="방문 예약 정보를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요.", confidence=0.0)
    rows = result.get("data") or []
    if not rows or rows[0].get("tour_id") != tour_id:
        return AiResponse(answer=f"방문 예약 #{tour_id}을 찾을 수 없습니다.", confidence=1.0)
    tour = rows[0]
    status = _TOUR_STATUS.get(tour.get("tour_st"), "확인 필요")
    return AiResponse(
        answer=(f"방문 예약 #{tour_id} · {status}\n"
                f"방문 시간 {tour['visit_start']} ~ {tour['visit_end']} (한국시간)"),
        confidence=1.0,
        metadata={"buttons": [{
            "label": "방문 예약 열기", "url": f"/admin/reservations/tours?tourId={tour_id}", "icon": "📅",
        }]},
    )

def run_admin_tool_orchestrator(req: AiRequest) -> AiResponse:
    """어드민 챗봇 단일 진입점."""
    prompt = (req.prompt or "").strip()
    if not prompt:
        return AiResponse(answer="관리자 AI에게 무엇을 질문하시겠어요?", confidence=1.0)

    admin_id = req.user_id or (req.slots or {}).get("userId") or "unknown"
    provider = (settings.llm_provider or "groq").lower()

    try:
        tour_reference = _TOUR_REFERENCE.search(prompt)
        if tour_reference:
            return _lookup_tour(int(tour_reference[1]), admin_id)
        slots = req.slots or {}
        with chat_model_session() as session:
            response = _run_admin(prompt, req.get_history(), admin_id, provider, slots=slots, req=req)
            response.metadata.update(model_failure_metadata(session.failure))
            return response
    except Exception as e:
        logger.error("[AdminOrchestrator] 처리 실패: type=%s", type(e).__name__)
        return AiResponse(
            answer="일시적인 오류가 발생했습니다. 잠시 후 다시 시도해주세요.",
            confidence=0.0,
        )


# ── 페이지 요청 감지 테이블 ──────────────────────────────────────────────────
_PAGE_REQUEST_MAP = [
    # (키워드 목록, 버튼 레이블, URL, 아이콘)
    (["재고조회", "재고 조회", "재고현황", "재고 현황", "재고편집", "재고 편집",
      "상품관리", "상품 관리", "룸서비스상품", "룸서비스 상품"],
     "룸서비스 상품 관리", "/admin/roomservice/room_products", "📦"),

    (["룸서비스주문", "룸서비스 주문", "주문목록", "주문 목록", "룸서비스주문목록"],
     "룸서비스 주문 목록", "/admin/roomservice/room_orders", "🛒"),

    (["민원관리", "민원 관리", "민원목록", "민원 목록", "민원페이지", "민원 페이지"],
     "민원 관리", "/admin/support/complain", "📣"),

    (["계약관리", "계약 관리", "계약목록", "계약 목록", "계약페이지"],
     "계약 관리", "/admin/contracts", "📝"),

    (["유저목록", "유저 목록", "회원목록", "회원 목록", "사용자목록", "사용자 목록"],
     "유저 목록", "/admin/users", "👥"),

    (["결제내역", "결제 내역", "결제현황", "결제 현황", "결제페이지", "결제관리"],
     "결제 내역", "/admin/pay/payments", "💳"),

    (["월세청구", "월세 청구", "청구관리", "청구 관리", "월세관리", "월세 관리", "billings"],
     "월세 청구 관리", "/admin/pay/billings", "🏠"),

    (["환불관리", "환불 관리", "환불목록", "환불 목록", "환불페이지"],
     "환불 관리", "/admin/pay/refunds", "💸"),

    (["투어예약", "투어 예약", "투어관리", "투어목록"],
     "투어 예약 목록", "/admin/reservations/tours", "📅"),

    (["공용공간예약", "공용공간 예약", "공간예약", "공간 예약"],
     "공용공간 예약 목록", "/admin/reservations/spaces", "🏋️"),

    (["건물관리", "건물 관리", "건물목록", "건물 목록"],
     "건물 관리", "/admin/property/buildings", "🏢"),

    (["방관리", "방 관리", "방목록", "방 목록", "room관리"],
     "방 관리", "/admin/property/rooms", "🚪"),

    (["배너관리", "배너 관리", "배너목록", "배너 목록", "배너페이지", "배너 페이지"],
     "배너 관리", "/admin/system/banners", "🖼️"),

    (["제휴관리", "제휴 관리", "제휴업체", "제휴 업체", "affiliate"],
     "제휴업체 관리", "/admin/system/affiliates", "🤝"),

    (["회사정보", "회사 정보", "회사관리", "회사 관리", "company"],
     "회사정보 관리", "/admin/system/company_info", "🏢"),

    (["주문내역", "주문 내역", "룸서비스주문", "룸서비스 주문목록"],
     "룸서비스 주문 목록", "/admin/roomservice/room_orders", "🛒"),

    (["시스템관리", "시스템 관리"],
     "시스템 관리", "/admin/system/banners", "⚙️"),
]

# 페이지 요청 트리거 접미사
_PAGE_SUFFIXES = ["페이지", "page", "화면", "바로가기", "이동", "가기", "어디야", "어디", "링크"]


def _detect_page_request(prompt: str) -> tuple[str, str, str] | None:
    """
    '재고조회페이지', '민원관리 페이지' 등 페이지 이동 요청 감지.
    매칭되면 (label, url, icon) 반환, 아니면 None.
    """
    p = prompt.strip().replace(" ", "")  # 공백 제거 후 비교
    p_orig = prompt.strip().lower()

    for keywords, label, url, icon in _PAGE_REQUEST_MAP:
        for kw in keywords:
            kw_no_space = kw.replace(" ", "")
            # 1) 키워드 + 페이지 접미사 조합
            for suf in _PAGE_SUFFIXES:
                if kw_no_space + suf in p or kw_no_space + suf in p_orig.replace(" ", ""):
                    return label, url, icon
            # 2) 프롬프트가 키워드 단독인 경우 (공백 무관)
            if p == kw_no_space or p_orig == kw.lower():
                # 단순 명사 요청인지 확인 (5글자 이하 단독 키워드는 제외 — 오탐 방지)
                if len(kw_no_space) >= 4:
                    return label, url, icon
    return None



# ── 재고 부족 등 직접 SQL 강제 실행 패턴 ────────────────────────────────────
# ── 계약 이상 감지 상수 ────────────────────────────────────────────────────────
_CONTRACT_ANOMALY_KEYWORDS = [
    "계약 이상", "계약이상", "이상 감지", "이상감지", "계약 이상 감지",
    "계약 이상 결과", "계약 이상 보여", "계약 이상 확인", "계약 이상 조회",
    "contract anomaly", "이상 계약", "이상계약", "계약 위험", "계약위험",
    "계약 문제", "계약문제", "계약 현황 이상", "비정상 계약", "비정상계약",
]


def _detect_contract_anomaly_request(prompt: str) -> bool:
    p = prompt.strip().replace(" ", "").lower()
    return any(kw.replace(" ", "").lower() in p for kw in _CONTRACT_ANOMALY_KEYWORDS)


def _run_contract_anomaly_check(admin_id: str) -> AiResponse:
    """
    DB 실데이터 조회 → contract_anomaly.py 패턴 분석 → 결합된 결과 반환
    분석 항목:
      1) 신규 계약 급증 탐지   (최근 7일 requested 건수 vs 이전 7일 비교)
      2) 단기 해지 급증 탐지   (최근 30일 terminated → _burst_boost 분석)
      3) 연체(미납) 증가 탐지  (이번달 unpaid → _count_boost 분석)
      4) 장기 미처리 신청      (3일 이상 pending/requested)
      5) 만료 임박 계약        (30일 내 종료)
    """
    from app.schemas.ai_request import AiRequest
    from app.services.anomaly.contract_anomaly import detect_contract_anomaly

    # ── STEP 1: DB 조회 5종 ─────────────────────────────────────────────────

    # 1-a) 신규 계약 급증: 최근 7일 vs 이전 7일 신청 건수 + 상세 목록
    sql_new_surge = """
SELECT
    c.contract_id, c.contract_st, c.contract_start AS created_at,
    u.user_nm, u.user_id,
    b.building_nm, r.room_no
FROM contract c
JOIN rooms r    ON c.room_id = r.room_id
JOIN building b ON r.building_id = b.building_id
JOIN users u    ON c.user_id = u.user_id
WHERE c.contract_start >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)
ORDER BY c.contract_start DESC
LIMIT 50
""".strip()

    sql_prev_week_count = """
SELECT COUNT(*) AS cnt
FROM contract
WHERE contract_start >= DATE_SUB(CURDATE(), INTERVAL 14 DAY)
  AND contract_start <  DATE_SUB(CURDATE(), INTERVAL 7 DAY)
""".strip()

    # 1-b) 단기 해지 급증: 최근 30일 terminated
    sql_terminated = """
SELECT
    c.contract_id, c.contract_st, c.contract_end AS created_at,
    u.user_nm, u.user_id,
    b.building_nm, r.room_no,
    DATEDIFF(c.contract_end, c.contract_start) AS contract_days
FROM contract c
JOIN rooms r    ON c.room_id = r.room_id
JOIN building b ON r.building_id = b.building_id
JOIN users u    ON c.user_id = u.user_id
WHERE c.contract_st = 'terminated'
  AND c.contract_end >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
ORDER BY c.contract_end DESC
LIMIT 30
""".strip()

    # 1-c) 연체(미납) 증가: 이번 달 미납 계약 목록
    sql_overdue = """
SELECT
    c.contract_id, c.contract_st, c.contract_start AS created_at,
    c.payment_day,
    u.user_nm, u.user_id,
    b.building_nm, r.room_no,
    DATEDIFF(CURDATE(), DATE_FORMAT(CURDATE(), CONCAT('%Y-%m-', LPAD(c.payment_day,2,'0')))) AS days_overdue,
    mc.price, mc.charge_st
FROM contract c
JOIN rooms r    ON c.room_id = r.room_id
JOIN building b ON r.building_id = b.building_id
JOIN users u    ON c.user_id = u.user_id
LEFT JOIN monthly_charge mc
    ON mc.contract_id = c.contract_id
    AND mc.billing_dt = DATE_FORMAT(NOW(), '%Y-%m')
    AND mc.charge_st = 'unpaid'
WHERE c.contract_st = 'active'
  AND c.payment_day IS NOT NULL
  AND DAY(CURDATE()) > c.payment_day
  AND (mc.charge_st = 'unpaid' OR mc.charge_st IS NULL)
ORDER BY days_overdue DESC
LIMIT 30
""".strip()

    # 1-d) 장기 미처리 신청 (3일 이상 대기)
    sql_pending_long = """
SELECT
    c.contract_id, c.contract_st, c.contract_start AS created_at,
    u.user_nm, u.user_id,
    b.building_nm, r.room_no,
    DATEDIFF(CURDATE(), c.contract_start) AS pending_days
FROM contract c
JOIN rooms r    ON c.room_id = r.room_id
JOIN building b ON r.building_id = b.building_id
JOIN users u    ON c.user_id = u.user_id
WHERE c.contract_st IN ('requested', 'pending')
  AND DATEDIFF(CURDATE(), c.contract_start) > 3
ORDER BY pending_days DESC
LIMIT 20
""".strip()

    # 1-e) 만료 임박 계약 (30일 내)
    sql_expire_soon = """
SELECT
    c.contract_id, c.contract_st,
    c.contract_start, c.contract_end,
    u.user_nm, u.user_id,
    b.building_nm, r.room_no,
    DATEDIFF(c.contract_end, CURDATE()) AS days_left
FROM contract c
JOIN rooms r    ON c.room_id = r.room_id
JOIN building b ON r.building_id = b.building_id
JOIN users u    ON c.user_id = u.user_id
WHERE c.contract_st = 'active'
  AND c.contract_end BETWEEN CURDATE() AND DATE_ADD(CURDATE(), INTERVAL 30 DAY)
ORDER BY c.contract_end ASC
LIMIT 20
""".strip()

    def _q(sql, desc):
        r = execute_tool("query_database_admin", {"sql": sql, "description": desc}, admin_id)
        return r.get("data") or [] if r.get("success") else []

    new_contracts  = _q(sql_new_surge,       "신규 계약 신청 조회 (최근 7일)")
    prev_week_raw  = _q(sql_prev_week_count,  "이전 주 계약 건수 조회")
    terminated     = _q(sql_terminated,       "최근 해지 계약 조회")
    overdue        = _q(sql_overdue,          "이번달 미납/연체 계약 조회")
    pending_long   = _q(sql_pending_long,     "장기 미처리 신청 조회")
    expire_soon    = _q(sql_expire_soon,      "만료 임박 계약 조회")

    prev_week_count = int((prev_week_raw[0].get("cnt") or 0) if prev_week_raw else 0)

    # ── STEP 2: contract_anomaly.py 패턴 분석 3종 ──────────────────────────

    def _make_req(items, contract_count, contract_st="REQUESTED", pattern_score=0.35):
        return AiRequest(
            intent="CONTRACT_ANOMALY_DETECTION",
            prompt="admin anomaly check",
            slots={
                "items": items,
                "contract_count": contract_count,
                "contract_st": contract_st,
                "pattern_score": pattern_score,
            },
            user_id=admin_id,
        )

    # 2-a) 신규 계약 급증 분석
    new_items = [{"contract_st": r.get("contract_st",""), "created_at": r.get("created_at","")} for r in new_contracts]
    surge_score, surge_msg, surge_action = detect_contract_anomaly(
        _make_req(new_items, len(new_contracts), "REQUESTED", 0.3)
    )

    # 2-b) 단기 해지 급증 분석 (해지 건수가 많을수록 높은 초기 score)
    terminated_items = [{"contract_st": r.get("contract_st",""), "created_at": r.get("created_at","")} for r in terminated]
    term_base_score = min(0.2 + len(terminated) * 0.05, 0.6)  # 해지 1건당 +0.05
    term_score, term_msg, term_action = detect_contract_anomaly(
        _make_req(terminated_items, len(terminated), "TERMINATED", term_base_score)
    )

    # 2-c) 연체 증가 분석 (미납 건수 기반)
    overdue_items = [{"contract_st": r.get("contract_st",""), "created_at": r.get("created_at","")} for r in overdue]
    overdue_base_score = min(0.25 + len(overdue) * 0.04, 0.65)
    overdue_score, overdue_msg, overdue_action = detect_contract_anomaly(
        _make_req(overdue_items, len(overdue), "ACTIVE", overdue_base_score)
    )

    # ── STEP 3: 분석 결과 + 상세 목록 결합 출력 ────────────────────────────

    def _score_bar(score: float) -> str:
        filled = round(score * 10)
        return "█" * filled + "░" * (10 - filled) + f" {score:.2f}"

    def _action_label(action: str, score: float) -> str:
        if action == "ALERT":   return "🔴 위험"
        if action == "MONITOR": return "🟠 주의"
        if score >= 0.4:        return "🟡 관찰"
        return "🟢 정상"

    lines = ["## 🔍 계약 이상 감지 분석 결과\n"]

    # ── 패턴 분석 요약 대시보드 ──────────────────────────────────
    lines.append("### 📊 패턴 분석 점수")
    lines.append(f"| 항목 | 점수 | 판정 |")
    lines.append(f"|------|------|------|")

    # 신규 급증: 이번주 vs 지난주 비교 표시
    surge_label = _action_label(surge_action.get("action",""), surge_score)
    week_compare = ""
    if prev_week_count > 0:
        ratio = len(new_contracts) / prev_week_count
        week_compare = f" (지난주 {prev_week_count}건 → 이번주 {len(new_contracts)}건, {ratio:.1f}배)"
    elif len(new_contracts) > 0:
        week_compare = f" (이번주 {len(new_contracts)}건, 지난주 0건)"
    lines.append(f"| 신규 계약 급증{week_compare} | {_score_bar(surge_score)} | {surge_label} |")

    term_label = _action_label(term_action.get("action",""), term_score)
    lines.append(f"| 단기 해지 급증 (최근 30일 {len(terminated)}건) | {_score_bar(term_score)} | {term_label} |")

    overdue_label = _action_label(overdue_action.get("action",""), overdue_score)
    lines.append(f"| 연체/미납 증가 (이번달 {len(overdue)}건) | {_score_bar(overdue_score)} | {overdue_label} |")
    lines.append("")

    # ── 알림 수준 메시지 ─────────────────────────────────────────
    alert_items = []
    if surge_action.get("action") in ("ALERT", "MONITOR"):
        alert_items.append(f"⚡ **신규 계약**: {surge_msg}")
    if term_action.get("action") in ("ALERT", "MONITOR"):
        alert_items.append(f"⚡ **해지 패턴**: {term_msg}")
    if overdue_action.get("action") in ("ALERT", "MONITOR"):
        alert_items.append(f"⚡ **연체 패턴**: {overdue_msg}")

    if alert_items:
        lines.append("### ⚠️ 이상 패턴 감지")
        lines.extend(alert_items)
        lines.append("")

    # ── 상세 목록 ────────────────────────────────────────────────

    # 연체/미납
    if overdue:
        lines.append(f"### 💸 이번달 연체 계약 ({len(overdue)}건)")
        lines.append("| 건물 | 호수 | 이름 | 납부일 | 경과일 |")
        lines.append("|---|---|---|---|---|")
        for row in overdue[:10]:
            days = row.get("days_overdue", "?")
            lines.append(
                f"| {row.get('building_nm','-')} | {row.get('room_no','-')}호 "
                f"| {row.get('user_nm','-')} "
                f"| 매월 {row.get('payment_day','-')}일 | {days}일 |"
            )
        if len(overdue) > 10:
            lines.append(f"  … 외 {len(overdue)-10}건")
        lines.append("")

    # 장기 미처리
    if pending_long:
        lines.append(f"### 🕐 장기 미처리 계약 신청 ({len(pending_long)}건)")
        lines.append("| 건물 | 호수 | 이름 | 대기일 | 상태 |")
        lines.append("|---|---|---|---|---|")
        for row in pending_long[:10]:
            days = row.get("pending_days", "?")
            lines.append(
                f"| {row.get('building_nm','-')} | {row.get('room_no','-')}호 "
                f"| {row.get('user_nm','-')} "
                f"| {days}일 | {row.get('contract_st','-')} |"
            )
        lines.append("")

    # 단기 해지
    if terminated:
        lines.append(f"### 🚪 최근 30일 해지 계약 ({len(terminated)}건)")
        lines.append("| 건물 | 호수 | 이름 | 계약기간 | 해지일 | 비고 |")
        lines.append("|---|---|---|---|---|---|")
        for row in terminated[:8]:
            days = row.get("contract_days", "?")
            short_flag = "⚡단기해지" if isinstance(days, (int, float)) and days < 30 else ""
            lines.append(
                f"| {row.get('building_nm','-')} | {row.get('room_no','-')}호 "
                f"| {row.get('user_nm','-')} "
                f"| {days}일 | {row.get('created_at','-')} | {short_flag} |"
            )
        if len(terminated) > 8:
            lines.append(f"  … 외 {len(terminated)-8}건")
        lines.append("")

    # 만료 임박
    if expire_soon:
        lines.append(f"### 🔔 30일 내 만료 예정 계약 ({len(expire_soon)}건)")
        lines.append("| 건물 | 호수 | 이름 | 만료일 | 남은일 |")
        lines.append("|---|---|---|---|---|")
        for row in expire_soon[:8]:
            days = row.get("days_left", "?")
            lines.append(
                f"| {row.get('building_nm','-')} | {row.get('room_no','-')}호 "
                f"| {row.get('user_nm','-')} "
                f"| {row.get('contract_end','-')} | {days}일 |"
            )
        lines.append("")

    # 신규 계약 (급증 탐지 시에만 표시)
    if surge_action.get("action") in ("ALERT", "MONITOR") and new_contracts:
        lines.append(f"### 📋 최근 7일 신규 계약 신청 ({len(new_contracts)}건)")
        lines.append("| 건물 | 호수 | 이름 | 상태 | 신청일 |")
        lines.append("|---|---|---|---|---|")
        for row in new_contracts[:8]:
            lines.append(
                f"| {row.get('building_nm','-')} | {row.get('room_no','-')}호 "
                f"| {row.get('user_nm','-')} "
                f"| {row.get('contract_st','-')} "
                f"| {str(row.get('created_at','-'))[:10]} |"
            )
        lines.append("")

    # 이상 없음
    all_clear = (
        not overdue and not pending_long and not terminated and not expire_soon
        and surge_action.get("action") == "ALLOW"
        and term_action.get("action") == "ALLOW"
        and overdue_action.get("action") == "ALLOW"
    )
    if all_clear:
        lines.append("✅ 현재 이상 징후가 감지된 계약이 없습니다. 모든 지표 정상입니다.")

    # 최고 위험 점수
    max_score = max(surge_score, term_score, overdue_score)

    return AiResponse(
        answer="\n".join(lines),
        confidence=round(max_score, 2),
        metadata={
            "buttons": [
                {"label": "📝 계약 관리",  "url": "/admin/contracts",    "icon": "📝"},
                {"label": "💰 미납 현황",  "url": "/admin/pay/payments", "icon": "💰"},
            ],
            "anomaly_scores": {
                "surge":   round(surge_score,   2),
                "termination": round(term_score, 2),
                "overdue": round(overdue_score,  2),
            },
            "anomaly_actions": {
                "surge":   surge_action.get("action"),
                "termination": term_action.get("action"),
                "overdue": overdue_action.get("action"),
            },
            "counts": {
                "new_contracts":  len(new_contracts),
                "terminated":     len(terminated),
                "overdue":        len(overdue),
                "pending_long":   len(pending_long),
                "expire_soon":    len(expire_soon),
            },
        },
    )


_LOW_STOCK_SQL = (
    "SELECT b.building_nm, p.prod_nm, pbs.stock "
    "FROM product_building_stock pbs "
    "JOIN building b ON pbs.building_id = b.building_id "
    "JOIN product p ON pbs.prod_id = p.prod_id "
    "WHERE b.delete_yn = 'N' AND pbs.stock < 5 "
    "ORDER BY b.building_nm, pbs.stock ASC LIMIT 50"
)
_LOW_STOCK_KEYWORDS = [
    "재고부족", "재고 부족", "재고없는", "재고 없는", "품절상품", "품절 상품",
    "부족한재고", "부족한 재고", "재고가부족", "재고가 부족",
    "5개미만", "5개 미만", "부족상품", "부족 상품",
]
_LOW_STOCK_BUTTONS = [{"label": "룸서비스 상품 관리", "url": "/admin/roomservice/room_products", "icon": "📦"}]


def _detect_low_stock_request(prompt: str) -> bool:
    p = prompt.strip().replace(" ", "").lower()
    return any(kw.replace(" ", "").lower() in p for kw in _LOW_STOCK_KEYWORDS)


def _billing_report_month(prompt: str, today: date) -> str:
    explicit = re.search(r"(?<!\d)(\d{4})\s*[-년]\s*(\d{1,2})(?!\d)", prompt)
    if explicit:
        month = date(int(explicit[1]), int(explicit[2]), 1)
    elif month_only := re.search(r"(?<!\d)(\d{1,2})\s*월", prompt):
        month = date(today.year, int(month_only[1]), 1)
    elif re.search(r"지난\s*달|저번\s*달|전월", prompt):
        month = today.replace(day=1) - timedelta(days=1)
    else:
        month = today
    return month.strftime("%Y-%m")


def _run_admin(prompt: str, history: list[dict], admin_id: str, provider: str, slots: dict = None, req: AiRequest = None) -> AiResponse:
    slots = slots or {}
    # nearby_property_search는 이제 Python 서버 자체에서 직방/MOLIT 호출 → market_data 불필요
    _market_data    = slots.get("market_data")    # 구버전 호환용 (있으면 그대로 사용)
    _nearby_request = slots.get("nearby_request") # 구버전 호환용
    # 가격 추천 요청 여부 (query_database 후 nearby_property_search 강제 실행 판단)
    _is_price_query = bool(re.search(
        r"가격\s*추천|월세\s*추천|임대료\s*추천|적정\s*가격|적정\s*월세|시세\s*분석|시세\s*비교|가격\s*분석|적정가",
        prompt
    ))

    # ── 빌딩별 결제 내역 리포트 (LLM 호출 전) ──────────────────────────────────
    _is_billing_report = bool(re.search(
        r"빌딩별\s*결제|건물별\s*결제|각\s*건물.*결제|각\s*빌딩.*결제"
        r"|결제\s*내역\s*문서|결제\s*리포트|결제\s*보고서"
        r"|결제\s*내역\s*생성|결제\s*문서\s*생성|결제\s*내역\s*만들|결제\s*문서\s*만들"
        r"|결제\s*문서\s*생성해|전체\s*결제\s*문서|건물\s*결제\s*문서"
        r"|결제\s*현황\s*문서|청구\s*내역\s*문서"
        r"|billing\s*report|전체\s*결제\s*내역\s*(문서|만들|생성|엑셀)",
        prompt, re.IGNORECASE
    ))
    if _is_billing_report:
        logger.info("[AdminOrchestrator] ★ 빌딩별 결제 리포트 생성")
        try:
            _target_month = _billing_report_month(prompt, datetime.now(ZoneInfo("Asia/Seoul")).date())
        except ValueError:
            return AiResponse(answer="조회 월을 YYYY-MM 형식으로 다시 입력해 주세요.", confidence=0.0)

        from app.services.document.order_form_generator import BillingReportTooLarge, generate_billing_report

        try:
            # 빌딩명 파싱 — DB에서 동적으로 건물 목록 조회
            _bld_map = {}
            for _b in get_buildings():
                _nm = _b.get("building_nm", "")
                if not _nm:
                    continue
                _bld_map[_nm] = _nm  # 영문명 직접 입력
                # 알파벳 suffix 기반 한글 alias 자동 생성 (예: "Uniplace A" → "유니플레이스 A", "A동")
                _suffix_m = re.search(r'\s+([A-Za-z0-9]+)$', _nm)
                if _suffix_m:
                    _sfx = _suffix_m.group(1).upper()
                    _bld_map[f"유니플레이스 {_sfx}"] = _nm
                    _bld_map[f"유니플{_sfx}"] = _nm
                    _bld_map[f"{_sfx}동"] = _nm
            _target_bld = next((_bld_map[name] for name in sorted(_bld_map, key=len, reverse=True)
                                if name.casefold() in prompt.casefold()), None)

            summary   = generate_billing_report(admin_id=admin_id, target_month=_target_month, building_nm=_target_bld)
            month_label = summary.get("month", "")
            bld_label   = (_target_bld + " ") if _target_bld else "전체 빌딩 "
            fname       = summary.get("file_name", "")
            mc_total    = summary.get("mc_total", 0)
            pay_total   = summary.get("pay_total", 0)
            buildings   = ", ".join(summary.get("buildings", []))

            answer_text = (
                "✅ " + bld_label + month_label + " 결제 내역 리포트가 생성되었습니다.\n\n"
                "🏢 대상 빌딩: " + (buildings or bld_label.strip()) + "\n"
                "📋 월세·관리비 청구: " + str(summary.get("mc_count", 0)) + "건 / " + format(mc_total, ",") + "원\n"
                "💳 기타 실결제: " + str(summary.get("pay_count", 0)) + "건 / " + format(pay_total, ",") + "원\n\n"
                "📥 파일: " + fname
            )
            dl_url = summary.get("download_url", "")
            return AiResponse(
                answer=answer_text,
                confidence=0.98,
                metadata={
                    "file_id":      summary.get("file_id"),
                    "file_name":    fname,
                    "download_url": dl_url,
                    "buttons": [
                        {"label": "📥 엑셀 다운로드", "url": (dl_url or (f"/api/files/{summary.get('file_id')}/download" if summary.get("file_id") else "")), "icon": "📥"},
                        {"label": "결제 내역 관리",   "url": "/admin/pay/payments", "icon": "💳"},
                    ],
                },
            )
        except BillingReportTooLarge:
            return AiResponse(answer="조회 건수가 많습니다. 건물을 지정해 다시 요청해 주세요.", confidence=0.0)
        except Exception as _e:
            logger.error("[AdminOrchestrator] 빌딩 결제 리포트 실패: type=%s", type(_e).__name__)
            return AiResponse(
                answer="결제 리포트 생성 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
                confidence=0.0,
            )

    # ── 결제 문서화 요청 강제 처리 (LLM 호출 전) ──────────────────────────────
    _is_payment_doc_query = bool(re.search(
        r"결제\s*내역\s*문서|결제\s*자동\s*문서|결제\s*문서화|발주\s*문서|결제\s*요약\s*문서|"
        r"payment\s*summary|결제\s*정리|발주서\s*정리|결제내역\s*정리|엑셀.*결제|결제.*엑셀",
        prompt, re.IGNORECASE
    ))
    if _is_payment_doc_query:
        logger.info("[AdminOrchestrator] ★ 결제 문서화 강제처리")
        try:
            from app.services.document.payment_summary_doc import make_payment_summary

            _pay_req = req if req is not None else AiRequest(prompt=prompt, slots=slots or {})
            answer, meta = make_payment_summary(_pay_req)
            draft_path  = meta.get("draft_path", "")
            draft_type  = meta.get("draft_type", "")
            file_id     = meta.get("file_id")
            xlsx_fname  = meta.get("xlsx_file_name")
            dl_url      = meta.get("download_url")
            if not dl_url and file_id:
                dl_url = f"/api/files/{file_id}/download"

            # 다운로드 안내 문구
            dl_text = ""
            if xlsx_fname:
                dl_text = f"\n\n📥 **엑셀 다운로드**: {xlsx_fname}"

            buttons = [{"label": "결제 내역 관리", "url": "/admin/pay/payments", "icon": "💳"}]
            if xlsx_fname:
                buttons.append({"label": "📥 엑셀 다운로드", "url": dl_url or "", "icon": "📥"})

            return AiResponse(
                answer=f"✅ 결제 문서가 자동 생성되었습니다.\n{answer}{dl_text}",
                confidence=0.97,
                metadata={
                    "draft_path": draft_path,
                    "draft_type": draft_type,
                    "file_id": file_id,
                    "xlsx_file_name": xlsx_fname,
                    "download_url": dl_url,
                    "buttons": buttons,
                },
            )
        except Exception as _e:
            logger.error("[AdminOrchestrator] 결제 문서화 실패: type=%s", type(_e).__name__)
            return AiResponse(
                answer="결제 문서 생성 중 오류가 발생했습니다. 엑셀 파일이 data/payments/raw 폴더에 있는지 확인해 주세요.",
                confidence=0.0,
            )

    # ── 가격 추천 요청 강제 처리 (LLM 호출 전) ──────────────────────────────
    if _is_price_query:
        # 프롬프트에서 건물명/호수 파싱
        # 건물 매핑 동적 생성
        _building_map = {}
        for _b in get_buildings():
            _nm = _b.get("building_nm", "")
            if not _nm:
                continue
            _building_map[_nm] = _nm
            import re as _re
            _suffix_m = _re.search(r'\s+([A-Za-z0-9]+)$', _nm)
            if _suffix_m:
                _sfx = _suffix_m.group(1).upper()
                _building_map[f"유니플레이스 {_sfx}"] = _nm
                _building_map[f"유니플{_sfx}"] = _nm
                _building_map[_sfx] = _nm   # "A", "B" 단독 입력도 허용
        _building_nm = None
        for k, v in _building_map.items():
            if k in prompt:
                _building_nm = v
                break
        _room_no_m = re.search(r"(\d{3,4})\s*호", prompt)
        _room_no = _room_no_m.group(1) if _room_no_m else None

        if _building_nm and _room_no:
            logger.info("[AdminOrchestrator] 가격추천 강제처리")
            _sql = (
                f"SELECT r.room_id, r.room_no, r.room_type, r.rent_type, r.room_size, "
                f"r.rent_price, r.deposit, r.floor, b.building_addr, b.building_nm "
                f"FROM rooms r JOIN building b ON r.building_id=b.building_id "
                f"WHERE r.room_no={_room_no} AND b.building_nm LIKE '%{_building_nm}%' "
                f"AND r.delete_yn='N' LIMIT 1"
            )
            _db_result = execute_tool(
                tool_name="query_database_admin",
                tool_args={"sql": _sql, "description": f"{_building_nm} {_room_no}호 방 정보 조회"},
                user_id=admin_id,
            )
            _rows = (_db_result.get("data") or []) if _db_result.get("success") else []
            logger.info("[AdminOrchestrator] 가격추천 DB조회 결과: rows=%d", len(_rows))

            # ✅ 방이 없는 경우 — LLM으로 넘기지 않고 즉시 명확한 메시지 반환
            if not _rows:
                return AiResponse(
                    answer=(
                        f"⚠️ **{_building_nm} {_room_no}호**를 찾을 수 없습니다.\n\n"
                        f"해당 호실이 DB에 존재하지 않거나 삭제된 방입니다.\n"
                        f"호실 번호를 다시 확인해 주세요."
                    ),
                    confidence=1.0,
                    metadata={"buttons": [{"label": "방 목록 관리", "url": "/admin/property/rooms", "icon": "🏠"}]},
                )

            if _rows:
                _row = _rows[0]
                _building_addr = _row.get("building_addr") or ""
                if not _building_addr:
                    return AiResponse(
                        answer=(
                            f"⚠️ **{_building_nm} {_room_no}호** 정보는 있으나 "
                            f"건물 주소가 DB에 등록되어 있지 않아 시세 분석을 할 수 없습니다.\n\n"
                            f"건물 정보에서 주소를 먼저 등록해 주세요."
                        ),
                        confidence=1.0,
                        metadata={"buttons": [{"label": "건물 관리", "url": "/admin/property/buildings", "icon": "🏢"}]},
                    )
                if _building_addr:
                    _rent_price_raw = _row.get("rent_price") or 0
                    try:
                        _rp = int(float(_rent_price_raw))
                        _rent_wan = _rp // 10000 if _rp > 1000 else _rp
                    except Exception:
                        _rent_wan = 0
                    _deposit_raw = _row.get("deposit") or 0
                    try:
                        _dep = int(float(_deposit_raw))
                        _deposit_wan = _dep // 10000 if _dep > 1000 else _dep
                    except Exception:
                        _deposit_wan = 0
                    _nearby_args = {
                        "address":           _building_addr,
                        "room_type":         _row.get("room_type") or "one_room",
                        "rent_type":         _row.get("rent_type") or "monthly_rent",
                        "room_size_sqm":     float(_row.get("room_size") or 0) or None,
                        "current_price_wan": _rent_wan,
                        "deposit_wan":       _deposit_wan,
                        "floor":             str(_row.get("floor") or ""),
                        "room_id":           _row.get("room_id"),
                    }
                    _property_result = execute_nearby_property_search(_nearby_args)
                    _formatted = format_nearby_property_result(_property_result)
                    logger.info("[AdminOrchestrator] ★ 가격추천 강제처리 완료 type=%s", _property_result.get("__type"))
                    return AiResponse(
                        answer=_formatted,
                        confidence=0.95,
                        metadata={"tools": ["query_database_admin", "nearby_property_search"]},
                    )

    # ── 계약 이상 감지 요청 강제 처리 (LLM 호출 전) ──────────────────────────
    if _detect_contract_anomaly_request(prompt):
        return _run_contract_anomaly_check(admin_id)

    # ── 룸서비스 주문 명령 선제 감지 (LLM 호출 전) ───────────────────────────
    # 관리자가 실수로 주문 요청을 하거나, 입주민이 어드민 챗봇에 주문 요청했을 때
    # LLM이 "접수했습니다" 같은 오해 응답을 생성하지 않도록 차단.
    _order_verbs = [
        "갖다 줘", "갖다줘", "가져다 줘", "가져다줘",
        "보내줘", "보내 줘", "배달해줘", "배달해 줘",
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
        "청소", "세탁", "laundry",
    ]
    _db_products = get_products()
    _product_keywords = (
        [p["prod_nm"].lower() for p in _db_products if p.get("prod_nm")]
        if _db_products else _fallback_keywords
    )
    _prompt_lower = prompt.lower()
    _has_verb = any(v in prompt for v in _order_verbs)
    _has_product = any(p in _prompt_lower for p in _product_keywords)
    _is_rs_order = (
        (_has_verb and _has_product)
        or (("내 방" in prompt or "방으로" in prompt) and (_has_verb or _has_product))
    )
    if _is_rs_order:
        logger.info("[AdminOrchestrator] 룸서비스 주문 명령 감지 → 안내 메시지 반환")
        return AiResponse(
            answer=(
                "룸서비스 주문은 어드민 챗봇에서 처리할 수 없습니다. "
                "입주민 앱에서 직접 주문해 주세요. "
                "주문 내역은 아래 관리자 페이지에서 확인하실 수 있습니다."
            ),
            confidence=1.0,
            metadata={"action_buttons": [{"label": "룸서비스 주문 목록", "url": "/admin/roomservice/room_orders", "icon": "🛒"}]},
        )

    # ── 페이지 안내 요청 강제 처리 (LLM 호출 전) ─────────────────────────────
    _page_button = _detect_page_request(prompt)
    if _page_button:
        label, url, icon = _page_button
        return AiResponse(
            answer=f"{label} 페이지로 이동하시려면 아래 버튼을 이용하세요.",
            confidence=1.0,
            metadata={"buttons": [{"label": label, "url": url, "icon": icon}]},
        )

    # ── 재고 부족 요청 강제 처리 (LLM 호출 전 — tool 미선택 오류 방지) ────────
    if _detect_low_stock_request(prompt):
        result = execute_tool(
            tool_name="query_database_admin",
            tool_args={"sql": _LOW_STOCK_SQL, "description": "재고 부족 상품 조회"},
            user_id=admin_id,
        )
        rows = result.get("data") or [] if result.get("success") else []
        if not result.get("success"):
            answer = "재고 조회 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."
        elif not rows:
            answer = "✅ 현재 재고 부족(5개 미만) 상품이 없습니다. 모든 상품 재고 정상입니다."
        else:
            lines = [f"⚠️ **재고 부족 상품** (5개 미만, 총 {len(rows)}개)\n"]
            cur_b = None
            for row in rows:
                b = row.get("building_nm", "?")
                if b != cur_b:
                    lines.append(f"\n🏢 **{b}**")
                    cur_b = b
                stock = int(row.get("stock", 0))
                icon_s = "⛔ 품절" if stock == 0 else f"⚠️ {stock}개"
                lines.append(f"  • {row.get('prod_nm', '-')}: {icon_s}")
            answer = "\n".join(lines)
        return AiResponse(
            answer=answer,
            confidence=1.0,
            metadata={"buttons": _LOW_STOCK_BUTTONS},
        )

    # ── 건물 목록 동적 조회 ────────────────────────────────────────────────────
    _buildings = get_buildings()
    _building_names = [b["building_nm"] for b in _buildings if b.get("building_nm")]
    _building_list = " / ".join(_building_names) if _building_names else "Uniplace A / Uniplace B / Uniplace C"
    _building_list_example = _building_names[0] if _building_names else "Uniplace A"

    system_prompt = _ADMIN_SYSTEM_PROMPT_TEMPLATE.format(
        today=datetime.now(ZoneInfo("Asia/Seoul")).date().isoformat(),
        admin_id=admin_id,
        DB_SCHEMA=DB_SCHEMA,
        building_list=_building_list,
        building_list_example=_building_list_example,
    )
    # ── 동적 alias 섹션 주입 (건물/공용공간/상품 목록) ───────────────────────
    _alias_section = build_system_prompt_section()
    if _alias_section:
        system_prompt += _alias_section

    endpoint = configured_chat_endpoint(provider if provider in {"gemini", "groq"} else "openai")
    if endpoint is None:
        return AiResponse(
            answer="관리자 AI 서비스 설정이 필요합니다.", confidence=0.0,
            metadata=model_failure_metadata("not_configured"),
        )
    primary_model = {
        "gemini": settings.gemini_model, "groq": settings.groq_model,
    }.get(provider, settings.openai_model)

    # 히스토리 맥락 강화 — 짧은 후속 답변도 이전 대화와 연결
    context_instruction = ""
    if history and len(history) >= 2:
        last_assistant = ""
        last_user_prompt = ""
        for h in reversed(history):
            if h.get("role") == "assistant" and not last_assistant:
                last_assistant = h.get("content", "")
            elif h.get("role") == "user" and not last_user_prompt:
                last_user_prompt = h.get("content", "")
            if last_assistant and last_user_prompt:
                break
        if last_assistant:
            context_instruction = (
                "\n\n⚠️ [대화 맥락 필수 참조]\n"
                f"직전 assistant 답변: \"{last_assistant[:300]}\"\n"
                f"직전 user 질문: \"{last_user_prompt[:100]}\"\n"
                f"현재 user 입력: \"{prompt}\"\n"
                "★ 현재 입력이 짧더라도(예: '3개월', '유니플레이스A 2월') 반드시 직전 대화 맥락과 연결하여 처리하세요. "
                "새로운 주제로 해석하지 마세요. 직전에 질문한 내용의 후속 답변입니다."
            )

    messages = [{"role": "system", "content": system_prompt + context_instruction}]
    for h in (history or []):
        if h.get("role") in ("user", "assistant"):
            messages.append({"role": h["role"], "content": h.get("content", "")})
    messages.append({"role": "user", "content": prompt})

    tool_definitions = _get_tool_definitions()

    # ── Step 1: Tool 선택 ────────────────────────────────────────────────────
    resp1, used_model = _call_with_fallback(endpoint, provider, primary_model, {
        "messages": messages,
        "tools": tool_definitions,
        "tool_choice": "auto",
        "max_tokens": 1000,
        "temperature": 0.2,
    })

    if resp1 is None:
        return AiResponse(answer="AI 서비스 일시 불가합니다.", confidence=0.0)

    choice1 = resp1.choices[0]

    if not (choice1.finish_reason == "tool_calls" and choice1.message.tool_calls):
        answer = (choice1.message.content or "").strip()
        answer, used_model = _sanitize_answer_with_guard(
            endpoint, provider, used_model, prompt, answer
        )

        # ★ LLM이 tool을 호출하는 대신 텍스트로 "admin_stats(...)" 같이 출력한 경우 감지
        # → tool_choice="required"로 강제 재시도
        _looks_like_tool_text = bool(re.search(
            r"admin_stats\s*\(|query_database\s*\(|nearby_property_search\s*\(",
            answer
        ))
        _needs_tool = bool(re.search(
            r"현황|통계|조회|미납|민원|계약|결제|예약|재고|점유율|입주|회원|배너|제휴|가격|시세|월세|분석"
            r"|만료|공실|방.*있|무슨.*방|어떤.*방|방.*목록|호실|호수"
            r"|게시글|게시판|커뮤니티|인기.*글|좋아요|댓글|조회수|공지사항|최신.*글|최근.*글",
            prompt
        ))

        if _looks_like_tool_text or (_needs_tool and not answer or len(answer) < 20):
            # tool_choice="required"로 강제 재시도
            logger.info("[AdminOrchestrator] ★ LLM이 tool 미호출 → tool_choice=required 재시도")
            resp1_retry, used_model = _call_with_fallback(endpoint, provider, used_model, {
                "messages": messages,
                "tools": tool_definitions,
                "tool_choice": "required",
                "max_tokens": 1000,
                "temperature": 0.1,
            })
            if resp1_retry and resp1_retry.choices[0].finish_reason == "tool_calls" and resp1_retry.choices[0].message.tool_calls:
                choice1 = resp1_retry.choices[0]
                # 아래 tool_calls 처리로 fall-through
            else:
                answer, used_model = _sanitize_answer_with_guard(
                    endpoint, provider, used_model, prompt, answer
                )
                clean, buttons = _extract_buttons(answer)
                return AiResponse(answer=clean, confidence=0.9, metadata={"buttons": buttons, "model": used_model})
        else:
            answer, used_model = _sanitize_answer_with_guard(
                endpoint, provider, used_model, prompt, answer
            )
            clean, buttons = _extract_buttons(answer)
            return AiResponse(answer=clean, confidence=0.9, metadata={"buttons": buttons, "model": used_model})

    tool_calls = choice1.message.tool_calls
    if tool_calls and all(tc.function.name == "rag_search" for tc in tool_calls):
        return answer_policy_tool((getattr(tc.function, "arguments", None) for tc in tool_calls), prompt)
    logger.info("[AdminOrchestrator] tools=%s model=%s",
                [tool_log_name(tc.function.name) for tc in tool_calls], used_model)

    # ── Step 2: Tool 실행 (최대 3라운드 — query_database → nearby_property_search 연속 지원) ──
    messages.append(choice1.message)
    all_context = []
    MAX_ROUNDS = 3

    all_tool_names: list[str] = []
    policy_lookup = PolicyLookup([])

    for _round in range(MAX_ROUNDS):
        # 이번 라운드에서 실행할 tool_calls
        for tc in tool_calls:
            tool_name = tc.function.name
            all_tool_names.append(tool_name)
            try:
                args = json.loads(tc.function.arguments or "{}")
            except Exception:
                args = {}

            # ── 웹 검색 ─────────────────────────────────────────────────────
            if tool_name == "web_search":
                query = args.get("query", "")
                topic = args.get("topic", "general")
                search_result = execute_web_search(query, topic)
                formatted_text = format_web_search_result(search_result)
                # 검색 결과가 너무 길면 상위 3개만 사용 (입력 토큰 절약 → 출력 잘림 방지)
                if len(formatted_text) > 2000:
                    lines = formatted_text.split("\n\n")
                    formatted_text = "\n\n".join(lines[:4])
                formatted_text += "\n\n★ 위 검색 결과의 출처 URL을 답변에 반드시 포함하세요. 형식: 📎 출처: URL"
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": formatted_text})
                all_context.append(f"[web_search:{query}] {formatted_text[:200]}")

            # ── RAG 검색 ────────────────────────────────────────────────────
            elif tool_name == "rag_search":
                found = retrieve_policy(policy_tool_query(args) or prompt)
                policy_lookup = policy_lookup.merge(found)
                context_docs = policy_tool_context(found)
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": "\n".join(context_docs)})
                all_context.extend(context_docs)

            # ── 주변 부동산 매물 조회 (가격 추천) ───────────────────────────
            elif tool_name == "nearby_property_search":
                # 프론트가 이미 수집한 market_data가 있으면 args에 주입 (2단계)
                if _market_data is not None:
                    args["market_data"] = _market_data
                if _nearby_request and not args.get("address"):
                    args.update(_nearby_request)
                logger.info("[AdminOrchestrator] nearby_property_search market_count=%d",
                            len(_market_data) if _market_data else 0)
                property_result = execute_nearby_property_search(args)
                formatted_text = format_nearby_property_result(property_result)
                # ★★★ 핵심: nearby_property_search 결과는 LLM에게 넘기지 않고 즉시 반환
                # LLM이 마커(__NEEDS_MARKET_DATA__ / __PRICE_REPORT__)를 무시하거나
                # "잠시만 기다려 주세요" 같은 자체 텍스트로 덮어쓰는 것을 방지
                logger.info("[AdminOrchestrator] nearby result type=%s, returning directly",
                            property_result.get("__type"))
                return AiResponse(
                    answer=formatted_text,
                    confidence=0.95,
                    metadata={"tools": all_tool_names + [tool_name], "model": used_model},
                )

            # ── admin_stats ──────────────────────────────────────────────────
            elif tool_name == "admin_stats":
                try:
                    tool_msg = _handle_admin_stats(args, admin_id, tc.id)
                except Exception as e:
                    logger.error("[AdminOrchestrator] admin_stats 실행 오류 type=%s", type(e).__name__)
                    tool_msg = {"role": "tool", "tool_call_id": tc.id,
                                "content": json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)}
                messages.append(tool_msg)
                all_context.append(f"[admin_stats] {tool_msg['content'][:300]}")
                # ★ admin_stats도 LLM 재호출 없이 직접 포맷해서 반환
                # LLM이 빈 content를 내놓는 경우를 방어
                try:
                    stats_data = json.loads(tool_msg["content"])
                    formatted_answer = _format_admin_stats_answer(args, stats_data)
                except Exception:
                    formatted_answer = None
                if formatted_answer:
                    all_tool_names.append(tool_name)
                    clean, buttons = _extract_buttons(formatted_answer)
                    return AiResponse(
                        answer=clean,
                        confidence=0.95,
                        metadata={"buttons": buttons, "tools": all_tool_names, "model": used_model},
                    )
                else:
                    # formatted_answer가 None인 경우 — raw 데이터로 직접 답변 생성
                    all_tool_names.append(tool_name)
                    try:
                        stats_data = json.loads(tool_msg["content"])
                        rows = stats_data.get("data") or []
                        metric = args.get("metric", "")
                        period_label = {"today": "오늘", "week": "이번 주", "month": "이번 달", "all": "전체"}.get(args.get("period", "all"), "전체")
                        if rows:
                            raw_answer = f"**{period_label} {metric} 조회 결과** — {len(rows)}건\n"
                            raw_answer += "\n".join(
                                " | ".join(f"{k}: {v}" for k, v in r.items() if v is not None)
                                for r in rows[:15]
                            )
                        else:
                            raw_answer = f"✅ {period_label} {metric} 데이터가 없습니다."
                    except Exception:
                        raw_answer = "조회가 완료됐으나 결과를 표시할 수 없습니다."
                    return AiResponse(
                        answer=raw_answer,
                        confidence=0.9,
                        metadata={"tools": all_tool_names, "model": used_model},
                    )

            # ── query_database / classify_complain_priority ──────────────────
            else:
                if "sql" in args:
                    args["sql"] = _normalize_prod_nm_in_sql(args["sql"])
                result = execute_tool(
                    tool_name="query_database_admin" if tool_name == "query_database" else tool_name,
                    tool_args=args,
                    user_id=admin_id,
                )
                _fmt_name = "query_database" if tool_name == "query_database" else tool_name
                formatted = format_tool_result(_fmt_name, result)
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(formatted, ensure_ascii=False)})
                all_context.append(f"[{tool_name}] {json.dumps(formatted, ensure_ascii=False)[:300]}")

                # ★ 가격추천 컨텍스트 감지: query_database로 방 정보 조회 완료 시
                # LLM이 nearby_property_search를 건너뛰는 경우를 방어하기 위해
                # 방 정보(building_addr 포함)가 있으면 강제로 nearby_property_search 실행
                if (
                    tool_name == "query_database"
                    and _is_price_query
                    and "nearby_property_search" not in all_tool_names
                ):
                    rows = result.get("data") or [] if result.get("success") else []
                    if rows and isinstance(rows, list) and len(rows) > 0:
                        row = rows[0]
                        building_addr = row.get("building_addr") or row.get("addr") or ""
                        if building_addr:
                            logger.info("[AdminOrchestrator] 가격추천 강제실행")
                            rent_price_raw = row.get("rent_price") or 0
                            try:
                                rent_wan = int(float(rent_price_raw)) // 10000 if int(float(rent_price_raw)) > 1000 else int(float(rent_price_raw))
                            except Exception:
                                rent_wan = 0
                            nearby_args = {
                                "address":           building_addr,
                                "room_type":         row.get("room_type") or "one_room",
                                "rent_type":         row.get("rent_type") or "monthly_rent",
                                "room_size_sqm":     float(row.get("room_size") or 0) or None,
                                "current_price_wan": rent_wan,
                                "room_id":           row.get("room_id"),
                            }
                            if _market_data is not None:
                                nearby_args["market_data"] = _market_data
                            property_result = execute_nearby_property_search(nearby_args)
                            formatted_text = format_nearby_property_result(property_result)
                            logger.info("[AdminOrchestrator] ★ nearby 강제실행 결과 type=%s", property_result.get("__type"))
                            all_tool_names.append("nearby_property_search")
                            return AiResponse(
                                answer=formatted_text,
                                confidence=0.95,
                                metadata={"tools": all_tool_names, "model": used_model},
                            )

            logger.info("[AdminOrchestrator] round=%d tool=%s", _round, tool_log_name(tool_name))

        # ── 다음 라운드: AI가 또 tool을 호출하는지 확인 ───────────────────────
        resp_next, used_model = _call_with_fallback(endpoint, provider, used_model, {
            "messages": messages,
            "tools": tool_definitions,
            "tool_choice": "auto",
            "max_tokens": 4096,
            "temperature": 0.3,
        })

        if resp_next is None:
            return AiResponse(
                answer="조회는 완료됐으나 응답 생성 중 오류가 발생했습니다.",
                confidence=0.5,
                metadata={"context": all_context},
            )

        choice_next = resp_next.choices[0]

        # tool_calls가 없으면 최종 답변 → 반환
        if not (choice_next.finish_reason == "tool_calls" and choice_next.message.tool_calls):
            answer = (choice_next.message.content or "").strip()

            # ★ 가격추천인데 nearby_property_search를 실행 안 했고 answer가 비어있는 경우
            # → all_context에서 방 정보 추출해 강제 실행
            if _is_price_query and "nearby_property_search" not in all_tool_names:
                room_info = _extract_room_from_context(all_context)
                if room_info and room_info.get("building_addr"):
                    logger.info("[AdminOrchestrator] ★ 최종답변 단계에서 nearby 강제실행")
                    nearby_args = {
                        "address":           room_info["building_addr"],
                        "room_type":         room_info.get("room_type", "one_room"),
                        "rent_type":         room_info.get("rent_type", "monthly_rent"),
                        "room_size_sqm":     room_info.get("room_size"),
                        "current_price_wan": room_info.get("rent_wan"),
                        "room_id":           room_info.get("room_id"),
                    }
                    if _market_data is not None:
                        nearby_args["market_data"] = _market_data
                    property_result = execute_nearby_property_search(nearby_args)
                    return AiResponse(
                        answer=format_nearby_property_result(property_result),
                        confidence=0.95,
                        metadata={"tools": all_tool_names + ["nearby_property_search"], "model": used_model},
                    )

            answer, used_model = _sanitize_answer_with_guard(
                endpoint, provider, used_model, prompt, answer, all_context
            )

            if not answer:
                # tool은 실행됐으나 LLM 최종 답변이 비어있는 경우
                # all_context에서 결과 요약 추출
                if all_context:
                    ctx_preview = " | ".join(all_context[:2])
                    answer = f"조회 결과: {ctx_preview[:200]}"
                else:
                    answer = "데이터를 조회했으나 결과가 없습니다."
            clean, buttons = _extract_buttons(answer)
            metadata = {"buttons": buttons, "tools": all_tool_names, "model": used_model}
            if "rag_search" in all_tool_names:
                metadata.update(policy_metadata(policy_lookup))
                if not policy_lookup.excerpts:
                    clean = f"{empty_policy_message(policy_lookup)}\n\n{clean}"
            return AiResponse(
                answer=clean,
                confidence=0.95,
                metadata=metadata,
            )

        # 다음 라운드 tool_calls 준비
        messages.append(choice_next.message)
        tool_calls = choice_next.message.tool_calls
        logger.info("[AdminOrchestrator] next round tools=%s",
                    [tool_log_name(tc.function.name) for tc in tool_calls])

    # MAX_ROUNDS 초과 시 강제 최종 응답
    resp_final, used_model_f = _call_with_fallback(endpoint, provider, used_model, {
        "messages": messages,
        "max_tokens": 4096,
        "temperature": 0.3,
    })
    if resp_final is None:
        return AiResponse(answer="응답 생성 오류.", confidence=0.3)
    answer = (resp_final.choices[0].message.content or "").strip()
    answer, used_model_f = _sanitize_answer_with_guard(
        endpoint, provider, used_model_f, prompt, answer, all_context
    )
    clean, buttons = _extract_buttons(answer)
    metadata = {"buttons": buttons, "tools": all_tool_names, "model": used_model_f}
    if "rag_search" in all_tool_names:
        metadata.update(policy_metadata(policy_lookup))
        if not policy_lookup.excerpts:
            clean = f"{empty_policy_message(policy_lookup)}\n\n{clean}"
    return AiResponse(
        answer=clean,
        confidence=0.9,
        metadata=metadata,
    )


# 상품명(prod_nm) 한글↔영문 양방향 매핑 (어드민용)
# _PROD_NAME_ALIASES → alias_registry.PROD_NAME_ALIASES 로 이전


def _normalize_prod_nm_in_sql(sql: str) -> str:
    """prod_nm LIKE '%키워드%' → (prod_nm LIKE '%한글%' OR prod_nm LIKE '%영문%') 확장.
    하드코딩 목록(_PROD_NAME_ALIASES) + DB 동적 목록(get_dynamic_prod_aliases) 합산 적용.
    """
    import re as _re_prod
    if not sql or "prod_nm" not in sql.lower():
        return sql
    combined = _PROD_NAME_ALIASES + get_dynamic_prod_aliases()
    pattern = _re_prod.compile(r"(?:[a-z_]+\.)?prod_nm\s+LIKE\s+'%([^%']+)%'", _re_prod.IGNORECASE)
    def _wrap(m):
        col = "prod_nm"
        raw_kw = m.group(1).strip()
        kw = raw_kw.replace(" ", "").lower()  # 공백 제거 후 비교
        for keywords, kor, eng in combined:
            if kw in [k.replace(" ", "").lower() for k in keywords]:
                if kor.lower() == eng.lower():
                    clean_kor = kor.replace(" ", "")
                    if clean_kor != kor:
                        return f"({col} LIKE '%{kor}%' OR {col} LIKE '%{clean_kor}%')"
                    return m.group(0)
                return f"({col} LIKE '%{kor}%' OR {col} LIKE '%{eng}%')"
        # alias 없는 경우 — 입력 공백 제거 버전으로 OR 확장
        clean_kw = raw_kw.replace(" ", "")
        if clean_kw != raw_kw:
            return f"({col} LIKE '%{raw_kw}%' OR {col} LIKE '%{clean_kw}%')"
        return m.group(0)
    return pattern.sub(_wrap, sql)



# _clean_function_call_text, _is_tool_call_json, _is_structured_tool_text
# → llm_sanitizer.py로 분리됨 (import는 파일 상단 참조)


def _regenerate_plain_answer(
    endpoint,
    provider: str,
    model: str,
    prompt: str,
    all_context: list[str] | None = None,
) -> tuple[str | None, str]:
    context_text = "\n".join((all_context or [])[:8]).strip()
    user_content = prompt
    if context_text:
        user_content = (
            f"{prompt}\n\n[참고 데이터]\n{context_text}\n\n"
            "위 참고 데이터를 바탕으로 답변하세요."
        )
    regen_messages = [
        {
            "role": "system",
            "content": (
                "당신은 UNI PLACE 관리자 AI입니다. "
                "반드시 한국어 자연어 문장으로만 답변하세요. "
                "JSON, 코드블록, 함수호출 텍스트(<function=...>, tool_code, [{\"name\":...}])를 절대 출력하지 마세요."
            ),
        },
        {
            "role": "user",
            "content": user_content,
        },
    ]
    resp, used_model = _call_with_fallback(
        endpoint,
        provider,
        model,
        {"messages": regen_messages, "temperature": 0.2, "max_tokens": 1200},
    )
    if resp is None:
        return None, used_model
    answer = (resp.choices[0].message.content or "").strip()
    answer = _clean_function_call_text(answer)
    if not answer or _is_structured_tool_text(answer):
        return None, used_model
    return answer, used_model


def _sanitize_answer_with_guard(
    endpoint,
    provider: str,
    model: str,
    prompt: str,
    answer: str,
    all_context: list[str] | None = None,
) -> tuple[str, str]:
    cleaned = _clean_function_call_text(answer)
    if not cleaned or _is_structured_tool_text(cleaned):
        regen, regen_model = _regenerate_plain_answer(endpoint, provider, model, prompt, all_context)
        if regen:
            return regen, regen_model
    return cleaned, model


def _extract_buttons(answer: str) -> tuple[str, list[dict]]:
    """일반 챗봇과 동일한 버튼 파싱 로직."""
    import re, json as _json

    buttons = []
    clean_answer = answer

    pattern1 = r'__BUTTONS__\s*(\[.*?\])'
    match = re.search(pattern1, answer, re.DOTALL)
    if match:
        try:
            raw_buttons = match.group(1).replace("{{", "{").replace("}}", "}")
            parsed = _json.loads(raw_buttons)
            if isinstance(parsed, list):
                buttons = [b for b in parsed if isinstance(b, dict) and b.get("url")]
        except Exception:
            pass
        clean_answer = answer[:match.start()].strip()
        return clean_answer, buttons

    pattern2 = r'<button\s+label=["\']([^"\']*)["\']\\s+url=["\']([^"\']*)["\'](?:\s+icon=["\']([^"\']*)["\'])?\s*(?:/>|>.*?</button>)'
    btn_matches = re.findall(pattern2, answer, re.DOTALL | re.IGNORECASE)
    if btn_matches:
        for label, url, icon in btn_matches:
            buttons.append({"label": label, "url": url, "icon": icon or "🔗"})
        clean_answer = re.sub(pattern2, '', answer, flags=re.DOTALL | re.IGNORECASE).strip()
        return clean_answer, buttons

    stripped = answer.strip()
    stripped_norm = stripped.replace("{{", "{").replace("}}", "}")
    json_arr_pattern = r'(\[\s*\{\s*"label".*?\]\s*)$'
    arr_match = re.search(json_arr_pattern, stripped_norm, re.DOTALL)
    if arr_match:
        try:
            parsed = _json.loads(arr_match.group(1))
            if isinstance(parsed, list):
                buttons = [b for b in parsed if isinstance(b, dict) and b.get("url")]
                clean_answer = stripped[:arr_match.start()].strip()
                if buttons:
                    return clean_answer, buttons
        except Exception:
            pass

    return answer.strip(), []

def _extract_room_from_context(all_context: list[str]) -> dict | None:
    """
    all_context에서 query_database 결과를 파싱해 방 정보(building_addr 등)를 추출.
    nearby_property_search 강제 실행 시 사용.
    """
    for ctx in all_context:
        if "[query_database]" not in ctx:
            continue
        try:
            # "[query_database] {json}" 형식에서 JSON 부분 추출
            json_start = ctx.index('{')
            data = json.loads(ctx[json_start:])
            rows = data.get("data") or data.get("rows") or []
            if not rows and isinstance(data.get("result"), list):
                rows = data["result"]
            if not rows:
                continue
            row = rows[0] if isinstance(rows, list) else rows
            building_addr = row.get("building_addr") or row.get("addr") or ""
            if not building_addr:
                continue
            rent_price_raw = row.get("rent_price") or 0
            try:
                rp = int(float(rent_price_raw))
                rent_wan = rp // 10000 if rp > 1000 else rp
            except Exception:
                rent_wan = 0
            return {
                "building_addr": building_addr,
                "room_type":     row.get("room_type") or "one_room",
                "rent_type":     row.get("rent_type") or "monthly_rent",
                "room_size":     float(row.get("room_size") or 0) or None,
                "rent_wan":      rent_wan,
                "room_id":       row.get("room_id"),
            }
        except Exception as e:
            logger.debug("[AdminOrchestrator] Room context parsing failed type=%s", type(e).__name__)
    return None


def _format_admin_stats_answer(args: dict, stats_data: dict) -> str | None:
    """
    admin_stats tool result를 사람이 읽기 좋은 텍스트로 변환.
    LLM 재호출 없이 직접 포맷.

    SQL 컬럼 매핑:
      all  쿼리: user_nm, building_nm, room_no, unpaid_months, total_unpaid
      month/today/week 쿼리: user_nm, building_nm, room_no, billing_dt, charge_type, price
    """
    metric  = args.get("metric", "")
    period  = args.get("period", "all")
    rows    = stats_data.get("data") or []
    success = stats_data.get("success", False)

    if not success:
        err = stats_data.get("error", "조회 실패")
        return f"조회 중 오류가 발생했습니다: {err}"

    period_label = {"today": "오늘", "week": "이번 주", "month": "이번 달", "all": "전체"}.get(period, period)

    # ── 미납 현황 ─────────────────────────────────────────────────────────────
    if metric == "unpaid_charges":
        if not rows:
            return f"✅ {period_label} 미납자가 없습니다. 모든 납부가 정상 처리됐습니다."

        def _amount(r):
            """all→total_unpaid(합산) / month·today·week→price(건별)"""
            for k in ("total_unpaid", "price", "amount", "charge_amount"):
                v = r.get(k)
                if v is not None:
                    try: return int(float(str(v).replace(",","")))
                    except: pass
            return 0

        def _unpaid_count(r):
            cnt = r.get("unpaid_count")
            if cnt is not None:
                try: return int(cnt)
                except: pass
            return 1

        total_amount = sum(_amount(r) for r in rows)
        lines = [f"⚠️ **{period_label} 미납 현황** — 총 {len(rows)}명 / 합계 {total_amount:,}원\n"]
        lines.append("| 이름 | 건물 | 호수 | 미납개월 | 미납금액 |")
        lines.append("|---|---|---|---|---|")
        for r in rows:
            name     = r.get("user_nm") or "알 수 없음"
            building = r.get("building_nm") or ""
            room     = r.get("room_no") or ""
            count    = _unpaid_count(r)
            amount   = _amount(r)
            lines.append(f"| {name} | {building} | {room}호 | {count}개월 | {amount:,}원 |")
        return "\n".join(lines) + '\n__BUTTONS__[{"label":"월세 청구 관리","url":"/admin/pay/billings","icon":"💰"}]'

    # ── 점유율 ────────────────────────────────────────────────────────────────
    if metric == "occupancy":
        if not rows:
            return "점유율 데이터를 조회할 수 없습니다."
        lines = [f"🏠 **{period_label} 점유율 현황**\n"]
        lines.append("| 건물 | 총 방수 | 계약중 | 공실 | 점유율 |")
        lines.append("|---|---|---|---|---|")
        for r in rows:
            building  = r.get("building_nm") or r.get("building_name") or "전체"
            occ       = r.get("occupancy_rate") or r.get("rate") or 0
            total     = r.get("total_rooms") or r.get("total") or 0
            contracted = r.get("contracted") or r.get("occupied_rooms") or r.get("occupied") or 0
            available  = r.get("available") or 0
            lines.append(f"| {building} | {total}실 | {contracted}실 | {available}실 | {occ}% |")
        return "\n".join(lines)

    # ── 예약 현황 ─────────────────────────────────────────────────────────────
    if metric == "reservations":
        count = (rows[0].get("count") or rows[0].get("reservation_count") or len(rows)) if rows else 0
        return f"📅 **{period_label} 예약 현황**: 총 {count}건"

    # ── 민원 현황 ─────────────────────────────────────────────────────────────
    if metric == "complaints":
        if not rows:
            return f"📋 {period_label} 접수된 민원이 없습니다."
        lines = [f"📋 **{period_label} 민원 현황** — 총 {len(rows)}건\n"]
        for r in rows:
            status = r.get("complain_st") or r.get("status") or ""
            count  = r.get("count") or r.get("cnt") or 1
            lines.append(f"• {status}: {count}건")
        return "\n".join(lines)

    # ── 계약 현황 ─────────────────────────────────────────────────────────────
    if metric in ("contracts", "contract"):
        count = (rows[0].get("count") or len(rows)) if rows else 0
        return f"📄 **{period_label} 계약 현황**: 총 {count}건"

    # ── 결제 현황 ─────────────────────────────────────────────────────────────
    if metric in ("payments", "payment"):
        if not rows:
            return f"💳 {period_label} 결제 내역이 없습니다."
        def _pay(r):
            for k in ("amount","pay_amount","price"):
                v = r.get(k)
                if v is not None:
                    try: return int(float(str(v).replace(",","")))
                    except: pass
            return 0
        total = sum(_pay(r) for r in rows)
        return f"💳 **{period_label} 결제 현황**: {len(rows)}건 / 합계 {total:,}원"

    # ── 기타 ──────────────────────────────────────────────────────────────────
    if rows:
        return f"**{period_label} {metric} 조회 결과**: {len(rows)}건\n" + "\n".join(
            " | ".join(f"{k}: {v}" for k, v in r.items() if v is not None)
            for r in rows[:10]
        )
    return None
