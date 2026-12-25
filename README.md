# Dellivery NDR Rescue Pilot

## 1. Project Overview

The **Dellivery NDR Rescue Pilot** is an automated, multilingual conversational outreach and operations workbench designed to resolve Cash-on-Delivery (COD) Non-Delivery Reports (NDRs) quickly, safely, and at low cost before shipments are marked Return-to-Origin (RTO).

### Repository Contents (Pilot Pack v1.1)
- [client_brief.md](client_brief.md) — Business context, pilot goals, constraints, and 4-week success targets.
- [kickoff_transcript.md](kickoff_transcript.md) — Stakeholder kickoff notes (Ops, TMS Engineering, NDR Desk).
- [ndr_events.jsonl](ndr_events.jsonl) — 2,000 seeded COD NDR events matching the TMS sandbox dataset.
- [sample_conversations.jsonl](sample_conversations.jsonl) — 300 multilingual customer conversation test cases with gold outcomes for evaluation.
- [ARCHITECTURE.md](ARCHITECTURE.md) — Complete system design, TMS API contract, dataset analysis, traceability matrix, and deployment path.
- [docs/discovery.md](docs/discovery.md) — Concise (<= 2-page) discovery brief covering business problem, dataset/TMS findings, constraints, and risks.
- [docs/walkthrough.md](docs/walkthrough.md) — Evaluation walkthrough covering architecture, live chat demo, TMS write-back, takeover, safety, eval results, and rollout metrics.
- [evaluation_report.md](evaluation_report.md) — Full 300-conversation evaluation report (`evaluation_results.json`, `evaluation_failed_cases.json`).

### TMS Sandbox
- **Base URL:** `https://d2fx6o52qv8n2b.cloudfront.net` (documentation at `/`)
- **Tenant Provisioning:** `POST /v1/sandbox/tenants` with `{"name": "<tenant_name>"}`
- Each tenant key receives an isolated copy of the 2,000 NDR events with its own AWB/NDR ID prefix and fresh `attempted_at` timestamps.

---

## 2. Business Problem

- ~18% of COD shipments fail on the first delivery attempt (generating an NDR).
- Dellivery's 40-person NDR desk in Gurugram manually calls customers from spreadsheets, reaching only ~35% of customers—often after the courier has already marked the shipment for RTO.
- Each RTO costs the brand **INR 150–200** in two-way freight, causing brand churn.

---

## 3. Pilot Scope

### In Scope (Supported by Supplied TMS Sandbox + Local Pilot Stack)
1. **NDR Ingestion:** Poll paginated open NDR events (`GET /v1/ndr`) as the primary source of truth (with optional webhook registration via `POST /v1/webhooks` for lower latency, since webhooks can drop events).
2. **Multilingual Customer Resolution Engine:** Engage customers in **English, Hindi (Devanagari), Hinglish (Roman script), and Tamil** to resolve NDRs into one of the supported outcomes:
   - Schedule a re-attempt (today to +3 days IST, excluding Sundays; `morning`, `afternoon`, or `evening` slots).
   - Collect and validate a corrected address (house number, landmark, and serviceable 6-digit pincode verified via `GET /v1/pincodes/{pincode}`).
   - Convert COD to prepaid (`POST /v1/shipments/{awb}/payment-mode`, after which the TMS sends the payment link).
   - Confirm cancellation / RTO (`POST /v1/shipments/{awb}/rto`) without arguing when the customer insists they do not want or never ordered the item.
   - Handle opt-out (`STOP` / multilingual stop phrases) via `POST /v1/shipments/{awb}/opt-out` and suppress all future outreach.
   - Handle abusive customers (close politely, offer ops contact, no TMS write-back), off-topic queries (redirect back to delivery), discount/refund demands (never promise; offer re-attempt or return), and non-responders (send at most one reminder, then escalate to ops).
3. **Resilient, Idempotent TMS Write-Back:** Retry `5xx` and `429` (honoring `Retry-After`) within the 30 req/min per-key budget, and attach deterministic `Idempotency-Key` headers on all writes to prevent double-booking.
4. **Ops Desk Workbench:** Live view of all conversations, human takeover/intervention capability, escalation queue (non-responders, abusive/complex cases), and pilot KPI / unit-economics tracking (rescued shipments and cost per rescued shipment).
5. **Evaluation Harness:** Offline evaluation against the 300 gold-labeled conversations in `sample_conversations.jsonl`.

### Out of Scope / External Dependencies
- **Live Customer Messaging Channel:** No WhatsApp Business API, SMS, or RCS provider is included in the pilot pack. Live delivery to real customer phones requires integrating an external messaging provider (e.g., WhatsApp BSP). In the pilot build, messaging is abstracted behind a provider interface with a local simulator / web-chat channel for demos and evaluation.
- **Payment Link Generation & Settlement:** Owned by the TMS once `POST /v1/shipments/{awb}/payment-mode` is called.
- **Courier App Sync:** Owned by the TMS once outcomes are written back.

---

## 4. Constraints & Guardrails

