# Dellivery NDR Rescue Pilot — Discovery Brief

**Prepared by:** Forward Deployed Engineer  
**Stakeholders:** Ritu Malhotra (Head of Last-Mile Ops), Fatima (NDR Desk Lead), Karan (TMS Engineering)

---

## 1. Business Problem & Pilot Goal

Approximately **18%** of Dellivery's Cash-on-Delivery (COD) shipments fail on the first delivery attempt, generating a Non-Delivery Report (NDR). The 40-person Gurugram NDR desk currently calls customers manually from spreadsheets and reaches only **~35%**—frequently after couriers have already marked shipments for Return-to-Origin (RTO). Each RTO costs pilot brands **INR 150–200** in two-way freight, driving brand churn.

**4-Week Pilot Targets:**
- Reduce pilot-brand RTO rate from **31% to < 24%**
- Achieve **> 70%** re-attempt delivery success rate
- Keep median time to resolve **< 2 hours** (with **< 30-minute** initial customer outreach)
- Maintain unit cost **<= INR 10 per rescued shipment**

---

## 2. Dataset & TMS Sandbox Findings

### Datasets Inspected
- **`ndr_events.jsonl` (2,000 COD NDRs):** 5 reason codes (`CUSTOMER_NOT_REACHABLE` 37.9%, `ADDRESS_ISSUE` 23.1%, `FUTURE_DELIVERY_REQUESTED` 13.5%, `CUSTOMER_REFUSED` 13.3%, `COD_NOT_READY` 12.3%), 10 brands, 10 cities, 50.8% already on attempt 2. Crucially, `preferred_language` is `null` in **30.65%** of records and never contains `hinglish`, requiring city-based fallback and dynamic reply-script detection.
- **`sample_conversations.jsonl` (300 gold cases):** Spans **English (94), Hinglish (88), Hindi Devanagari (69), and Tamil (49)** across 9 outcomes (`reattempt`, `address_update`, `prepaid`, `rto`, `no_reply`, `close_politely`, `redirect`, `no_promise`, `opt_out`). All 209 actionable cases require explicit customer confirmation before write-back; 11/55 address updates begin with malformed 5-digit pincodes that must be rejected; opt-out includes Hinglish (`stop bhejna band karo`).

### Live TMS Sandbox Verification (`https://d2fx6o52qv8n2b.cloudfront.net`)
- **Limits & Flakiness:** `30 req/min/key` (`429 + Retry-After`), intermittent `5xx` responses, and webhooks that drop events (requiring poll-first `GET /v1/ndr?status=open&page=1&per_page=50` as the primary feed).
- **Idempotency:** Write endpoints deduplicate **only** when `Idempotency-Key` is provided; blind retries double-book courier runs and trigger penalties.
- **Verified Behaviors:** `GET /v1/pincodes/{pincode}` returns HTTP `200` with `{valid, serviceable}` booleans; `POST /v1/shipments/{awb}/payment-mode` returns `payment_mode: "PREPAID_PENDING"` and `payment_link`; `POST /v1/webhooks` does not document or return a signing secret.

---

## 3. Core Constraints & Scoping Decisions

1. **Privacy & Legal (Zero-Compromise):** Customer phone numbers and street addresses are encrypted at rest, hashed for lookups, scrubbed from all logs/audit trails, and **never** sent to third-party AI APIs. `STOP` / multilingual opt-out is detected deterministically before any LLM call, persists local suppression immediately (even if TMS fails), and sends at most 1 confirmation.
2. **Brand Guardrails:** Never promise refunds, discounts, or free delivery; never argue with angry/abusive customers (close politely, offer ops contact, 0 TMS writes); send at most **1 reminder** for non-responders before escalating to ops.
3. **Deterministic Validation:** All re-attempt dates are validated in **IST (`Asia/Kolkata`)** for `today..+3 days`, excluding Sundays, with slots `morning | afternoon | evening`. Address updates require house number, landmark, city, and a TMS-verified serviceable 6-digit pincode.
4. **Messaging Boundary:** No WhatsApp/SMS BSP is supplied in the pilot pack. Outbound messaging is abstracted behind `MessagingProvider` with an honest `DevSimulatorMessagingProvider` and a WhatsApp-style evaluation web chat; the system never claims a customer was contacted unless a real provider confirms delivery.

---

## 4. Key Risks & Week-One Mitigations

| Risk | Mitigation Implemented |
| :--- | :--- |
| Duplicate re-attempts after TMS write timeout | Deterministic `Idempotency-Key` + DB partial unique index + read-only `GET /v1/shipments/{awb}` & timeline reconciliation |
| Unauthenticated TMS webhooks | Authoritative server-side verification via `GET /v1/ndr?awb={awb}` before ingestion |
| Real-world linguistic drift beyond synthetic templates | PII-redacted configurable LLM fallback (`LLM_PROVIDER=openai\|gemini`) for low-confidence turns + human takeover |
| Incomplete cost visibility before BSP onboarding | Configurable INR pricing that explicitly reports unmeasured components as `unknown` rather than `₹0` |
