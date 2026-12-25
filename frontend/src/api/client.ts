export interface SystemHealth {
  status: "ok" | "degraded";
  app_name: string;
  environment: string;
  database: "ok" | "error";
  alembic_revision: string | null;
  delivery_timezone: string;
  messaging_provider: string;
  tms_configured: boolean;
  timestamp_utc: string;
}

export interface CostComponent {
  status: "measured" | "configured" | "unknown";
  amount_inr: number | null;
  record_count: number;
  detail: string;
}

export interface AnalyticsSummary {
  scope: {
    brand_filter: string | null;
    data_basis: string;
  };
  observed: {
    total_ndr_events_processed: number;
    confirmed_customer_contacts: number;
    simulated_outreach_count: number;
    customer_contact_rate: number | null;
    successful_customer_conversations: number;
    scheduled_reattempts: number;
    rescue_actions_applied: number;
    rescued_shipments: number;
    delivered_after_reattempt: number;
    actual_rto_count: number;
    rto_rate: number | null;
    predicted_rto_risk_count: number;
    reattempt_success_rate: number | null;
    median_resolution_time_minutes: number | null;
    average_resolution_time_minutes: number | null;
    human_escalation_count: number;
    human_escalation_rate: number | null;
  };
  costs: {
    completeness: "complete" | "partial" | "unknown";
    unknown_components: string[];
    known_total_cost_inr: number | null;
    cost_per_rescued_shipment_inr: number | null;
    denominator_rescued_shipments: number;
    cost_alert_threshold_inr: number;
    exceeds_cost_threshold: boolean | null;
    components: Record<string, CostComponent>;
    llm_tokens: {
      input_tokens: number;
      output_tokens: number;
    };
  };
  pilot_targets: {
    note: string;
    rto_rate_target_max: number;
    reattempt_success_rate_target_min: number;
    median_resolution_time_minutes_target_max: number;
    outreach_sla_minutes: number;
    cost_per_rescued_shipment_inr_target_max: number;
  };
  formulas: Record<string, string>;
}

export type SupportedLanguage = "en" | "hi" | "hinglish" | "ta";

export interface ChatMessage {
  id: string;
  direction: "inbound" | "outbound";
  sender_type: "customer" | "ai" | "human_agent" | "system";
  content: string;
  detected_language: string | null;
  created_at: string;
}

export interface ChatSession {
  conversation_id: string;
  ndr_id: string;
  awb: string;
  brand: string;
  customer_name: string;
  city: string;
  cod_amount: number;
  payment_mode: string;
  shipment_status: string;
  reason_code: string;
  courier_remark: string;
  state: string;
  control_mode: string;
  active_language: SupportedLanguage;
  resolution_outcome: string | null;
  updated_at: string;
  last_message_preview: string;
  message_count: number;
  messages?: ChatMessage[];
}

export interface SendMessageResponse {
  session: ChatSession;
  customer_message: ChatMessage;
  ai_message: ChatMessage | null;
  decision: {
    state: string;
    detected_language: SupportedLanguage;
    intent: string;
    confidence: number;
    action_executed: string | null;
    escalated_to_ops: boolean;
    blocked_by_human_takeover: boolean;
  };
}

export interface CreateSessionInput {
  customer_name: string;
  brand: string;
  city: string;
  reason_code: string;
  language: SupportedLanguage;
  cod_amount: number;
  use_live_sandbox: boolean;
}

function resolveApiBase(): string {
  const raw = (import.meta.env.VITE_API_BASE_URL ?? "").trim().replace(/\/+$/, "");
  if (!raw) return "/api/v1";
  return raw.endsWith("/api/v1") ? raw : `${raw}/api/v1`;
}

const API_BASE = resolveApiBase();

export async function fetchSystemHealth(): Promise<SystemHealth> {
  const res = await fetch(`${API_BASE}/system/health`);
  if (!res.ok) {
    throw new Error(`Health check failed with status ${res.status}`);
  }
  return (await res.json()) as SystemHealth;
}

export async function fetchAnalyticsSummary(opsToken: string, brand?: string): Promise<AnalyticsSummary> {
  const query = brand ? `?brand=${encodeURIComponent(brand)}` : "";
  const res = await fetch(`${API_BASE}/analytics/summary${query}`, {
    headers: { "X-Ops-Token": opsToken },
  });
  if (!res.ok) {
    throw new Error(`Analytics fetch failed (${res.status})`);
  }
  return (await res.json()) as AnalyticsSummary;
}

export async function listChatSessions(): Promise<ChatSession[]> {
  const res = await fetch(`${API_BASE}/chat/sessions`);
  if (!res.ok) {
    throw new Error(`Failed to load chat sessions (${res.status})`);
  }
  const data = (await res.json()) as { items: ChatSession[] };
  return data.items;
}

