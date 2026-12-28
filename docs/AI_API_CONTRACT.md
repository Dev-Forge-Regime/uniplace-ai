# AI API Contract (Spring -> FastAPI)

Contract version: `2026-03-08.3`

This document is the single source of truth for intent-to-endpoint mapping.

## Endpoint mapping

| Intent | Spring endpoint | FastAPI endpoint | Notes |
|---|---|---|---|
| `GENERAL_QA` | `/ai/chat` | `/api/v1/ai/chat/general-qa` | `prompt` required |
| `AI_AGENT_CHATBOT` | `/ai/chat/agent-chatbot` | `/api/v1/ai/chat/agent-chatbot` | chatbot mode |
| `ADMIN_CHATBOT` | `/ai/chat/admin-chatbot` | `/api/v1/ai/chat/admin-chatbot` | current administrator |
| `VOICE_CHATBOT` | `/ai/chat/voice` | `/api/v1/ai/chat/voice-assistant` | faster-whisper + melotts |
| `AI_AGENT_RAG_SEARCH` | `/ai/search/rag` | `/api/v1/ai/search/rag` | rag search mode |
| `COMMUNITY_CONTENT_SEARCH` | `/ai/community/search` | `/api/v1/ai/community/content-search` | topic/keyword/search |
| `COMMUNITY_CONTENT_MODERATION` | `/ai/community/moderate` | `/api/v1/ai/community/content-moderation` | profanity/slander/political filter |
| `CONTRACT_RENEWAL_RECOMMEND` | `/ai/contract/recommend` | `/api/v1/ai/contracts/renewal-recommendations` | contract end + pricing slots |
| `CONTRACT_ANOMALY_DETECTION` | `/ai/contract/anomaly` | `/api/v1/ai/contracts/anomaly-detections` | anomaly score/count slots |
| `ROOM_AVAILABILITY_SEARCH` | `/ai/room/search` | `/api/v1/ai/rooms/availability-searches` | check-in/out + room filters |
| `COMMON_SPACE_RECOMMEND` | `/ai/common-space/recommend` | `/api/v1/ai/common-spaces/recommendations` | space + time slots |
| `PAYMENT_SUMMARY_DOCUMENT` | `/ai/payment/summary` | `/api/v1/ai/payments/summary-documents` | summary document text |
| `PAYMENT_STATUS_SUMMARY` | `/ai/payment/status` | `/api/v1/ai/payments/status-summaries` | payment status text |
| `PAYMENT_ORDER_SUGGESTION` | `/ai/payment/order-suggestion` | `/api/v1/ai/payments/order-suggestions` | payment-based purchase draft |
| `PAYMENT_ORDER_FORM_CREATE` | `/ai/payment/order-form` | `/api/v1/ai/payments/order-forms` | administrator workbook and retry key |
| `ROOMSERVICE_STOCK_MONITOR` | `/ai/roomservice/stock` | `/api/v1/ai/operations/roomservice-stock-monitoring` | stock shortage detection |
| `COMPLAIN_PRIORITY_CLASSIFY` | `/ai/complain/priority` | `/api/v1/ai/operations/complaint-priority-classification` | priority scoring |
| `BUILDING_LIST` | `/ai/chat/agent-chatbot` | `/api/v1/ai/rooms/list` | buildings selected by Spring |
| `REVIEW_INFO` | `/ai/chat/agent-chatbot` | `/api/v1/ai/reviews/info` | reviews selected by Spring |
| `TOUR_INFO` | `/ai/chat/agent-chatbot` | `/api/v1/ai/tours/info` | availability computed by Spring |
| `COMPANY_INFO` | `/ai/chat/agent-chatbot` | `/api/v1/ai/company/info` | company contact details |
| `MY_CONTRACT` | `/ai/chat/agent-chatbot` | `/api/v1/ai/my/contract` | current account's contracts |
| `MY_RESERVATION` | `/ai/chat/agent-chatbot` | `/api/v1/ai/my/reservation` | current account's space bookings |
| `MY_TOUR` | `/ai/chat/agent-chatbot` | `/api/v1/ai/my/tour` | tour credentials checked in Spring |
| `MY_COMPLAIN` | `/ai/chat/agent-chatbot` | `/api/v1/ai/my/complain` | current account's complaints |

## Payload compatibility rules

1. Spring sends `AiGatewayRequest` with camelCase fields.
2. FastAPI accepts both top-level fields and nested `slots`.
3. FastAPI normalizes slot names by snake_case/camelCase (`get_slot`).
4. Spring sends `X-AI-Contract-Version` header for version tracking.
5. FastAPI exposes `/api/v1/ai/contract` for contract introspection.

The building, review, tour, company and account lookups format the records supplied by Spring
without a model call. For `MY_TOUR`, Spring sends only the matching records or the instructions
for a lookup. It keeps the lookup phone number and password on the Spring side.
Spring shares the phone-based attempt limit between `MY_TOUR` and the public tour lookup and
cancellation endpoints. When the limit is reached, Spring returns HTTP 429 and `Retry-After`.
The administrator's chat can read tour IDs, dates, rooms, and statuses. The tour management screen
provides contact information to administrators who need it.
An explicit request such as `투어 예약 #123` or `방문 예약 번호 123` reads that reservation through
Spring without calling a model. A matching row includes a link to `/admin/reservations/tours?tourId=123`.

### Contract renewal room recommendations

The active contract card in **My room** sends `roomId` to Spring's `POST /ai/contract/recommend`.
Spring reads active contracts for the authenticated account using the Seoul date. An active
contract for the selected room supplies the defaults, with the most recent active contract as
the fallback. Spring ranks currently available rooms by distance from the reference rent before
applying the three-room limit. It excludes the current room and uses a range of up to 200,000 KRW
above or below a known reference rent. Without a reference rent, the response leaves the
difference empty.

FastAPI reads the supplied candidates in both legacy modes without a prompt or a model. It
returns `metadata.recommendations` with `room_id`, `building_id`, `name`, `rent_price`, and
`rent_difference`. Spring preserves `message` and `confidence` and exposes the list as
`recommendations`. A result with no suitable rooms has an empty list. Zero rent is a known
amount, and rent values can use all 12 whole-won digits stored by the application.

### Structured common-space recommendations

