# Dellivery NDR Rescue Pilot — Complete Technical Architecture

> **Status:** Final Evaluation Ready (Pilot Scope) — 14 Alembic-managed tables (`2dd01c105893 (head)`), 65 automated tests, 300-case evaluation (`evaluation_report.md`), `docs/discovery.md`, and `docs/walkthrough.md` complete. Dual SQLite/PostgreSQL support verified on Supabase PostgreSQL 17. External production dependencies (WhatsApp BSP, SSO/JWT, KMS) explicitly documented.

---

## 1. Architectural Overview

The Dellivery NDR Rescue Pilot is designed as a modular monolith with an embedded async worker (cleanly separable into services for production). It sits between the **Dellivery TMS API**, an **abstracted Customer Messaging Layer**, a **PII-safe Multilingual AI Intent Extractor**, a **Deterministic Decision Engine**, and the **Operations Dashboard**.

### System Architecture Diagram

```mermaid
flowchart TB
    subgraph External["External Systems"]
        TMS["Dellivery TMS API\n(30 req/min, 5xx flaky, Idempotency-Key)"]
        LLM["LLM Provider API\n(Zero-PII Boundary)"]
        MSG_EXT["External Messaging BSP\n(Out of Pilot Pack: WhatsApp/SMS)"]
    end

    subgraph Ingestion["Ingestion & Scheduling"]
        POLLER["2. NDR Ingestion Service\n(Poller + Webhook Receiver)"]
        JOBS["3. Background Job Processor\n(Priority Queue, Reminders, Retries)"]
    end

    subgraph Core["Conversation & Resolution Core"]
        CONV["4. Conversation Management Service\n(Lifecycle, Threads, Turn History)"]
        OPT["8. Consent & Opt-Out Management\n(Global Phone & AWB Suppression)"]
        PII["PII Redaction & Tokenization Boundary"]
        NLU["5. Multilingual AI Intent Extraction\n(en / hi / hinglish / ta)"]
        DEC["6. Deterministic Decision Engine\n(IST Dates, Sundays, Pincodes, Guardrails)"]
        EXEC["7. Resolution & TMS Action Executor\n(Transactional Outbox + Idempotency)"]
        TAKE["9. Human Agent Takeover\n(AI Pause / Resume + Manual Override)"]
    end

    subgraph Gateway["TMS Gateway & Messaging Adapter"]
        TMS_SVC["1. TMS Integration Service\n(30 rpm Limiter, 429/5xx Retry, Cache)"]
        MSG_ADP["Messaging Provider Adapter\n(Pilot: Local Simulator / Web Chat)"]
    end

    subgraph Data["Persistence & Observability"]
        DB[("Relational DB\nSQLite WAL (Pilot) / PostgreSQL (Prod)")]
        AUDIT["Audit & Observability Log\n(PII-Redacted Structured Events)"]
        COST["12. Analytics & Cost Tracking\n(KPIs, Token & Msg Cost Ledger)"]
    end

    subgraph Surfaces["User & Testing Surfaces"]
        UI["10. Operations Dashboard\n(React SPA + SSE Live Updates)"]
        EVAL["11. Evaluation Harness\n(300 Gold Conversations Runner)"]
    end

    TMS <-->|"GET /v1/ndr, /shipments, /pincodes\nPOST /reattempt, /address, /payment-mode, /rto, /opt-out"| TMS_SVC
    TMS -->|"POST webhook (ndr.created)"| POLLER
    TMS_SVC <--> POLLER
    TMS_SVC <--> EXEC
    TMS_SVC <--> DEC

    POLLER --> DB
    JOBS <--> DB
    JOBS --> POLLER
    JOBS --> EXEC
    JOBS --> CONV

    MSG_EXT -.->|"Prod Integration"| MSG_ADP
    MSG_ADP <--> CONV
    CONV <--> OPT
    CONV --> PII
    PII --> NLU
    NLU <--> LLM
    NLU --> DEC
    DEC --> CONV
    DEC --> EXEC
    TAKE <--> CONV
    TAKE --> EXEC

    CONV --> DB
    OPT --> DB
    EXEC --> DB
    CONV --> AUDIT
    EXEC --> AUDIT
    NLU --> COST
    MSG_ADP --> COST
    COST --> DB

    UI <-->|"REST API + SSE"| CONV
    UI <-->|"Takeover / Manual Actions"| TAKE
    UI <-->|"KPIs & Cost"| COST
    EVAL -->|"Drives Simulated Turns"| CONV
```

---

## 2. Module Responsibilities (12 Core Modules)

### 1. TMS Integration Service (`tms_client`)
- **Single egress point** for all calls to `https://d2fx6o52qv8n2b.cloudfront.net`.
- Enforces the **30 requests/minute/key** ceiling using a centralized token-bucket/sliding-window rate limiter with **priority lanes**:
  - **Lane P0 (Highest):** Customer-facing pincode checks (`GET /v1/pincodes/{pincode}`) and resolution write-backs (`POST /v1/shipments/{awb}/*`).
  - **Lane P1 (Medium):** Shipment status/timeline reconciliation (`GET /v1/shipments/{awb}`).
  - **Lane P2 (Lowest):** Background NDR feed polling (`GET /v1/ndr`).
- Handles `429 Too Many Requests` by honoring `Retry-After` and pausing lower-priority lanes first.
- Retries transient `5xx` responses and network timeouts with bounded exponential backoff + jitter.
- Caches `GET /v1/pincodes/{pincode}` results locally (TTL 24h) to conserve the 30 rpm budget.
- Attaches `Authorization: Bearer <key>` on every call and requires an explicit `Idempotency-Key` on every `POST /v1/shipments/{awb}/*` write call.

