import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  fetchAnalyticsSummary,
  fetchSystemHealth,
  type AnalyticsSummary,
  type SystemHealth,
} from "./api/client";
import { OpsInbox } from "./components/OpsInbox";
import { WhatsAppChat } from "./components/WhatsAppChat";

function fmtPct(v: number | null): string {
  return v === null ? "N/A" : `${(v * 100).toFixed(1)}%`;
}

function fmtInr(v: number | null): string {
  return v === null ? "UNKNOWN" : `₹${v.toFixed(2)}`;
}

function fmtMins(v: number | null): string {
  return v === null ? "N/A" : `${v.toFixed(1)} min`;
}

export function App() {
  const [activeTab, setActiveTab] = useState<"chat" | "ops">("chat");
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [analytics, setAnalytics] = useState<AnalyticsSummary | null>(null);
  const initialToken = import.meta.env.DEV ? (import.meta.env.VITE_DEV_OPS_TOKEN ?? "") : "";
  const [opsTokenDraft, setOpsTokenDraft] = useState<string>(initialToken);
  const [opsToken, setOpsToken] = useState<string>(initialToken);
  const [healthErr, setHealthErr] = useState<string | null>(null);
  const [analyticsErr, setAnalyticsErr] = useState<string | null>(null);
  const analyticsReqId = useRef(0);

  const loadAnalytics = useCallback((token: string) => {
    const reqId = ++analyticsReqId.current;
    const trimmed = token.trim();
    if (!trimmed) {
      setAnalytics(null);
      setAnalyticsErr("Enter an Operations Auth Token above to load analytics and Ops Inbox.");
      return;
    }
    fetchAnalyticsSummary(trimmed)
      .then((data) => {
        if (reqId !== analyticsReqId.current) return;
        setAnalytics(data);
        setAnalyticsErr(null);
      })
      .catch((err: unknown) => {
        if (reqId !== analyticsReqId.current) return;
        setAnalytics(null);
        setAnalyticsErr(err instanceof Error ? err.message : "Unable to load analytics");
      });
  }, []);

  useEffect(() => {
    fetchSystemHealth()
      .then((data) => {
        setHealth(data);
        setHealthErr(null);
      })
      .catch((err: unknown) => {
        setHealthErr(err instanceof Error ? err.message : "Unable to reach backend API");
      });
  }, []);

  useEffect(() => {
    if (activeTab === "ops") {
      loadAnalytics(opsToken);
    }
  }, [activeTab, loadAnalytics, opsToken]);

  function handleApplyOpsToken(e: FormEvent) {
    e.preventDefault();
    const trimmed = opsTokenDraft.trim();
    setOpsToken(trimmed);
    loadAnalytics(trimmed);
  }

  return (
    <div className="shell">
      <header className="topbar">
        <div>
          <h1>Dellivery NDR Rescue Pilot</h1>
          <p className="subtitle">Multilingual Customer Delivery Chat &amp; Operations Analytics</p>
        </div>
        <div className="topbar-actions">
          <nav className="tab-group" aria-label="Workspace views">
            <button
              className={`tab-btn ${activeTab === "chat" ? "active" : ""}`}
              onClick={() => setActiveTab("chat")}
            >
              Customer Chat
            </button>
            <button
              className={`tab-btn ${activeTab === "ops" ? "active" : ""}`}
              onClick={() => {
                setActiveTab("ops");
                loadAnalytics(opsToken);
              }}
            >
              Ops Analytics
            </button>
          </nav>
          <span className={`badge ${health?.status === "ok" ? "ok" : "warn"}`}>
            {health ? `API: ${health.status.toUpperCase()}` : healthErr ? "API OFFLINE" : "CHECKING..."}
          </span>
        </div>
      </header>

      {activeTab === "chat" ? (
        <WhatsAppChat />
      ) : (
        <>
          <form className="ops-toolbar" onSubmit={handleApplyOpsToken}>
            <input
              className="token-input"
              type="password"
              value={opsTokenDraft}
              onChange={(e) => setOpsTokenDraft(e.target.value)}
              placeholder="Ops Auth Token"
              aria-label="Ops Auth Token"
            />
            <button className="btn" type="submit">
              Apply &amp; Refresh
            </button>
          </form>
          <OpsInbox opsToken={opsToken} />
          <main className="grid">
            <section className="card">
              <h2>Observed Pilot Metrics (Persisted DB Only)</h2>
              {analyticsErr && <p className="error">{analyticsErr}</p>}
              {analytics && (
                <dl className="kv">
                  <dt>Total NDRs Processed</dt>
                  <dd>{analytics.observed.total_ndr_events_processed}</dd>
                  <dt>Customer Contact Rate</dt>
                  <dd>
                    {fmtPct(analytics.observed.customer_contact_rate)} ({analytics.observed.confirmed_customer_contacts}{" "}
                    confirmed; {analytics.observed.simulated_outreach_count} simulated)
                  </dd>
                  <dt>Successful Conversations</dt>
                  <dd>{analytics.observed.successful_customer_conversations}</dd>
                  <dt>Scheduled Reattempts</dt>
                  <dd>{analytics.observed.scheduled_reattempts}</dd>
                  <dt>Confirmed Rescued Shipments</dt>
                  <dd>{analytics.observed.rescued_shipments} (final DELIVERED after rescue)</dd>
                  <dt>Reattempt Success Rate</dt>
                  <dd>{fmtPct(analytics.observed.reattempt_success_rate)}</dd>
                  <dt>Actual RTO / Rate</dt>
                  <dd>
                    {analytics.observed.actual_rto_count} ({fmtPct(analytics.observed.rto_rate)}) · Predicted Risk:{" "}
                    {analytics.observed.predicted_rto_risk_count}
                  </dd>
                  <dt>Median / Avg Resolve Time</dt>
                  <dd>
                    {fmtMins(analytics.observed.median_resolution_time_minutes)} /{" "}
                    {fmtMins(analytics.observed.average_resolution_time_minutes)}
                  </dd>
                  <dt>Human Escalation Rate</dt>
                  <dd>
                    {fmtPct(analytics.observed.human_escalation_rate)} ({analytics.observed.human_escalation_count})
                  </dd>
                </dl>
              )}
            </section>

            <section className="card">
              <h2>Cost Tracking &amp; Unit Economics</h2>
              {analytics && (
                <>
                  <dl className="kv">
                    <dt>Cost Completeness</dt>
                    <dd>{analytics.costs.completeness.toUpperCase()}</dd>
                    <dt>Known Total Cost</dt>
                    <dd>{fmtInr(analytics.costs.known_total_cost_inr)}</dd>
                    <dt>Cost / Rescued Shipment</dt>
                    <dd>
                      {fmtInr(analytics.costs.cost_per_rescued_shipment_inr)} (denom:{" "}
                      {analytics.costs.denominator_rescued_shipments})
                      {analytics.costs.exceeds_cost_threshold ? " — ALERT > ₹10" : ""}
                    </dd>
                  </dl>
                  <h3>Cost Components (Unknown ≠ ₹0)</h3>
                  <dl className="kv">
                    {Object.entries(analytics.costs.components).map(([name, comp]) => (
                      <div className="kv-row" key={name}>
                        <dt>{name}</dt>
                        <dd>
                          {comp.status === "unknown" ? "UNKNOWN" : fmtInr(comp.amount_inr)} ({comp.status})
                        </dd>
                      </div>
                    ))}
                  </dl>
                </>
              )}
            </section>

            <section className="card">
              <h2>4-Week Pilot Targets (Projected Goals)</h2>
              {analytics && (
                <dl className="kv">
                  <dt>RTO Rate Target</dt>
                  <dd>&lt; {(analytics.pilot_targets.rto_rate_target_max * 100).toFixed(0)}%</dd>
                  <dt>Reattempt Success Target</dt>
                  <dd>&gt; {(analytics.pilot_targets.reattempt_success_rate_target_min * 100).toFixed(0)}%</dd>
                  <dt>Median Resolve Target</dt>
                  <dd>&lt; {analytics.pilot_targets.median_resolution_time_minutes_target_max} min</dd>
                  <dt>Cost / Rescue Target</dt>
                  <dd>&le; ₹{analytics.pilot_targets.cost_per_rescued_shipment_inr_target_max.toFixed(2)}</dd>
                </dl>
              )}
            </section>

            <section className="card">
              <h2>System Health</h2>
              {healthErr && <p className="error">{healthErr}</p>}
              {health && (
                <dl className="kv">
                  <dt>Environment</dt>
                  <dd>{health.environment}</dd>
                  <dt>Database</dt>
                  <dd>{health.database}</dd>
                  <dt>Alembic Revision</dt>
                  <dd>{health.alembic_revision ?? "unmigrated"}</dd>
                  <dt>Delivery Timezone</dt>
                  <dd>{health.delivery_timezone}</dd>
                  <dt>Messaging Provider</dt>
                  <dd>{health.messaging_provider}</dd>
                </dl>
              )}
            </section>
          </main>
        </>
      )}
    </div>
  );
}
