# uniplace-ai

UniPlace(공유 주거 플랫폼)의 AI 서비스입니다. FastAPI로 만들었고, UniPlace 백엔드(Spring)만 이 서비스를 호출합니다.
UniPlace 본체는 [Dev-Forge-Regime/IBM-1st-Project](https://github.com/Dev-Forge-Regime/IBM-1st-Project)입니다.

> 이 브랜치(`docs/review-guide`)는 코드 리뷰용 안내를 담은 문서 브랜치입니다. 제품 코드는 `main`과 같고, 문서와 이미지만 다릅니다.

## 최신 변경 확인

[AI #19](https://github.com/Dev-Forge-Regime/uniplace-ai/pull/19)와 [본체 #90](https://github.com/Dev-Forge-Regime/IBM-1st-Project/pull/90)을 함께 검증했습니다.

- **계약 이상 탐지** · 위험 점수가 0일 때 그대로 사용합니다. 한국시간과 UTC가 섞인 이력에서도 같은 시각을 기준으로 최근 신청을 집계합니다. [시간대와 경계값 검사](tests/test_contract_anomaly.py)
- **민원 우선순위** · 명확한 사고 신고는 모델 응답을 기다리지 않고 즉시 검토 대상으로 표시합니다. 두 API 모드에서 제목과 본문의 같은 필드를 읽습니다. [긴급 신고와 일반 문의 검사](tests/test_urgent_complaints.py) · [Spring 관리자 알림과 장애 복구 절차](https://github.com/Dev-Forge-Regime/IBM-1st-Project/blob/main/uni-place-backend/scripts/COMPLAINT_DELIVERY.md)
- **개인별 조회** · 로그인한 이용자의 정보로 조회하고 내 민원 요약에서 내부 분류와 판단 근거를 제외합니다. [계정 확인 검사](tests/test_personal_lookup_identity.py)
- **결제와 발주** · 월별 결제 명세서에 환불 내역을 반영하고, 발주 알림이 끊긴 경우 기존 문서를 다시 사용합니다. [명세서 검사](tests/test_monthly_payment_statement.py) · [발주 재시도 검사](tests/test_order_form_retries.py)

## 1. 하는 일

| 기능 | 설명 |
|---|---|
| 일반·에이전트 챗봇 | 일반 질의응답과, 계약·예약·투어 같은 개인 정보를 다루는 에이전트형 챗봇 |
| 음성 비서 | 음성 입력(faster-whisper)과 음성 출력(MeloTTS) |
| RAG 검색 | `rag_docs/`의 FAQ·약관 문서를 벡터 검색(Milvus)해 답변 |
| 커뮤니티 | 게시글 검색, 욕설·비방·정치 내용 검열 |
| 추천 | 재계약 방 추천, 방 검색, 공용시설 예약 시간 추천 |
| 결제 | 결제 요약 문서, 결제 상태 요약, 발주 초안과 발주서(xlsx) |
| 운영 모니터링 | 룸서비스 재고 부족 감지, 민원 우선순위 분류, 계약 이상 탐지 |

계약 추천, 공용시설 추천, 개인 정보 조회, 재고 감지는 모델 호출 없이 Spring이 보낸 데이터를 규칙으로 처리합니다(아래 예시 참고). 챗봇·RAG·음성은 LLM·임베딩 제공자가 필요합니다. 아래 화면은 API 키 없이 동작하는 기능만 담았습니다. 챗봇·RAG·음성은 `.env`에 제공자 키를 넣어야 동작합니다.

## 2. 실행 화면

모두 이 저장소를 로컬에서 띄워 Playwright(1440×900, 2배율)로 찍었습니다. API 키 없이 동작하는 엔드포인트만 호출했고, 입력 값은 지어낸 값입니다.

**API 문서(Swagger UI, `/docs`)** — 엔드포인트 목록
![Swagger UI 목록](docs/review/images/01-swagger-overview.png)

**공용시설 추천 호출** — 지어낸 시설·시간대를 보내면 가능한 시간대를 추려 돌려줍니다.
![공용시설 추천 요청과 응답](docs/review/images/02-try-common-spaces.png)

**재계약 방 추천 호출** — 기준 월세와 후보 방을 보내면 월세 차이 ±200,000원 안의 방만 정렬해 돌려줍니다.
![재계약 방 추천 요청과 응답](docs/review/images/03-try-renewal.png)

**ReDoc(`/redoc`)** — 같은 OpenAPI 명세를 읽기용으로 본 화면
![ReDoc](docs/review/images/04-redoc.png)

**상태 확인(`/health`)**
![상태 확인](docs/review/images/05-health.png)

### 예시 요청·응답 (키 없이 실행)

```bash
curl -s -X POST localhost:8000/api/v1/ai/common-spaces/recommendations -H 'content-type: application/json' -d '{
  "userId":"demo-tenant",
  "slots":{"spaceId":1,"date":"2026-12-20","items":[{"space_id":1,"building_id":2,"space_name":"Meeting room A","capacity":8,
    "available_slots":[{"start_at":"2026-12-20T10:00","end_at":"2026-12-20T12:00"},{"start_at":"2026-12-20T14:00","end_at":"2026-12-20T16:00"}]}]}}'
```
```json
{"answer":"예약 가능한 공용시설이 1개 있습니다. 추천 목록:\n1. Meeting room A | 2026-12-20 10:00 ~ 2026-12-20 12:00","confidence":0.78,
 "metadata":{"recommendations":[{"space_id":1,"building_id":2,"space_name":"Meeting room A","start_at":"2026-12-20T10:00","end_at":"2026-12-20T12:00"}]}}
```

재고 모니터링(`POST /api/v1/ai/operations/roomservice-stock-monitoring`, 재고가 충분한 경우):

```json
{"answer":"현재 모든 재고가 안정적입니다. 추가 발주가 필요하지 않습니다.","confidence":0.7,"metadata":{"required_orders":0}}
```

더 많은 고정 입력은 [`tests/test_ai_rest_smoke.py`](tests/test_ai_rest_smoke.py)와 [`tests/test_space_recommendations.py`](tests/test_space_recommendations.py)에 있습니다.

## 3. 구조

```mermaid
flowchart LR
    SP["UniPlace 백엔드 (Spring)"] -->|"REST /api/v1/ai/*<br/>X-AI-Contract-Version"| AI["uniplace-ai (FastAPI)"]
    AI --> LLM["LLM<br/>OpenAI / watsonx.ai"]
    AI --> EMB["임베딩<br/>OpenAI / watsonx.ai / 로컬 모델"]
    AI --> MV[("Milvus 벡터 DB<br/>etcd + MinIO")]
    AI -.->|"AiDataContract (필요한 데이터만)"| SP
```

이 서비스는 UniPlace의 MySQL에 직접 연결하지 않습니다. 업무 데이터는 Spring이 요청에 담아 보내거나, Spring의 `AiDataContract`를 통해 받습니다.

- **스택:** Python 3.11, FastAPI 0.165.1, Pydantic 2.14.4, Uvicorn 0.55.0, OpenAI SDK, IBM watsonx.ai SDK, pymilvus, faster-whisper, MeloTTS, openpyxl (전체 목록과 판은 [`requirements.txt`](requirements.txt))
- **API 계약:** [`docs/AI_API_CONTRACT.md`](docs/AI_API_CONTRACT.md) — 계약 판 `2026-03-08.3`. 이 저장소가 소유하며, 서비스와 함께 바꿉니다. 런타임에는 `GET /api/v1/ai/contract`로도 볼 수 있습니다.
- **배포:** `Dockerfile`(python:3.11-slim, 포트 8000), GitHub Actions 이미지 빌드(ECR), `Jenkinsfile`, `deploy/`.

## 4. 로컬 실행

아래 명령은 직접 실행해 확인한 것만 적었습니다. 검증 범위: Linux, Python 3.11, API 키 없음.

### 4-1. 키 없이 서버 띄우기 (확인함)

Python 3.11이 필요합니다(컨테이너 이미지와 CI도 3.11). 전체 `requirements.txt` 설치는 Python 3.11 venv에서 성공했고 `pip check`도 통과했습니다. MeloTTS를 GitHub에서 받고 torch 계열을 설치하므로 오래 걸립니다.

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

```bash
curl localhost:8000/health                  # {"status":"ok"}
```

그다음 http://localhost:8000/docs (Swagger), http://localhost:8000/redoc 에서 확인합니다. 운영과 달리 `--reload`는 개발할 때만 붙입니다(이번에는 쓰지 않았습니다).
Swagger UI와 ReDoc은 정적 파일을 jsDelivr CDN에서 받으므로, 인터넷 접속이 막힌 환경에서는 화면이 비어 보일 수 있습니다. `/health`와 API 호출 자체는 영향이 없습니다.

### 4-2. 환경 변수

`cp .env.example .env` 후 채웁니다(`.env`는 커밋하지 않습니다). 값 없이 띄우는 것은 4-1에서 확인했습니다. 이름과 용도는 다음과 같습니다.

| 이름 | 용도 |
|---|---|
| `APP_HOST`, `APP_PORT`, `APP_ENV` | 서버 주소·포트·실행 환경 |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | OpenAI 키와 챗 모델 |
| `LLM_PROVIDER` | 사용할 LLM 제공자 선택 |
| `CHAT_MODEL_BUDGET_SECONDS`, `CHAT_MODEL_ATTEMPT_SECONDS`, `CHAT_MODEL_MAX_ATTEMPTS` | 챗 모델 호출의 전체 시간 한도, 1회 시간 한도, 최대 재시도 |
| `WATSONX_API_KEY`, `WATSONX_PROJECT_ID`, `WATSONX_URL`, `WATSONX_MODEL_ID` | IBM watsonx.ai 접속 정보와 모델 |
| `MILVUS_URI`, `MILVUS_TOKEN`, `MILVUS_DB_NAME`, `MILVUS_COLLECTION` | Milvus(또는 Zilliz Cloud) 접속과 컬렉션 |
| `EMBEDDING_PROVIDER`, `OPENAI_EMBEDDING_MODEL`, `WATSONX_EMBEDDING_MODEL_ID` | 임베딩 제공자와 모델 |
| `TOP_K`, `SIMILARITY_THRESHOLD` | 검색 결과 수, 유사도 하한 |
| `RAG_SOURCE_DIR`, `RAG_MANIFEST_PATH` | RAG 원문 폴더, 색인 상태 파일 |
| `RAG_AUTO_REINDEX_ENABLED`, `RAG_REINDEX_INTERVAL_SECONDS`, `RAG_REINDEX_STRATEGY`, `RAG_CHUNK_SIZE` | 자동 재색인과 청크 크기 |
| `RAG_VECTOR_TIMEOUT_SECONDS`, `RAG_VECTOR_CONCURRENCY` | 벡터 검색 제한 시간·동시성 |
| `VOICE_INPUT_DIR`, `VOICE_OUTPUT_DIR` | 음성 파일 입출력 경로 |
| `DOCUMENT_OUTPUT_DIR`, `PAYMENT_ORDER_OUTPUT_DIR` | 결제 문서·발주서 저장 경로 |
| `MODERATION_TERMS_PATH` | 검열 용어 파일 |
| `ACTION_WEBHOOK_URL`, `ACTION_WEBHOOK_TIMEOUT_SECONDS` | 조치 알림 웹훅 |
| `SPRING_BASE_URL`, `AI_INTERNAL_TOKEN` | Spring 주소와 내부 호출 토큰 |
| `AI_ADMIN_API_KEY` | RAG 상태·재색인 같은 관리 API 접근 키 |
| `LEGACY_EXECUTE_ENABLED` | 기존 `/execute` 방식 경로 사용 여부(CI는 true/false 둘 다 시험) |
| `FACE_AES_KEY` | `.env.example`에 "face-api AES Key"로 표시된 암호화 키 |

### 4-3. Milvus가 필요한 기능과 아닌 기능

- **필요:** RAG 검색과 정책 문서 색인(벡터 검색), 그리고 그에 쓰는 임베딩. `MILVUS_URI`·`MILVUS_COLLECTION`이 모두 있을 때만 시작 시 임베딩 워밍업을 합니다(`app/main.py`).
- **필요 없음:** 계약·공용시설 추천, 개인 정보 조회, 재고 감지, `/health`, API 문서, 테스트. 위 예시가 이 경우입니다.
- 챗봇·음성은 Milvus와 별개로 LLM(또는 음성 모델)이 필요합니다.

### 4-4. docker compose로 Milvus 띄우기

`docker-compose.yml`은 etcd, MinIO, Milvus v2.4.4를 띄웁니다. Milvus는 `127.0.0.1:19530`으로만 열립니다. 절차는 [`docs/LOCAL_RUNBOOK_EN.md`](docs/LOCAL_RUNBOOK_EN.md)(기존 영문 안내 그대로)에 있습니다. 요약:

```bash
(umask 077; set -C; printf 'MINIO_ROOT_PASSWORD=%s\nMILVUS_STORAGE_PASSWORD=%s\n' \
  "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" > .env.compose)
docker compose --env-file .env.compose up -d --wait
# .env: MILVUS_URI=http://127.0.0.1:19530
```

**검증 범위:** `docker compose --env-file .env.compose config -q`(설정 검증)까지 확인했습니다. `docker compose up`과 Milvus 기동, `tests/check_local_vector_store.sh`는 이 안내에서 아직 검증하지 않았습니다.

### 4-5. 테스트 (확인함)

2026년 12월 21일에 `LEGACY_EXECUTE_ENABLED`를 켠 경우와 끈 경우 각각 [FastAPI 테스트 206건](https://github.com/Dev-Forge-Regime/uniplace-ai/actions/runs/50814788112)이 통과했습니다. 12월 22일 한국시간 기준으로 민원 긴급도 분류를 포함한 [Spring 연동 테스트 19건](https://github.com/Dev-Forge-Regime/IBM-1st-Project/actions/runs/50921619296)도 두 모드에서 모두 통과했습니다.

[연동 검사](tests/run_spring_wire_contract.py)를 실행하려면 두 저장소를 같은 상위 폴더에 두고 Python 가상 환경을 활성화한 뒤 `uniplace-ai` 루트에서 아래 명령을 실행합니다. 연동 테스트에는 Java 21이 필요합니다.

```bash
(
  set -e
  scratch=$(mktemp -d)
  for mode in true false; do
    LEGACY_EXECUTE_ENABLED="$mode" RAG_MANIFEST_PATH="$scratch/$mode.json" \
      python -m unittest discover -s tests -v
    LEGACY_EXECUTE_ENABLED="$mode" python tests/run_spring_wire_contract.py \
      ../IBM-1st-Project/uni-place-backend --max-workers=2
  done
)
```

### 4-6. 자주 막히는 곳

- **`pip install`이 오래 걸리거나 실패:** MeloTTS를 GitHub에서 받고 정해진 판(transformers 4.27.4 등)에 맞춰 설치합니다. GitHub에 접근할 수 있어야 하고, Python 3.11이 아니면 판 충돌이 날 수 있습니다.
- **`/docs` 화면이 비어 있음:** CDN 접근이 막힌 경우입니다(4-1).
- **테스트가 RAG 색인 파일을 남김:** `RAG_MANIFEST_PATH`를 임시 경로로 지정합니다.
- **관리용 RAG API가 거절됨:** `AI_ADMIN_API_KEY`를 설정하고 요청에 같이 보내야 합니다.
- **`docker compose up`이 변수 오류:** `.env.compose`에 두 비밀번호가 모두 있어야 합니다(없으면 의도적으로 실패합니다).

## 5. 저장소 구조와 더 읽을 문서

```
app/
  main.py          FastAPI 앱, 미들웨어, 시작 작업
  api/v1/          라우터와 API 계약(contract.py)
  services/        orchestrator, rag, moderation, recommendation, document, monitor, voice …
  integrations/    LLM 클라이언트(OpenAI·watsonx 등), Milvus
  config/          설정(settings.py)
  core/            요청 추적, 인증, 사용자 식별
data/, rag_docs/   RAG 원문과 정책 자료
tests/             unittest 120개(키 없이 실행)
deploy/            로컬 Milvus 버킷 정책 등 배포 자료
docs/              API 계약, 로컬 실행 상세, 리뷰 화면
```

- [API 계약](docs/AI_API_CONTRACT.md)
- [로컬 실행 상세(영문, 기존 README)](docs/LOCAL_RUNBOOK_EN.md)
- [UniPlace 본체 Dev-Forge-Regime/IBM-1st-Project](https://github.com/Dev-Forge-Regime/IBM-1st-Project)