### 2. NDR Ingestion Service (`ingestion`)
- **Primary path (Polling):** Polls `GET /v1/ndr?status=open&page=1&per_page=50` iterating pages until `next_page` is `null`.
- **Secondary path (Webhook):** Exposes `POST /api/v1/webhooks/tms` (registered via `POST /v1/webhooks`) for `ndr.created` events to lower outreach latency.
- **Deduplication:** Normalizes incoming payloads and performs an idempotent upsert keyed by `ndr_id` (and tracks `awb` + `attempt_no`). Duplicate events from overlapping polls and webhooks are safely ignored without spawning duplicate conversations or messages.
- Computes SLA deadline (`attempted_at + 30 minutes`) and enqueues an initial outreach job in the Background Job Processor.

### 3. Background Job Processor (`jobs`)
- Durable, DB-backed job queue supporting scheduled execution, leasing/locking (`locked_until`), retries, and dead-lettering (`FAILED_NEEDS_OPS`).
- Job types:
  - `POLL_NDR_FEED` (periodic, e.g., every 60–120s, yielding to P0 traffic)
  - `SEND_INITIAL_OUTREACH` (SLA-prioritized by earliest `attempted_at`)
  - `SEND_REMINDER` (scheduled once per non-responder; strictly max 1 reminder)
  - `ESCALATE_NO_REPLY` (hands conversation to Ops Desk after reminder timeout)
  - `EXECUTE_TMS_ACTION` (dispatches transactional outbox writes with idempotency)
  - `RECONCILE_SHIPMENT_STATUS` (periodic `GET /v1/shipments/{awb}` for KPI outcome tracking)

### 4. Conversation Management Service (`conversations`)
- Owns conversation state transitions, message history, language preference tracking, and turn sequencing.
- Enforces **optimistic concurrency / per-conversation locking** so concurrent inbound messages or human-agent actions cannot interleave state transitions.
- Selects initial outreach language: uses `customer.preferred_language` if present (`en`, `hi`, `ta`); if `null` (30.65% of NDRs), applies city-based fallback (`Chennai/Coimbatore -> ta`, `Bengaluru/Hyderabad/Pune -> en`, `Delhi/Mumbai/Jaipur/Lucknow/Patna -> hi`) and dynamically switches to the customer's detected script/language (`en`, `hi`, `hinglish`, `ta`) upon first reply.
- Interfaces with the `MessagingProvider` abstraction (pilot: local simulator/web-chat; prod: WhatsApp BSP).

### 5. Multilingual AI Intent Extraction (`nlu`)
- Extracts structured intent and slots from customer utterances in **English, Hindi (Devanagari), Hinglish (Roman script), and Tamil**.
- Operates strictly behind the **PII Redaction & Tokenization Boundary**: phone numbers and stored addresses are never sent to external LLM APIs.
- Outputs a strict Pydantic-validated JSON schema:
  - `detected_language`: `en | hi | hinglish | ta`
  - `intent`: `reattempt | address_update | prepaid | rto | opt_out | abusive | discount_or_refund | off_topic | confirm_yes | confirm_no | unclear`
  - `slots`: `{day_offset?, requested_date?, slot?, address_line1?, landmark?, pincode?, rto_reason?}`
  - `confidence`: `0.0..1.0`
  - `suggested_reply`: localized draft response (subject to guardrail verification)
- Records prompt/completion token usage and latency to the Analytics & Cost Tracking module.

### 6. Deterministic Decision Engine (`decision_engine`)
- **Single source of truth for business rules, safety guardrails, and state transitions.** AI output is treated as an untrusted proposal and validated here before any reply is sent or any TMS action is enqueued:
  1. **Opt-Out Short-Circuit (Deterministic Regex + AI):** Checks case-insensitive `STOP` and multilingual stop phrases (`stop bhejna band karo`, etc.) *before* LLM invocation. Immediately triggers `opt_out`.
  2. **No-Promise Guardrail:** Scans outbound responses against forbidden promise patterns (discounts, refunds, cashback, free delivery, % off) across all 4 languages; replaces with policy-compliant template if violated.
  3. **IST Date & Sunday Validator:** Converts `day_offset` / `requested_date` to `Asia/Kolkata` (IST). Enforces `today <= date <= today + 3 days` and `weekday != Sunday`. Rejects invalid dates and prompts for a valid slot.
  4. **Address & Pincode Validator:** Verifies `line1` (house/flat number present), `landmark`, and 6-digit numeric `pincode`. Calls `GET /v1/pincodes/{pincode}` via TMS Integration Service. Rejects malformed (e.g., 5-digit `40002`) or unserviceable pincodes and re-prompts.
  5. **Confirmation Gate:** For all 4 TMS mutation intents (`reattempt`, `address_update`, `prepaid`, `rto`), requires an explicit customer confirmation turn (`AWAITING_CONFIRMATION -> confirm_yes`) before creating a TMS action.
  6. **Abuse & Off-Topic Policies:** `abusive` -> polite close + ops contact + **zero TMS write-back** + escalate flag. `off_topic` -> redirect back to delivery. `discount_or_refund` -> refuse promise + offer re-attempt or return.

### 7. Resolution and TMS Action Executor (`executor`)
- Implements the **Transactional Outbox Pattern** for all TMS write operations (`reattempt`, `address`, `payment-mode`, `rto`, `opt-out`).
- Computes a deterministic `Idempotency-Key` before the first HTTP attempt and persists it in `tms_actions`.
- Guarantees **at-most-once logical execution** per `(ndr_id, action_type)` even across crashes, `5xx` errors, and read timeouts.
- Updates shipment and conversation status upon confirmed TMS success, or escalates to `FAILED_NEEDS_OPS` if retries exhaust.

