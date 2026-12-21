CONTRACT_VERSION = "2026-03-08.3"

# Intent contract is intentionally explicit to reduce drift between Spring and FastAPI.
INTENT_CONTRACT: dict[str, dict[str, object]] = {
    "GENERAL_QA": {
        "endpoint": "/api/v1/ai/chat/general-qa",
        "required": ["prompt"],
        "optional": ["userId", "userSegment", "slots.topic", "slots.keyword"],
    },
    "AI_AGENT_CHATBOT": {
        "endpoint": "/api/v1/ai/chat/agent-chatbot",
        "required": ["prompt"],
        "optional": ["userId", "userSegment", "topic", "keyword", "slots.*"],
    },
    "ADMIN_CHATBOT": {
        "endpoint": "/api/v1/ai/chat/admin-chatbot",
        "required": ["prompt"],
        "optional": ["userId", "slots.*"],
    },
    "VOICE_CHATBOT": {
        "endpoint": "/api/v1/ai/chat/voice-assistant",
        "required": [],
        "optional": ["userId", "prompt", "audioPath", "audioBase64", "ttsEnabled", "voiceLocale", "slots.*"],
    },
    "AI_AGENT_RAG_SEARCH": {
        "endpoint": "/api/v1/ai/search/rag",
        "required": [],
        "optional": ["userId", "query", "topic", "keyword", "slots.*"],
    },
    "POLICY_SOURCE_READ": {
        "endpoint": "/api/v1/ai/policies/source",
        "required": ["slots.path", "slots.revision", "slots.entry"],
        "optional": ["userId"],
    },
    "COMMUNITY_CONTENT_SEARCH": {
        "endpoint": "/api/v1/ai/community/content-search",
        "required": [],
        "optional": ["userId", "userSegment", "topic", "keyword", "sort", "boardId", "slots.*"],
    },
    "COMMUNITY_CONTENT_MODERATION": {
        "endpoint": "/api/v1/ai/community/content-moderation",
        "required": ["content"],
        "optional": ["userId", "authorId", "boardId", "slots.*"],
    },
    "CONTRACT_RENEWAL_RECOMMEND": {
        "endpoint": "/api/v1/ai/contracts/renewal-recommendations",
        "required": [],
        "optional": ["userId", "contractEnd", "asOfDate", "roomId", "rentPrice", "buildingId", "items", "slots.*"],
    },
    "CONTRACT_ANOMALY_DETECTION": {
        "endpoint": "/api/v1/ai/contracts/anomaly-detections",
        "required": [],
        "optional": ["userId", "contractCount", "contractSt", "createdAt", "patternScore", "items", "slots.*"],
    },
    "ROOM_AVAILABILITY_SEARCH": {
        "endpoint": "/api/v1/ai/rooms/availability-searches",
        "required": [],
        "optional": [
            "userId",
            "checkInDate",
            "checkOutDate",
            "buildingAddr",
            "buildingNm",
            "roomType",
            "rentPrice",
            "minRentPrice",
            "maxRentPrice",
            "roomCapacity",
            "minParkingCapacity",
            "minRoomSize",
            "maxRoomSize",
            "floor",
            "petAllowedYn",
            "option",
            "items",
            "matchedRoomCount",
            "rentalCostsSource",
            "slots.*",
        ],
    },
    "COMMON_SPACE_RECOMMEND": {
        "endpoint": "/api/v1/ai/common-spaces/recommendations",
        "required": [],
        "optional": ["userId", "spaceId", "buildingId", "date", "srNoPeople", "srStartAt", "srEndAt",
                     "usagePattern", "items", "slots.*"],
    },
    "PAYMENT_SUMMARY_DOCUMENT": {
        "endpoint": "/api/v1/ai/payments/summary-documents",
        "required": [],
        "optional": ["userId", "month", "paymentId", "totalPrice", "paymentAmounts", "paymentSource",
                     "paidAt", "paymentSt", "serviceGoodsNm", "targetType", "slots.*"],
    },
    "PAYMENT_STATUS_SUMMARY": {
        "endpoint": "/api/v1/ai/payments/status-summaries",
        "required": [],
        "optional": ["userId", "paymentId", "billingMonth", "paymentSt", "chargeStatus", "dueDate", "chargeSchedule",
                     "paidAt", "totalPrice", "paymentAmounts", "paymentSource", "slots.*"],
    },
    "PAYMENT_ORDER_SUGGESTION": {
        "endpoint": "/api/v1/ai/payments/order-suggestions",
        "required": [],
        "optional": ["userId", "buildingId", "month", "items", "slots.*"],
    },
    "PAYMENT_ORDER_FORM_CREATE": {
        "endpoint": "/api/v1/ai/payments/order-forms",
        "required": [],
        "optional": ["userId", "requestId", "buildingId", "month", "approved", "approvedItems", "items",
                     "orderDate", "orderNo", "slots.*"],
    },
    "ROOMSERVICE_STOCK_MONITOR": {
        "endpoint": "/api/v1/ai/operations/roomservice-stock-monitoring",
        "required": [],
        "optional": ["buildingId", "prodId", "prodNm", "prodStock", "affiliateId", "items", "slots.*"],
    },
    "COMPLAIN_PRIORITY_CLASSIFY": {
        "endpoint": "/api/v1/ai/operations/complaint-priority-classification",
        "required": [],
        "optional": ["userId", "compId", "compTitle", "compCtnt", "compSt", "keyword", "priorityScore", "items", "slots.*"],
    },
    "BUILDING_LIST": {
        "endpoint": "/api/v1/ai/rooms/list",
        "required": [],
        "optional": ["items", "availableBuildingNames", "appliedFilters", "slots.*"],
    },
    "REVIEW_INFO": {
        "endpoint": "/api/v1/ai/reviews/info",
        "required": [],
        "optional": ["items", "sortBy", "sortOrder", "slots.*"],
    },
    "TOUR_INFO": {
        "endpoint": "/api/v1/ai/tours/info",
        "required": [],
        "optional": ["items", "tourGuide", "slots.*"],
    },
    "COMPANY_INFO": {
        "endpoint": "/api/v1/ai/company/info",
        "required": [],
        "optional": ["companyInfo", "slots.*"],
    },
    "MY_CONTRACT": {
        "endpoint": "/api/v1/ai/my/contract",
        "required": [],
        "optional": ["userId", "items", "authRequired", "sortBy", "slots.*"],
    },
    "MY_RESERVATION": {
        "endpoint": "/api/v1/ai/my/reservation",
        "required": [],
        "optional": ["userId", "items", "authRequired", "slots.*"],
    },
    "MY_TOUR": {
        "endpoint": "/api/v1/ai/my/tour",
        "required": [],
        "optional": ["userId", "items", "guide", "slots.*"],
    },
    "MY_COMPLAIN": {
        "endpoint": "/api/v1/ai/my/complain",
        "required": [],
        "optional": ["userId", "items", "authRequired", "sortBy", "sortOrder", "slots.*"],
    },
}