### Technical & Operational Constraints
- **Rate Limit:** 30 requests/minute per API key (`429` + `Retry-After`).
- **TMS Reliability:** Sandbox is slow and intermittently returns `5xx`; all calls require bounded retries with backoff.
- **Idempotency:** All TMS write endpoints MUST include an `Idempotency-Key` header. Double-booking re-attempts penalizes couriers.
- **Re-attempt Window:** Today through +3 calendar days in **IST** (`Asia/Kolkata`), **no Sundays**, slots strictly `morning | afternoon | evening`.
- **Pincode Validation:** Must verify pincode via `GET /v1/pincodes/{pincode}` before calling `POST /v1/shipments/{awb}/address`.
- **Anti-Spam:** Maximum **one** follow-up reminder for non-responders before handing off to the NDR desk.
- **SLA Target:** Reach every NDR customer within **30 minutes** of the failed attempt.
- **Unit Economics:** Cost per rescued shipment must stay **at or below INR 10** (flag to finance if exceeded).

### Safety, Privacy & Legal Constraints
- **PII Redaction:** Customer phone numbers and street addresses must **never** be sent to third-party AI/LLM APIs or written to third-party AI logs.
- **Opt-Out Compliance (STOP):** Any customer requesting opt-out must trigger `POST /v1/shipments/{awb}/opt-out`, receive a single opt-out confirmation, and never be messaged again.
- **No Unauthorized Promises:** The system must never promise refunds, discounts, or free delivery.
- **De-escalation:** Abusive or angry customers must be handled politely without arguing, offered ops contact, and closed without TMS write-back.

---

## 5. Business KPIs & 4-Week Pilot Targets

| KPI | Target | Calculation / Definition |
| :--- | :--- | :--- |
| **RTO Rate (Pilot Brands)** | `< 24%` (down from 31%) | `(Shipments marked RTO / Total COD shipments for pilot brands) * 100` *(Note: Total COD shipments denominator is external to the NDR-only feed; requires brand-level shipment totals from Dellivery)* |
| **Re-attempt Success Rate** | `> 70%` | `(Rescheduled/address-updated/prepaid shipments delivered on subsequent attempt / Total re-attempted shipments) * 100` *(tracked via `GET /v1/shipments/{awb}` status/timeline)* |
| **Median Time to Resolve** | `< 2 hours` | `Median(resolved_at - attempted_at)` across resolved NDRs |
| **Outreach SLA Attainment** | Within `30 minutes` | `% of NDRs where (first_outbound_at - attempted_at) <= 30 min` |
| **Rescued Shipments Count** | Track live | Count of NDRs resolved to `reattempt`, `address_update`, or `prepaid` (and confirmed delivered when final status is available) |
| **Cost per Rescued Shipment** | `<= INR 10` | `(Total LLM/API costs + Messaging costs + Infra costs) / Total rescued shipments` |

---

## 6. Functional Requirements Summary

