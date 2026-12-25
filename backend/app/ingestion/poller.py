import logging
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.time_utils import ensure_utc, utc_now
from app.db.models import PollingCheckpoint
from app.ingestion.service import ingest_ndr_event
from app.tms.client import TMSClient, TMSClientError
from app.tms.schemas import NDRStatusFilter

logger = logging.getLogger("app.ingestion.poller")


@dataclass(frozen=True)
class PollRunSummary:
    feed_name: str
    pages_fetched: int
    seen: int
    ingested: int
    duplicates: int
    completed_cycle: bool
    next_page: int


class IncrementalNDRPoller:
    """Checkpointed, restart-safe incremental poller for GET /v1/ndr.

    - Persists `next_page` after every page so crashes or TMS outages resume from the
      interrupted page instead of re-fetching already-processed pages.
    - Supports incremental runs: once a cycle reaches `next_page = None`, resets checkpoint
      to page 1 and records `last_success_at` + `last_attempted_at` watermark.
    - Deduplicates strictly via `ndr_id` across overlapping polls and webhooks.
    """

    def __init__(
        self,
        tms_client: TMSClient,
        *,
        status: NDRStatusFilter = "open",
        per_page: int = 50,
        settings: Settings | None = None,
    ) -> None:
        self._tms = tms_client
        self._status = status
        self._per_page = per_page
        self._feed_name = f"ndr_{status}"
        self._settings = settings or get_settings()

    def _get_or_create_checkpoint(self, db: Session) -> PollingCheckpoint:
        cp = db.get(PollingCheckpoint, self._feed_name)
        if cp is None:
            cp = PollingCheckpoint(
                feed_name=self._feed_name,
                next_page=1,
                consecutive_failures=0,
                status="IDLE",
            )
            db.add(cp)
            db.commit()
            db.refresh(cp)
        return cp

    def poll(self, db: Session, *, max_pages: int | None = None) -> PollRunSummary:
        cp = self._get_or_create_checkpoint(db)
        cp.status = "RUNNING"
        cp.last_error = None
        db.commit()

        page: int | None = max(1, cp.next_page)
        pages_fetched = 0
        seen = 0
        ingested = 0
        duplicates = 0
        max_attempted = cp.last_attempted_at
        completed_cycle = False

        try:
            while page is not None:
                if max_pages is not None and pages_fetched >= max_pages:
                    break

                resp = self._tms.list_ndr(status=self._status, page=page, per_page=self._per_page)
                pages_fetched += 1

                for event in resp.data:
                    seen += 1
                    ev_attempted = ensure_utc(event.attempted_at)
                    if max_attempted is None or ev_attempted > ensure_utc(max_attempted):
                        max_attempted = ev_attempted

                    res = ingest_ndr_event(
                        db,
                        event,
                        source="poll",
                        tms_status=self._status,
                        settings=self._settings,
                    )
                    if res.ingested:
                        ingested += 1
                    elif res.duplicate:
                        duplicates += 1

                # Persist checkpoint after every page for crash/outage recovery
                if resp.next_page is None:
                    completed_cycle = True
                    cp.next_page = 1
                    cp.last_success_at = utc_now()
                    cp.consecutive_failures = 0
                    cp.status = "IDLE"
                    if max_attempted is not None:
                        cp.last_attempted_at = max_attempted
                    db.commit()
                    page = None
                else:
                    cp.next_page = resp.next_page
                    if max_attempted is not None:
                        cp.last_attempted_at = max_attempted
                    db.commit()
                    page = resp.next_page

            if not completed_cycle:
                cp.status = "IDLE"
                db.commit()

            logger.info(
                "NDR poll cycle finished",
                extra={
                    "extra_data": {
                        "feed": self._feed_name,
                        "pages_fetched": pages_fetched,
                        "seen": seen,
                        "ingested": ingested,
                        "duplicates": duplicates,
                        "completed_cycle": completed_cycle,
                        "next_page": cp.next_page,
                    }
                },
            )
            return PollRunSummary(
                feed_name=self._feed_name,
                pages_fetched=pages_fetched,
                seen=seen,
                ingested=ingested,
                duplicates=duplicates,
                completed_cycle=completed_cycle,
                next_page=cp.next_page,
            )

        except TMSClientError as exc:
            # Preserve cp.next_page so recovery resumes from the failed page
            cp.status = "ERROR"
            cp.consecutive_failures += 1
            cp.last_error = str(exc)[:500]
            db.commit()
            logger.error(
                "NDR polling interrupted by TMS error; checkpoint preserved for recovery",
                extra={
                    "extra_data": {
                        "feed": self._feed_name,
                        "resume_page": cp.next_page,
                        "consecutive_failures": cp.consecutive_failures,
                        "error": type(exc).__name__,
                    }
                },
            )
            raise