### 8. Customer Consent and Opt-Out Management (`consent`)
- Maintains a local suppression table (`opt_outs`) keyed by **hashed phone number** (`phone_hash`) and `awb`.
- Checked synchronously before *every* outbound message (initial outreach, reminder, AI reply, and manual ops reply—with explicit compliance lock).
- On opt-out trigger: records suppression locally immediately, sends exactly **one** opt-out confirmation message, and enqueues `POST /v1/shipments/{awb}/opt-out` with `Idempotency-Key`.

### 9. Human Agent Takeover (`takeover`)
- Allows Ops Desk agents to claim/take over any active or escalated conversation.
- Sets `conversation.control_mode = HUMAN`, immediately pausing automated AI replies and cancelling pending reminder jobs for that thread.
- Allows agents to send direct replies (subject to opt-out suppression and no-promise lint warnings), trigger validated TMS actions from the UI, or explicitly hand control back (`control_mode = AI`) with an audit note.

### 10. Operations Dashboard (`ops_dashboard`)
- Web UI for Gurugram NDR Desk agents and Ops leadership (Ritu & Fatima):
  - **Live Conversation Inbox:** Filterable by status (`OPEN`, `AWAITING_CONFIRMATION`, `ESCALATED_TO_OPS`, `HUMAN_TAKEOVER`, `RESOLVED`, `OPTED_OUT`), language, brand, reason code, and SLA breach risk.
  - **Thread Detail & Takeover Pane:** Full transcript, masked phone/address reveal (audited), shipment timeline, extracted slots, "Take Over / Resume AI" button, manual composer, and validated manual TMS action forms.
  - **KPI & Unit Economics View:** Live rescued count, resolution breakdown, median time to resolve, SLA attainment, and INR cost per rescued shipment (with alert if `> INR 10`).
  - **Demo Simulator Panel (Pilot-only):** Allows simulating inbound customer chat messages since no external WhatsApp BSP is provided.

### 11. Evaluation Harness (`eval_harness`)
- CLI/batch runner executing all 300 gold-labeled cases in `sample_conversations.jsonl` against the live Conversation Management + NLU + Decision Engine pipeline (with mocked or sandbox TMS pincode checks).
- Measures:
  - Action accuracy across all 9 gold actions
  - Slot extraction accuracy (`day_offset`, `slot`, `line1`, `landmark`, `pincode`)
  - Invalid pincode rejection rate (11/11 `must_reject_pincode` cases)
  - Guardrail compliance (0% PII leakage to LLM, 0% unauthorized promises, 100% opt-out suppression, 0% TMS write-back on `close_politely`)
  - Simulated token & INR cost per rescued conversation

### 12. Analytics and Cost Tracking (`analytics`)
- Tracks per-conversation and aggregate operational metrics:
  - Rescued shipments (`reattempt`, `address_update`, `prepaid`)
  - Confirmed deliveries (via `GET /v1/shipments/{awb}` reconciliation)
  - Median time to resolve (`resolved_at - attempted_at`) and 30-min outreach SLA rate
  - **Cost Ledger:** Records exact LLM token costs (converted to INR), configurable messaging cost per conversation (INR), and amortized infra cost -> computes live `cost_per_rescued_shipment_inr` and flags if `> 10.00 INR`.

---

## 3. Database Schema & Relationships

### Entity-Relationship Diagram

```mermaid
erDiagram
    SHIPMENTS ||--o{ NDR_EVENTS : "has"
    NDR_EVENTS ||--o| CONVERSATIONS : "initiates"
    CONVERSATIONS ||--o{ CONVERSATION_MESSAGES : "contains"
    CONVERSATIONS ||--o{ RESOLUTION_ATTEMPTS : "proposes"
    NDR_EVENTS ||--o{ RESOLUTION_ATTEMPTS : "targets"
    CONVERSATIONS ||--o{ TMS_ACTION_LOGS : "triggers"
    NDR_EVENTS ||--o{ TMS_ACTION_LOGS : "targets"
    SHIPMENTS ||--o{ TMS_ACTION_LOGS : "mutates"
    CONVERSATIONS ||--o{ HUMAN_AGENT_ASSIGNMENTS : "assigned_to"
    CONVERSATIONS ||--o{ COST_RECORDS : "incurs"
    BRAND_CONFIGS ||--o{ NDR_EVENTS : "configures"
    SHIPMENTS ||--o{ SHIPMENT_TIMELINE_EVENTS : "records"

    BRAND_CONFIGS {
        string brand_id PK
        string brand_name
        string conversation_tone
        json supported_languages
        json allowed_actions
        json escalation_rules
        int max_reminders
        int reminder_delay_minutes
        datetime updated_at
    }

    SHIPMENTS {
        string awb PK
        string brand
        string payment_mode
        int cod_amount
        string current_status
        string customer_name
        string phone_hash
        string phone_encrypted
        string address_encrypted
        string city
        string pincode
        string preferred_language
        json items_json
        datetime last_synced_at
        datetime created_at
        datetime updated_at
    }

    NDR_EVENTS {
        string ndr_id PK
        string awb FK
        string reason_code
        string courier_remark
        int attempt_no
        datetime attempted_at
        string tms_status
        string ingestion_source
        datetime ingested_at
        datetime sla_due_at
    }

    CONVERSATIONS {
        string id PK
        string ndr_id UK
        string awb FK
        string state
        string control_mode
        string active_language
        int reminder_count
        json pending_action_json
        string resolution_outcome
        datetime first_outbound_at
        datetime last_customer_at
        datetime resolved_at
        int version
        datetime created_at
        datetime updated_at
    }

    CONVERSATION_MESSAGES {
        string id PK
        string conversation_id FK
        string direction
        string sender_type
        string content
        string detected_language
        string provider_msg_id UK
        datetime created_at
    }

    CUSTOMER_CONSENTS {
        string id PK
        string phone_hash UK
        string status
        string last_awb
        string opt_out_reason
        string tms_sync_status
        datetime opted_out_at
        datetime updated_at
    }

    RESOLUTION_ATTEMPTS {
        string id PK
        string conversation_id FK
        string ndr_id FK
        string action_type
        json proposed_payload
        string status
        string rejection_reason
        string confirmed_by
        datetime created_at
        datetime updated_at
    }

    TMS_ACTION_LOGS {
        string id PK
        string ndr_id FK
        string awb FK
        string conversation_id FK
        string action_type
        string idempotency_key UK
        json request_payload_redacted
        string status
        int attempt_count
        int last_http_status
        string last_error
        datetime next_retry_at
        datetime completed_at
        datetime created_at
    }

    HUMAN_AGENT_ASSIGNMENTS {
        string id PK
        string conversation_id FK
        string agent_id
        string handoff_reason
        boolean is_active
        datetime assigned_at
        datetime released_at
    }

    AUDIT_EVENTS {
        string id PK
        string entity_type
        string entity_id
        string event_type
        string actor_type
        string actor_id
        json metadata_redacted
        datetime created_at
    }

    COST_RECORDS {
        string id PK
        string conversation_id FK
        string category
        string provider
        int input_tokens
        int output_tokens
        float cost_inr
        datetime created_at
    }

    BACKGROUND_JOBS {
        string id PK
        string job_type
        string dedupe_key UK
        string status
        json payload_json
        int attempts
        datetime run_after
        datetime locked_until
        datetime updated_at
    }

    POLLING_CHECKPOINTS {
        string job_name PK
        int next_page
        datetime last_polled_at
        datetime updated_at
    }

    SHIPMENT_TIMELINE_EVENTS {
        string id PK
        string awb FK
        string ndr_id
        string conversation_id
        string event_type
        string actor_type
        string idempotency_key
        string operation_status
        json payload_redacted
        datetime created_at
    }
```

