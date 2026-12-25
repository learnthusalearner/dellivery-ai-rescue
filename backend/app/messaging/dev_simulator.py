import uuid
from dataclasses import dataclass

from app.messaging.base import DeliveryResult


@dataclass(frozen=True)
class SimulatedOutboundRecord:
    message_id: str
    conversation_id: str
    awb: str
    language: str
    content: str


class DevSimulatorMessagingProvider:
    """Development/testing-only messaging simulator.

    Clearly separated from production messaging:
    - Refuses to initialize in production environments.
    - Always returns status='SIMULATED' and confirmed_delivery=False so the system
      never pretends a real customer was contacted.
    """

    provider_name = "dev_simulator"
    is_production_channel = False

    def __init__(self, app_env: str = "development") -> None:
        if app_env == "production":
            raise RuntimeError("DevSimulatorMessagingProvider cannot be used in production.")
        self.sent_messages: list[SimulatedOutboundRecord] = []

    def send_message(
        self,
        *,
        conversation_id: str,
        awb: str,
        recipient_token: str,
        content: str,
        language: str,
    ) -> DeliveryResult:
        msg_id = f"sim-{uuid.uuid4().hex[:16]}"
        self.sent_messages.append(
            SimulatedOutboundRecord(
                message_id=msg_id,
                conversation_id=conversation_id,
                awb=awb,
                language=language,
                content=content,
            )
        )
        return DeliveryResult(
            status="SIMULATED",
            provider_name=self.provider_name,
            confirmed_delivery=False,
            provider_msg_id=msg_id,
            detail="Captured by development simulator; no real customer message sent.",
        )
