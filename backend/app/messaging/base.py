from dataclasses import dataclass
from typing import Literal, Protocol

from app.config import Settings, get_settings

DeliveryStatus = Literal["DELIVERED", "SIMULATED", "NOT_CONFIGURED", "FAILED"]


@dataclass(frozen=True)
class DeliveryResult:
    """Honest delivery outcome returned by a MessagingProvider.

    `confirmed_delivery` MUST ONLY be True when a real external provider confirms delivery.
    """

    status: DeliveryStatus
    provider_name: str
    confirmed_delivery: bool
    provider_msg_id: str | None = None
    detail: str | None = None


class MessagingProvider(Protocol):
    """Adapter interface for outbound customer messaging channels (e.g. WhatsApp BSP, SMS)."""

    provider_name: str
    is_production_channel: bool

    def send_message(
        self,
        *,
        conversation_id: str,
        awb: str,
        recipient_token: str,
        content: str,
        language: str,
    ) -> DeliveryResult: ...


class UnconfiguredProductionMessagingProvider:
    """Default safe provider when no real messaging BSP (WhatsApp/SMS) is configured.

    Never claims a customer was contacted.
    """

    provider_name = "unconfigured_production"
    is_production_channel = True

    def send_message(
        self,
        *,
        conversation_id: str,
        awb: str,
        recipient_token: str,
        content: str,
        language: str,
    ) -> DeliveryResult:
        return DeliveryResult(
            status="NOT_CONFIGURED",
            provider_name=self.provider_name,
            confirmed_delivery=False,
            provider_msg_id=None,
            detail="No production messaging BSP (WhatsApp/SMS) is configured.",
        )


def get_messaging_provider(settings: Settings | None = None) -> MessagingProvider:
    cfg = settings or get_settings()
    if cfg.messaging_provider == "simulator" and cfg.app_env != "production":
        from app.messaging.dev_simulator import DevSimulatorMessagingProvider

        return DevSimulatorMessagingProvider(app_env=cfg.app_env)
    return UnconfiguredProductionMessagingProvider()