### Key Integrity Constraints (Implemented Across Alembic Migrations `16f0a36dd86e` → `2dd01c105893`)
- `ndr_events.ndr_id` is Primary Key → prevents duplicate NDR ingestion across overlapping polls and webhooks.
- `conversations.ndr_id` is `UNIQUE` → at most one active rescue conversation per NDR event, with `CHECK (reminder_count BETWEEN 0 AND 1)`.
- `tms_action_logs.idempotency_key` is `UNIQUE`, plus partial unique index `uq_tms_active_ndr_action` on `(ndr_id, action_type)` where `status IN ('PENDING', 'IN_FLIGHT', 'UNKNOWN_TIMEOUT', 'SUCCEEDED', 'SUCCEEDED_RECONCILED')` → prevents duplicate re-attempts even across request timeouts.
- `human_agent_assignments` has partial unique index `uq_active_agent_assignment` on `(conversation_id)` where `is_active = 1` → at most one active human agent per conversation.
- `customer_consents.phone_hash` is `UNIQUE` → single authoritative opt-out status per customer phone hash.
- Raw API keys are **never** stored in any table.

---

## 4. Lifecycles & Core Workflows

### 4.1 Conversation Lifecycle Diagram

```mermaid
stateDiagram-v2
    [*] --> QUEUED : NDR ingested
    QUEUED --> SUPPRESSED_OPT_OUT : phone_hash in OPT_OUTS
    QUEUED --> OUTREACH_SENT : Initial message sent (SLA <= 30m)

    OUTREACH_SENT --> REMINDER_SENT : No reply after T1 (max 1 reminder)
    REMINDER_SENT --> ESCALATED_TO_OPS : No reply after T2
    OUTREACH_SENT --> ACTIVE_AI : Customer replies
    REMINDER_SENT --> ACTIVE_AI : Customer replies

    ACTIVE_AI --> AWAITING_CONFIRMATION : Validated intent + slots ready
    ACTIVE_AI --> ACTIVE_AI : Invalid pincode / Sunday / off-topic / no-promise
    ACTIVE_AI --> OPTED_OUT : STOP / opt-out detected
    ACTIVE_AI --> CLOSED_POLITELY : Abusive (no TMS write-back)

    AWAITING_CONFIRMATION --> ACTION_PENDING : Customer confirms (Yes)
    AWAITING_CONFIRMATION --> ACTIVE_AI : Customer corrects / declines (No)
    AWAITING_CONFIRMATION --> OPTED_OUT : STOP detected

    ACTION_PENDING --> RESOLVED : TMS write succeeded
    ACTION_PENDING --> ESCALATED_TO_OPS : TMS write exhausted retries

    OUTREACH_SENT --> HUMAN_TAKEOVER : Ops claims thread
    REMINDER_SENT --> HUMAN_TAKEOVER : Ops claims thread
    ACTIVE_AI --> HUMAN_TAKEOVER : Ops claims thread
    AWAITING_CONFIRMATION --> HUMAN_TAKEOVER : Ops claims thread
    ESCALATED_TO_OPS --> HUMAN_TAKEOVER : Ops claims thread

    HUMAN_TAKEOVER --> ACTIVE_AI : Ops resumes AI
    HUMAN_TAKEOVER --> ACTION_PENDING : Ops submits TMS action
    HUMAN_TAKEOVER --> RESOLVED : Ops closes manually

    OPTED_OUT --> [*]
    CLOSED_POLITELY --> [*]
    RESOLVED --> [*]
    SUPPRESSED_OPT_OUT --> [*]
```

### 4.2 Shipment Lifecycle (Local Tracking Mirrors TMS)
1. `NDR_OPEN` — Ingested from `GET /v1/ndr?status=open` or `ndr.created` webhook.
2. `IN_RESCUE` — Active outreach or Ops handling in progress.
3. `REATTEMPT_SCHEDULED` — `POST /v1/shipments/{awb}/reattempt` succeeded.
4. `ADDRESS_UPDATED` — `POST /v1/shipments/{awb}/address` succeeded.
5. `PREPAID_LINK_SENT` — `POST /v1/shipments/{awb}/payment-mode` succeeded.
6. `RTO_CONFIRMED` — `POST /v1/shipments/{awb}/rto` succeeded.
7. `OPTED_OUT` — `POST /v1/shipments/{awb}/opt-out` succeeded (no further outreach).
8. `DELIVERED` / `RTO_COMPLETED` — Reconciled asynchronously via `GET /v1/shipments/{awb}` for 4-week KPI reporting.

