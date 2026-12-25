import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  createChatSession,
  getChatSession,
  listChatSessions,
  sendCustomerMessage,
  type ChatSession,
  type SupportedLanguage,
} from "../api/client";

const QUICK_REPLIES: { label: string; text: string }[] = [
  { label: "EN: Tomorrow evening", text: "Deliver tomorrow evening please" },
  { label: "HI: कल शाम", text: "हाँ चाहिए, कल शाम में आ जाइए।" },
  { label: "Hinglish: Address", text: "Address galat hai. Flat 302, Shanti Apartments, SBI ATM ke paas, pincode 560038" },
  { label: "TA: Online Pay", text: "பணம் இல்லை. ஆன்லைனில் செலுத்தலாமா?" },
  { label: "Confirm: Yes", text: "Yes, correct" },
  { label: "Opt-Out: STOP", text: "STOP" },
];

const REASON_OPTIONS = [
  "CUSTOMER_NOT_REACHABLE",
  "ADDRESS_ISSUE",
  "COD_NOT_READY",
  "CUSTOMER_REFUSED",
  "FUTURE_DELIVERY_REQUESTED",
];

function formatTime(iso: string): string {
  try {
    return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } catch {
    return "";
  }
}

function statusClass(state: string): string {
  if (state === "RESOLVED") return "st-resolved";
  if (state === "OPTED_OUT" || state === "CLOSED_POLITELY") return "st-closed";
  if (state === "AWAITING_CONFIRMATION") return "st-confirm";
  if (state === "ESCALATED_TO_OPS" || state === "HUMAN_TAKEOVER") return "st-ops";
  return "st-active";
}

