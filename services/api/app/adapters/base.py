from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class NormalizedMessage:
    tenant_id: str
    channel: str
    provider_message_id: str
    sender_id: str
    message_type: str
    text: str
    raw_payload: dict[str, Any]


class ChannelAdapter(ABC):
    channel_name: str

    @abstractmethod
    def parse_webhook(self, payload: dict[str, Any]) -> list[NormalizedMessage]:
        """Extrai mensagens normalizadas do payload do provedor."""

    @abstractmethod
    def verify_signature(self, raw_body: bytes, signature_header: str | None) -> bool:
        """Valida assinatura quando aplicável; no mock local pode ser no-op configurável."""