### 4.3 Resolution & Idempotent TMS Write Workflow

```mermaid
sequenceDiagram
    autonumber
    participant Cust as Customer
    participant Conv as Conversation Service
    participant PII as PII Redactor
    participant NLU as AI Intent Extractor
    participant Dec as Decision Engine
    participant Exec as Action Executor
    participant TMS as Dellivery TMS API

    Cust->>Conv: Inbound message (en/hi/hinglish/ta)
    Conv->>Dec: Pre-check STOP / opt-out regex
    alt Opt-out detected
        Dec->>Conv: Lock OPTED_OUT + send 1 confirmation
        Dec->>Exec: Enqueue opt-out (Idempotency-Key)
        Exec->>TMS: POST /v1/shipments/{awb}/opt-out
    else Normal turn
        Conv->>PII: Redact phone & stored address
        PII->>NLU: Sanitized transcript + context
        NLU-->>Dec: Structured JSON (intent, slots, draft_reply)
        Dec->>Dec: Validate IST date, no Sunday, no-promise check
        opt Address update intent
            Dec->>TMS: GET /v1/pincodes/{pincode} (cached)
            TMS-->>Dec: Serviceability result
        end
        alt Needs confirmation
            Dec->>Conv: Transition AWAITING_CONFIRMATION + ask confirm
            Conv->>Cust: Localized summary & confirmation prompt
        else Customer confirmed
            Dec->>Exec: Insert TMS_ACTIONS (PENDING + deterministic Idempotency-Key)
            Exec->>TMS: POST /v1/shipments/{awb}/{action} + Idempotency-Key
            alt 2xx Success
                TMS-->>Exec: 2xx OK
                Exec->>Conv: Mark RESOLVED + confirm to customer
            else 429 / 5xx / Timeout
                TMS-->>Exec: 429 (Retry-After) or 5xx or ReadTimeout
                Exec->>Exec: Keep SAME Idempotency-Key; mark UNKNOWN_TIMEOUT/RETRY
                Exec->>TMS: Retry with IDENTICAL Idempotency-Key
                Note over Exec,TMS: TMS deduplicates on Idempotency-Key; zero double-booking
            end
        end
    end
```

---

## 5. Deep-Dive Architectural Strategies

### 5.1 Rate Limiting (`30 req/min/key`), Retries, Timeouts & Idempotency
- **Rate Budget Allocation:** Hard cap at **26–28 req/min** (leaving safety headroom below 30 rpm).
  - Reserve **60% of tokens** for `P0` interactive/write traffic (`GET /pincodes/{pin}`, `POST /shipments/{awb}/*`).
  - `P2` polling (`GET /v1/ndr`) pauses automatically whenever `P0` queue depth > 0 or a `429` was recently received.
- **Retry & Backoff Policy:**
  - `429`: Honor `Retry-After` header (default 5s if absent); pause all lower-priority lanes for that duration.
  - `5xx` (500, 502, 503, 504) & network/read timeouts: Exponential backoff (`2s, 4s, 8s, 16s, 32s` + jitter), max 5 attempts.
  - `4xx` (400, 404, 422): Do **not** retry; mark `FAILED_VALIDATION` and escalate to Ops Desk with error details.
- **Preventing Duplicate Reattempts on Timeout:**
  1. Before any HTTP call, persist `tms_actions` row with deterministic `idempotency_key = sha256(tenant_id + ":" + ndr_id + ":" + action_type + ":" + canonical_json(payload))`.
  2. Use a reasonable HTTP timeout (connect 5s, read 15s).
  3. On timeout, mark `status = UNKNOWN_TIMEOUT`. **Never** regenerate the `Idempotency-Key` and **never** create a second `tms_actions` row.
  4. Retry sends the **exact same `Idempotency-Key`** so the TMS deduplicates if the first request actually committed.
  5. If retries exhaust while in `UNKNOWN_TIMEOUT`, run a read-only reconciliation (`GET /v1/shipments/{awb}`) to check if the action is reflected in the shipment timeline before escalating to `FAILED_NEEDS_OPS`.

### 5.2 Polling + Webhooks & Duplicate NDR Handling
- **Polling** (`GET /v1/ndr?status=open&page=1&per_page=50`) runs every 60–120 seconds, advancing `page` until `next_page` is `null`.
- **Webhooks** (`POST /v1/webhooks` receiving `ndr.created`) feed the exact same `ingest_ndr_event()` function for sub-minute outreach latency.
- **Deduplication:** `INSERT ... ON CONFLICT(ndr_id) DO NOTHING`. If an `ndr_id` already exists, the event is ignored (only `tms_status` is updated if changed). If a *new* `ndr_id` arrives for the same `awb` (e.g., `attempt_no: 2` after an earlier failed `attempt_no: 1`), the old unresolved conversation is superseded/closed and a new conversation is opened for the new `ndr_id`.

### 5.3 AI Output Validation Before Actions
- The LLM **never** calls TMS endpoints directly and has no write tools.
- Every LLM output is parsed into a strict Pydantic model; malformed JSON triggers 1 retry with schema reminder, then falls back to safe clarification or Ops escalation.
- The **Deterministic Decision Engine** independently validates:
  - Date window (`[today, today+3]` IST) and non-Sunday constraint.
  - Slot enum (`morning | afternoon | evening`).
  - Pincode 6-digit regex + live/cached `GET /v1/pincodes/{pincode}`.
  - Explicit customer confirmation turn before enqueueing writes.
  - Outbound text guardrail check (zero promise of refund/discount/free delivery).