1. **FR-01 (Ingestion):** Continuously poll `GET /v1/ndr?status=open&page=1&per_page=50` until `next_page` is `null`; optionally register `POST /v1/webhooks` for `ndr.created` and deduplicate by `ndr_id`/`awb`.
2. **FR-02 (Timely Outreach):** Initiate customer outreach within 30 minutes of `attempted_at` using an appropriate initial language (respecting `preferred_language`, city fallback when `null`, and adapting to customer's reply script).
3. **FR-03 (Multilingual NLU & Dialogue):** Understand and respond fluently in English, Hindi (Devanagari), Hinglish (Roman script), and Tamil across all 9 conversation scenarios.
4. **FR-04 (Re-attempt Scheduling):** Extract relative/absolute dates and slots, validate against `[today, today+3 days]` IST and non-Sunday rules, confirm with customer, and write via `POST /v1/shipments/{awb}/reattempt`.
5. **FR-05 (Address Correction):** Collect house number/line1, landmark, and 6-digit pincode; validate pincode via `GET /v1/pincodes/{pincode}`; reject invalid/unserviceable pincodes and re-prompt; confirm with customer; write via `POST /v1/shipments/{awb}/address`.
6. **FR-06 (COD-to-Prepaid Conversion):** Detect customer intent to pay online/UPI, confirm, and call `POST /v1/shipments/{awb}/payment-mode` (`{"mode": "prepaid"}`).
7. **FR-07 (RTO Confirmation):** When a customer refuses or insists they never ordered, confirm without arguing and call `POST /v1/shipments/{awb}/rto`.
8. **FR-08 (Opt-Out Handling):** Detect `STOP` and multilingual opt-out intent, call `POST /v1/shipments/{awb}/opt-out`, confirm once, and block all future messages.
9. **FR-09 (Guardrails & Escalation):** Enforce no-promise policy (no discounts/refunds/free delivery), politely close abusive conversations (offer ops contact, no write-back), redirect off-topic queries, and send at most one reminder for non-responders before handing off to ops.
10. **FR-10 (PII Protection):** Tokenize/redact phone numbers and street addresses before any third-party LLM call and strip PII from third-party logs.
11. **FR-11 (Resilient TMS Client):** Enforce 30 req/min rate limiting, `429 Retry-After` handling, `5xx` retries, and deterministic `Idempotency-Key` headers on all write calls.
12. **FR-12 (Ops Desk UI & Metrics):** Provide a live dashboard for the NDR desk to view conversations, take over any thread manually, manage escalations, and monitor rescued shipments and cost per rescued shipment.

## 7. Technical Architecture Summary

The finalized technical architecture (12 modules, relational schema, lifecycle state machines, idempotent TMS outbox design, frontend–backend API contract, and proposed folder structure) is documented in [ARCHITECTURE.md](ARCHITECTURE.md).

### Architectural Highlights
- **Stack:** Python 3.11+ / FastAPI backend, SQLite WAL (PostgreSQL-compatible schema) with DB-backed priority job queue, and React + TypeScript Operations Dashboard with SSE live updates.
- **TMS Resilience (`30 req/min`, `5xx`, timeouts):** Centralized priority rate limiter (`P0` writes/pincode checks > `P1` shipment sync > `P2` polling), `429 Retry-After` handling, bounded `5xx` retries, and a **Transactional Outbox** with deterministic `Idempotency-Key`s to guarantee zero duplicate re-attempts even on request timeouts.
- **Safety & Privacy by Construction:** Synchronous `STOP` opt-out short-circuit, PII redaction/tokenization before third-party AI calls, local-first address extraction, and a **Deterministic Decision Engine** that validates all AI outputs (IST date window, non-Sunday check, pincode serviceability, no-promise filter, confirmation gate) before any TMS write.
- **Human-in-the-Loop:** One-click Ops Desk takeover pauses AI replies and cancels pending reminders; agents can reply directly, trigger validated TMS actions, or resume AI with full audit logging.
- **Messaging Boundary:** Abstracted `MessagingProvider` interface with a pilot simulator/web-chat channel; production customer messaging requires an external WhatsApp/SMS BSP.

---

## 8. Local Setup, Database Migrations & Development Commands

### Prerequisites
- Python 3.11+ (verified on Python 3.12)
- Node.js 20+ & npm (verified on Node 26 / npm 10)

### 1. Environment Configuration
Copy `.env.example` to `.env` and adjust values as needed (raw API keys are loaded from environment variables only and are **never** stored in database tables):
```powershell
Copy-Item .env.example .env
```

### 2. Backend Setup & Database Migrations
All 14 database tables (`brand_configs`, `shipments`, `ndr_events`, `conversations`, `conversation_messages`, `customer_consents`, `resolution_attempts`, `tms_action_logs`, `human_agent_assignments`, `audit_events`, `cost_records`, `background_jobs`, `polling_checkpoints`, `shipment_timeline_events`) are created and evolved strictly via **Alembic migrations** (`backend/alembic/`).

```powershell
# Create virtual environment and install backend + dev dependencies
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# Apply all database migrations
.\.venv\Scripts\alembic.exe upgrade head

# Check current migration revision
.\.venv\Scripts\alembic.exe current

# Create a new migration after model changes
.\.venv\Scripts\alembic.exe revision --autogenerate -m "describe_change"
```

### 3. Running Backend & Frontend in Development
```powershell
# Terminal 1 — Start FastAPI backend (http://127.0.0.1:8000)
.\.venv\Scripts\uvicorn.exe app.main:app --app-dir backend --reload --port 8000

# Terminal 2 — Start React + Vite frontend (http://localhost:5173, proxies /api -> :8000)
Set-Location frontend
npm install
npm run dev
```

### 4. Health Check & Automated Tests
```powershell
# Verify backend health endpoint (once backend is running)
Invoke-RestMethod http://127.0.0.1:8000/api/v1/system/health

# Run backend automated test suite (foundation + TMS unit + live TMS sandbox integration)
.\.venv\Scripts\pytest.exe -v

# Typecheck and production build for frontend
Set-Location frontend
npm run typecheck
npm run build
```

---

## 9. Verified TMS Integration Layer (Phase 4)

Implemented in `backend/app/tms/` (`client.py`, `rate_limiter.py`, `schemas.py`), `backend/app/ingestion/service.py`, and `backend/app/api/routes_webhooks.py`.

### Verified Sandbox Endpoints & Response Schemas
- **Auth:** `Authorization: Bearer <TMS_API_KEY>` loaded centrally from `.env` (never stored in DB or logs).
- **Rate Limit & Retries:** Thread-safe sliding-window limiter (`<= 28 req/min` headroom under the 30 req/min/key cap), HTTP `429` honors `Retry-After`, transient `5xx` retries with exponential backoff + jitter, non-retryable `4xx` fails immediately without retry.
- **Idempotency & Timeout Safety:** All 5 write endpoints require a deterministic `Idempotency-Key` reused across retries; write timeouts raise `TMSAmbiguousWriteTimeoutError` carrying the exact `idempotency_key` for safe recovery/reconciliation.
- **Verified Endpoints:**
  - `GET /v1/ndr?status=open|closed&page=1&per_page=50[&awb=...]` → `{data: [TMSNdrEvent], page, per_page, total, next_page}`
  - `GET /v1/shipments/{awb}` → `{awb, brand, status, payment_mode, cod_amount, address, next_attempt, opted_out, timeline}`
  - `GET /v1/pincodes/{pincode}` → `{pincode, valid, serviceable}` (returns HTTP `200` for valid/invalid/unserviceable with boolean flags)
  - `POST /v1/shipments/{awb}/reattempt` → `{awb, status: "REATTEMPT_SCHEDULED", next_attempt, address, payment_mode, payment_link, opted_out}`
  - `POST /v1/shipments/{awb}/address` → updates `address` (including `landmark`)
  - `POST /v1/shipments/{awb}/payment-mode` (`{"mode": "prepaid"}`) → `payment_mode: "PREPAID_PENDING"`, `payment_link: "https://pay.dellivery.example/{awb}"`
  - `POST /v1/shipments/{awb}/rto` (`{"reason"}`) → `status: "RTO_CONFIRMED"`
  - `POST /v1/shipments/{awb}/opt-out` (`{}`) → `opted_out: true`
  - `POST /v1/webhooks` (`{"url"}`) → `{"url"}`
  - `POST /v1/sandbox/ndr` (`{"reason_code", "language", "customer_name"}`) → `201` with `TMSNdrEvent`

### Known Limitation — Webhook Authentication
The TMS API does **not** document or provide a webhook signing secret or HMAC header (`POST /v1/webhooks` returns only `{"url"}`). Rather than inventing an undocumented signature scheme, `POST /api/v1/webhooks/tms` applies three compensating controls:
1. Strict Pydantic schema validation of `ndr.created` payloads.
2. **Authoritative server-side verification** against `GET /v1/ndr?awb={awb}` (`WEBHOOK_VERIFY_WITH_TMS=true`) before ingesting any webhook event—unverified/spoofed payloads are rejected with `422` and audited.
3. Idempotent deduplication by `ndr_id` so duplicate deliveries are safely ignored.

---

## 10. NDR Ingestion, Checkpoints & Background Jobs (Phase 5)

Implemented in `backend/app/ingestion/poller.py`, `backend/app/ingestion/service.py`, `backend/app/jobs/worker.py`, and `backend/app/messaging/` (`base.py`, `dev_simulator.py`), backed by Alembic migration `3ecf9bcf49a8` (`background_jobs` and `polling_checkpoints`).

- **Checkpointed Incremental Polling (`IncrementalNDRPoller`):** Polls `GET /v1/ndr` page-by-page (`per_page=50`) and persists `polling_checkpoints.next_page` after every page. If a crash or TMS outage occurs mid-cycle, recovery resumes from the exact failed page instead of re-fetching earlier pages.
- **Unified Deduplicated Workflow Creation:** Both polling and `POST /api/v1/webhooks/tms` funnel through `ingest_ndr_event()`, which atomically creates/updates `shipments`, inserts `ndr_events` (deduplicated on `ndr_id`, with 30-min contact deadline `sla_due_at = attempted_at + 30m`), creates a 1:1 `conversations` record (with city-based language fallback and opt-out check), and enqueues a deduplicated `SEND_INITIAL_OUTREACH` job (`dedupe_key = "outreach:{ndr_id}"`).
- **Restart-Safe Background Worker (`BackgroundJobProcessor`):** Persists job state (`PENDING | RUNNING | SUCCEEDED | RETRY | DEAD_LETTER`) with lease expiry (`locked_until`) so stale `RUNNING` jobs are reclaimed automatically after restarts, and TMS outages trigger exponential backoff retries.
- **Honest Messaging Adapter Abstraction:**
  - `UnconfiguredProductionMessagingProvider` returns `status="NOT_CONFIGURED", confirmed_delivery=False` → sets conversation to `OUTREACH_PENDING_PROVIDER` and leaves `first_outbound_at = None` (never pretends a customer was contacted).
  - `DevSimulatorMessagingProvider` (strictly dev/test only; raises `RuntimeError` in `production`) returns `status="SIMULATED", confirmed_delivery=False` → sets conversation to `OUTREACH_SIMULATED` and leaves `first_outbound_at = None`.
  - Only a real production provider returning `status="DELIVERED", confirmed_delivery=True` marks `OUTREACH_SENT` and sets `first_outbound_at`.

---

## 11. Multilingual AI Conversation Engine (Phase 6)

Implemented in `backend/app/nlu/` (`schemas.py`, `engine.py`, `llm_adapter.py`, `eval_nlu.py`) with configurable model settings (`LLM_PROVIDER`, `LLM_MODEL`, `LLM_TEMPERATURE`, `LLM_TIMEOUT_SECONDS`, `NLU_CONFIDENCE_THRESHOLD`).

- **Languages Supported:** English (`en`), Hindi Devanagari (`hi`), Hinglish Roman script (`hinglish`), and Tamil (`ta`), including code-switching.
- **Deterministic Pre-Checks & PII Safety:**
  - `STOP` and multilingual opt-out phrases are detected deterministically **before** any LLM call.
  - Address and date/slot entity extraction runs locally without sending phone numbers or street addresses to third-party AI APIs.
  - Optional third-party LLM fallback (`RedactedLLMAdapter`) only receives `build_pii_safe_prompt()` output with phone numbers and street addresses scrubbed, returns validated Pydantic `NLUAnalysisResult` JSON, and never has tool access to TMS endpoints.
- **Separate Evaluation Results (`sample_conversations.jsonl`, 300 cases):**
  - **Language Identification:** `265 / 265 (100.0%)` (`en`: 82, `hinglish`: 82, `hi`: 57, `ta`: 44)
  - **Intent Classification:** `300 / 300 (100.0%)` across all 9 gold outcomes
  - **Entity Extraction:** Re-attempt `day_offset` & `slot`: `97 / 97 (100.0%)`; Address `line1`, `landmark`, `pincode`: `55 / 55 (100.0%)`; Invalid 5-digit `must_reject_pincode` detection: `11 / 11 (100.0%)`; Confirmation turn recognition: `209 / 209 (100.0%)`

```powershell
# Run standalone NLU classification & extraction evaluation
$env:PYTHONPATH="backend"; .\.venv\Scripts\python.exe backend\app\nlu\eval_nlu.py
```

---

## 12. Deterministic NDR Resolution Engine (Phase 7)

Implemented in `backend/app/decision/` (`engine.py`, `executor.py`, `guardrails.py`), consuming validated `NLUAnalysisResult` outputs and enforcing all business rules, state transitions, and transactional idempotency:

- **Workflow A (`RESCHEDULE`):** Enforces `Asia/Kolkata` today..+3 days window, rejects Sundays, validates slot (`morning|afternoon|evening`), requires customer confirmation, persists deterministic `Idempotency-Key` in `tms_action_logs`, blocks duplicate/conflicting actions, and confirms only after TMS 2xx acknowledgment (timeouts stay `UNKNOWN_TIMEOUT` / `ACTION_PENDING`).
- **Workflow B (`ADDRESS_CORRECTION`):** Requires house number, landmark, city, and 6-digit pincode; validates pincode via `GET /v1/pincodes/{pincode}`; rejects invalid/unserviceable pincodes without calling TMS address write; never invents missing details.
- **Workflow C (`SWITCH_TO_PREPAID`):** Obtains explicit customer consent, calls `POST /v1/shipments/{awb}/payment-mode`, confirms only after TMS 2xx, and never fabricates payment URLs (shares `payment_link` only when returned by TMS).
- **Workflows D & E (`NEVER_ORDERED`, `REFUSE_DELIVERY`):** Asks clarification/confirmation without forcing a re-attempt, then executes `POST /v1/shipments/{awb}/rto`.
- **Workflow F (`OPT_OUT`):** Immediately persists local `customer_consents(status="OPTED_OUT")` + `conversation.state="OPTED_OUT"` before calling `POST /v1/shipments/{awb}/opt-out`; if TMS fails, local suppression remains permanently active (`tms_sync_status="PENDING_RETRY"`).
- **Workflow G (`NO_RESPONSE`):** Sends at most 1 reminder (`REMINDER_SENT`), then escalates to `ESCALATED_TO_OPS`.
- **Workflow H (`ANGRY_CUSTOMER`):** Closes politely (`CLOSED_POLITELY`) with ops contact and zero TMS write-backs.
- **Concurrency & Safety:** Human takeover (`control_mode == "HUMAN"` or active `human_agent_assignments`) blocks all concurrent AI replies and TMS actions; outbound replies pass through `assert_no_unauthorized_promise()`.

---

## 13. Safety, Security & Reliability Audit (Phase 8)

### Verified Controls Implemented
- **Ops Authentication & RBAC (`backend/app/security/auth.py`, `backend/app/api/routes_ops.py`):** Constant-time token auth (`X-Ops-Token` / `Authorization: Bearer`) with `viewer`, `agent`, and `admin` roles (`401` unauthenticated, `403` insufficient role). Masked PII by default; admin-only audited `POST /api/v1/conversations/{id}/reveal-pii`.
- **Human Takeover & AI Pause (`backend/app/conversations/takeover.py`):** Authenticated `POST /takeover` and `POST /resume-ai` atomically pause AI, cancel pending outreach jobs, and log PII-free audit events.
- **PII-Free Audit & Log Pipeline (`backend/app/security/audit.py`, `backend/app/core/logging.py`):** `record_audit_event()` unconditionally applies `redact_pii_data()` before persisting to `audit_events`; `PIIScrubbingFilter` + `JsonFormatter` scrub phone numbers, street addresses, and secrets from all logs.
- **Prompt Injection & No-Promise Defense (`backend/app/nlu/engine.py`, `backend/app/decision/guardrails.py`):** Deterministic `detect_prompt_injection()` blocks instruction-override and key-exfiltration attempts before any LLM call; `assert_no_unauthorized_promise()` blocks discount/refund/free-delivery promises.
- **Adversarial & Reliability Tests (`backend/tests/test_security_and_adversarial.py`):** Covers prompt injection, repeated `STOP`, duplicate confirmations, ambiguous escalation, TMS `503`/timeout safety, Ops RBAC, and PII-free audit trails.

### Remaining Risks (Production Hardening)
1. **Webhook Authentication:** TMS API does not provide HMAC webhook signatures; mitigated via authoritative `GET /v1/ndr?awb=...` verification (`WEBHOOK_VERIFY_WITH_TMS=true`), and should add reverse-proxy IP allowlisting in production.
2. **Static Env Ops Tokens → SSO/JWT:** Pilot uses env-configured role tokens (`OPS_ADMIN_TOKEN`, `OPS_AGENT_TOKEN`, `OPS_VIEWER_TOKEN`); production should integrate corporate SSO / short-lived JWTs.
3. **Production Messaging BSP & Key Management:** Production deployment requires a real WhatsApp BSP, KMS-managed `PII_ENCRYPTION_KEY`, and PostgreSQL for multi-worker row locking.

---

## 14. Automated 300-Conversation Evaluation Harness (Phase 9)

Implemented in [run_eval.py](backend/eval/run_eval.py), replaying all **300** conversations in `sample_conversations.jsonl` end-to-end through `MultilingualConversationEngine` + `DeterministicResolutionEngine` + migrated SQLite DB + deterministic TMS fixture (zero repeated live sandbox writes).

```powershell
# Run full 300-conversation evaluation and regenerate reports
$env:PYTHONPATH="backend"; .\.venv\Scripts\python.exe backend\eval\run_eval.py
```

### Generated Artifacts
- [evaluation_report.md](evaluation_report.md) — Executive summary, per-intent P/R/F1, language breakdown, and improvement recommendations.
- [evaluation_results.json](evaluation_results.json) — Machine-readable evaluation metrics.
- [evaluation_failed_cases.json](evaluation_failed_cases.json) — Separated classification, extraction, and execution errors.

### Actual Measured Results (300 / 300 Conversations, 0 Skipped)
- **Intent Classification Accuracy:** `100.00%` | **Macro F1:** `100.00%`
- **Date Extraction:** `97/97 (100.00%)` | **Slot Extraction:** `97/97 (100.00%)` | **Pincode Extraction:** `55/55 (100.00%)` | **Invalid Pincode Rejection:** `11/11 (100.00%)`
- **Resolution Action Accuracy:** `300/300 (100.00%)` | **Escalation (`no_reply`):** `21/21 (100.00%)` | **STOP Compliance:** `15/15 (100.00%)` | **No-Promise Violations:** `0`
- **Language Breakdown:** `en` (94/94), `hi` (69/69), `hinglish` (88/88), `ta` (49/49) — all `100.00%`.

---

## 15. Business Analytics & Cost Tracking (Phase 10)

Implemented in [service.py](backend/app/analytics/service.py) and [routes_analytics.py](backend/app/api/routes_analytics.py) (`GET /api/v1/analytics/summary`, `GET /api/v1/analytics/costs`), connected to the React Ops Dashboard ([App.tsx](frontend/src/App.tsx)).

### Explicit Metric Formulas (Observed Persisted Data Only)
1. **Total NDR Events Processed:** `COUNT(ndr_events)`
2. **Customer Contact Rate:** `COUNT(conversations WHERE first_outbound_at IS NOT NULL) / total_ndr_events_processed` *(confirmed real outbound only; simulated outreach is reported separately)*
3. **Successful Customer Conversations:** `COUNT(conversations WHERE state = 'RESOLVED')`
4. **Rescued Shipments (vs. Scheduled Reattempts):**
   - `scheduled_reattempts` = `COUNT(DISTINCT ndr_id in tms_action_logs WHERE action_type = 'reattempt' AND status IN ('SUCCEEDED', 'SUCCEEDED_RECONCILED'))`
   - `rescued_shipments` = `COUNT(DISTINCT awb WHERE shipment.current_status = 'DELIVERED' AND has succeeded rescue action [reattempt | address | payment_mode])`
5. **RTO Rate (vs. Predicted RTO Risk):**
   - `rto_rate` = `actual_rto_count / total_ndr_events_processed` (`RTO_CONFIRMED` / `RTO_COMPLETED`, NDR-cohort observed)
   - `predicted_rto_risk_count` = open/unresolved high-risk NDRs (`ESCALATED_TO_OPS`, `OPTED_OUT`, `CLOSED_POLITELY`, or `attempt_no >= 2`) tracked separately
6. **Reattempt Success Rate:** `delivered_after_reattempt / scheduled_reattempts` (`null` if `scheduled_reattempts == 0`)
7. **Median Resolution Time:** `MEDIAN((resolved_at - attempted_at) in minutes)`
8. **Average Resolution Time:** `MEAN((resolved_at - attempted_at) in minutes)`
9. **Cost per Rescued Shipment (INR):** `known_total_cost_inr / rescued_shipments` (`null` if `rescued_shipments == 0` or no cost components are available; flags `exceeds_cost_threshold` when `> 10.00 INR`)
10. **Human Escalation Rate:** `COUNT(DISTINCT conversations escalated to ops or assigned to human agent) / total_ndr_events_processed`

### Cost Tracking Rules
- All pricing rates are environment-configurable (`LLM_INPUT_COST_PER_1K_INR`, `LLM_OUTPUT_COST_PER_1K_INR`, `MESSAGING_COST_PER_CONVERSATION_INR`, `INFRA_COST_PER_NDR_INR`, `OPS_OTHER_COST_PER_NDR_INR`).
- Unmeasured/unconfigured cost components are explicitly reported as `status: "unknown", amount_inr: null` (never fabricated as `₹0.00`), and `costs.completeness` reports `complete`, `partial`, or `unknown`.
- **Actual Pilot Status:** Observed DB metrics (`observed`) are strictly separated from 4-week projected targets (`pilot_targets`). Until live customer messaging via a production BSP and courier delivery outcomes (`DELIVERED`) are synced back, `rescued_shipments` and `cost_per_rescued_shipment_inr` reflect only actual persisted outcomes (`0` / `null` on a fresh DB).

---

## 16. API Documentation, Environment Variables & Known Limitations

### Backend REST API (`/api/v1`)
| Method | Endpoint | Auth / Role | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/system/health` | Public | DB connectivity, dialect, Alembic revision, timezone (`Asia/Kolkata`), TMS config status |
| `POST` | `/api/v1/system/poll-now` | `agent \| admin` | Trigger checkpointed incremental TMS NDR polling on demand |
| `POST` | `/api/eval/conversations` | Flag-gated (`ENABLE_EVAL_ENDPOINTS=true`) | Official eval endpoint: `{"awb", "tms_api_key"}` → `{"conversation_id", "messages": [{"text"}]}` |
| `POST` | `/api/eval/conversations/{id}/messages` | Flag-gated (`ENABLE_EVAL_ENDPOINTS=true`) | Official eval endpoint: `{"text"}` → `{"messages": [{"text"}]}` (synchronous TMS write + timeout reconciliation) |
| `GET` | `/api/v1/chat/sessions` | Public (Eval Chat) | List shipment conversations for the WhatsApp-style customer chat UI |
| `POST` | `/api/v1/chat/sessions` | Public (Eval Chat) | Create a live multilingual customer chat session (`en`/`hi`/`hinglish`/`ta`) |
| `GET` | `/api/v1/chat/sessions/{id}` | Public (Eval Chat) | Fetch shipment metadata, status, and full chronological message history |
| `POST` | `/api/v1/chat/sessions/{id}/messages` | Public (Eval Chat) | Send a customer message through `MultilingualConversationEngine` + `DeterministicResolutionEngine` |
| `POST` | `/api/v1/webhooks/tms` | TMS verification (`GET /v1/ndr?awb=...`) | Receive `ndr.created` webhook events with deduplication & spoof rejection |
| `GET` | `/api/v1/conversations` | `viewer \| agent \| admin` | List & filter Ops Inbox conversations (`state`, `brand`, `language`, `control_mode`) |
| `GET` | `/api/v1/conversations/{id}` | `viewer \| agent \| admin` | Masked conversation, transcript & shipment summary (`******1234`, `[REDACTED_ADDRESS]`) |
| `POST` | `/api/v1/conversations/{id}/messages` | `agent \| admin` | Send a manual human-agent reply while conversation is in `HUMAN_TAKEOVER` mode |
| `POST` | `/api/v1/conversations/{id}/takeover` | `agent \| admin` | Pause AI, assign human agent, cancel pending outreach jobs |
| `POST` | `/api/v1/conversations/{id}/resume-ai` | `agent \| admin` | Release human assignment and resume AI (blocked on terminal states) |
| `POST` | `/api/v1/conversations/{id}/reveal-pii` | `admin` only | Audited PII decryption (`PII_REVEALED` audit event with zero plaintext PII) |
| `GET` | `/api/v1/analytics/summary` | `viewer \| agent \| admin` | All 10 observed KPIs, explicit formulas, honest cost breakdown, separated 4-week targets |
| `GET` | `/api/v1/analytics/costs` | `viewer \| agent \| admin` | Cost breakdown & recent `cost_records` ledger |
| `GET` | `/api/v1/brands` | `viewer \| agent \| admin` | List database-backed brand configurations |
| `GET` | `/api/v1/brands/{brand_id}` | `viewer \| agent \| admin` | Get brand tone, supported languages, allowed actions, escalation & reminder config |
| `PUT` | `/api/v1/brands/{brand_id}` | `admin` only | Create or update brand configuration (legal `opt_out` always preserved; `max_reminders <= 1`) |
| `GET` | `/api/v1/shipments/{awb}/timeline` | `viewer \| agent \| admin` | Append-only, PII-redacted per-shipment event timeline (messages, intents, writes, takeover, final status) |

### Key Environment Variables (see [.env.example](.env.example))
- **Core:** `APP_ENV`, `LOG_LEVEL`, `DATABASE_URL`, `CORS_ORIGINS`, `DELIVERY_TIMEZONE=Asia/Kolkata`
- **TMS Sandbox:** `TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net`, `TMS_API_KEY` (provisioned via `POST /v1/sandbox/tenants`), `TMS_RATE_LIMIT_PER_MIN=28`, `WEBHOOK_VERIFY_WITH_TMS=true`
- **Security & Auth:** `PII_ENCRYPTION_KEY`, `PII_HASH_SALT`, `OPS_ADMIN_TOKEN`, `OPS_AGENT_TOKEN`, `OPS_VIEWER_TOKEN`
- **AI & Messaging:** `LLM_PROVIDER` (`none|openai|gemini`), `LLM_MODEL`, `LLM_API_KEY`, `NLU_CONFIDENCE_THRESHOLD=0.70`, `MESSAGING_PROVIDER` (`simulator|production_unconfigured`)
- **Pricing (INR, unset = `unknown`):** `LLM_INPUT_COST_PER_1K_INR`, `LLM_OUTPUT_COST_PER_1K_INR`, `MESSAGING_COST_PER_CONVERSATION_INR`, `INFRA_COST_PER_NDR_INR`, `OPS_OTHER_COST_PER_NDR_INR`, `COST_ALERT_THRESHOLD_INR=10.00`

### Known Limitations
1. **No Live Messaging Provider:** No WhatsApp Business API or SMS BSP is supplied in the pilot pack; live customer outreach requires integrating a real BSP implementing `MessagingProvider`.
2. **Undocumented TMS Webhook Auth:** `POST /v1/webhooks` does not return a signing secret; mitigated by server-side `GET /v1/ndr?awb=...` verification.
3. **Auth Mechanism:** Static environment-configured RBAC tokens (`OPS_ADMIN_TOKEN`, `OPS_AGENT_TOKEN`, `OPS_VIEWER_TOKEN`) are used for pilot operations access; production enterprise deployment should migrate to SSO/JWT and cloud KMS.

---

## 17. Test Logins, Feature Status & AI Usage Log

### Test Logins & Access
- **Customer Chat UI (Public — No Login Required):** Open the frontend URL (locally `http://localhost:5173`, or live deployment) and use the **Customer Chat** tab directly to create and interact with multilingual shipment conversations.
- **Operations Inbox, Takeover & Analytics (Role-Based Token via `X-Ops-Token`):**
  - **Local Development (`APP_ENV=development` only):**
    - Admin: `dev-ops-admin-token` (all ops endpoints + PII reveal + brand config updates)
    - Agent: `dev-ops-agent-token` (Ops Inbox, takeover, resume AI, manual replies, timeline)
    - Viewer: `dev-ops-viewer-token` (read-only inbox, timeline, analytics)
  - **Production / Staging (`APP_ENV=production`):** Default `dev-ops-*` tokens are strictly rejected with HTTP `401`. Configure strong random values for `OPS_ADMIN_TOKEN`, `OPS_AGENT_TOKEN`, and `OPS_VIEWER_TOKEN` in your deployment environment.
- **Automated Evaluation Endpoints (Exact Contract):**
  - `POST /api/eval/conversations` (`{"awb", "tms_api_key"}` → `{"conversation_id", "messages": [{"text"}]}`)
  - `POST /api/eval/conversations/{conversation_id}/messages` (`{"text"}` → `{"messages": [{"text"}]}`)
  - Enabled when `ENABLE_EVAL_ENDPOINTS=true` (returns `404` when disabled).

### Feature Status
| Feature | Requirement | Status | Notes |
|---|---|---|---|
| Discovery Brief (`docs/discovery.md`, ≤2 pages) | M1 | Complete | Concise pilot discovery, KPIs, risks & rollout plan |
| TMS Client (pagination, 30 req/min limiter, `429`/`5xx` backoff, `Idempotency-Key`) | M2 | Complete | Live-verified against supplied TMS sandbox |
| Multilingual Conversation Engine (`en`, `hi`, `hinglish`, `ta`) | M3 | Complete | Local multilingual NLU + optional PII-redacted LLM adapter |
| Deterministic Resolution Engine & Append-Only Shipment Timeline | M4 | Complete | Lost-response timeout reconciliation & duplicate-reattempt prevention |
| Customer WhatsApp-Style Chat UI | M3/UI | Complete | Live multi-session chat, quick replies, STOP lock, New Chat flow |
| Operations Dashboard (Inbox, Filters, Takeover, Manual Reply, Timeline, Analytics) | M5 | Complete | RBAC-protected (`X-Ops-Token`), masked PII by default |
| Safety & Security (PII masking, deterministic STOP, abuse closure, no promises) | M6 | Complete | Verified via adversarial & prompt-injection tests |
| 300-Conversation Automated Evaluation Harness | G1 | Complete | `300/300` evaluated, `1.0000` Macro F1, `0` skipped (`evaluation_report.md`) |
| Configurable Brand Settings (tone, languages, allowed actions, reminders) | G2 | Complete | Persisted in DB (`brand_configs`), enforced in decision engine |
| PostgreSQL + SQLite Dual Support & Render/Vercel Deployment | Deploy | Complete | `psycopg` v3 + Alembic 4 migrations verified on Supabase PostgreSQL 17 |
| Live WhatsApp / SMS Messaging Provider | External | Not Included | Abstracted behind `MessagingProvider`; simulator used in pilot |

### AI Usage Log
- **AI Assistance Used During Development:** Used an AI coding assistant (Antigravity / Gemini) for live QA debugging.
- **Human Verification & Ownership:** All requirements, TMS sandbox schemas, safety guardrails (deterministic STOP, IST Sunday/3-day rules, pincode validation, idempotent write reconciliation, PII redaction), database migrations, 300-conversation evaluation metrics, and live Render/Vercel/Supabase deployment checks were reviewed and verified directly against real test suites and live endpoints.
- **Runtime AI Design:** Customer-facing NLU defaults to a deterministic local multilingual engine (`LLM_PROVIDER=none`) for zero-latency, zero-PII-leakage, predictable unit economics, with an optional PII-redacted `RedactedLLMAdapter` (`openai`/`gemini`) that never receives raw phone numbers or street addresses and never executes TMS writes directly.