Spring sends the authenticated tenant's building and the available fixed booking slots for the requested day
to `POST /api/v1/ai/common-spaces/recommendations`. No chat prompt is required. The response includes
a human-readable answer and `metadata.recommendations` (up to three spaces). Each recommendation includes
`space_id`, `building_id`, `space_name`, `start_at`, and `end_at` copied from the supplied inventory.
The list is empty when there is no matching availability or the signed-in account lacks an eligible contract.
Spring returns HTTP 401 for unauthenticated requests and HTTP 403 for guest sessions on the structured recommendation route.
Spring checks the tenant's active contract for the booking date in the requested building. Both the
contract start date and end date are eligible. If the date falls outside that interval, Spring sends
`no_active_contract` with no candidates, and FastAPI returns an empty recommendation list.
An explicit building is never replaced by a different contracted building. Without a building,
Spring uses the most recently started eligible contract. The booking form calls Spring's
`POST /api/ai/common-space/recommend` with the selected `buildingId`, `spaceId`, and `date` (ISO
calendar date) and the optional positive integer `srNoPeople`. Spring excludes spaces with a known
capacity below `srNoPeople` before sending candidates to FastAPI. A missing capacity has no configured
limit, following the booking API. When both `srStartAt` and `date` are absent, the default is tomorrow
in Asia/Seoul.
The booking form waits up to five seconds for a recommendation while keeping its time slots usable.
Spring uses a separate timeout for the recommendation call. It defaults to one second to connect and
three seconds to read. Configure these with `AI_FASTAPI_RECOMMENDATION_CONNECT_TIMEOUT_MILLIS` and
`AI_FASTAPI_RECOMMENDATION_READ_TIMEOUT_MILLIS`. A connection failure, timeout, or upstream service
error returns HTTP 503 (`AI_RECOMMEND_503`). The booking form leaves the selected time usable for
manual booking. Run `BOOKING_E2E_AI_OFFLINE=1 bash e2e/run-booking-conflict.sh` from the frontend to
verify the fallback and check the resulting booking and cancellation in MySQL.
The tenant chat form sends the chosen date, party size, and optional time preference. `usagePattern`
accepts `morning` (start at or before noon) and `evening` (start at or after 17:00). Spring applies
capacity before paging and counts a space toward the 20 candidates only when it has a matching slot.
Spring reads occupied reservations over the relevant slots' time window and skips space and occupancy
queries when no fixed slot can meet the time criteria. `srStartAt` and `srEndAt` can use Seoul local time
or an explicit UTC offset. Spring normalizes offset timestamps to Seoul before checking contract dates.
FastAPI verifies the candidate date, capacity, and chronological start and end, and checks the duration
when supplied. Its answer displays Korea time while `metadata.recommendations` preserves supplied times.
An explicit `available_slots` or `availableSlots` list takes precedence over the item's own times, even
when empty. Legacy items without either field still use the item's start and end. A full `srStartAt`
timestamp excludes earlier slots and supplies the Seoul calendar date if `date` is absent.
The frontend keeps the original criteria with each answer, then opens the booking form with the selected
building, space, date, slot, and party size. The manual booking link keeps the requested date and party
size. The form fetches current availability and lets the tenant pick another slot when necessary.
If a suggested space falls outside the first availability page, the frontend uses
`GET /api/space-reservations/spaces/{spaceId}?buildingId=…&date=…` with the same authenticated
building and date checks. Both the availability and booking endpoints use the same contract lookup.
Spring sends eligible slots without personal reservation history or contract expiry dates.
The booking screen and AI only offer slots whose start time is still in the future in Asia/Seoul.
An open form submitted at or after the start returns HTTP 409 (`SPACE_RSV_409_STARTED`) and refreshes availability.
The booking service checks availability again on submission. This response does not quote a price.

| Spring operation | Access |
|---|---|
| Availability and new bookings | An active tenant with an active contract for that building on the requested day, including both contract boundary dates. |
| Own bookings and cancellation | An active account can list, recover and cancel its own bookings after its contract ends. `GET /api/space-reservations/requests/{key}` looks up a completed submission by its existing key and returns `SPACE_RSV_404` if the account has no matching booking. Cancellation returns `SPACE_RSV_403` when there is no booking belonging to that account. |
| Administrative list, detail and status changes | An active administrator. The service checks the current account role in addition to the request's role. |
| Structured recommendations | Spring obtains the account from authentication and sends current eligible slots. For example, a tenant requesting the day after contract expiry or requesting another building receives `metadata.recommendations: []`. |

### Rental costs and payment summaries

Room list and detail responses include `rentalCosts` with `currency: "KRW"`, `unit: "major"`,
`rent`, `managementFee`, and `refundableDeposit`. The amounts are read from the room record.
`GET /api/rooms/{roomId}` and `POST /api/ai/room/search` expose the same components for the same room.
FastAPI's dedicated room search copies the supplied components to each recommendation's
`rental_costs` and returns `rental_costs_source` with the source table and UTC read time.
The response omits any combined total. A component with a null amount is shown as 미정, and
an explicit zero is shown as 0원. The answer includes the supplied floor and room area
in square metres (㎡). Missing values appear as 층수 미정 and 면적 미정. Rent limits and
displayed amounts retain fractional values. Send decimal strings when exact precision
is required. The recommendation metadata keeps the original rental cost values.
Room availability search accepts `minParkingCapacity`, `minRoomSize`, `maxRoomSize`, `floor`,
and a rent range. `rentPrice` remains an alias for the upper rent limit. The `option` value
`주차 가능` or `parking` requires building parking, including when combined with a room option
such as `desk, parking`. Spring ranks available rooms within the budget before taking the first
page and passes the count of matching rooms. FastAPI shows up to five recommendations.

The structured search matches all filters in the existing `slots` together. Slot names
and candidate fields may use camelCase or snake_case. `buildingId` and `roomNo` require
exact positive integers. `buildingNm` matches part of the building name. `floor` accepts
zero and negative floors. `rentType` accepts `monthly_rent` or `stay`, and `sunDirection`
accepts `n`, `s`, `e` or `w`. These filters combine with `roomType` and `petAllowedYn`.
`minRoomCapacity` and `maxRoomCapacity` are inclusive positive occupancy limits.
`roomCapacity` still supplies the lower bound if `minRoomCapacity` is absent.
Area and parking limits must be nonnegative. Even a parking limit
of zero requires a known capacity. Legacy `parking: true` confirms one space when
the capacity field is absent. A room must have a known value for each requested filter.
Older candidates may omit `roomSt`. If supplied, it must be `available`. FastAPI returns an explanation
and an empty list for invalid integer filters or reversed ranges. Spring rejects malformed
integer filters before querying rooms. The web client includes these filters in budget
recommendations only when the user selects 검색 조건도 적용. It checks the latest public
details and shows up to three matches in recommendation order.