### 5.4 Human Takeover & AI Pause/Resume Behavior
- **Takeover (`POST /api/v1/conversations/{id}/takeover`):**
  - Atomically updates `control_mode = HUMAN`, `assigned_agent_id = <agent>`, increments `version`.
  - Cancels any queued `SEND_REMINDER` / `ESCALATE_NO_REPLY` jobs for that conversation.
  - Subsequent inbound customer messages are stored and pushed to the Ops UI via SSE, **without** invoking NLU or sending AI replies.
- **Resume AI (`POST /api/v1/conversations/{id}/resume-ai`):**
  - Allowed only if the conversation is not in a terminal state (`RESOLVED`, `OPTED_OUT`, `CLOSED_POLITELY`).
  - Sets `control_mode = AI` and logs the handback in `AUDIT_LOGS`.
- **Manual TMS Actions:** Ops agents can submit `reattempt`, `address`, `prepaid`, `rto`, or `opt-out` through the same validated `Resolution and TMS Action Executor`, ensuring identical idempotency and rate-limit protection.

### 5.5 PII Handling & Retention
- **Storage:** Customer phone numbers and street addresses are stored encrypted at rest (`phone_encrypted`, `address_encrypted`) in the local DB; lookups and opt-out matching use salted SHA-256 `phone_hash`.
- **AI Boundary:** Before calling any third-party LLM, the `PII Redactor` strips stored phone numbers, stored addresses, and masks any 10-digit phone numbers detected in free text.
  - *Address Extraction Note:* To satisfy Legal's rule ("no customer phone numbers or addresses in third-party AI logs"), address fields (`line1`, `landmark`, `pincode`) should be extracted via a **local deterministic/regex parser first**; only if a self-hosted model or zero-retention DPA is approved should raw address utterances go to an external LLM (see Section 8).
- **Logging:** Structured application and audit logs automatically scrub phone numbers and addresses; UI shows masked phone numbers (`******1521`) by default with audited reveal.
- **Retention:** Configurable TTL (e.g., purge/anonymize encrypted PII 30 days after shipment reaches terminal status, while retaining `phone_hash` in `OPT_OUTS` permanently for legal compliance).

### 5.6 Observability & Audit Logging
- **Structured JSON Logs:** Correlated by `trace_id`, `ndr_id`, `awb`, and `conversation_id` (PII-scrubbed).
- **Immutable Audit Trail (`AUDIT_LOGS`):** Records every state transition, opt-out event, guardrail block, human takeover/resume, PII reveal, and TMS write attempt (with `idempotency_key` and HTTP status).
- **Operational Metrics:** TMS request rate (req/min), 429/5xx error rates, outbox queue depth, outreach SLA latency histogram, LLM token spend, and INR cost per rescued shipment.

---

## 6. Frontend ↔ Backend API Contract

Base prefix: `/api/v1` (JSON request/response, plus SSE for live updates).

