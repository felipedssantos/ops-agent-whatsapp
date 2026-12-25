"""Máquina de estados determinística da conversa (TASK-002).

Módulo puro, sem I/O: o worker decide aqui o próximo estado e o motivo de handoff.
"""

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum


class ConversationState(StrEnum):
    OPEN = "OPEN"
    AWAITING_INFO = "AWAITING_INFO"
    HUMAN_HANDOFF = "HUMAN_HANDOFF"
    RESOLVED = "RESOLVED"


class HandoffReason(StrEnum):
    USER_REQUESTED_HUMAN = "USER_REQUESTED_HUMAN"
    POLICY_EXCEPTION = "POLICY_EXCEPTION"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    GUARDRAIL_VIOLATION = "GUARDRAIL_VIOLATION"
    SCHEMA_VALIDATION_FAILURE = "SCHEMA_VALIDATION_FAILURE"
    LLM_PROVIDER_FAILURE = "LLM_PROVIDER_FAILURE"
    AWAITING_INFO_LIMIT = "AWAITING_INFO_LIMIT"


CONFIDENCE_THRESHOLD = 0.70
MAX_AWAITING_INFO_TURNS = 3
HUMAN_REQUEST_KEYWORDS = ("falar com atendente", "atendente", "humano", "suporte")
_HUMAN_REQUEST_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(k) for k in HUMAN_REQUEST_KEYWORDS) + r")\b"
)

S = ConversationState
ALLOWED_TRANSITIONS: dict[ConversationState, frozenset[ConversationState]] = {
    S.OPEN: frozenset({S.AWAITING_INFO, S.RESOLVED, S.HUMAN_HANDOFF}),
    S.AWAITING_INFO: frozenset({S.OPEN, S.HUMAN_HANDOFF}),
    S.RESOLVED: frozenset({S.OPEN}),
    # Bloqueado para automação até intervenção humana.
    S.HUMAN_HANDOFF: frozenset(),
}


class InvalidStateTransitionError(Exception):
    def __init__(self, from_state: str, to_state: str) -> None:
        super().__init__(f"Invalid state transition: {from_state} -> {to_state}")
        self.from_state = from_state
        self.to_state = to_state


def transition(current: str, target: str) -> ConversationState:
    """Valida a transição e devolve o estado alvo; levanta erro se fora da tabela."""
    try:
        src, dst = ConversationState(current), ConversationState(target)
    except ValueError as exc:
        raise InvalidStateTransitionError(str(current), str(target)) from exc
    if dst not in ALLOWED_TRANSITIONS[src]:
        raise InvalidStateTransitionError(src.value, dst.value)
    return dst


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def is_human_request(text: str) -> bool:
    return bool(_HUMAN_REQUEST_RE.search(_normalize(text)))


@dataclass(frozen=True)
class Outcome:
    to_state: ConversationState
    handoff_reason: HandoffReason | None = None


def decide_outcome(
    *,
    action: str,
    confidence: float,
    awaiting_info_turns: int,
    violation: HandoffReason | None = None,
) -> Outcome:
    """Regras determinísticas aplicadas sobre uma decisão do LLM já validada por schema."""
    if action == "HANDOFF":
        return Outcome(S.HUMAN_HANDOFF, HandoffReason.POLICY_EXCEPTION)
    if confidence < CONFIDENCE_THRESHOLD:
        return Outcome(S.HUMAN_HANDOFF, HandoffReason.LOW_CONFIDENCE)
    if violation is not None:
        return Outcome(S.HUMAN_HANDOFF, violation)
    if action == "ASK_INFO":
        if awaiting_info_turns + 1 > MAX_AWAITING_INFO_TURNS:
            return Outcome(S.HUMAN_HANDOFF, HandoffReason.AWAITING_INFO_LIMIT)
        return Outcome(S.AWAITING_INFO)
    return Outcome(S.RESOLVED)
