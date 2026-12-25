import json
import logging
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.nlu.schemas import NLUAnalysisResult
from app.security.pii import redact_pii_data, redact_pii_text

logger = logging.getLogger("app.nlu.llm")


def build_pii_safe_prompt(
    *,
    utterance: str,
    reason_code: str,
    active_language: str,
    recent_turns: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Construct an LLM payload guaranteed to contain zero customer phone numbers or street addresses."""
    safe_utterance = redact_pii_text(utterance)
    safe_turns = [
        {"role": t.get("role", "user"), "text": redact_pii_text(t.get("text", ""))}
        for t in (recent_turns or [])[-4:]
    ]
    return redact_pii_data(
        {
            "task": "classify_ndr_intent_json",
            "reason_code": reason_code,
            "active_language": active_language,
            "recent_turns": safe_turns,
            "customer_message": safe_utterance,
        }
    )


class RedactedLLMAdapter:
    """Configurable third-party LLM fallback adapter with strict PII redaction boundary.

    - Never receives raw customer phone numbers or street addresses.
    - Returns validated NLUAnalysisResult JSON or None if disabled/unavailable.
    - Never has tool access to TMS endpoints.
    """

    def __init__(self, settings: Settings | None = None, http_client: httpx.Client | None = None) -> None:
        self._settings = settings or get_settings()
        self._provider = self._settings.llm_provider.strip().lower()
        self._model = self._settings.llm_model
        self._api_key = self._settings.llm_api_key.get_secret_value().strip()
        self._temperature = self._settings.llm_temperature
        self._timeout = self._settings.llm_timeout_seconds
        self._http = http_client

    @property
    def is_enabled(self) -> bool:
        return self._provider in {"openai", "gemini"} and bool(self._api_key)

    def classify_redacted(
        self,
        *,
        utterance: str,
        reason_code: str,
        active_language: str,
        recent_turns: list[dict[str, str]] | None = None,
    ) -> NLUAnalysisResult | None:
        if not self.is_enabled:
            return None

        safe_payload = build_pii_safe_prompt(
            utterance=utterance,
            reason_code=reason_code,
            active_language=active_language,
            recent_turns=recent_turns,
        )

        system_prompt = (
            "You are an NDR logistics classifier for Dellivery (India). "
            "Classify into one of: RESCHEDULE, ADDRESS_CORRECTION, SWITCH_TO_PREPAID, "
            "NEVER_ORDERED, REFUSE_DELIVERY, OPT_OUT, NO_RESPONSE, ANGRY_CUSTOMER, OTHER. "
            "Return ONLY valid JSON matching NLUAnalysisResult. Never invent missing details. "
            "Never promise refunds, discounts, or free delivery."
        )

        client = self._http or httpx.Client(timeout=self._timeout)
        owns = self._http is None
        try:
            if self._provider == "openai":
                resp = client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={
                        "model": self._model,
                        "temperature": self._temperature,
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": json.dumps(safe_payload, ensure_ascii=False)},
                        ],
                    },
                )
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
            elif self._provider == "gemini":
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{self._model}:generateContent?key={self._api_key}"
                )
                resp = client.post(
                    url,
                    json={
                        "contents": [
                            {"parts": [{"text": f"{system_prompt}\n\n{json.dumps(safe_payload, ensure_ascii=False)}"}]}
                        ],
                        "generationConfig": {
                            "temperature": self._temperature,
                            "responseMimeType": "application/json",
                        },
                    },
                )
                resp.raise_for_status()
                content = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            else:
                return None

            parsed = NLUAnalysisResult.model_validate_json(content)
            parsed.source = "llm_redacted"
            return parsed
        except Exception as exc:
            logger.warning(
                "Redacted LLM fallback failed; retaining local NLU result",
                extra={"extra_data": {"provider": self._provider, "error": type(exc).__name__}},
            )
            return None
        finally:
            if owns:
                client.close()