In the existing room search `slots`, Spring can also set `minDeposit`, `maxDeposit`,
`minManageFee` and `maxManageFee` or their snake_case equivalents. Each limit is inclusive
and applies to its own cost in won. A zero limit is active. Missing limits leave that cost
unrestricted. A negative or invalid limit, or a minimum above the maximum, returns no
recommendations and asks the caller to correct the affected range. FastAPI checks
the requested components in `rental_costs` or `rentalCosts`
using `currency` KRW and `unit` major. For older rooms without a cost object, the values come
from `rentPrice`, `manageFee` and `deposit` in won. A room with an unknown amount for a
requested component cannot satisfy that limit. When FastAPI excludes a supplied candidate,
it reports the remaining count before selecting up to five rooms.

The payment history and summary expose `paymentAmounts` with `currency`, `unit: "major"`,
`requested`, and `captured`. Payment amounts are exact decimal strings, and unavailable amounts
are null. Spring reads the signed-in account's payment and sends `payment_amounts` and
`payment_source` to FastAPI. The summary answer and generated workbook use those values.
For individual payments, `paymentAmounts.refunded` is the optional total confirmed refund in the same currency.
Spring supplies an exact decimal string when the total is known, including `"0"`. An explicit null displays as
`확정 환불액: -`. The status answer, document answer and workbook also show `환불 후 결제금액` as
`captured` minus `refunded` in major units. A full refund leaves zero. A missing or invalid amount,
an unsupported unit or a refund above the captured amount leaves this value unknown (`-`).
When older senders omit `refunded`, both refund labels are omitted. The status and document drafts
preserve the supplied amounts. `captured` remains the original captured amount.
For a month-only request to the existing single-payment summary, Spring selects the latest matching
payment in the same history window as the payment screen. It matches the payment date, or the
creation date before payment. An empty month returns `PAYMENT_404`.
The room price fields and payment `totalPrice` / `capturedPrice` remain available to legacy consumers.
FastAPI also accepts the legacy `totalPrice` slot for summary generation and leaves the captured amount unknown.

The payment history detail calls `POST /ai/payment/summary` with the selected `paymentId`. Spring
reads that account's payment and supplies the workbook facts. The workbook identifies the selected
payment, its status and amounts. Worksheet labels and other string values are stored as text. When the
file is ready, the screen downloads it from `downloadUrl` with the signed-in session. It reuses that
link while the detail is open and can generate a new workbook when the link expires.
Payment dates in the history, summary answer, and workbook are shown in Seoul time. A Spring
`LocalDateTime` is already in Seoul time. An offset-bearing date is converted for display without
changing the `paid_at` field in status metadata. When no payment time is available, the workbook
leaves the payment date unspecified and the history labels the creation time as a request time.

The administrator's building billing report reads charges by billing month and paid room-service
orders by payment date in Korea. It uses the delivery building, or the contract on the order date
for older orders without a delivery record. All-building reports include a `건물 미확인` group for
orders without either record. Building-specific reports match the selected building name exactly.
The workbook and chatbot summary keep monthly charges and captured order payments in separate
totals. A missing amount is blank in the workbook and an explicit zero is recorded as a number.
The report uses KRW. The internal Spring tool checks the administrator's current account and
returns an error when either section exceeds 1,000 rows. FastAPI does not generate a partial workbook.
Deploy the Spring version that exposes `read_billing_report` before updating FastAPI.

The payment status summary and room-service stock endpoints use the same structured handlers in both
legacy modes. A payment status summary returns `metadata.draft_path` for its JSON draft. Stock monitoring
returns a draft path when stock needs replenishment and `required_orders: 0` when there is no shortage.

`POST /ai/payment/status` checks payments for the signed-in account. With `paymentId`, it selects that
account's payment, including pending or cancelled payments. Without an ID it selects the latest
record matching `paymentSt`, which defaults to `paid`. The optional `billingMonth` filters the
payment date, or the creation date before payment, using the same calendar month boundaries as
the payment history screen. An unknown payment or a month with no matching record returns
`PAYMENT_404`.

Spring supplies the payment state and exact amounts. For rent, it checks every linked contract
against the signed-in account before sending the optional `chargeSchedule`. Each entry contains
the charge's `billingMonth`, current `chargeStatus` and `dueDate` in the Seoul calendar. The
top-level `billingMonth` still selects the transaction month. A single charge can also supply
the legacy `dueDate`. Different charge states in a batch yield `UNKNOWN` for the aggregate state.

`metadata.payment_status_summary.charge_schedule` and the JSON draft list the individual months
in deadline order. If any entry is invalid the summary omits the entire schedule. Payloads without
a schedule keep the existing status and deadline fields. The status event excludes the schedule.

Run the smoke suite in both modes from the AI repository to verify the generated files:

```bash
LEGACY_EXECUTE_ENABLED=true python -m unittest discover -s tests -p 'test_ai_rest_smoke.py'
LEGACY_EXECUTE_ENABLED=false python -m unittest discover -s tests -p 'test_ai_rest_smoke.py'
```

### Monthly payment statements

Spring sends the signed-in account's complete monthly snapshot to
`POST /api/v1/ai/payments/monthly-statements`. This internal endpoint requires
`X-Internal-Token` and the authenticated account's UTF-8 ID encoded as Base64url in
`X-Document-Owner`. The decoded ID must match `userId`. The operation is available only
at this dedicated endpoint in both routing modes.

```json
{
  "intent": "PAYMENT_MONTHLY_STATEMENT",
  "userId": "tenant",
  "userSegment": null,
  "prompt": null,
  "slots": {
    "month": "2026-12",
    "targetType": null,
    "payments": [{
      "paymentId": 940001,
      "targetType": "order",
      "paymentSt": "paid",
      "paidAt": "2026-12-01T00:00:00",
      "createdAt": null,
      "paymentAmounts": {
        "currency": "KRW", "unit": "major", "requested": "10000", "captured": "10000", "refunded": "3500"
      },
      "netPaid": "6500"
    }],
    "totals": [{
      "currency": "KRW", "captured": "10000", "refunded": "3500", "netPaid": "6500", "unresolvedCount": 0
    }]
  }
}
```

FastAPI checks 1 to 2,000 distinct payment IDs against the selected Seoul calendar month and
optional `targetType` filter (`order` or `monthly_charge`). The date is `paidAt` when present,
otherwise `createdAt`. Refunds affect the original payment month. FastAPI checks Spring's exact
decimal values and one total per currency. If a captured amount or confirmed refund is unknown,
negative, or the refund exceeds the capture, the row's `netPaid` is null. Each such row increases
`unresolvedCount` and makes that currency's `refunded` and `netPaid` totals null. The workbook
shows unknown values as `-` and zero as a number.

The `월별 요약` and `거래 내역` worksheets are generated directly from the snapshot. FastAPI
uploads the workbook as an `AI_DOCUMENT` owned by the verified account and removes the temporary
file. This flow skips model calls, local drafts and action events. A successful response has
`Cache-Control: no-store` and `metadata` such as
`{"month":"2026-12","payment_count":1,"download_url":"/api/files/123/download"}`.
An invalid token returns HTTP 401, a malformed owner header returns 400 and an owner mismatch
returns 403. An inconsistent snapshot returns 422 before file generation. An unavailable
document service or failed upload returns 503 without a link.