export function WhatsAppChat() {
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [activeSession, setActiveSession] = useState<ChatSession | null>(null);
  const [loadingSessions, setLoadingSessions] = useState(true);
  const [loadingThread, setLoadingThread] = useState(false);
  const [sending, setSending] = useState(false);
  const [connected, setConnected] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [mobileShowList, setMobileShowList] = useState(true);

  // New session form state
  const [showNewForm, setShowNewForm] = useState(false);
  const [newBrand, setNewBrand] = useState("boAt");
  const [newLang, setNewLang] = useState<SupportedLanguage>("en");
  const [newReason, setNewReason] = useState("CUSTOMER_NOT_REACHABLE");
  const [newCity, setNewCity] = useState("Bengaluru");
  const [creating, setCreating] = useState(false);

  const endRef = useRef<HTMLDivElement | null>(null);

  const refreshSessions = useCallback(async (selectId?: string) => {
    setLoadingSessions(true);
    try {
      const items = await listChatSessions();
      setSessions(items);
      setConnected(true);
      setError(null);
      const targetId = selectId ?? items[0]?.conversation_id;
      if (targetId) {
        setLoadingThread(true);
        const full = await getChatSession(targetId);
        setActiveSession(full);
        setLoadingThread(false);
      }
    } catch (err: unknown) {
      setConnected(false);
      setError(err instanceof Error ? err.message : "Disconnected from backend");
    } finally {
      setLoadingSessions(false);
    }
  }, []);

  useEffect(() => {
    void refreshSessions();
  }, [refreshSessions]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [activeSession?.messages?.length, sending]);

  async function handleSelectSession(id: string) {
    setLoadingThread(true);
    setError(null);
    setMobileShowList(false);
    try {
      const full = await getChatSession(id);
      setActiveSession(full);
      setConnected(true);
    } catch (err: unknown) {
      setConnected(false);
      setError(err instanceof Error ? err.message : "Failed to load chat history");
    } finally {
      setLoadingThread(false);
    }
  }

  async function handleCreateSession(e: FormEvent) {
    e.preventDefault();
    setCreating(true);
    setError(null);
    try {
      const created = await createChatSession({
        customer_name: "Eval Customer",
        brand: newBrand,
        city: newCity,
        reason_code: newReason,
        language: newLang,
        cod_amount: 699,
        use_live_sandbox: false,
      });
      setShowNewForm(false);
      setDraft("");
      setActiveSession(created);
      setMobileShowList(false);
      setSessions((prev) => [created, ...prev.filter((s) => s.conversation_id !== created.conversation_id)]);
      setConnected(true);
    } catch (err: unknown) {
      setConnected(false);
      setError(err instanceof Error ? err.message : "Could not create session");
    } finally {
      setCreating(false);
    }
  }

  async function handleSend(textToSend?: string) {
    const content = (textToSend ?? draft).trim();
    if (!content || !activeSession || sending) return;
    setSending(true);
    setError(null);
    if (!textToSend) setDraft("");
    try {
      const resp = await sendCustomerMessage(activeSession.conversation_id, content);
      setActiveSession(resp.session);
      setSessions((prev) =>
        prev.map((s) => (s.conversation_id === resp.session.conversation_id ? resp.session : s))
      );
      setConnected(true);
    } catch (err: unknown) {
      setConnected(false);
      setError(err instanceof Error ? err.message : "Message failed to send. Check backend connection.");
      if (!textToSend) setDraft(content);
    } finally {
      setSending(false);
    }
  }

  function openNewChatForm() {
    setShowNewForm(true);
    setMobileShowList(true);
    setActiveSession(null);
    setDraft("");
    setError(null);
  }

  const isTerminalState =
    activeSession?.state === "OPTED_OUT" ||
    activeSession?.state === "CLOSED_POLITELY" ||
    activeSession?.state === "RESOLVED";

  const isInputLocked = !activeSession || sending || isTerminalState;

  return (
    <div className="wa-container">
      {/* Left Sidebar: Shipment Conversations */}
      <aside className={`wa-sidebar ${mobileShowList ? "mobile-open" : ""}`}>
        <div className="wa-sidebar-header">
          <div>
            <strong>Dellivery Shipments</strong>
            <span className={`wa-conn-dot ${connected ? "online" : "offline"}`}>
              {connected ? "Connected" : "Disconnected"}
            </span>
          </div>
          <button
            className="wa-new-btn"
            onClick={() => (showNewForm ? setShowNewForm(false) : openNewChatForm())}
          >
            {showNewForm ? "Close" : "+ New Chat"}
          </button>
        </div>

        {showNewForm && (
          <form className="wa-new-form" onSubmit={handleCreateSession}>
            <label>
              Brand
              <input value={newBrand} onChange={(e) => setNewBrand(e.target.value)} required />
            </label>
            <label>
              City
              <input value={newCity} onChange={(e) => setNewCity(e.target.value)} required />
            </label>
            <label>
              Language
              <select value={newLang} onChange={(e) => setNewLang(e.target.value as SupportedLanguage)}>
                <option value="en">English (en)</option>
                <option value="hi">Hindi (हिन्दी)</option>
                <option value="hinglish">Hinglish (Roman)</option>
                <option value="ta">Tamil (தமிழ்)</option>
              </select>
            </label>
            <label>
              NDR Reason
              <select value={newReason} onChange={(e) => setNewReason(e.target.value)}>
                {REASON_OPTIONS.map((r) => (
                  <option key={r} value={r}>
                    {r}
                  </option>
                ))}
              </select>
            </label>
            <button type="submit" className="wa-create-submit" disabled={creating}>
              {creating ? "Creating..." : "Start Customer Chat"}
            </button>
          </form>
        )}

        <div className="wa-session-list">
          {loadingSessions && <p className="wa-empty">Loading shipment conversations...</p>}
          {!loadingSessions && sessions.length === 0 && (
            <div className="wa-empty">
              <p>No shipment chats yet.</p>
              <button className="wa-create-submit" onClick={() => setShowNewForm(true)}>
                Create Evaluation Chat Session
              </button>
            </div>
          )}
          {sessions.map((s) => (
            <button
              key={s.conversation_id}
              className={`wa-session-item ${activeSession?.conversation_id === s.conversation_id ? "selected" : ""}`}
              onClick={() => void handleSelectSession(s.conversation_id)}
            >
              <div className="wa-session-top">
                <span className="wa-brand">{s.brand}</span>
                <span className={`wa-status-pill ${statusClass(s.state)}`}>{s.state}</span>
              </div>
              <div className="wa-session-meta">
                <span>{s.awb}</span> · <span>{s.active_language.toUpperCase()}</span> · <span>₹{s.cod_amount}</span>
              </div>
              <div className="wa-session-preview">{s.last_message_preview || s.reason_code}</div>
            </button>
          ))}
        </div>
      </aside>

      {/* Right Pane: WhatsApp-style Chat */}
      <section className="wa-chat-pane">
        {!connected && (
          <div className="wa-banner wa-banner-error">
            <span>Disconnected from backend API. {error}</span>
            <button onClick={() => void refreshSessions(activeSession?.conversation_id)}>Retry</button>
          </div>
        )}

        {activeSession ? (
          <>
            <header className="wa-chat-header">
              <button className="wa-mobile-back" onClick={() => setMobileShowList(true)}>
                ← Chats
              </button>
              <div className="wa-avatar">D</div>
              <div className="wa-header-info">
                <div className="wa-header-title">
                  Dellivery Support · {activeSession.brand} ({activeSession.awb})
                </div>
                <div className="wa-header-sub">
                  COD ₹{activeSession.cod_amount} · {activeSession.city} · {activeSession.reason_code}
                </div>
              </div>
              <span className={`wa-status-pill ${statusClass(activeSession.state)}`}>{activeSession.state}</span>
              <button
                type="button"
                className="wa-new-btn"
                onClick={openNewChatForm}
                style={{ marginLeft: "0.25rem", background: "rgba(255,255,255,0.18)" }}
              >
                + New Chat
              </button>
            </header>

            <div className="wa-context-bar">
              <span>Shipment: <strong>{activeSession.shipment_status}</strong></span>
              <span>Mode: <strong>{activeSession.control_mode}</strong></span>
              <span>Language: <strong>{activeSession.active_language}</strong></span>
              {activeSession.resolution_outcome && (
                <span>Outcome: <strong>{activeSession.resolution_outcome}</strong></span>
              )}
            </div>

            {activeSession.state === "OPTED_OUT" && (
              <div className="wa-banner wa-banner-warn">
                <span>You have opted out (STOP). All automated and follow-up messages are permanently suppressed.</span>
                <button type="button" className="wa-new-btn" onClick={openNewChatForm}>
                  + New Chat
                </button>
              </div>
            )}
            {activeSession.state === "RESOLVED" && (
              <div className="wa-banner wa-banner-info">
                <span>This delivery request is resolved ({activeSession.resolution_outcome ?? "completed"}).</span>
                <button type="button" className="wa-new-btn" onClick={openNewChatForm}>
                  + New Chat
                </button>
              </div>
            )}
            {activeSession.state === "HUMAN_TAKEOVER" && (
              <div className="wa-banner wa-banner-info">
                Human NDR desk agent has taken over this chat. Automated AI replies are paused.
              </div>
            )}
            {error && connected && (
              <div className="wa-banner wa-banner-error">
                <span>{error}</span>
              </div>
            )}

            <div className="wa-messages">
              {loadingThread && <p className="wa-empty">Loading conversation history...</p>}
              {activeSession.messages?.map((m) => (
                <div key={m.id} className={`wa-bubble-row ${m.direction === "inbound" ? "customer" : "assistant"}`}>
                  <div className="wa-bubble">
                    <div className="wa-bubble-text">{m.content}</div>
                    <div className="wa-bubble-meta">
                      <span>{m.sender_type === "customer" ? "You" : "Dellivery"}</span>
                      {m.detected_language && <span>· {m.detected_language}</span>}
                      <span>· {formatTime(m.created_at)}</span>
                    </div>
                  </div>
                </div>
              ))}
              {sending && (
                <div className="wa-bubble-row assistant">
                  <div className="wa-bubble wa-typing">Dellivery Assistant is typing...</div>
                </div>
              )}
              <div ref={endRef} />
            </div>

            <div className="wa-quick-replies">
              {QUICK_REPLIES.map((q) => (
                <button
                  key={q.label}
                  type="button"
                  className="wa-chip"
                  disabled={isInputLocked}
                  onClick={() => void handleSend(q.text)}
                >
                  {q.label}
                </button>
              ))}
            </div>

            <form
              className="wa-composer"
              onSubmit={(e) => {
                e.preventDefault();
                void handleSend();
              }}
            >
              <input
                type="text"
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                disabled={isInputLocked}
                placeholder={
                  activeSession.state === "OPTED_OUT"
                    ? "Messaging disabled after STOP opt-out — click + New Chat"
                    : activeSession.state === "RESOLVED"
                    ? "Conversation resolved — click + New Chat to start a fresh chat"
                    : "Type a message in English, Hindi, Hinglish, or Tamil..."
                }
              />
              <button type="submit" disabled={isInputLocked || !draft.trim()}>
                {sending ? "..." : "Send"}
              </button>
            </form>
          </>
        ) : (
          <div className="wa-empty-pane">
            <h3>Dellivery Customer Delivery Chat</h3>
            <p>Select a shipment conversation or click <strong>+ New Chat</strong> to start an evaluation session.</p>
          </div>
        )}
      </section>
    </div>
  );
}
