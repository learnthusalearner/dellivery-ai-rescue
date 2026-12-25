from statistics import mean, median
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.time_utils import ensure_utc
from app.db.models import (
    Conversation,
    CostRecord,
    HumanAgentAssignment,
    NDREvent,
    Shipment,
    TMSActionLog,
)

SUCCEEDED_ACTION_STATUSES = ("SUCCEEDED", "SUCCEEDED_RECONCILED")
RESCUE_ACTION_TYPES = ("reattempt", "address", "payment_mode")
ACTUAL_RTO_STATUSES = ("RTO_CONFIRMED", "RTO_COMPLETED")

METRIC_FORMULAS: dict[str, str] = {
    "total_ndr_events_processed": "COUNT(ndr_events)",
    "customer_contact_rate": "COUNT(conversations WHERE first_outbound_at IS NOT NULL) / total_ndr_events_processed",
    "successful_customer_conversations": "COUNT(conversations WHERE state = 'RESOLVED')",
    "scheduled_reattempts": "COUNT(DISTINCT ndr_id in tms_action_logs WHERE action_type = 'reattempt' AND status IN ('SUCCEEDED', 'SUCCEEDED_RECONCILED'))",
    "rescued_shipments": "COUNT(DISTINCT awb WHERE shipment.current_status = 'DELIVERED' AND has succeeded rescue action [reattempt|address|payment_mode])",
    "rto_rate": "actual_rto_count / total_ndr_events_processed (NDR-cohort observed RTO rate; overall brand COD denominator is external)",
    "reattempt_success_rate": "delivered_after_reattempt_count / scheduled_reattempts (null if scheduled_reattempts = 0)",
    "median_resolution_time_minutes": "MEDIAN((conversation.resolved_at - ndr.attempted_at) in minutes) across resolved conversations",
    "average_resolution_time_minutes": "MEAN((conversation.resolved_at - ndr.attempted_at) in minutes) across resolved conversations",
    "cost_per_rescued_shipment_inr": "known_total_cost_inr / rescued_shipments (null if rescued_shipments = 0 or no cost components available)",
    "human_escalation_rate": "COUNT(DISTINCT conversations escalated to ops or assigned to human agent) / total_ndr_events_processed",
}

PILOT_TARGETS: dict[str, Any] = {
    "note": "4-week targets from client_brief.md (projected goals, strictly separated from observed metrics)",
    "rto_rate_target_max": 0.24,
    "reattempt_success_rate_target_min": 0.70,
    "median_resolution_time_minutes_target_max": 120.0,
    "outreach_sla_minutes": 30.0,
    "cost_per_rescued_shipment_inr_target_max": 10.0,
}