```bash
python -m unittest discover -s tests -p 'test_monthly_payment_statement.py'
```

### Retrying purchase order forms

Spring's purchase order suggestion, form generation, and form download routes require an administrator.
Before forwarding suggestions and generation, Spring rechecks the account's current administrator role
and sends `X-Internal-Token` plus the authenticated account ID as Base64url-encoded UTF-8 in `X-Order-Owner`.
FastAPI requires both and verifies that the order owner matches the request. Explicit purchase order
intents at `/api/v1/ai/execute` use the same checks in both routing modes. Browser callers continue to use
the Spring routes with their application session.
The generation request accepts an optional `requestId` consisting of 32 lowercase hexadecimal characters.
New requests with a `requestId` require `approved: true` and at least one named item. An explicit
`order_qty` or legacy `qty` must be a positive whole number of up to 15 digits. Approved unit prices,
supply amounts, taxes and the total including tax must fit Excel's 15-digit integer precision.
Invalid approvals or orders that exceed the configured template's item rows return HTTP 400
(`AI_ORDER_REQUEST_INVALID`). The inputs can be corrected using the same identifier. The bundled
template has 20 item rows. A missing or unusable item table returns HTTP 503 (`FILE_AI_503`), and the
same request can be retried after the template is repaired.
The administrator and request ID identify a form. Repeating the same request returns the existing download.
Reusing the ID with different inputs returns HTTP 409 (`AI_ORDER_409`).
Once the workbook and receipt are saved, retries can download the workbook while the optional
creation webhook is still sending. In that interval, `metadata.event_status.status` is `unconfirmed`.

After an interrupted response, the client can check `GET /api/ai/payment/order-form/requests/{requestId}`.
Spring checks the current administrator role and forwards the authenticated account ID as Base64url-encoded
UTF-8 in `X-Order-Owner` to FastAPI's `GET /api/v1/ai/payments/order-forms/requests/{requestId}`.
The internal endpoint requires `X-Internal-Token`. Both responses use `Cache-Control: no-store`.
The lookup is scoped to the generating account and does not write files, submit an order, or publish events.

| Status | Client action |
| --- | --- |
| `ready` | Use the returned `answer` and `metadata`, including the existing download link. |
| `processing` | Wait and check again. |
| `missing`, `retryable` | Retry with the same request ID and inputs. |
| `expired` | Ask the administrator to create a new form. |
| `unavailable` | Keep the original request and check again after storage is restored. |

Replaying a completed request whose workbook is missing returns `503 FILE_AI_503`.
An active expiration record also protects a missing workbook when its request receipt is still
pending. Status returns `unavailable` and creation returns `503` until the original workbook is
restored. The same request can then finish saving its receipt with the existing file.
Downloading a missing workbook with a stored request receipt or retention record also returns
`503`. Unknown filenames return `404`, and expired workbooks return `410`.
The same response applies when a workbook or its expiration record has been restored without the
request receipt. Restoring both the workbook and the receipt allows reuse of the original response.
An unreadable or invalid receipt returns `503` for both status checks and creation retries.
Storage I/O failures before creating or opening a workbook, or while looking up its request state,
return `503` with `Cache-Control: no-store`. If only the event result cannot be written after a
successful creation, the same workbook remains available with an `unconfirmed` event status.
If the stored expiration is invalid or unreadable, creation retries, status checks, and downloads
return `503` until the original expiration record can be read again.

FastAPI stores the receipt and workbook under `PAYMENT_ORDER_OUTPUT_DIR`. Retry coverage lasts as long as
that directory preserves both files. A receipt is recorded before sending the optional action event, which
carries a stable `action_id`. An interrupted event leaves the workbook downloadable and the event state
`unconfirmed` during replay. A retry reuses the existing workbook if FastAPI exited after saving it and
before completing its receipt. If the event was delivered before FastAPI could record the outcome, the
request stays `ready` with the same link and `unconfirmed` event status. Form replay does not resend the event.

The Kubernetes deployment mounts an order-form volume at `PAYMENT_ORDER_OUTPUT_DIR` so the replacement
process can read the same files. When migrating from container-local storage, copy the workbooks together
with their `.requests` receipts and `.expirations` markers to keep the original links and retention deadlines.

### Purchase order notifications

Deploy Spring with the V27 notification receipt table and configure `SPRING_BASE_URL` and the shared
`AI_INTERNAL_TOKEN` before setting `PAYMENT_ORDER_NOTIFICATION_VIA_SPRING=true`. The default is
`false`. With the option enabled, newly completed requests with a `requestId` use the generating
administrator's in-app inbox. Each completed request retains its delivery method across restarts and
configuration changes. Older webhook receipts and orders without a request ID keep their original behavior.

The workbook can be `ready` in all three states below. Read `metadata.event_status` independently.

| Status | Retryable | Meaning |
| --- | --- | --- |
| `pending` | true | The workbook and receipt are saved. Delivery has yet to start. |
| `unconfirmed` | true | The attempt was recorded. The notice may already be in the inbox. |
| `sent` | false | Spring confirmed a committed in-app notice for the same action ID. |

To retry, the generating administrator calls
`POST /api/ai/payment/order-form/requests/{requestId}/notification/retry` without a body. Spring checks
the current role and forwards the same owner and token headers as the status lookup to
`POST /api/v1/ai/payments/order-forms/requests/{requestId}/notification/retry`. The response has the
same shape as the status lookup. A concurrent attempt returns the current state. A status lookup,
file download or order replay never sends another notice. Only show a retry action for an explicit
`retryable: true`. An older webhook's `unconfirmed` state carries no safe retry guarantee.

FastAPI sends `actionId`, `requestId` and `ownerId` with `X-Internal-Token` to Spring's
`POST /api/v1/ai/order-notifications`. Every attempt reuses the same action ID. Only HTTP 200 with
`status` equal to `accepted` and a matching `actionId` confirms delivery. Spring commits the receipt
and the notice together. A retry after a lost response returns the original acknowledgement even
if the administrator has since deleted the notice.

Run `python -m unittest discover -s tests -p 'test_order_form_retries.py'` to check concurrent delivery,
missing acknowledgements, storage failures, and prior webhook receipts.

### Document downloads

