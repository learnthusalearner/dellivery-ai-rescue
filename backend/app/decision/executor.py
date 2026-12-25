import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.time_utils import utc_now
from app.db.models import AuditEvent, Shipment, TMSActionLog
from app.security.pii import redact_pii_data
from app.timeline.service import append_shipment_timeline_event
from app.tms.client import (
    TMSAmbiguousWriteTimeoutError,
    TMSClient,
    TMSClientError,
    TMSValidationError,
    build_deterministic_idempotency_key,
)
from app.tms.schemas import (
    TMSAddressUpdateRequest,
    TMSPaymentModeRequest,
    TMSReattemptRequest,
    TMSRtoRequest,
    TMSShipmentActionResponse,
)

logger = logging.getLogger("app.decision.executor")

ACTIVE_OR_SUCCEEDED_STATUSES = (
    "PENDING",
    "IN_FLIGHT",
    "UNKNOWN_TIMEOUT",
    "SUCCEEDED",
    "SUCCEEDED_RECONCILED",
)

# Mutually exclusive action groups on the same shipment/NDR
CONFLICTING_ACTIONS: dict[str, tuple[str, ...]] = {
    "reattempt": ("reattempt", "rto"),
    "rto": ("rto", "reattempt"),
    "address": ("rto",),
    "payment_mode": ("rto",),
    "opt_out": (),
}

TERMINAL_SHIPMENT_STATES = frozenset({"RTO_CONFIRMED", "DELIVERED"})


@dataclass(frozen=True)
class ActionExecutionResult:
    status: str  # SUCCEEDED | UNKNOWN_TIMEOUT | FAILED_RETRYABLE | FAILED_VALIDATION | CONFLICT
    tms_action_id: str | None
    idempotency_key: str | None
    tms_response: TMSShipmentActionResponse | None = None
    error: str | None = None