### Conversations & Ops Inbox
| Method | Endpoint | Purpose | Request / Query | Response |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/conversations` | List & filter NDR conversations | `?state=&brand=&language=&reason_code=&control_mode=&page=&per_page=` | `{items: [ConversationSummary], total, page, per_page}` |
| `GET` | `/conversations/{id}` | Full conversation detail, messages, shipment, TMS actions | Path: `id` | `{conversation, shipment, ndr, messages, tms_actions}` |
| `POST` | `/conversations/{id}/takeover` | Claim thread & pause AI | `{"agent_id": "string", "note": "string?"}` | `{conversation_id, control_mode: "HUMAN", assigned_agent_id, version}` |
| `POST` | `/conversations/{id}/resume-ai` | Hand thread back to AI | `{"agent_id": "string", "note": "string?"}` | `{conversation_id, control_mode: "AI", version}` |
| `POST` | `/conversations/{id}/messages` | Send manual agent message (requires `HUMAN` mode) | `{"agent_id": "string", "content": "string"}` | `{message_id, sent_at, guardrail_warnings: []}` |
| `POST` | `/conversations/{id}/actions` | Trigger validated TMS action manually | `{"agent_id": "string", "action_type": "reattempt\|address\|prepaid\|rto\|opt_out", "payload": {...}}` | `{tms_action_id, idempotency_key, status}` |
| `POST` | `/conversations/{id}/reveal-pii` | Audited reveal of customer phone/address | `{"agent_id": "string", "reason": "string"}` | `{phone, address_line1}` |
| `GET` | `/events/stream` | Server-Sent Events (SSE) live updates | `?since_id=` | Stream of `conversation.updated`, `message.created`, `action.updated`, `sla.alert` |

### Simulator (Pilot Demo Only), Webhooks, Analytics & Health
| Method | Endpoint | Purpose | Request / Query | Response |
| :--- | :--- | :--- | :--- | :--- |
| `POST` | `/simulator/inbound` | Inject simulated customer reply (no live BSP) | `{"conversation_id": "string", "text": "string"}` | `{message_id, conversation_state, outbound_replies: [...]}` |
| `POST` | `/webhooks/tms` | Receive TMS `ndr.created` webhook | TMS webhook JSON payload | `202 Accepted` `{ingested: boolean, ndr_id}` |
| `GET` | `/analytics/summary` | Pilot KPIs & cost per rescued shipment | `?from=&to=&brand=` | `{total_ndrs, rescued_count, rescue_rate, rto_count, opt_out_count, escalated_count, median_resolve_mins, sla_30m_pct, total_cost_inr, cost_per_rescued_inr, cost_alert}` |
| `GET` | `/system/health` | TMS rate-limit budget, queue depth, worker status | None | `{status, tms_rpm_used, tms_429_count_1h, pending_jobs, failed_actions}` |

---

## 7. Proposed Folder Structure

```text
dellivery-ndr-rescue/
├── README.md
├── ARCHITECTURE.md
├── client_brief.md
├── kickoff_transcript.md
├── ndr_events.jsonl
├── sample_conversations.jsonl
├── pyproject.toml
├── .env.example
├── backend/
│   ├── app/
│   │   ├── main.py                  # FastAPI entrypoint, lifespan, SSE
│   │   ├── config.py                # Env settings (TMS URL, key, cost rates, IST tz)
│   │   ├── db/
│   │   │   ├── session.py           # SQLite WAL / Postgres engine & session
│   │   │   └── models.py            # SQLAlchemy models (10 tables)
│   │   ├── tms/
│   │   │   ├── client.py            # 30 rpm rate limiter, 429/5xx retry, Idempotency-Key
│   │   │   └── schemas.py           # Request models & validated response parsers
│   │   ├── ingestion/
│   │   │   ├── poller.py            # Paginated GET /v1/ndr poller
│   │   │   └── service.py           # Deduplicated upsert + SLA scheduling
│   │   ├── jobs/
│   │   │   └── worker.py            # Priority job runner (poll, outreach, reminder, outbox)
│   │   ├── messaging/
│   │   │   ├── base.py              # MessagingProvider protocol
│   │   │   └── simulator.py         # Local simulator / web-chat provider
│   │   ├── security/
│   │   │   ├── pii.py               # Redaction, tokenization, phone hashing, encryption
│   │   │   └── audit.py             # Structured PII-safe audit logger
│   │   ├── nlu/
│   │   │   ├── extractor.py         # Multilingual intent/slot extraction (en/hi/hinglish/ta)
│   │   │   ├── local_address.py     # Local regex/heuristic address & pincode parser
│   │   │   └── schemas.py           # Strict Pydantic NLU output schema
│   │   ├── decision/
│   │   │   ├── engine.py            # Deterministic state transitions & business rules
│   │   │   ├── validators.py        # IST date/Sunday check, pincode check
│   │   │   └── guardrails.py        # Opt-out detector, no-promise filter, abuse/redirect
│   │   ├── executor/
│   │   │   └── outbox.py            # Deterministic Idempotency-Key + timeout reconciliation
│   │   ├── conversations/
│   │   │   ├── service.py           # Conversation orchestration & optimistic locking
│   │   │   └── takeover.py          # Human takeover, AI pause/resume, manual actions
│   │   ├── consent/
│   │   │   └── service.py           # Opt-out suppression registry
│   │   ├── analytics/
│   │   │   └── service.py           # KPI calculations & INR cost ledger
│   │   └── api/
│   │       ├── routes_conversations.py
│   │       ├── routes_simulator.py
│   │       ├── routes_webhooks.py
│   │       ├── routes_analytics.py
│   │       └── routes_events.py     # SSE stream
│   ├── eval/
│   │   └── run_eval.py              # 300-case eval harness against sample_conversations.jsonl
│   └── tests/
│       ├── test_tms_client.py       # 30 rpm, 429, 5xx, timeout idempotency tests
│       ├── test_decision_engine.py  # IST dates, Sundays, pincodes, guardrails
│       ├── test_pii_redaction.py    # Zero PII leakage assertions
│       ├── test_takeover.py         # Pause/resume & concurrency tests
│       └── test_ingestion.py        # Poll + webhook dedupe tests
└── frontend/
    ├── package.json
    ├── vite.config.ts
    └── src/
        ├── api/client.ts            # Typed REST + SSE client
        ├── components/
        │   ├── InboxList.tsx
        │   ├── ThreadView.tsx
        │   ├── TakeoverControls.tsx
        │   ├── ManualActionModal.tsx
        │   ├── SimulatorPanel.tsx
        │   └── KpiDashboard.tsx
        └── App.tsx
