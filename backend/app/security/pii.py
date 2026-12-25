import base64
import hashlib
import hmac
import re
from typing import Any

from cryptography.fernet import Fernet

# Matches 10-digit Indian mobile numbers (optionally prefixed with +91 / 91 / 0 and separators)
_PHONE_REGEX = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)")

# Matches structured street/flat/house address patterns in free text
_ADDRESS_REGEX = re.compile(
    r"\b(?:flat|house|plot|door|h\.?\s*no\.?|room|apt|apartment|b-\d+)\s*[:#-]?\s*[A-Za-z0-9/-]*(?:,\s*[^,\n]{2,60}){1,4}",
    re.IGNORECASE,
)

# Sensitive dictionary keys whose values must never be logged
SENSITIVE_KEYS = frozenset(
    {
        "phone",
        "customer_phone",
        "phone_number",
        "mobile",
        "address",
        "line1",
        "address_line1",
        "full_address",
        "landmark",
        "authorization",
        "api_key",
        "tms_api_key",
        "llm_api_key",
        "secret",
        "password",
        "token",
    }
)


def normalize_phone(phone: str) -> str:
    """Strip non-digits and leading +91/91/0 prefix to yield a 10-digit mobile number."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def hash_phone(phone: str, salt: str) -> str:
    """Compute a deterministic salted HMAC-SHA256 hash of a normalized phone number."""
    normalized = normalize_phone(phone)
    return hmac.new(salt.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def mask_phone(phone: str) -> str:
    """Mask all but the last 4 digits of a phone number for display."""
    normalized = normalize_phone(phone)
    if len(normalized) < 4:
        return "******"
    return f"******{normalized[-4:]}"


def mask_address(_: str | None) -> str:
    """Always mask full street addresses in non-privileged views and logs."""
    return "[REDACTED_ADDRESS]"


def redact_pii_text(text: str) -> str:
    """Scrub phone numbers and street addresses from arbitrary text."""
    if not text:
        return text
    redacted = _PHONE_REGEX.sub("[REDACTED_PHONE]", text)
    redacted = _ADDRESS_REGEX.sub("[REDACTED_ADDRESS]", redacted)
    return redacted


def redact_pii_data(value: Any) -> Any:
    """Recursively scrub sensitive keys, phone numbers, and addresses from dicts/lists."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if key_lower in SENSITIVE_KEYS or any(
                tok in key_lower for tok in ("password", "secret", "api_key", "token")
            ):
                sanitized[k] = "[REDACTED]"
            else:
                sanitized[k] = redact_pii_data(v)
        return sanitized
    if isinstance(value, list):
        return [redact_pii_data(item) for item in value]
    if isinstance(value, str):
        return redact_pii_text(value)
    return value


class PIIVault:
    """Symmetric Fernet encryption for PII columns stored at rest."""

    def __init__(self, encryption_key: str, app_env: str = "development") -> None:
        key_bytes: bytes
        if encryption_key:
            key_bytes = encryption_key.encode("utf-8")
        else:
            if app_env in {"staging", "production"}:
                raise ValueError("PII_ENCRYPTION_KEY must be set in staging/production environments.")
            # Deterministic dev/test key derived locally (never used in production)
            digest = hashlib.sha256(b"dellivery-ndr-pilot-dev-fernet-key").digest()
            key_bytes = base64.urlsafe_b64encode(digest)
        self._fernet = Fernet(key_bytes)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
