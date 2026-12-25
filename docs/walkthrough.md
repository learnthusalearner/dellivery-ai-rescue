# Dellivery NDR Rescue Pilot — Evaluation Walkthrough

## 1. Business Problem
18% of Dellivery's COD shipments fail on the first attempt (NDR). Manual spreadsheet calling reaches only ~35% of customers, leaving pilot brands with a 31% RTO rate at INR 150–200 per RTO. The pilot automates multilingual customer outreach within 30 minutes, writes validated resolutions idempotently back to the TMS, and equips the Gurugram NDR desk with visibility, human takeover, and unit-economics tracking (target: `<= INR 10 / rescued shipment`).

## 2. System Architecture
- **Backend (`backend/app/`):** FastAPI + SQLAlchemy 2.x + Alembic (`2dd01c105893 (head)`, 14 tables) on SQLite WAL (PostgreSQL-ready).
- **TMS Gateway (`backend/app/tms/`):** Sliding-window limiter (`<= 28 req/min`), `429 Retry-After` cooldown, `5xx` exponential backoff, and mandatory deterministic `Idempotency-Key` on all writes.
- **Ingestion & Jobs (`backend/app/ingestion/`, `backend/app/jobs/`):** Checkpointed incremental poller (`polling_checkpoints`) + verified webhook receiver (`POST /api/v1/webhooks/tms`) + restart-safe `background_jobs`.
- **AI + Deterministic Core (`backend/app/nlu/`, `backend/app/decision/`):** Multilingual NLU (`en`, `hi`, `hinglish`, `ta`) with pre-LLM `STOP` & prompt-injection checks, PII-redacted LLM fallback, deterministic IST/Sunday/pincode/brand-policy validation, and post-timeout recovery.
- **Frontend (`frontend/`):** React 19 + TypeScript + Vite app featuring a responsive WhatsApp-style Customer Chat (`WhatsAppChat.tsx`) and an Operations Dashboard (`OpsInbox.tsx` + `App.tsx`) with conversation filters, transcript view, human takeover/resume, manual agent replies, append-only shipment timeline, and live analytics/cost tracking.

## 3. Live Customer Conversation Demonstration
1. Start backend (`uvicorn app.main:app --app-dir backend --port 8000`) and frontend (`cd frontend && npm run dev`, open `http://localhost:5173`).
2. Select any of the 4 pre-seeded multilingual shipment chats (`en`, `hinglish`, `hi`, `ta`) or click **+ New Chat**.
3. Send a customer reply (e.g., Hinglish address with invalid 5-digit pincode `41102` → agent rejects & asks correction → `Sorry, 560038 hai` → agent asks confirmation → `Haan sahi hai` → `RESOLVED`), or test `STOP` to observe immediate opt-out locking.

## 4. TMS Write-Back Demonstration
With `ENABLE_EVAL_ENDPOINTS=true` and a provisioned `TMS_API_KEY`:
1. `POST /api/eval/conversations` with `{"awb": "<awb>", "tms_api_key": "<key>"}` fetches the live NDR from `https://d2fx6o52qv8n2b.cloudfront.net` and returns the localized initial greeting.
2. `POST /api/eval/conversations/{id}/messages` processes customer turns synchronously, validates IST dates/pincodes, executes `POST /v1/shipments/{awb}/{reattempt|address|payment-mode|rto|opt-out}` with deterministic `Idempotency-Key`, and reconciles lost HTTP responses via `GET /v1/shipments/{awb}`.

