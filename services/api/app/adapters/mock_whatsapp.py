from typing import Any

from .base import ChannelAdapter, NormalizedMessage


class MockWhatsAppAdapter(ChannelAdapter):
    channel_name = "whatsapp"

    def verify_signature(self, raw_body: bytes, signature_header: str | None) -> bool:
        return True

    def parse_webhook(self, payload: dict[str, Any]) -> list[NormalizedMessage]:
        if not isinstance(payload, dict):
            raise TypeError("Webhook payload must be a JSON object")

        tenant_id = str(payload.get("tenant_id") or "").strip()
        if not tenant_id:
            raise ValueError("tenant_id is required in mock whatsapp payload")

        entries = payload.get("entry") or []
        if not isinstance(entries, list):
            raise TypeError("entry must be a list")

        messages: list[NormalizedMessage] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise TypeError("each entry item must be an object")
            changes = entry.get("changes") or []
            if not isinstance(changes, list):
                raise TypeError("changes must be a list")
            for change in changes:
                if not isinstance(change, dict):
                    raise TypeError("each change item must be an object")
                value = change.get("value") or {}
                if not isinstance(value, dict):
                    raise TypeError("value must be an object")
                raw_messages = value.get("messages") or []
                if not isinstance(raw_messages, list):
                    raise TypeError("messages must be a list")
                for msg in raw_messages:
                    if not isinstance(msg, dict):
                        raise TypeError("each message must be an object")
                    provider_message_id = str(msg.get("id") or "").strip()
                    sender_id = str(msg.get("from") or "").strip()
                    if not provider_message_id or not sender_id:
                        raise ValueError("message id and from are required")

                    msg_type = str(msg.get("type") or "text")
                    text_body = ""
                    if msg_type == "text":
                        text_obj = msg.get("text") or {}
                        if not isinstance(text_obj, dict):
                            raise TypeError("text field must be an object")
                        text_body = str(text_obj.get("body") or "")

                    messages.append(
                        NormalizedMessage(
                            tenant_id=tenant_id,
                            channel=self.channel_name,
                            provider_message_id=provider_message_id,
                            sender_id=sender_id,
                            message_type=msg_type,
                            text=text_body,
                            raw_payload=msg,
                        )
                    )
        return messages