class TMSActionExecutor:
    """Transactional outbox & idempotent executor for all TMS shipment write operations.

    - Persists TMSActionLog with deterministic Idempotency-Key BEFORE sending HTTP requests.
    - Prevents duplicate reattempts and conflicting actions (e.g., reattempt vs RTO).
    - Never assumes success when a request times out (records UNKNOWN_TIMEOUT).
    - Never stores raw API keys or unredacted PII in logs/audit trails.
    """

    def __init__(self, tms_client: TMSClient) -> None:
        self._tms = tms_client

    def _has_conflicting_action(self, db: Session, ndr_id: str, action_type: str) -> str | None:
        conflicts = CONFLICTING_ACTIONS.get(action_type, ())
        if not conflicts:
            return None
        existing = db.scalar(
            select(TMSActionLog).where(
                and_(
                    TMSActionLog.ndr_id == ndr_id,
                    TMSActionLog.action_type.in_(conflicts),
                    TMSActionLog.status.in_(ACTIVE_OR_SUCCEEDED_STATUSES),
                )
            )
        )
        if existing is not None:
            return f"Conflicting {existing.action_type} action ({existing.status}) already exists for NDR {ndr_id}."
        return None

    def execute_action(
        self,
        db: Session,
        *,
        ndr_id: str,
        awb: str,
        conversation_id: str | None,
        action_type: str,
        payload: dict[str, Any],
        actor_type: str = "ai",
        actor_id: str | None = None,
    ) -> ActionExecutionResult:
        shipment = db.get(Shipment, awb)
        if shipment is None:
            return ActionExecutionResult(status="FAILED_VALIDATION", tms_action_id=None, idempotency_key=None, error="Shipment not found")

        if action_type != "opt_out" and shipment.current_status in TERMINAL_SHIPMENT_STATES:
            return ActionExecutionResult(
                status="CONFLICT",
                tms_action_id=None,
                idempotency_key=None,
                error=f"Shipment {awb} is already in terminal state {shipment.current_status}.",
            )

        conflict_msg = self._has_conflicting_action(db, ndr_id, action_type)
        if conflict_msg:
            db.add(
                AuditEvent(
                    entity_type="tms_action",
                    entity_id=ndr_id,
                    event_type="ACTION_BLOCKED_CONFLICT",
                    actor_type=actor_type,
                    actor_id=actor_id,
                    metadata_redacted={"awb": awb, "action_type": action_type, "reason": conflict_msg},
                )
            )
            db.commit()
            return ActionExecutionResult(
                status="CONFLICT",
                tms_action_id=None,
                idempotency_key=None,
                error=conflict_msg,
            )

        idem_key = build_deterministic_idempotency_key(ndr_id, action_type, payload)

        # Persist action log BEFORE sending HTTP request
        action_log = TMSActionLog(
            ndr_id=ndr_id,
            awb=awb,
            conversation_id=conversation_id,
            action_type=action_type,
            idempotency_key=idem_key,
            request_payload_redacted=redact_pii_data(payload),
            status="IN_FLIGHT",
            attempt_count=1,
        )
        db.add(action_log)
        append_shipment_timeline_event(
            db,
            awb=awb,
            ndr_id=ndr_id,
            conversation_id=conversation_id,
            event_type="TMS_WRITE_ATTEMPT",
            actor_type=actor_type,
            actor_id=actor_id,
            idempotency_key=idem_key,
            operation_status="IN_FLIGHT",
            payload={"action_type": action_type, "attempt": 1, "request": payload},
        )
        try:
            db.commit()
            db.refresh(action_log)
        except IntegrityError:
            db.rollback()
            return ActionExecutionResult(
                status="CONFLICT",
                tms_action_id=None,
                idempotency_key=idem_key,
                error=f"Duplicate active {action_type} action blocked by database constraint.",
            )

        return self._perform_and_record_write(
            db,
            action_log=action_log,
            shipment=shipment,
            payload=payload,
            actor_type=actor_type,
            actor_id=actor_id,
        )

    def recover_uncertain_action(
        self,
        db: Session,
        *,
        action_log_id: str,
        original_payload: dict[str, Any] | None = None,
        actor_type: str = "system",
        actor_id: str | None = None,
    ) -> ActionExecutionResult:
        """Recover an UNKNOWN_TIMEOUT or FAILED_RETRYABLE TMSActionLog without creating a new operation.

        1. Preserves the exact original Idempotency-Key (never creates a new TMSActionLog).
        2. Reconciles first via GET /v1/shipments/{awb} and its timeline.
        3. Only retries the TMS POST if reconciliation confirms the write was NOT applied and no conflict exists.
        """
        action_log = db.get(TMSActionLog, action_log_id)
        if action_log is None:
            return ActionExecutionResult(
                status="FAILED_VALIDATION", tms_action_id=None, idempotency_key=None, error="Action log not found"
            )
        if action_log.status in {"SUCCEEDED", "SUCCEEDED_RECONCILED"}:
            return ActionExecutionResult(
                status="SUCCEEDED", tms_action_id=action_log.id, idempotency_key=action_log.idempotency_key
            )
        if action_log.status not in {"UNKNOWN_TIMEOUT", "FAILED_RETRYABLE"}:
            return ActionExecutionResult(
                status="CONFLICT",
                tms_action_id=action_log.id,
                idempotency_key=action_log.idempotency_key,
                error=f"Action {action_log.id} is in non-recoverable status {action_log.status}.",
            )

        shipment = db.get(Shipment, action_log.awb)
        if shipment is None:
            return ActionExecutionResult(
                status="FAILED_VALIDATION",
                tms_action_id=action_log.id,
                idempotency_key=action_log.idempotency_key,
                error="Shipment not found",
            )

        payload = original_payload if original_payload is not None else dict(action_log.request_payload_redacted)

        # Step 1: Read-only reconciliation via GET /v1/shipments/{awb} + timeline
        reconciled = self._try_reconcile_after_timeout(action_log.awb, action_log.action_type, payload)
        if reconciled is not None:
            return self._mark_reconciled(db, action_log=action_log, shipment=shipment, reconciled=reconciled, actor_type=actor_type, actor_id=actor_id)

        # Step 2: Safe retry ONLY with the exact original Idempotency-Key
        action_log.attempt_count += 1
        action_log.status = "IN_FLIGHT"
        append_shipment_timeline_event(
            db,
            awb=action_log.awb,
            ndr_id=action_log.ndr_id,
            conversation_id=action_log.conversation_id,
            event_type="TMS_WRITE_ATTEMPT",
            actor_type=actor_type,
            actor_id=actor_id,
            idempotency_key=action_log.idempotency_key,
            operation_status="IN_FLIGHT",
            payload={"action_type": action_log.action_type, "attempt": action_log.attempt_count, "recovery_retry": True},
        )
        db.commit()

        return self._perform_and_record_write(
            db,
            action_log=action_log,
            shipment=shipment,
            payload=payload,
            actor_type=actor_type,
            actor_id=actor_id,
        )

    def _mark_reconciled(
        self,
        db: Session,
        *,
        action_log: TMSActionLog,
        shipment: Shipment,
        reconciled: TMSShipmentActionResponse,
        actor_type: str,
        actor_id: str | None,
    ) -> ActionExecutionResult:
        action_log.status = "SUCCEEDED_RECONCILED"
        action_log.last_http_status = 200
        action_log.completed_at = utc_now()
        action_log.last_error = None
        shipment.current_status = reconciled.status
        shipment.payment_mode = reconciled.payment_mode
        shipment.pincode = reconciled.address.pincode
        shipment.city = reconciled.address.city
        shipment.last_synced_at = utc_now()

        db.add(
            AuditEvent(
                entity_type="tms_action",
                entity_id=action_log.id,
                event_type="TMS_ACTION_RECONCILED_AFTER_TIMEOUT",
                actor_type=actor_type,
                actor_id=actor_id,
                metadata_redacted={
                    "awb": action_log.awb,
                    "action_type": action_log.action_type,
                    "idempotency_key": action_log.idempotency_key,
                },
            )
        )
        append_shipment_timeline_event(
            db,
            awb=action_log.awb,
            ndr_id=action_log.ndr_id,
            conversation_id=action_log.conversation_id,
            event_type="TMS_WRITE_RECONCILED",
            actor_type="tms",
            idempotency_key=action_log.idempotency_key,
            operation_status="SUCCEEDED_RECONCILED",
            payload={"action_type": action_log.action_type, "tms_response": reconciled.model_dump(mode="json")},
        )
        append_shipment_timeline_event(
            db,
            awb=action_log.awb,
            ndr_id=action_log.ndr_id,
            conversation_id=action_log.conversation_id,
            event_type="SHIPMENT_FINAL_STATUS",
            actor_type="system",
            operation_status=reconciled.status,
            payload={"status": reconciled.status, "payment_mode": reconciled.payment_mode, "opted_out": reconciled.opted_out},
        )
        db.commit()
        return ActionExecutionResult(
            status="SUCCEEDED",
            tms_action_id=action_log.id,
            idempotency_key=action_log.idempotency_key,
            tms_response=reconciled,
        )

    def _perform_and_record_write(
        self,
        db: Session,
        *,
        action_log: TMSActionLog,
        shipment: Shipment,
        payload: dict[str, Any],
        actor_type: str,
        actor_id: str | None,
    ) -> ActionExecutionResult:
        awb = action_log.awb
        ndr_id = action_log.ndr_id
        action_type = action_log.action_type
        idem_key = action_log.idempotency_key

        try:
            tms_resp = self._dispatch_to_tms(awb, action_type, payload, idem_key)
        except TMSAmbiguousWriteTimeoutError as exc:
            reconciled = self._try_reconcile_after_timeout(awb, action_type, payload)
            if reconciled is not None:
                return self._mark_reconciled(
                    db, action_log=action_log, shipment=shipment, reconciled=reconciled, actor_type=actor_type, actor_id=actor_id
                )

            action_log.status = "UNKNOWN_TIMEOUT"
            action_log.last_error = str(exc)[:500]
            db.add(
                AuditEvent(
                    entity_type="tms_action",
                    entity_id=action_log.id,
                    event_type="TMS_ACTION_UNKNOWN_TIMEOUT",
                    actor_type=actor_type,
                    actor_id=actor_id,
                    metadata_redacted={"awb": awb, "action_type": action_type, "idempotency_key": idem_key},
                )
            )
            append_shipment_timeline_event(
                db,
                awb=awb,
                ndr_id=ndr_id,
                conversation_id=action_log.conversation_id,
                event_type="TMS_WRITE_TIMEOUT_UNCERTAIN",
                actor_type="tms",
                idempotency_key=idem_key,
                operation_status="UNKNOWN_TIMEOUT",
                payload={"action_type": action_type, "error": str(exc)[:300]},
            )
            db.commit()
            return ActionExecutionResult(
                status="UNKNOWN_TIMEOUT",
                tms_action_id=action_log.id,
                idempotency_key=idem_key,
                error=str(exc),
            )
        except TMSValidationError as exc:
            action_log.status = "FAILED_VALIDATION"
            action_log.last_http_status = exc.status_code
            action_log.last_error = str(exc)[:500]
            append_shipment_timeline_event(
                db,
                awb=awb,
                ndr_id=ndr_id,
                conversation_id=action_log.conversation_id,
                event_type="TMS_WRITE_FAILED",
                actor_type="tms",
                idempotency_key=idem_key,
                operation_status="FAILED_VALIDATION",
                payload={"action_type": action_type, "http_status": exc.status_code, "error": str(exc)[:300]},
            )
            db.commit()
            return ActionExecutionResult(
                status="FAILED_VALIDATION",
                tms_action_id=action_log.id,
                idempotency_key=idem_key,
                error=str(exc),
            )
        except TMSClientError as exc:
            action_log.status = "FAILED_RETRYABLE"
            action_log.last_http_status = exc.status_code
            action_log.last_error = str(exc)[:500]
            append_shipment_timeline_event(
                db,
                awb=awb,
                ndr_id=ndr_id,
                conversation_id=action_log.conversation_id,
                event_type="TMS_WRITE_FAILED",
                actor_type="tms",
                idempotency_key=idem_key,
                operation_status="FAILED_RETRYABLE",
                payload={"action_type": action_type, "http_status": exc.status_code, "error": str(exc)[:300]},
            )
            db.commit()
            return ActionExecutionResult(
                status="FAILED_RETRYABLE",
                tms_action_id=action_log.id,
                idempotency_key=idem_key,
                error=str(exc),
            )

        # Confirmed 2xx TMS acknowledgment
        action_log.status = "SUCCEEDED"
        action_log.last_http_status = 200
        action_log.completed_at = utc_now()
        action_log.last_error = None

        shipment.current_status = tms_resp.status
        shipment.payment_mode = tms_resp.payment_mode
        shipment.pincode = tms_resp.address.pincode
        shipment.city = tms_resp.address.city
        shipment.last_synced_at = utc_now()

        db.add(
            AuditEvent(
                entity_type="tms_action",
                entity_id=action_log.id,
                event_type="TMS_ACTION_SUCCEEDED",
                actor_type=actor_type,
                actor_id=actor_id,
                metadata_redacted={
                    "awb": awb,
                    "ndr_id": ndr_id,
                    "action_type": action_type,
                    "idempotency_key": idem_key,
                    "tms_status": tms_resp.status,
                },
            )
        )
        append_shipment_timeline_event(
            db,
            awb=awb,
            ndr_id=ndr_id,
            conversation_id=action_log.conversation_id,
            event_type="TMS_WRITE_SUCCEEDED",
            actor_type="tms",
            idempotency_key=idem_key,
            operation_status="SUCCEEDED",
            payload={"action_type": action_type, "tms_response": tms_resp.model_dump(mode="json")},
        )
        append_shipment_timeline_event(
            db,
            awb=awb,
            ndr_id=ndr_id,
            conversation_id=action_log.conversation_id,
            event_type="SHIPMENT_FINAL_STATUS",
            actor_type="system",
            operation_status=tms_resp.status,
            payload={"status": tms_resp.status, "payment_mode": tms_resp.payment_mode, "opted_out": tms_resp.opted_out},
        )
        db.commit()

        return ActionExecutionResult(
            status="SUCCEEDED",
            tms_action_id=action_log.id,
            idempotency_key=idem_key,
            tms_response=tms_resp,
        )

    def _dispatch_to_tms(
        self,
        awb: str,
        action_type: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> TMSShipmentActionResponse:
        if action_type == "reattempt":
            req = TMSReattemptRequest.model_validate(payload)
            return self._tms.schedule_reattempt(awb, req, idempotency_key=idempotency_key)
        if action_type == "address":
            req = TMSAddressUpdateRequest.model_validate(payload)
            return self._tms.update_address(awb, req, idempotency_key=idempotency_key)
        if action_type == "payment_mode":
            req = TMSPaymentModeRequest.model_validate(payload)
            return self._tms.switch_payment_mode(awb, req, idempotency_key=idempotency_key)
        if action_type == "rto":
            req = TMSRtoRequest.model_validate(payload)
            return self._tms.confirm_rto(awb, req, idempotency_key=idempotency_key)
        if action_type == "opt_out":
            return self._tms.record_opt_out(awb, idempotency_key=idempotency_key)
        raise ValueError(f"Unsupported TMS action_type: {action_type}")

    def _try_reconcile_after_timeout(
        self,
        awb: str,
        action_type: str,
        payload: dict[str, Any],
    ) -> TMSShipmentActionResponse | None:
        """Read-only reconciliation via GET /v1/shipments/{awb} and its timeline when a write timed out."""
        try:
            ship = self._tms.get_shipment(awb)
        except Exception:
            return None

        timeline_events = {(e.event or "").upper() for e in ship.timeline}
        matched = False
        if action_type == "reattempt":
            matched = (
                ship.status == "REATTEMPT_SCHEDULED"
                and ship.next_attempt is not None
                and ship.next_attempt.date.isoformat() == str(payload.get("date"))
                and ship.next_attempt.slot == payload.get("slot")
            ) or ("REATTEMPT_SCHEDULED" in timeline_events and ship.next_attempt is not None)
        elif action_type == "address":
            matched = ship.address.pincode == str(payload.get("pincode")) or "ADDRESS_UPDATED" in timeline_events
        elif action_type == "payment_mode":
            matched = ship.payment_mode.upper().startswith("PREPAID") or "PAYMENT_MODE_UPDATED" in timeline_events
        elif action_type == "rto":
            matched = ship.status in {"RTO_CONFIRMED", "RTO_COMPLETED"} or "RTO_CONFIRMED" in timeline_events
        elif action_type == "opt_out":
            matched = ship.opted_out is True or "OPT_OUT" in timeline_events

        if not matched:
            return None

        return TMSShipmentActionResponse(
            awb=ship.awb,
            status=ship.status,
            next_attempt=ship.next_attempt,
            address=ship.address,
            payment_mode=ship.payment_mode,
            payment_link=None,
            opted_out=ship.opted_out,
        )