export async function createChatSession(input: CreateSessionInput): Promise<ChatSession> {
  const res = await fetch(`${API_BASE}/chat/sessions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new Error(`Failed to create chat session (${res.status})`);
  }
  return (await res.json()) as ChatSession;
}

export async function getChatSession(conversationId: string): Promise<ChatSession> {
  const res = await fetch(`${API_BASE}/chat/sessions/${encodeURIComponent(conversationId)}`);
  if (!res.ok) {
    throw new Error(`Failed to load conversation (${res.status})`);
  }
  return (await res.json()) as ChatSession;
}

export interface OpsConversationSummary {
  id: string;
  ndr_id: string;
  awb: string;
  brand: string;
  city: string;
  cod_amount: number;
  reason_code: string;
  state: string;
  control_mode: string;
  active_language: string;
  resolution_outcome: string | null;
  masked_phone: string;
  masked_address: string;
  updated_at: string;
}

export interface OpsConversationDetail extends OpsConversationSummary {
  shipment_status: string;
  version: number;
  viewer_role: string;
  messages: ChatMessage[];
}

export interface TimelineEventItem {
  id: string;
  event_type: string;
  actor_type: string;
  actor_id: string | null;
  idempotency_key: string | null;
  operation_status: string | null;
  payload: Record<string, unknown>;
  created_at: string;
}

export async function listOpsConversations(
  opsToken: string,
  filters: { state?: string; brand?: string; language?: string; control_mode?: string } = {}
): Promise<OpsConversationSummary[]> {
  const params = new URLSearchParams();
  if (filters.state) params.set("state", filters.state);
  if (filters.brand) params.set("brand", filters.brand);
  if (filters.language) params.set("language", filters.language);
  if (filters.control_mode) params.set("control_mode", filters.control_mode);
  const qs = params.toString() ? `?${params.toString()}` : "";
  const res = await fetch(`${API_BASE}/conversations${qs}`, {
    headers: { "X-Ops-Token": opsToken },
  });
  if (!res.ok) throw new Error(`Failed to load ops conversations (${res.status})`);
  const data = (await res.json()) as { items: OpsConversationSummary[] };
  return data.items;
}

export async function getOpsConversation(opsToken: string, id: string): Promise<OpsConversationDetail> {
  const res = await fetch(`${API_BASE}/conversations/${encodeURIComponent(id)}`, {
    headers: { "X-Ops-Token": opsToken },
  });
  if (!res.ok) throw new Error(`Failed to load conversation detail (${res.status})`);
  return (await res.json()) as OpsConversationDetail;
}

export async function takeoverOpsConversation(opsToken: string, id: string, note = "Ops takeover"): Promise<void> {
  const res = await fetch(`${API_BASE}/conversations/${encodeURIComponent(id)}/takeover`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Ops-Token": opsToken },
    body: JSON.stringify({ note }),
  });
  if (!res.ok) throw new Error(`Takeover failed (${res.status})`);
}

export async function resumeOpsConversation(opsToken: string, id: string, note = "AI resumed"): Promise<void> {
  const res = await fetch(`${API_BASE}/conversations/${encodeURIComponent(id)}/resume-ai`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Ops-Token": opsToken },
    body: JSON.stringify({ note }),
  });
  if (!res.ok) throw new Error(`Resume AI failed (${res.status})`);
}

export async function sendOpsAgentMessage(opsToken: string, id: string, content: string): Promise<void> {
  const res = await fetch(`${API_BASE}/conversations/${encodeURIComponent(id)}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Ops-Token": opsToken },
    body: JSON.stringify({ content }),
  });
  if (!res.ok) throw new Error(`Agent reply failed (${res.status})`);
}

export async function getShipmentTimeline(opsToken: string, awb: string): Promise<TimelineEventItem[]> {
  const res = await fetch(`${API_BASE}/shipments/${encodeURIComponent(awb)}/timeline`, {
    headers: { "X-Ops-Token": opsToken },
  });
  if (!res.ok) throw new Error(`Timeline fetch failed (${res.status})`);
  const data = (await res.json()) as { events: TimelineEventItem[] };
  return data.events;
}

export async function sendCustomerMessage(conversationId: string, content: string): Promise<SendMessageResponse> {
  const res = await fetch(`${API_BASE}/chat/sessions/${encodeURIComponent(conversationId)}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content }),
  });
  if (!res.ok) {
    throw new Error(`Message failed to send (${res.status})`);
  }
  return (await res.json()) as SendMessageResponse;
}