Payment summaries keep the `/api/files/{id}/download` URL and use the authenticated owner recorded
at generation. Older summaries without an owner must be regenerated to get a downloadable copy.
Before requesting a workbook, Spring checks the selected payment belongs to the current account and
sends `X-Internal-Token` with its Base64url-encoded UTF-8 user ID in `X-Document-Owner`. FastAPI
requires a matching owner on `/api/v1/ai/payments/summary-documents` and its explicit `/execute` alias.
The administrator chatbot can also create reports. It requires the same owner proof and a verified
`X-Policy-Role: admin`. Spring checks the account's current administrator role before sending it.
Purchase order forms keep `/api/ai/payment/order-form/download/{fileName}` for active administrators.
Spring checks the current account role and forwards the download request to FastAPI using the shared
`AI_INTERNAL_TOKEN`. Both application download responses use `Cache-Control: no-store`.

New downloadable documents are retained for 30 days by default. Set `AI_DOCUMENT_RETENTION_DAYS` in both
services to use another retention period. Existing documents keep their original policy until regenerated.
An authorized download after the deadline returns HTTP 410 (`FILE_AI_410`). Spring clears expired content
from private file records in batches. FastAPI removes expired order workbooks on its periodic sweep and
keeps the expiration markers and request receipts on the order-form volume. Retrying an expired order
request returns HTTP 410. An explicit new request with a fresh `requestId` generates a new workbook.
New payment summary and payment status JSON drafts also record their own expiration at creation.
If draft storage is unavailable, the answer and any successfully uploaded workbook are still
returned. In that case, `metadata.draft_path` is `null` and the draft notification is skipped
with `metadata.event_status.reason` set to `draft_unavailable`.
An hourly FastAPI sweep removes expired drafts. Earlier drafts without an expiration and order
suggestion drafts keep their existing retention behavior.

Run `bash gradlew test --tests '*AiDownloadAccessMySqlTest'` from `uni-place-backend` with Docker and
JDK 21 to verify the account checks. From the AI repository, run
`python -m unittest discover -s tests -p 'test_payment_summary_amounts.py'` to verify ownership checks
and workbook facts. Run `python -m unittest discover -s tests -p 'test_order_form_retries.py'` to verify
order status lookup, restoration, and replay after abrupt process exit on the same storage.

### Policy index administration

Set `AI_ADMIN_API_KEY` on FastAPI to enable RAG status and manual reindexing. Send that key in
`X-AI-Admin-Key` to both the current and legacy endpoint URLs.

| Method | Current path | Legacy path |
| --- | --- | --- |
| GET | `/api/v1/ai/admin/rag/status` | `/api/v1/ai/rag/status` |
| POST | `/api/v1/ai/admin/rag/reindex-if-changed` | `/api/v1/ai/rag/reindex` |

Missing or invalid keys return HTTP 401 when a key is configured. If the service has no configured key,
these operations return HTTP 503. POST accepts the existing `force` query parameter. In each FastAPI
process, startup, scheduled indexing, and manual requests share the same reindex lock.
After startup indexing, the scheduler waits for `RAG_REINDEX_INTERVAL_SECONDS` before its first
scheduled run when `RAG_AUTO_REINDEX_ENABLED` is enabled. Shutdown interrupts that wait.

For multiple Linux workers indexing the same Milvus collection, mount the same policy files
and the same writable **directory** containing `RAG_MANIFEST_PATH` on each worker. Use the
same model and indexing settings. The directory must support cross-worker `flock` and
atomic file replacement. The service locks a persistent sibling named
`<RAG_MANIFEST_PATH>.lock` before scanning. A waiting worker reads the newly published
manifest and skips an unchanged index. An explicit `force=true` still runs in turn.
Process exit releases the lock. The next run retries unfinished work. Keep the lock
file in place during operation. Separate local filesystems cannot coordinate workers.

If locking fails, the job reports `status=error` and `reason=reindex_lock_unavailable`.
Restore the shared directory and permissions before retrying. Search and source retrieval
do not wait for the writer. Without a configured Milvus collection, file search requires
no lock file. Non-POSIX runtimes retain process-local locking.

Incremental indexing synchronizes Milvus with the policy corpus in `RAG_SOURCE_DIR`. Each chunk has a
stable ID based on its relative file path and position. A successful reindex replaces amended chunks
and removes retired chunks, including rows written by the earlier positional-ID indexer. An empty
source directory clears the policy rows. An unavailable directory, a source read error, or an incomplete
embedding result leaves the index available. Incremental reindexing preserves rows whose chunk data
and embedding model settings match. Removing a source can therefore update Milvus during an embedding
provider outage. A model change or `force=true` re-embeds the remaining chunks. Use the `rebuild`
strategy to replace the collection when changing the embedding dimension.

#### Restoring a policy index

Pause search traffic and stop all writers to the collection before restoring files. Set
`RAG_RESTORE_MODE=true` on **every** worker that will start during recovery. This setting
defaults to `false`. Disabling `RAG_AUTO_REINDEX_ENABLED` alone still allows the startup
scan. In restore mode, startup, scheduled, ordinary and `force=true` jobs skip indexing
before creating any lock files. Manual attempts return HTTP 200 with `status=skipped`
and `reason=restore_mode`. Verify `restore_mode=true` on each worker via the authenticated
status endpoint. The mode does not change search permissions or disable reads.

Restore the complete policy tree, including audience directories. Check the file inventory
against the backup **before** requesting reconciliation. A missing policy in a partial
restore looks like a retired policy. A normal `no_changes` result only
checks the manifest fingerprint and collection existence. Two snapshots can have the same
number of rows and different content.

With the configured admin header, call
`POST /api/v1/ai/admin/rag/reindex-if-changed?reconcile=true` or its `/api/v1/ai/rag/reindex`
alias. This checks row IDs and stored chunk fingerprints even when the manifest matches.
It uses incremental writes even under the `rebuild` strategy. The collection must have a
compatible vector dimension. Combining `force=true` and `reconcile=true` returns HTTP 422.

Check for `status=ok` and the expected chunk count. Repeat the same call with unchanged
files and settings. Expect `reused=documents`, `upserted=0` and `removed=0`. Verify search
and source access for each audience before resuming traffic. Retry with `reconcile=true`
after resolving errors. An empty restore returns `empty_restore_source` without deleting
rows. An ID already held by another owner blocks incremental writes with `policy_id_conflict`.
Resolve ownership or select a dedicated collection before retrying.

Reconciliation leaves restore mode enabled. After verifying the result, restart all workers
with `RAG_RESTORE_MODE=false` and confirm the setting on each worker. Normal indexing
again treats an empty source directory as an intentional removal of all policy rows.

Run `python -m unittest discover -s tests -p 'test_rag_reindex.py'` for reindex regression coverage.
On Linux, run `python -m unittest discover -s tests -p 'test_shared_rag_reindex.py'` for
multi-process publication and recovery.
To run the same cases and verify search results against Milvus, set
`UNIPLACE_RAG_TEST_MILVUS_URI` to an isolated Milvus instance. The suite uses temporary collections
and deterministic fixture embeddings.

