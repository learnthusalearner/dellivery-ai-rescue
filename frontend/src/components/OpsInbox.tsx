import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  getOpsConversation,
  getShipmentTimeline,
  listOpsConversations,
  resumeOpsConversation,
  sendOpsAgentMessage,
  takeoverOpsConversation,
  type OpsConversationDetail,
  type OpsConversationSummary,
  type TimelineEventItem,
} from "../api/client";

export function OpsInbox({ opsToken }: { opsToken: string }) {
  const [items, setItems] = useState<OpsConversationSummary[]>([]);
  const [selected, setSelected] = useState<OpsConversationDetail | null>(null);
  const [timeline, setTimeline] = useState<TimelineEventItem[]>([]);
  const [stateFilter, setStateFilter] = useState("");
  const [langFilter, setLangFilter] = useState("");
  const [modeFilter, setModeFilter] = useState("");
  const [brandFilter, setBrandFilter] = useState("");
  const [agentReply, setAgentReply] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const listReqId = useRef(0);

  const loadList = useCallback(async () => {
    const reqId = ++listReqId.current;
    if (!opsToken.trim()) {
      setItems([]);
      setSelected(null);
      setTimeline([]);
      setErr("Enter an Operations Auth Token above to view the Ops Inbox.");
      return;
    }
    try {
      const data = await listOpsConversations(opsToken, {
        state: stateFilter || undefined,
        language: langFilter || undefined,
        control_mode: modeFilter || undefined,
        brand: brandFilter || undefined,
      });
      if (reqId !== listReqId.current) return;
      setItems(data);
      setErr(null);
    } catch (e: unknown) {
      if (reqId !== listReqId.current) return;
      setItems([]);
      setSelected(null);
      setTimeline([]);
      setErr(e instanceof Error ? e.message : "Failed to load ops inbox");
    }
  }, [opsToken, stateFilter, langFilter, modeFilter, brandFilter]);

  const loadDetail = useCallback(
    async (id: string) => {
      try {
        const detail = await getOpsConversation(opsToken, id);
        setSelected(detail);
        const tl = await getShipmentTimeline(opsToken, detail.awb);
        setTimeline(tl);
        setErr(null);
      } catch (e: unknown) {
        setErr(e instanceof Error ? e.message : "Failed to load thread detail");
      }
    },
    [opsToken]
  );

  useEffect(() => {
    void loadList();
  }, [loadList]);

  async function handleTakeover() {
    if (!selected) return;
    setBusy(true);
    try {
      await takeoverOpsConversation(opsToken, selected.id, "Ops desk manual takeover");
      await loadList();
      await loadDetail(selected.id);
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : "Takeover failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleResume() {
    if (!selected) return;
    setBusy(true);
    try {
      await resumeOpsConversation(opsToken, selected.id, "Ops desk resumed AI");
      await loadList();
      await loadDetail(selected.id);
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : "Resume AI failed");
    } finally {
      setBusy(false);
    }
  }

  async function handleSendAgentReply(e: FormEvent) {
    e.preventDefault();
    if (!selected || !agentReply.trim()) return;
    setBusy(true);
    try {
      await sendOpsAgentMessage(opsToken, selected.id, agentReply.trim());
      setAgentReply("");
      await loadDetail(selected.id);
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : "Agent reply failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="card" style={{ marginBottom: "1.25rem" }}>
      <h2>Operations Conversation Inbox &amp; Human Takeover</h2>
      <div className="ops-toolbar" style={{ flexWrap: "wrap" }}>
        <select value={stateFilter} onChange={(e) => setStateFilter(e.target.value)} aria-label="Filter by state">
          <option value="">All States</option>
          <option value="OUTREACH_SIMULATED">OUTREACH_SIMULATED</option>
          <option value="ACTIVE_AI">ACTIVE_AI</option>
          <option value="AWAITING_CONFIRMATION">AWAITING_CONFIRMATION</option>
          <option value="ESCALATED_TO_OPS">ESCALATED_TO_OPS</option>
          <option value="HUMAN_TAKEOVER">HUMAN_TAKEOVER</option>
          <option value="RESOLVED">RESOLVED</option>
          <option value="OPTED_OUT">OPTED_OUT</option>
        </select>
        <select value={langFilter} onChange={(e) => setLangFilter(e.target.value)} aria-label="Filter by language">
          <option value="">All Languages</option>
          <option value="en">en</option>
          <option value="hi">hi</option>
          <option value="hinglish">hinglish</option>
          <option value="ta">ta</option>
        </select>
        <select value={modeFilter} onChange={(e) => setModeFilter(e.target.value)} aria-label="Filter by control mode">
          <option value="">All Modes</option>
          <option value="AI">AI</option>
          <option value="HUMAN">HUMAN</option>
        </select>
        <input
          className="token-input"
          value={brandFilter}
          onChange={(e) => setBrandFilter(e.target.value)}
          placeholder="Filter Brand (e.g. boAt)"
        />
        <button className="btn" onClick={() => void loadList()}>
          Apply Filters
        </button>
      </div>

      {err && <p className="error">{err}</p>}

      <div className="grid">
        <div>
          <h3>Conversations ({items.length})</h3>
          {items.length === 0 && <p className="subtitle">No matching conversations.</p>}
          <div style={{ maxHeight: "340px", overflowY: "auto", border: "1px solid #e2e8f0", borderRadius: "8px" }}>
            {items.map((item) => (
              <button
                key={item.id}
                className={`wa-session-item ${selected?.id === item.id ? "selected" : ""}`}
                onClick={() => void loadDetail(item.id)}
              >
                <div className="wa-session-top">
                  <span className="wa-brand">
                    {item.brand} · {item.awb}
                  </span>
                  <span className="wa-status-pill st-active">{item.state}</span>
                </div>
                <div className="wa-session-meta">
                  Mode: <strong>{item.control_mode}</strong> · {item.active_language} · {item.masked_phone}
                </div>
              </button>
            ))}
          </div>
        </div>

        <div>
          <h3>Conversation &amp; Timeline Detail</h3>
          {!selected ? (
            <p className="subtitle">Select a conversation to view transcript, takeover controls, and shipment timeline.</p>
          ) : (
            <>
              <div className="ops-toolbar">
                <span>
                  <strong>{selected.awb}</strong> ({selected.state} · {selected.control_mode})
                </span>
                {selected.control_mode === "AI" ? (
                  <button className="wa-new-btn" disabled={busy} onClick={() => void handleTakeover()}>
                    Take Over (Pause AI)
                  </button>
                ) : (
                  <button className="btn" disabled={busy} onClick={() => void handleResume()}>
                    Resume AI
                  </button>
                )}
              </div>

              <div style={{ maxHeight: "170px", overflowY: "auto", background: "#f8fafc", padding: "0.6rem", borderRadius: "8px", marginBottom: "0.6rem", fontSize: "0.82rem" }}>
                {selected.messages.map((m) => (
                  <div key={m.id} style={{ marginBottom: "0.35rem" }}>
                    <strong>{m.sender_type}:</strong> {m.content}
                  </div>
                ))}
              </div>

              {selected.control_mode === "HUMAN" && (
                <form className="ops-toolbar" onSubmit={handleSendAgentReply}>
                  <input
                    className="token-input"
                    style={{ flex: 1 }}
                    value={agentReply}
                    onChange={(e) => setAgentReply(e.target.value)}
                    placeholder="Send manual agent reply..."
                  />
                  <button className="wa-new-btn" type="submit" disabled={busy || !agentReply.trim()}>
                    Send Reply
                  </button>
                </form>
              )}

              <h3>Shipment Event Timeline ({timeline.length})</h3>
              <div style={{ maxHeight: "140px", overflowY: "auto", fontSize: "0.76rem", color: "#334155" }}>
                {timeline.map((ev) => (
                  <div key={ev.id} style={{ padding: "0.2rem 0", borderBottom: "1px solid #f1f5f9" }}>
                    <strong>{ev.event_type}</strong> ({ev.actor_type})
                    {ev.operation_status ? ` · ${ev.operation_status}` : ""}
                    {ev.idempotency_key ? ` · key:${ev.idempotency_key.slice(0, 18)}…` : ""}
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </div>
    </section>
  );
}
