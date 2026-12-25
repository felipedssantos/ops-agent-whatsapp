import asyncio
import json
import os
import random
import unicodedata
from typing import Protocol

TRANSIENT_STATUS = frozenset({429, 502, 503, 504})
RETRY_BACKOFFS = (0.2, 0.5)


class ProviderHTTPError(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"provider returned HTTP {status_code}")
        self.status_code = status_code


class ProviderFailure(Exception):
    """Falha do provedor após esgotar retry; o worker converte em HUMAN_HANDOFF."""


class LLMProvider(Protocol):
    async def generate(self, text: str, *, correction: bool = False) -> str: ...


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def _fake_decision(text: str) -> dict:
    t = _normalize(text)
    if any(k in t for k in ("excecao", "desconto", "multa")):
        return {
            "intent": "contract_exception",
            "action": "HANDOFF",
            "confidence": 0.85,
            "reply_text": "Vou encaminhar seu pedido de exceção.",
            "handoff_reason": "Pedido de exceção comercial/contratual",
        }
    if "reembolso" in t:
        return {
            "intent": "refund_deadline",
            "action": "REPLY",
            "confidence": 0.92,
            "reply_text": "O prazo de reembolso é de 7 dias após o recebimento do produto.",
            "policy_ref": "POL-REFUND-7D",
        }
    if "entrega" in t:
        return {
            "intent": "delivery_time",
            "action": "REPLY",
            "confidence": 0.9,
            "reply_text": "O prazo de entrega é de até 5 dias úteis.",
            "policy_ref": "POL-DELIVERY-5D",
        }
    if "pedido" in t:
        return {
            "intent": "order_status",
            "action": "ASK_INFO",
            "confidence": 0.88,
            "reply_text": "Pode me informar o número do pedido?",
        }
    return {
        "intent": "unknown",
        "action": "REPLY",
        "confidence": 0.4,
        "reply_text": "Não tenho certeza de como ajudar com isso.",
    }


class FakeLLMProvider:
    """Provedor determinístico local; fail_rate simula 429/timeout de forma reproduzível."""

    def __init__(self, fail_rate: float = 0.0, seed: int = 0) -> None:
        if not 0.0 <= fail_rate <= 1.0:
            raise ValueError("LLM_FAIL_RATE must be between 0.0 and 1.0")
        self.fail_rate = fail_rate
        self.calls = 0
        self._rng = random.Random(seed)

    async def generate(self, text: str, *, correction: bool = False) -> str:
        self.calls += 1
        if self._rng.random() < self.fail_rate:
            if self._rng.random() < 0.5:
                raise ProviderHTTPError(429)
            raise TimeoutError("simulated provider timeout")
        return json.dumps(_fake_decision(text), ensure_ascii=False)


def get_provider() -> FakeLLMProvider:
    name = os.getenv("LLM_PROVIDER", "fake").strip().lower()
    if name != "fake":
        raise ValueError(f"LLM_PROVIDER not supported yet: {name!r}")
    return FakeLLMProvider(fail_rate=float(os.getenv("LLM_FAIL_RATE", "0.0")))


async def generate_with_retry(
    provider: LLMProvider,
    text: str,
    *,
    correction: bool = False,
    timeout: float | None = None,
    backoffs: tuple[float, ...] = RETRY_BACKOFFS,
) -> str:
    """Timeout por chamada + retry curto só para erros transitórios; nunca retry infinito."""
    if timeout is None:
        timeout = float(os.getenv("LLM_TIMEOUT_SECONDS", "5.0"))
    attempts = len(backoffs) + 1
    for attempt in range(attempts):
        try:
            return await asyncio.wait_for(
                provider.generate(text, correction=correction), timeout
            )
        except Exception as exc:
            transient = isinstance(exc, TimeoutError) or (
                isinstance(exc, ProviderHTTPError) and exc.status_code in TRANSIENT_STATUS
            )
            if not transient or attempt == attempts - 1:
                raise ProviderFailure(
                    f"{type(exc).__name__} after {attempt + 1} attempt(s): {exc}"
                ) from exc
            await asyncio.sleep(backoffs[attempt])
    raise AssertionError("unreachable")