def record_llm_cost(
    db: Session,
    *,
    conversation_id: str | None,
    provider: str,
    input_tokens: int,
    output_tokens: int,
    settings: Settings | None = None,
) -> CostRecord | None:
    """Persist an LLM CostRecord using configured INR pricing (skips if pricing is unconfigured)."""
    cfg = settings or get_settings()
    if cfg.llm_input_cost_per_1k_inr is None or cfg.llm_output_cost_per_1k_inr is None:
        return None
    cost_inr = (input_tokens / 1000.0) * cfg.llm_input_cost_per_1k_inr + (
        output_tokens / 1000.0
    ) * cfg.llm_output_cost_per_1k_inr
    rec = CostRecord(
        conversation_id=conversation_id,
        category="llm",
        provider=provider,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_inr=round(cost_inr, 6),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


def record_cost_event(
    db: Session,
    *,
    conversation_id: str | None,
    category: str,
    provider: str,
    cost_inr: float,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> CostRecord:
    """Persist an explicit measured cost record (llm | messaging | infra | ops_other)."""
    rec = CostRecord(
        conversation_id=conversation_id,
        category=category,
        provider=provider,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_inr=round(cost_inr, 6),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


def _build_cost_component(
    *,
    measured_records: list[CostRecord],
    configured_unit_rate: float | None,
    unit_count: int,
    unit_label: str,
    unavailable_reason: str,
) -> dict[str, Any]:
    """Return measured cost, configured cost, or explicit 'unknown' (never 0 when unavailable)."""
    if measured_records:
        total = round(sum(r.cost_inr for r in measured_records), 4)
        return {
            "status": "measured",
            "amount_inr": total,
            "record_count": len(measured_records),
            "detail": f"Summed from {len(measured_records)} persisted cost_records",
        }
    if configured_unit_rate is not None:
        total = round(configured_unit_rate * unit_count, 4)
        return {
            "status": "configured",
            "amount_inr": total,
            "record_count": 0,
            "detail": f"{configured_unit_rate} INR x {unit_count} {unit_label}",
        }
    return {
        "status": "unknown",
        "amount_inr": None,
        "record_count": 0,
        "detail": unavailable_reason,
    }


def compute_analytics_summary(
    db: Session,
    *,
    brand: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Compute all 10 required business KPIs and honest cost breakdown from persisted DB tables."""
    cfg = settings or get_settings()

    # Load NDRs joined with Shipments (optional brand filter)
    ndr_stmt = select(NDREvent, Shipment).join(Shipment, NDREvent.awb == Shipment.awb)
    if brand:
        ndr_stmt = ndr_stmt.where(Shipment.brand == brand)
    ndr_rows = db.execute(ndr_stmt).all()

    ndr_ids = [ndr.ndr_id for ndr, _ in ndr_rows]
    awb_to_shipment: dict[str, Shipment] = {ship.awb: ship for _, ship in ndr_rows}
    ndr_map: dict[str, NDREvent] = {ndr.ndr_id: ndr for ndr, _ in ndr_rows}

    total_ndrs = len(ndr_ids)

    if ndr_ids:
        conversations = db.scalars(select(Conversation).where(Conversation.ndr_id.in_(ndr_ids))).all()
        conv_ids = [c.id for c in conversations]
        actions = db.scalars(select(TMSActionLog).where(TMSActionLog.ndr_id.in_(ndr_ids))).all()
        assignments = (
            db.scalars(select(HumanAgentAssignment).where(HumanAgentAssignment.conversation_id.in_(conv_ids))).all()
            if conv_ids
            else []
        )
        costs = (
            db.scalars(
                select(CostRecord).where(
                    (CostRecord.conversation_id.in_(conv_ids)) | (CostRecord.conversation_id.is_(None))
                )
            ).all()
            if conv_ids
            else db.scalars(select(CostRecord).where(CostRecord.conversation_id.is_(None))).all()
        )
    else:
        conversations = []
        actions = []
        assignments = []
        costs = []

    # 1 & 2. Contact rate (confirmed real outbound only; simulated tracked separately)
    confirmed_contacted = sum(1 for c in conversations if c.first_outbound_at is not None)
    simulated_outreach = sum(1 for c in conversations if c.state == "OUTREACH_SIMULATED")
    contact_rate = round(confirmed_contacted / total_ndrs, 4) if total_ndrs > 0 else None

    # 3. Successful customer conversations
    successful_conversations = sum(1 for c in conversations if c.state == "RESOLVED")

    # 4. Scheduled reattempts vs. Confirmed rescued shipments (strictly separated!)
    succeeded_reattempt_awbs = {
        a.awb for a in actions if a.action_type == "reattempt" and a.status in SUCCEEDED_ACTION_STATUSES
    }
    succeeded_rescue_action_awbs = {
        a.awb for a in actions if a.action_type in RESCUE_ACTION_TYPES and a.status in SUCCEEDED_ACTION_STATUSES
    }
    scheduled_reattempts = len(succeeded_reattempt_awbs)

    delivered_after_reattempt = sum(
        1
        for awb in succeeded_reattempt_awbs
        if awb in awb_to_shipment and awb_to_shipment[awb].current_status == "DELIVERED"
    )
    rescued_shipments = sum(
        1
        for awb in succeeded_rescue_action_awbs
        if awb in awb_to_shipment and awb_to_shipment[awb].current_status == "DELIVERED"
    )

    # 5. Actual RTO outcomes vs. Predicted RTO risk (strictly separated!)
    actual_rto_awbs = {
        awb for awb, ship in awb_to_shipment.items() if ship.current_status in ACTUAL_RTO_STATUSES
    }
    actual_rto_count = len(actual_rto_awbs)
    rto_rate = round(actual_rto_count / total_ndrs, 4) if total_ndrs > 0 else None

    predicted_rto_risk_count = sum(
        1
        for c in conversations
        if c.awb not in actual_rto_awbs
        and awb_to_shipment[c.awb].current_status != "DELIVERED"
        and (
            c.state in {"ESCALATED_TO_OPS", "OPTED_OUT", "CLOSED_POLITELY", "SUPPRESSED_OPT_OUT"}
            or ndr_map[c.ndr_id].attempt_no >= 2
        )
    )

    # 6. Reattempt success rate (confirmed delivered / scheduled reattempts)
    reattempt_success_rate = (
        round(delivered_after_reattempt / scheduled_reattempts, 4) if scheduled_reattempts > 0 else None
    )

    # 7 & 8. Median & Average resolution time (minutes)
    resolution_durations_min: list[float] = []
    for c in conversations:
        if c.resolved_at is not None and c.ndr_id in ndr_map:
            delta_min = (ensure_utc(c.resolved_at) - ensure_utc(ndr_map[c.ndr_id].attempted_at)).total_seconds() / 60.0
            if delta_min >= 0:
                resolution_durations_min.append(delta_min)

    median_resolution_min = round(median(resolution_durations_min), 2) if resolution_durations_min else None
    average_resolution_min = round(mean(resolution_durations_min), 2) if resolution_durations_min else None

    # 10. Human escalation rate
    assigned_conv_ids = {a.conversation_id for a in assignments}
    escalated_conv_ids = {
        c.id for c in conversations if c.state in {"ESCALATED_TO_OPS", "HUMAN_TAKEOVER"} or c.id in assigned_conv_ids
    }
    human_escalation_count = len(escalated_conv_ids)
    human_escalation_rate = round(human_escalation_count / total_ndrs, 4) if total_ndrs > 0 else None

    # 9. Cost tracking & Cost per rescued shipment (unknown != 0!)
    llm_records = [r for r in costs if r.category == "llm"]
    msg_records = [r for r in costs if r.category == "messaging"]
    infra_records = [r for r in costs if r.category == "infra"]
    ops_other_records = [r for r in costs if r.category == "ops_other"]

    llm_comp = (
        _build_cost_component(
            measured_records=llm_records,
            configured_unit_rate=None,
            unit_count=0,
            unit_label="calls",
            unavailable_reason=(
                "Local deterministic NLU active (0 external LLM calls)"
                if cfg.llm_provider == "none"
                else "LLM pricing not configured (set LLM_INPUT_COST_PER_1K_INR & LLM_OUTPUT_COST_PER_1K_INR)"
            ),
        )
        if (llm_records or cfg.llm_provider != "none")
        else {
            "status": "measured",
            "amount_inr": 0.0,
            "record_count": 0,
            "detail": "External LLM disabled (LLM_PROVIDER=none; 0 external tokens used)",
        }
    )

    msg_comp = _build_cost_component(
        measured_records=msg_records,
        configured_unit_rate=cfg.messaging_cost_per_conversation_inr,
        unit_count=confirmed_contacted,
        unit_label="confirmed customer conversations",
        unavailable_reason="No production messaging BSP pricing configured (MESSAGING_COST_PER_CONVERSATION_INR unset)",
    )
    infra_comp = _build_cost_component(
        measured_records=infra_records,
        configured_unit_rate=cfg.infra_cost_per_ndr_inr,
        unit_count=total_ndrs,
        unit_label="NDR events",
        unavailable_reason="Infrastructure unit cost not configured (INFRA_COST_PER_NDR_INR unset)",
    )
    ops_comp = _build_cost_component(
        measured_records=ops_other_records,
        configured_unit_rate=cfg.ops_other_cost_per_ndr_inr,
        unit_count=total_ndrs,
        unit_label="NDR events",
        unavailable_reason="Other operational cost not configured (OPS_OTHER_COST_PER_NDR_INR unset)",
    )

    components = {
        "llm": llm_comp,
        "messaging": msg_comp,
        "infrastructure": infra_comp,
        "ops_other": ops_comp,
    }
    unknown_components = [k for k, v in components.items() if v["status"] == "unknown"]
    known_amounts = [v["amount_inr"] for v in components.values() if v["amount_inr"] is not None]

    if not known_amounts:
        cost_completeness = "unknown"
        known_total_cost_inr: float | None = None
    elif unknown_components:
        cost_completeness = "partial"
        known_total_cost_inr = round(sum(known_amounts), 4)
    else:
        cost_completeness = "complete"
        known_total_cost_inr = round(sum(known_amounts), 4)

    cost_per_rescued_inr = (
        round(known_total_cost_inr / rescued_shipments, 4)
        if (known_total_cost_inr is not None and rescued_shipments > 0)
        else None
    )
    exceeds_cost_threshold = (
        (cost_per_rescued_inr > cfg.cost_alert_threshold_inr) if cost_per_rescued_inr is not None else None
    )

    return {
        "scope": {"brand_filter": brand, "data_basis": "observed_persisted_database_only"},
        "observed": {
            "total_ndr_events_processed": total_ndrs,
            "confirmed_customer_contacts": confirmed_contacted,
            "simulated_outreach_count": simulated_outreach,
            "customer_contact_rate": contact_rate,
            "successful_customer_conversations": successful_conversations,
            "scheduled_reattempts": scheduled_reattempts,
            "rescue_actions_applied": len(succeeded_rescue_action_awbs),
            "rescued_shipments": rescued_shipments,
            "delivered_after_reattempt": delivered_after_reattempt,
            "actual_rto_count": actual_rto_count,
            "rto_rate": rto_rate,
            "predicted_rto_risk_count": predicted_rto_risk_count,
            "reattempt_success_rate": reattempt_success_rate,
            "median_resolution_time_minutes": median_resolution_min,
            "average_resolution_time_minutes": average_resolution_min,
            "human_escalation_count": human_escalation_count,
            "human_escalation_rate": human_escalation_rate,
        },
        "costs": {
            "completeness": cost_completeness,
            "unknown_components": unknown_components,
            "known_total_cost_inr": known_total_cost_inr,
            "cost_per_rescued_shipment_inr": cost_per_rescued_inr,
            "denominator_rescued_shipments": rescued_shipments,
            "cost_alert_threshold_inr": cfg.cost_alert_threshold_inr,
            "exceeds_cost_threshold": exceeds_cost_threshold,
            "components": components,
            "llm_tokens": {
                "input_tokens": sum(r.input_tokens for r in llm_records),
                "output_tokens": sum(r.output_tokens for r in llm_records),
            },
        },
        "pilot_targets": PILOT_TARGETS,
        "formulas": METRIC_FORMULAS,
    }