### Policy document access

The first directory under `RAG_SOURCE_DIR` sets the audience for each policy file:

| Location | Who can retrieve the document |
| --- | --- |
| Corpus root or a general subdirectory | Everyone, including guests |
| `tenant/` | Active tenants and administrators |
| `admin/` | Active administrators |

Spring sends `X-Policy-Role` with `X-Internal-Token` for policy search and chat requests when the signed-in
tenant or administrator still has that role on the active account. Without a verified role, FastAPI
uses the public audience. JSON sources can supply a display `source` and `version`. Their file location
sets access. Symbolic-link files are excluded.

Milvus filters by audience before selecting search results. FastAPI verifies the source file and revision
before returning a vector hit, so moving or editing a file takes effect for access even while indexing
catches up. For structured documents it resolves each hit to its original JSON or JSONL entry.
Reindex existing rows to add audience and revision metadata. If vector search finds fewer than three
relevant sources, keyword search supplements them from authorized Markdown, text, JSON and JSONL files.
Unreadable authorized files set `policy_source_unavailable` in search metadata. Search still returns
other matching sources, or reports a temporary outage when no evidence is available. Opening an
authorized source that cannot be read returns HTTP 503. Missing and unauthorized sources return
HTTP 404. Search skips malformed files and the indexing manifest.
Deploy these search changes to every instance that reads the collection before adding restricted documents.

Run `python -m unittest discover -s tests -p 'test_rag_policy_access.py'` to verify policy access. Set
`UNIPLACE_RAG_TEST_MILVUS_URI` to run the vector cases against an isolated Milvus instance.

The policy search endpoint and policy-only chat quote relevant passages from up to three authorized
documents. The search checks the meaningful terms in the question and keeps policy sections together
where they fit in the returned excerpt. If no passage matches, the answer says that the policy could
not be verified and `metadata.policy_status` is `no_evidence`.

With matching passages, `metadata.policy_status` is `source_found` and `metadata.policy_sources` contains
`path` relative to the corpus root, `title`, `version`, full SHA-256 `revision`, and the zero-based `entry`
within the file. The list is empty when the lookup has no
evidence. An explicit JSON or JSONL document version is preserved during vector or file search.
Separate matching entries in one JSON or JSONL file can be cited independently up to the usual
three-source limit. Search normalizes Unicode when comparing terms and preserves the original
text and revision in citations.
Sources without a version use a content hash. The chat UI displays the title and version and can open
the cited original text from `POST /api/ai/policies/source`. The browser sends `path`, `revision`, and
`entry`. Spring checks the caller's current role and forwards the reference in `slots` to
`POST /api/v1/ai/policies/source`. The source reader returns 404 for a missing or unauthorized source
and 409 when an authorized source has changed. Reopening a source rechecks access. The response uses
`Cache-Control: no-store`. Deploy Spring's source route before exposing citations from the new FastAPI version.
On requests that also use other tools, the source list records
the verified policy documents supplied to the model.

When a chat follow-up requests only policy search tools, it looks up the first usable tool query
once and returns the verified sources directly. If there is no usable query, it searches the user's
prompt. The caller's verified role still determines which policies can appear in the answer.

### Tour availability

`get_tour_available_slots` requires `room_id` and accepts an optional Seoul date in `YYYY-MM-DD`
format. When the date is absent, it checks today and the next six days. Spring uses the same
availability rules as the public reservation form. The result retains `date`, `start_time`,
`end_time`, and `available`. Chat uses the rows marked available when offering times.
The chat reservation action sets `tour_prefill_verified` and includes the verified tool response's
`building_id` and `room_id` in `tour_reserve` metadata. It includes `date`, `start_at`, and `end_at`
when an explicitly requested Seoul date and time match one available slot. When the flag is true,
the browser uses those fields for prefill. The existing `/reservations/tour/create` button can open the
same room even when the room or building falls outside the first listing page.

Policy search waits up to `RAG_VECTOR_TIMEOUT_SECONDS` for query embedding and Milvus together. The
default is three seconds. Each process runs up to `RAG_VECTOR_CONCURRENCY` vector searches, four by
default. A timed-out call occupies its slot until it finishes. When slots are full, the request starts
the authorized file lookup immediately. Set the concurrency value before starting FastAPI.

If vector lookup fails, `metadata.policy_vector_error` records `timeout`, `busy`, or `unavailable`.
The answer still quotes authorized files when they contain matching evidence. When the lookup fails
and the file search finds no match, `metadata.policy_status` is `temporarily_unavailable` and the
answer asks the user to retry. A successful lookup with no relevant evidence keeps the
`no_evidence` status.
An unavailable policy directory or a traversal error in the caller's allowed directories sets
`metadata.policy_source_unavailable`. When readable sources provide evidence, the result retains
`source_found`. Otherwise, the result is `temporarily_unavailable` and asks the caller to retry.

### Chat model deadlines

General and administrator chat share one model budget per request. The default is 25 seconds from the
first model call, with a limit of eight seconds per attempt and five attempts across fallback models,
alternate Gemini keys, and follow-up calls after tool results. The client enforces each deadline
through the response body and disables SDK retries. Set `CHAT_MODEL_BUDGET_SECONDS`,
`CHAT_MODEL_ATTEMPT_SECONDS`, or `CHAT_MODEL_MAX_ATTEMPTS` to tune these limits.

When model access fails or the budget runs out, the chat response includes the fallback message,
`metadata.error_kind: "AI_MODEL_UNAVAILABLE"`, and a `model_failure` reason. Policy lookups that
answer from verified documents can complete without calling a chat model.

Run `python -m unittest discover -s tests -p 'test_chat_model_limits.py'` to check with a local
HTTP fixture that rate limits do not add SDK retries and that a slowly streaming response is
interrupted at the deadline.

### Speech processing

`POST /api/v1/ai/voice/stt` accepts a multipart audio `file` and an optional `language`. It returns
`text` and `language` as JSON. `POST /api/v1/ai/voice/tts` accepts a form with `text`, optional
`lang`, `speed` between 0.5 and 2.0, and `output_format` of `wav`, `mp3`, or `ogg`. It returns
audio in the selected format. Both successful responses include `Cache-Control: no-store`.

The default processing limits are 50 MiB per audio file and 3,000 characters per synthesis request.
Set `VOICE_MAX_UPLOAD_BYTES` and `VOICE_MAX_TEXT_CHARS` to adjust the limits. Oversized input
returns 413, and empty input or invalid synthesis parameters return 422. Each worker process
runs one recognition and one synthesis at a time. A busy engine returns 503 with
`Retry-After: 1`. Temporary audio files are cleaned up when processing succeeds or fails.

