import hashlib
import json
import logging
import random
import time
from collections.abc import Iterator
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.tms.rate_limiter import SlidingWindowRateLimiter
from app.tms.schemas import (
    NDRStatusFilter,
    TMSAddressUpdateRequest,
    TMSNdrEvent,
    TMSNdrPageResponse,
    TMSPaymentModeRequest,
    TMSPincodeResponse,
    TMSReattemptRequest,
    TMSRtoRequest,
    TMSSandboxNdrCreateRequest,
    TMSShipmentActionResponse,
    TMSShipmentResponse,
    TMSWebhookRegisterRequest,
    TMSWebhookResponse,
)

logger = logging.getLogger("app.tms.client")


class TMSClientError(Exception):
    """Base error raised by TMSClient."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TMSAuthError(TMSClientError):
    """Raised when TMS API key is missing or rejected (401/403)."""


class TMSValidationError(TMSClientError):
    """Raised on non-retryable 4xx TMS responses (400/404/422)."""


class TMSRateLimitError(TMSClientError):
    """Raised when 429 retries are exhausted."""


class TMSServerError(TMSClientError):
    """Raised when 5xx retries are exhausted."""


class TMSAmbiguousWriteTimeoutError(TMSClientError):
    """Raised when a write operation times out and server commit state is uncertain.

    Carries the exact idempotency_key so callers MUST reuse it on subsequent recovery attempts.
    """

    def __init__(self, message: str, idempotency_key: str) -> None:
        super().__init__(message, status_code=None)
        self.idempotency_key = idempotency_key


def build_deterministic_idempotency_key(
    ndr_id: str,
    action_type: str,
    payload: dict[str, Any] | None = None,
) -> str:
    """Create a stable Idempotency-Key for a logical TMS write operation."""
    canonical = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(f"{ndr_id}:{action_type}:{canonical}".encode("utf-8")).hexdigest()[:32]
    return f"dlv-{action_type}-{digest}"


def _parse_retry_after(header_val: str | None, default_seconds: float = 2.0) -> float:
    if not header_val:
        return default_seconds
    try:
        parsed = float(header_val.strip())
        return max(0.5, min(parsed, 60.0))
    except ValueError:
        return default_seconds


class TMSClient:
    """Centralized, rate-limited, retry-safe, idempotent client for Dellivery TMS API."""

    def __init__(
        self,
        settings: Settings | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        http_client: httpx.Client | None = None,
        max_retries: int = 4,
        base_backoff_seconds: float = 0.8,
        connect_timeout: float = 5.0,
        read_timeout: float = 15.0,
        pincode_cache_ttl_seconds: float = 3600.0,
    ) -> None:
        self._settings = settings or get_settings()
        self._api_key = self._settings.tms_api_key.get_secret_value().strip()
        self._base_url = self._settings.tms_base_url.rstrip("/")
        self._rate_limiter = rate_limiter or SlidingWindowRateLimiter(
            max_requests=min(self._settings.tms_rate_limit_per_min, 30),
            window_seconds=60.0,
        )
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self._base_url,
            timeout=httpx.Timeout(connect=connect_timeout, read=read_timeout, write=10.0, pool=5.0),
        )
        self._max_retries = max_retries
        self._base_backoff = base_backoff_seconds
        self._pincode_cache_ttl = pincode_cache_ttl_seconds
        self._pincode_cache: dict[str, tuple[float, TMSPincodeResponse]] = {}

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "TMSClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def _auth_headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        if not self._api_key:
            raise TMSAuthError("TMS_API_KEY is not configured in environment variables.", status_code=401)
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _backoff_sleep(self, attempt: int) -> float:
        # Exponential backoff with full jitter
        ceiling = min(self._base_backoff * (2**attempt), 20.0)
        delay = random.uniform(ceiling * 0.5, ceiling)
        time.sleep(delay)
        return delay

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        is_write: bool = False,
    ) -> httpx.Response:
        if is_write and not idempotency_key:
            raise ValueError("Write operations require a deterministic Idempotency-Key.")

        headers = self._auth_headers(idempotency_key=idempotency_key)
        last_timeout_exc: Exception | None = None

        for attempt in range(self._max_retries + 1):
            waited = self._rate_limiter.acquire()
            started = time.monotonic()

            try:
                response = self._client.request(
                    method=method,
                    url=path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.TimeoutException as exc:
                elapsed_ms = round((time.monotonic() - started) * 1000, 1)
                last_timeout_exc = exc
                logger.warning(
                    "TMS request timed out",
                    extra={
                        "extra_data": {
                            "method": method,
                            "path": path,
                            "attempt": attempt + 1,
                            "latency_ms": elapsed_ms,
                            "is_write": is_write,
                            "idempotency_key": idempotency_key,
                        }
                    },
                )
                if attempt < self._max_retries:
                    # Safe for writes ONLY because the exact same Idempotency-Key is reused
                    self._backoff_sleep(attempt)
                    continue
                if is_write and idempotency_key:
                    raise TMSAmbiguousWriteTimeoutError(
                        f"TMS write {method} {path} timed out after {attempt + 1} attempts; "
                        "server outcome unknown. Reuse the same Idempotency-Key or reconcile via GET /v1/shipments.",
                        idempotency_key=idempotency_key,
                    ) from exc
                raise TMSServerError(f"TMS read {method} {path} timed out after {attempt + 1} attempts.") from exc
            except httpx.TransportError as exc:
                elapsed_ms = round((time.monotonic() - started) * 1000, 1)
                logger.warning(
                    "TMS transport error",
                    extra={
                        "extra_data": {
                            "method": method,
                            "path": path,
                            "attempt": attempt + 1,
                            "latency_ms": elapsed_ms,
                            "error": type(exc).__name__,
                            "idempotency_key": idempotency_key,
                        }
                    },
                )
                if attempt < self._max_retries:
                    self._backoff_sleep(attempt)
                    continue
                if is_write and idempotency_key:
                    raise TMSAmbiguousWriteTimeoutError(
                        f"TMS write {method} {path} failed with transport error after {attempt + 1} attempts.",
                        idempotency_key=idempotency_key,
                    ) from exc
                raise TMSServerError(f"TMS transport error on {method} {path}: {type(exc).__name__}") from exc

            elapsed_ms = round((time.monotonic() - started) * 1000, 1)
            status_code = response.status_code

            logger.info(
                "TMS HTTP call completed",
                extra={
                    "extra_data": {
                        "method": method,
                        "path": path,
                        "status_code": status_code,
                        "attempt": attempt + 1,
                        "latency_ms": elapsed_ms,
                        "rate_limit_wait_s": round(waited, 3),
                        "idempotency_key": idempotency_key,
                    }
                },
            )

            if 200 <= status_code < 300:
                return response

            if status_code in (401, 403):
                raise TMSAuthError(f"TMS authentication failed ({status_code}) on {method} {path}.", status_code)

            if status_code == 429:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                self._rate_limiter.apply_cooldown(retry_after)
                if attempt < self._max_retries:
                    continue
                raise TMSRateLimitError(
                    f"TMS rate limit (429) persisted after {attempt + 1} attempts on {method} {path}.",
                    status_code=429,
                )

            if status_code >= 500:
                if attempt < self._max_retries:
                    self._backoff_sleep(attempt)
                    continue
                raise TMSServerError(
                    f"TMS server error ({status_code}) persisted after {attempt + 1} attempts on {method} {path}.",
                    status_code=status_code,
                )

            # Non-retryable 4xx (never blindly retry)
            raise TMSValidationError(
                f"TMS rejected request ({status_code}) on {method} {path}.",
                status_code=status_code,
            )

        raise TMSServerError(f"TMS request exhausted retries: {last_timeout_exc}")

    # --- Read Endpoints ---

    def list_ndr(
        self,
        *,
        status: NDRStatusFilter = "open",
        page: int = 1,
        per_page: int = 50,
        awb: str | None = None,
    ) -> TMSNdrPageResponse:
        params: dict[str, Any] = {"status": status, "page": page, "per_page": per_page}
        if awb:
            params["awb"] = awb
        resp = self._request("GET", "/v1/ndr", params=params)
        return TMSNdrPageResponse.model_validate(resp.json())

    def iter_all_ndr(
        self,
        *,
        status: NDRStatusFilter = "open",
        per_page: int = 50,
        max_pages: int | None = None,
    ) -> Iterator[TMSNdrEvent]:
        """Paginate GET /v1/ndr following next_page until null, deduplicating by ndr_id."""
        seen_ids: set[str] = set()
        page: int | None = 1
        pages_fetched = 0

        while page is not None:
            if max_pages is not None and pages_fetched >= max_pages:
                break
            page_resp = self.list_ndr(status=status, page=page, per_page=per_page)
            pages_fetched += 1
            for event in page_resp.data:
                if event.ndr_id not in seen_ids:
                    seen_ids.add(event.ndr_id)
                    yield event
            page = page_resp.next_page

    def get_shipment(self, awb: str) -> TMSShipmentResponse:
        resp = self._request("GET", f"/v1/shipments/{awb}")
        return TMSShipmentResponse.model_validate(resp.json())

    def check_pincode(self, pincode: str, *, use_cache: bool = True) -> TMSPincodeResponse:
        now = time.monotonic()
        if use_cache and pincode in self._pincode_cache:
            expires_at, cached = self._pincode_cache[pincode]
            if now < expires_at:
                return cached
        resp = self._request("GET", f"/v1/pincodes/{pincode}")
        parsed = TMSPincodeResponse.model_validate(resp.json())
        if use_cache:
            self._pincode_cache[pincode] = (now + self._pincode_cache_ttl, parsed)
        return parsed

    # --- Idempotent Write Endpoints ---

    def schedule_reattempt(
        self,
        awb: str,
        payload: TMSReattemptRequest,
        *,
        idempotency_key: str,
    ) -> TMSShipmentActionResponse:
        body = {
            "date": payload.date.isoformat(),
            "slot": payload.slot,
            "note": payload.note,
        }
        resp = self._request(
            "POST",
            f"/v1/shipments/{awb}/reattempt",
            json_body=body,
            idempotency_key=idempotency_key,
            is_write=True,
        )
        return TMSShipmentActionResponse.model_validate(resp.json())

    def update_address(
        self,
        awb: str,
        payload: TMSAddressUpdateRequest,
        *,
        idempotency_key: str,
    ) -> TMSShipmentActionResponse:
        resp = self._request(
            "POST",
            f"/v1/shipments/{awb}/address",
            json_body=payload.model_dump(),
            idempotency_key=idempotency_key,
            is_write=True,
        )
        return TMSShipmentActionResponse.model_validate(resp.json())

    def switch_payment_mode(
        self,
        awb: str,
        payload: TMSPaymentModeRequest,
        *,
        idempotency_key: str,
    ) -> TMSShipmentActionResponse:
        resp = self._request(
            "POST",
            f"/v1/shipments/{awb}/payment-mode",
            json_body=payload.model_dump(),
            idempotency_key=idempotency_key,
            is_write=True,
        )
        return TMSShipmentActionResponse.model_validate(resp.json())

    def confirm_rto(
        self,
        awb: str,
        payload: TMSRtoRequest,
        *,
        idempotency_key: str,
    ) -> TMSShipmentActionResponse:
        resp = self._request(
            "POST",
            f"/v1/shipments/{awb}/rto",
            json_body=payload.model_dump(),
            idempotency_key=idempotency_key,
            is_write=True,
        )
        return TMSShipmentActionResponse.model_validate(resp.json())

    def record_opt_out(
        self,
        awb: str,
        *,
        idempotency_key: str,
    ) -> TMSShipmentActionResponse:
        resp = self._request(
            "POST",
            f"/v1/shipments/{awb}/opt-out",
            json_body={},
            idempotency_key=idempotency_key,
            is_write=True,
        )
        return TMSShipmentActionResponse.model_validate(resp.json())

    # --- Webhook & Sandbox Testing Endpoints ---

    def register_webhook(self, url: str) -> TMSWebhookResponse:
        req = TMSWebhookRegisterRequest(url=url)
        resp = self._request("POST", "/v1/webhooks", json_body=req.model_dump())
        return TMSWebhookResponse.model_validate(resp.json())

    def create_sandbox_ndr(self, payload: TMSSandboxNdrCreateRequest) -> TMSNdrEvent:
        resp = self._request("POST", "/v1/sandbox/ndr", json_body=payload.model_dump())
        return TMSNdrEvent.model_validate(resp.json())