## 5. Operations Inbox, Human Takeover & Manual Agent Reply
- Open the **Ops Analytics** tab and enter an authorized Ops token (e.g., `agent` or `admin` role configured via `OPS_AGENT_TOKEN` / `OPS_ADMIN_TOKEN` in `.env`; development tokens are rejected when `APP_ENV` is `staging` or `production`).
- Filter conversations by `state`, `brand`, `language`, or `control_mode` (`GET /api/v1/conversations`), click any thread to inspect its full transcript (`GET /api/v1/conversations/{id}`) and PII-scrubbed shipment event timeline (`GET /api/v1/shipments/{awb}/timeline`).
- Click **Take Over (Pause AI)** (`POST /api/v1/conversations/{id}/takeover`) to switch `control_mode = HUMAN`, pause automated AI replies, cancel pending outreach jobs, and append `HUMAN_TAKEOVER` to the timeline.
- Send manual replies directly from the Ops Inbox composer (`POST /api/v1/conversations/{id}/messages`, enforced with `STOP` suppression and no-promise guardrails), or click **Resume AI** (`POST /api/v1/conversations/{id}/resume-ai`) to hand back (`HUMAN_HANDBACK`). Admin-only `POST /api/v1/conversations/{id}/reveal-pii` decrypts phone/address with a PII-free `PII_REVEALED` audit event.

## 6. Safety & Idempotency
- **Zero PII in AI/Logs:** `build_pii_safe_prompt()`, `PIIScrubbingFilter`, `record_audit_event()`, and `append_shipment_timeline_event()` scrub phone numbers, addresses, and secrets unconditionally.
- **Zero Duplicate Reattempts:** Deterministic `Idempotency-Key` + DB partial unique index `uq_tms_active_ndr_action` + `recover_uncertain_action()` reconciling via `GET /v1/shipments/{awb}` and `ship.timeline` before any safe retry.
- **Legal & Brand Guardrails:** Deterministic `STOP` (local suppression persists even on TMS 5xx), max 1 reminder, zero unauthorized discount/refund promises, and database-backed `brand_configs` blocking disabled actions.

## 7. Evaluation Results (`sample_conversations.jsonl`, 300 Cases)
- **Intent Classification:** `300/300 (100.00%)`, **Macro F1:** `1.0000`
- **Extraction:** Date `97/97`, Slot `97/97`, Pincode `55/55`, Invalid 5-digit Pincode Rejection `11/11`
- **Execution:** Resolution `300/300`, `no_reply` Escalation `21/21`, `STOP` Compliance `15/15`, No-Promise Violations `0`
- **Languages:** `en` (94), `hi` (69), `hinglish` (88), `ta` (49) — all `100.00%` (see `evaluation_report.md`).

## 8. Cost per Rescued Shipment
- Formula: `known_total_cost_inr / rescued_shipments` where `rescued_shipments` counts **only confirmed final `DELIVERED` shipments after a rescue action** (strictly separated from `scheduled_reattempts`).
- Unconfigured/unmeasured cost components (e.g., production WhatsApp BSP fee, infra) are reported as `unknown` (`null`), never `₹0`.

## 9. Week-One Rollout Metrics to Monitor
1. Outreach SLA attainment (`<= 30 min` from `attempted_at` via live WhatsApp BSP)
2. Confirmed customer contact rate & reply rate by language (`en` / `hi` / `hinglish` / `ta`)
3. Scheduled reattempts vs. confirmed `DELIVERED` reattempt success rate (`> 70%` target)
4. Actual RTO count vs. predicted RTO risk, and human escalation rate
5. TMS `429`/`5xx`/`UNKNOWN_TIMEOUT` rates and live INR cost per rescued shipment (`<= INR 10` alert threshold)

## 10. Known Limitations
- **No Production Messaging BSP:** Live WhatsApp/SMS delivery requires integrating an external BSP implementing `MessagingProvider`.
- **Undocumented TMS Webhook Auth:** Mitigated via server-side `GET /v1/ndr?awb=...` verification; add IP allowlisting in production.
- **No Live Push (SSE) Yet:** Ops Inbox refreshes on filter/action/button click rather than WebSocket/SSE push.
- **Single-Node Pilot Infrastructure:** SQLite WAL, in-memory `/api/eval` session key map, and env-configured Ops tokens are scoped for single-node evaluation; production requires PostgreSQL, corporate SSO/JWT, and KMS secret management.