With `VOICE_ENABLED=false` or a missing engine package, the corresponding audio route returns
503 before parsing the form or uploaded file. Unavailable model weights and dictionary loading
failures also return 503. These responses have `Cache-Control: no-store` and omit `Retry-After`.
The text routes, including `/api/v1/ai/chat/voice-assistant` for already transcribed text,
remain available. The [search profile](../README.md#choose-a-runtime) omits both audio engines.

### Facility inspection comparison

`POST /api/v1/ai/inspections/image-compare` accepts `after_image_b64`, `space_type`, and
`space_id`. Provide `before_image_b64` for a comparison or omit it for the first inspection.
Each photo is limited to 10 MiB of decoded bytes and 20 million pixels. The JSON body is limited
to the combined Base64 size of two maximum-size photos plus 4 KiB for the other fields.
JPEG, PNG, GIF, and WebP are supported. Animated photos use their first frame.

The existing success fields describe a first inspection, a comparison below the 1% threshold,
or a completed model analysis. The change percentage uses the full decoded images, and the
annotated PNG is scaled to at most 2,048 pixels on its longest edge. First inspections and
comparisons below the threshold complete without the model. Model requests, including an alternate
key on rate limit, share a 20-second deadline.

Errors contain `detail.code` and `detail.message`.

| HTTP | Code |
|---|---|
| 400 | `INSPECTION_REQUEST_INVALID`, `INSPECTION_AFTER_INVALID`, `INSPECTION_BEFORE_INVALID` |
| 413 | `INSPECTION_REQUEST_TOO_LARGE`, `INSPECTION_AFTER_TOO_LARGE`, `INSPECTION_BEFORE_TOO_LARGE` |
| 503 | `INSPECTION_ANALYSIS_UNAVAILABLE` |

`BEFORE` errors identify a problem with the previous photo after the current photo has been
validated. A busy worker, missing key, provider failure, invalid model response, or deadline returns 503.
Each worker handles up to two inspection comparisons at a time.
If the caller disconnects, the server skips analysis that has yet to start or cancels the active
model request. A local image comparison already running in a worker thread retains its slot until
the comparison finishes. The server then releases the slot without starting the model.
Run `python -m unittest discover -s tests -p 'test_inspection_images.py'` to exercise these outcomes
with synthetic photos and provider responses.

### Contract verification

With JDK 21 and the Python dependencies from `requirements.txt`, run this from the AI repository:

```bash
python tests/run_spring_wire_contract.py /path/to/IBM-1st-Project/uni-place-backend --no-daemon
LEGACY_EXECUTE_ENABLED=false python tests/run_spring_wire_contract.py /path/to/IBM-1st-Project/uni-place-backend --no-daemon
```

The runner starts FastAPI on a local port and exercises the Spring gateway over HTTP. It checks OpenAPI
paths, Seoul date boundaries, empty recommendations, rental costs and payment amounts, legacy fields,
and policy search by account role.
The Spring PR workflow checks against the AI repository's `main` branch by default. The manual workflow
takes an `ai_ref` input. For a private AI repository, configure a read-only repository secret named
`UNIPLACE_AI_READ_TOKEN` in the Spring repository.

For a compatibility check, run the same command with the previous AI checkout and the current
Spring checkout, then with the current AI checkout and the previous Spring checkout.

### Order form restore check

```bash
python -m unittest discover -s tests -p 'test_order_form_retries.py'
```

The restore test copies the entire order form directory, including `.requests` and `.expirations`,
into a fresh location. A replacement process reads that copy and returns the original result on retry.
The test downloads the workbook by its existing link, compares its bytes and expiration, and verifies
that the retry produces no additional event.

### Request tracing

Spring and FastAPI return `X-Request-ID` in HTTP responses. They accept a single ID of up to 64 ASCII letters,
digits, underscores, or hyphens. Each generates a UUID when the header is absent, invalid, or repeated.
Spring forwards the resolved ID to FastAPI on its shared HTTP client. FastAPI forwards it to Spring
when executing a tool or uploading a generated document.

The Spring `ai_http` log records the ID, method, status and time until response headers arrive.
The FastAPI `ai_request` log records the same ID, route template, status, total duration, model call
count and model duration in milliseconds. `non_model_ms` includes all work outside the timed model calls,
including any tool or retrieval I/O. Request and diagnostic logs use route templates, known tool names,
statuses, counts, and exception types. Keep account IDs, prompts, SQL, returned rows, file names,
document contents, credentials, and upstream error bodies out of these logs. Unexpected FastAPI errors
before a response starts return a generic 500 with the same request ID.
Order-form replay uses the `requestId` field in the JSON body.

`GET /health/molit` reports `molit_key_loaded` and `kakao_key_loaded` as booleans. Both flags
describe provider configuration. Speech-to-text and text-to-speech use the same routes in both
legacy modes. They return transcripts and audio on success, and a short generic message on a
processing error. Speech diagnostics record language, timing and error type.

## Data access for generated SQL (FastAPI -> Spring)

The chatbot's text-to-SQL tools send SQL to Spring's `/v1/ai/tools/execute`, which runs it. What that SQL may read is
decided in one place, `AiDataContract` in `uni-place-backend/.../domain/ai/application/tool/`:

| Tool | Reads |
|---|---|
| `query_database` (signed out) | Open tables and projections of `building`, `room_reservation`, `space_reservations`, `board`, `reply` and the like tables without personal columns. Personal tables (`users`, `contract`, `complain`, `payment`, `monthly_charge`, `qna`, `orders`, `order_items`) answer `AUTH_REQUIRED`. |
| `query_my_data` (signed in) | The same, plus the personal tables restricted to the signed-in user's rows. The restriction is applied to each table the SQL reads, so conditions in the SQL cannot widen it. |
| `query_database_admin` (administrators) | Administrative data excluding credentials, biometrics, login tokens, internal booking request receipts, password hashes, and resident registration numbers. |

For an account's personal chat lookup, Spring sends `X-Internal-Token` and the signed-in
account ID as Base64url-encoded UTF-8 in `X-AI-Actor` after checking the active account.
Both legacy and modern chat verify the service token and match the actor to the account in
the request before enabling personal tools. FastAPI forwards that verified actor on
`query_my_data` and `recommend_room_service`. Spring checks the actor and current account status again before reading.
General chat dispatches only the tools listed in its user-facing schema. The dedicated
administrator chatbot uses its existing administrator authorization. Structured `/my/*`
and `/payments/status-summaries` format data supplied in their request. Spring retrieves
the account's records and verifies tour credentials before forwarding that data.
Roll out Spring and FastAPI together to keep personal chat available. For a staged rollout,
update FastAPI first. Personal chat tool calls without the actor proof require sign-in
and public chat stays available throughout the rollout.

Before running a statement, Spring replaces every table it reads with what the contract allows. Comments and other
schemas are refused. `AiDataContractMySqlTest` applies the Flyway migrations to MySQL and checks the contract against
the real schema, so a migration that drops a column the contract reads fails there. `app/services/tools/db_schema.py`
only describes the schema to the LLM; it does not decide access.

The AI service has no database connection of its own. Its fixed reads go through Spring tools that take bound
parameters and read through the same public view (`AiPublicReads`):

| Tool | Args | Used by |
|---|---|---|
| `search_community_posts` | `keyword`, `limit` (≤ 10) | RAG community search; an empty keyword gives the newest posts |
| `popular_community_posts` | `days` (≤ 90), `limit` (≤ 10) | RAG popular posts |
| `list_rooms_for_embedding` | none | `python -m app.ai.room_embed` (needs `SPRING_BASE_URL` and `AI_INTERNAL_TOKEN`) |
| `list_low_stock_alerts` | none | Daily stock alerts for up to 50 rows. Returns building name, product name and stock below five. |

## Room service recommendations

An explicit room service recommendation request uses one internal call to
`POST /api/v1/ai/tools/execute` with `tool="recommend_room_service"`, empty `args` and
the verified `userId`. Both `X-Internal-Token` and `X-AI-Actor` are required. Neither
chat model can invoke this tool. Spring omits checkout keys and fingerprints from
all SQL views, including the administrator view.

Spring returns at most ten rows with `building_id`, `building_nm`, `prod_id`, `prod_nm`,
`prod_price` in whole won and `my_quantity`. The quantity counts the buyer's paid units
in that building after confirmed item refunds. Spring ranks by that quantity, then by
product and building ID. A building qualifies on both boundary dates of a current
lease in Seoul. Only in-stock items on sale within the payment range qualify.
Checkout verifies the price and stock again.

Deploy the Spring tool before enabling this FastAPI release. An older Spring service
or an invalid response produces a retry message. An empty list produces an availability
message. Neither case triggers a generated SQL query or a model call.

## Daily stock alerts

Spring checks administrator access for `GET /ai/admin/stock-alerts` and supplies
`X-Internal-Token` to `GET /api/v1/ai/admin/stock-alerts`. FastAPI reads the current
result without querying stock and returns `{"alert": "<message>"}` or `{"alert": null}`.
The optional `adminId` parameter does not grant access. Missing or invalid credentials
return 401. An unconfigured token or an unreadable daily result returns 503. All these
responses set `Cache-Control: no-store`. Spring exposes the message as `data.alert`.
Deploy the Spring change first when updating the services separately.

The daemon checks every ten minutes starting at 09:00 Asia/Seoul. It retries failures
and saves the first successful result, including an empty list. The API returns `null`
before publication, for an empty list and from Seoul midnight until the next result.
The browser tracks which administrator has seen the message for that Seoul calendar day.

Leave `STOCK_ALERT_STATE_DIR` unset for in-memory state per process. For multiple Linux
workers or persistence across restarts, configure all workers together.

1. Provision the same persistent directory on every worker, owned by the service UID
   with mode `0700`. Set `STOCK_ALERT_STATE_DIR` to its absolute path. Keep it private
   and separate from uploads, documents, order forms, RAG files and any static paths.
   The service does not create the directory. Ensure the directory exists only on the
   mounted volume so a lost mount cannot leave a usable local directory.
2. Use a filesystem supporting cross-worker `flock`, atomic same-directory replacement,
   immediate visibility and file and directory `fsync`. Keep clocks synchronized.
   Workers serialize the Spring lookup with `stock-alert.lock`. They replace
   `stock-alert.json` with the Seoul date and formatted message, using an empty string
   for a successful empty list. Readers see a complete snapshot without waiting on
   the lookup. An interruption before publication can lead to another lookup.
3. Keep both files in place. On storage errors, restore the mount or permissions.
   For a corrupt or lost snapshot, stop writers, restore the last valid state from
   backup and restart the workers. A live worker never switches to memory on error.
   Loss of both files is indistinguishable from a new installation and can cause
   another lookup. The next successful day replaces the previous snapshot.

Run `python -m unittest discover -s tests -p 'test_daily_stock_alerts.py'` on Linux
to check two simultaneous workers and a restart with synthetic stock.

## Building status summaries

Spring calls `POST /api/v1/ai/buildings/status-summary` with `X-Internal-Token` after checking
access to one building and one scope. Spring computes the counts. The only request fields
are `scope` and `counts`. For example, `{"scope":"CONTRACT_READ","counts":{"requested":1,"active":2}}`
returns `{"answer":"계약 총 3건입니다. 신청 1건, 진행 중 2건입니다."}` with `Cache-Control: no-store`.
An empty map or all-zero counts produce an explicit empty result.

| Scope | Accepted status keys |
|---|---|
| `CONTRACT_READ` | `requested`, `approved`, `active`, `ended`, `cancelled` |
| `INSPECTION_READ` | `issue_detected`, `analysis_failed`, `analysis_pending`, `analysis_running`, `analysis_cancelled`, `no_change`, `completed` |

Missing or invalid credentials return 401. An unconfigured `AI_INTERNAL_TOKEN` returns 503.
The endpoint rejects bodies larger than 4096 bytes with 413. Unknown fields, mixed scopes,
identifiers, and values outside the nonnegative signed 64-bit integer range return 422.
Formatting is deterministic and requires no database or external model. Deploy this endpoint
before enabling summaries in Spring. Spring rechecks access after the call.

## Contract risk history

Spring supplies the signed-in user's recent contracts. A finite `patternScore` of zero
is valid. Missing, null, boolean and non-finite scores use the default of 0.35.
History timestamps without an offset use Asia/Seoul. Values with an offset or a
trailing Z represent instants and are converted to Seoul time. Date-only records
from the admin overview use local midnight. The one-hour and 24-hour windows
include their endpoints and exclude future timestamps.

## Complaint priority

Both values of `LEGACY_EXECUTE_ENABLED` expose a single
`POST /api/v1/ai/operations/complaint-priority-classification` handler.
It reads the first nonblank string for each of `comp_title` and `comp_ctnt`,
including camelCase aliases, from the request body and then from `slots`.
The result has `importance` (`high`, `medium` or `low`) and `ai_reason`
(up to 500 characters). Spring keeps both fields for administrators.

Explicit incident reports, such as a suspected gas leak or an active fire,
can receive immediate high priority without waiting for a model. Routine
billing and equipment questions keep the standard classification path.
The label is a review priority. The handler does not dispatch emergency services.