```

---

## 8. Assumptions & Unresolved Dependencies

### Explicit Architectural Assumptions
1. **Pilot Persistence:** SQLite in WAL mode is sufficient for the 5-day pilot (2,000 NDRs, single-node deployment); schema uses standard SQLAlchemy types for drop-in PostgreSQL migration in production.
2. **Messaging Channel in Pilot:** Because no WhatsApp/SMS API is provided, the pilot uses a `SimulatedMessagingProvider` exposed via the Operations Dashboard and Evaluation Harness, while preserving a clean `MessagingProvider` interface for production BSP plug-in.
3. **Configurable Operational Timers:** Default reminder delay (`T1 = 2 hours`), ops escalation delay (`T2 = 4 hours`), and simulated messaging cost (`INR 0.80/conversation`) will be configurable via environment variables until Ops confirms exact production values.
4. **Local-First Address Extraction:** To strictly honor Legal's no-address-in-third-party-AI-logs rule, address parsing defaults to local extraction unless a zero-retention LLM DPA or self-hosted model is confirmed.
5. **Sunday Handling:** If a customer requests a date that falls on a Sunday (IST), the Decision Engine rejects it and proposes the next valid non-Sunday date (e.g., Monday) for confirmation.

### Verified TMS API Schemas & Known Limitations (Live-Verified in Phase 4)
1. **Verified Response Schemas (`backend/app/tms/schemas.py`):**
   - `GET /v1/ndr` → `{"data": [...], "page": int, "per_page": int, "total": int, "next_page": int | null}`.
   - `GET /v1/shipments/{awb}` → `{"awb", "brand", "status", "payment_mode", "cod_amount", "address", "next_attempt", "opted_out", "timeline": [{"at", "event", "detail"}]}`.
   - `GET /v1/pincodes/{pincode}` → `{"pincode": str, "valid": bool, "serviceable": bool}` (returns HTTP `200` even for invalid 5-digit or unserviceable 6-digit pincodes).
   - `POST /v1/shipments/{awb}/reattempt|address|payment-mode|rto|opt-out` → `{"awb", "status", "next_attempt", "address", "payment_mode", "payment_link", "opted_out"}`.
   - `POST /v1/webhooks` → `{"url": str}`.
   - `POST /v1/sandbox/ndr` → `201 Created` returning a full `TMSNdrEvent`.
2. **Known Limitation — Undocumented Webhook Authentication:** `POST /v1/webhooks` does not return a signing secret and no signature header is documented. Compensating controls implemented in `backend/app/api/routes_webhooks.py`: strict Pydantic validation, live server-side verification via `GET /v1/ndr?awb={awb}` (`WEBHOOK_VERIFY_WITH_TMS=true`) rejecting unverified/spoofed payloads, and idempotent `ndr_id` deduplication.

### Remaining Unresolved Dependencies & Open Questions
1. **External Messaging BSP (Production Blocker):** A WhatsApp Business Solution Provider (Gupshup/Twilio/Meta) with pre-approved multilingual NDR templates is required before real customers can be messaged.
2. **LLM Provider & Legal DPA:** Confirm which LLM provider/key is available for the pilot (and whether zero-data-retention is enabled) vs. running a local/hybrid deterministic + LLM setup.
3. **Pilot Brand COD Denominator:** Overall RTO % (`31% -> <24%`) requires total COD shipment volume per pilot brand, which is not exposed by the NDR-only feed.
4. **Ops Helpline Contact & Quiet Hours:** Confirm the exact support contact to share on `close_politely` closures and whether IST quiet hours (e.g., 21:00–08:00) apply to outreach/reminders.
5. **RTO Reason Enum:** Confirm if `POST /v1/shipments/{awb}/rto` requires specific enum values for `{"reason"}` or accepts free text.

---

## 9. Key Architectural Trade-offs

| Decision | Chosen Approach | Alternative Considered | Rationale & Trade-off |
|---|---|---|---|
| **NLU vs. Direct LLM Tool Calling** | Deterministic local multilingual NLU + optional PII-redacted LLM fallback feeding a strict deterministic decision engine | Allowing an LLM to call TMS endpoints directly via tool-calling | Guarantees zero unauthorized promises, deterministic STOP opt-out before any external call, strict IST Sunday/3-day & pincode validation, and predictable cost (<₹10/rescue). Trade-off: nuanced free-form edge cases outside local patterns require enabling the redacted LLM fallback or escalating to ops. |
| **Idempotent Write Recovery** | Persist deterministic `Idempotency-Key` before HTTP call; on timeout, mark `UNKNOWN_TIMEOUT` and reconcile via `GET /v1/shipments/{awb}` before retrying | Blindly retrying `POST` on timeout with a fresh request | Prevents duplicate reattempts when TMS processes a write but drops the HTTP response. Trade-off: adds one extra `GET` reconciliation call during network faults. |
| **Dual Database Support (SQLite + PostgreSQL)** | SQLAlchemy 2.x + Alembic with `normalize_database_url()` supporting local SQLite WAL and remote Supabase PostgreSQL (`psycopg` v3, `NullPool` + `prepare_threshold=None` for Transaction Pooler `:6543`) | PostgreSQL-only or SQLite-only | Enables zero-setup local dev/testing while running persistent multi-restart deployments on Render + Supabase. Trade-off: migrations must stay compatible with both SQLite batch mode and PostgreSQL transactional DDL. |
| **Webhook Security Compensating Control** | Server-side re-verification via `GET /v1/ndr?awb=...` + strict schema validation + idempotent `ndr_id` dedupe | Inventing an undocumented HMAC signature check | The TMS sandbox does not issue a webhook signing secret; verifying against the live TMS API prevents spoofed webhooks without breaking compatibility. Trade-off: consumes 1 rate-limited TMS `GET` per incoming webhook. |
| **Eval Session Key Storage** | In-memory cache + Fernet-encrypted ciphertext (`PIIVault`) in `conversations.pending_action_json`, scrubbed on terminal state | Storing raw plaintext `tms_api_key` in DB or keeping only in-memory | Survives Render free-tier restarts during multi-turn `/api/eval/*` runs while never storing raw plaintext API keys in DB tables. |

---

## 10. Deployment Architecture (Pilot vs. Production Path)

- **Current Deployed Pilot Architecture:** FastAPI (`uvicorn`) on Render (`render.yaml`, Python `3.12.4`) + Supabase PostgreSQL 17 (`psycopg` v3 via IPv4 Transaction Pooler `:6543`, Alembic revision `2dd01c105893`) + React/Vite SPA on Vercel (`frontend/dist`) + env-configured secrets. Local dev continues to support SQLite WAL out of the box.
- **Production Target Architecture:**
  - **API & Worker Tier:** Containerized FastAPI replicas + dedicated background worker replicas behind an HTTPS load balancer (with IP allowlisting for `/api/v1/webhooks/tms`).
  - **Database Tier:** Managed PostgreSQL (reusing existing SQLAlchemy models & Alembic migrations) with row-level locking (`SELECT ... FOR UPDATE SKIP LOCKED`) for multi-worker job claiming.
  - **Security & Secrets:** Corporate SSO / short-lived JWTs replacing static env Ops tokens; cloud KMS / Secrets Manager for `PII_ENCRYPTION_KEY`, `TMS_API_KEY`, and BSP credentials.
  - **Messaging & Observability:** Production WhatsApp BSP implementing `MessagingProvider` (confirming real delivery before setting `OUTREACH_SENT`), centralized PII-scrubbed JSON log aggregation, and alerts on TMS `429`/`5xx` spikes, outbox `UNKNOWN_TIMEOUT` counts, and `cost_per_rescued_shipment_inr > 10.00`.
