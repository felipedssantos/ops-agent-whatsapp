from pydantic import ValidationError

from app.domain.state_machine import HandoffReason

from .schemas import DecisionOutput

# shortcut: base de políticas única para todos os tenants; mover para tabela por tenant_id
# quando existir cadastro de políticas.
POLICY_BASE: dict[str, str] = {
    "refund_deadline": "POL-REFUND-7D",
    "delivery_time": "POL-DELIVERY-5D",
    "order_status": "POL-ORDER-STATUS",
}


class SchemaValidationError(Exception):
    pass


def parse_decision(raw: str) -> DecisionOutput:
    """Validação estrita da saída do LLM; qualquer desvio vira SchemaValidationError."""
    try:
        return DecisionOutput.model_validate_json(raw)
    except ValidationError as exc:
        raise SchemaValidationError(f"{exc.error_count()} schema error(s)") from exc


def check_policy(decision: DecisionOutput) -> HandoffReason | None:
    """Grounding: intenção precisa existir na base e REPLY precisa citar a regra correta."""
    if decision.action == "HANDOFF":
        return None
    if decision.intent not in POLICY_BASE:
        return HandoffReason.POLICY_EXCEPTION
    if not decision.reply_text.strip():
        return HandoffReason.GUARDRAIL_VIOLATION
    if decision.action == "REPLY" and decision.policy_ref != POLICY_BASE[decision.intent]:
        return HandoffReason.GUARDRAIL_VIOLATION
    return None
