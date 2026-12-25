import asyncio
import json
import logging
import os
import socket
import uuid
from typing import Any

import asyncpg

from app.domain.state_machine import (
    ConversationState,
    HandoffReason,
    InvalidStateTransitionError,
    Outcome,
    decide_outcome,
    is_human_request,
    transition,
)

from .guardrails import SchemaValidationError, check_policy, parse_decision
from .llm_provider import (
    LLMProvider,
    ProviderFailure,
    generate_with_retry,
    get_provider,
)
from .schemas import DecisionOutput

logger = logging.getLogger("worker.consumer")

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://ops:ops_dev_password@localhost:5432/ops_agent",
)
WORKER_LEASE_SECONDS = float(os.getenv("WORKER_LEASE_SECONDS", "30.0"))
SAFE_HANDOFF_MESSAGE = "Estou transferindo seu atendimento para um especialista."

# Transação curta: reivindica QUEUED ou lease expirado e libera o lock antes da chamada ao LLM.
CLAIM_SQL = """
WITH candidate AS (
    SELECT id
    FROM inbound_events
    WHERE (
        status = 'QUEUED'
        OR (
            status = 'PROCESSING'
            AND locked_at < NOW() - ($2::double precision * INTERVAL '1 second')
        )
    )
      AND ($1::text IS NULL OR tenant_id = $1::text)
    ORDER BY created_at ASC
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
UPDATE inbound_events e
SET status = 'PROCESSING',
    locked_by = $3,
    locked_at = NOW(),
    attempt_count = e.attempt_count + 1
FROM candidate
WHERE e.id = candidate.id
RETURNING e.id, e.tenant_id, e.channel, e.provider_message_id, e.payload
"""

CAS_MARK_PROCESSED_SQL = """
UPDATE inbound_events
SET status = 'PROCESSED',
    processed_at = NOW(),
    locked_by = NULL,
    locked_at = NULL,
    last_error = $3
WHERE id = $1
  AND status = 'PROCESSING'
  AND locked_by = $2
RETURNING id
"""

CAS_MARK_FAILED_SQL = """
UPDATE inbound_events
SET status = 'FAILED',
    locked_by = NULL,
    locked_at = NULL,
    last_error = $3
WHERE id = $1
  AND status = 'PROCESSING'
  AND locked_by = $2
RETURNING id
"""

# DO UPDATE trava a linha da conversa até o commit da transação curta de persistência.
UPSERT_CONVERSATION_SQL = """
INSERT INTO conversations (tenant_id, channel, external_user_id)
VALUES ($1, $2, $3)
ON CONFLICT (tenant_id, channel, external_user_id)
DO UPDATE SET updated_at = NOW()
RETURNING id, state, awaiting_info_turns
"""


def _new_claim_token(worker_id: str | None = None) -> str:
    prefix = worker_id or f"{socket.gethostname()}-{os.getpid()}"
    return f"{prefix}:{uuid.uuid4().hex[:12]}"[:128]


def _sanitize(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}".replace("\n", " ")[:300]


def _extract_message(event: asyncpg.Record) -> tuple[str, str]:
    payload = event["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    sender = str(payload.get("from") or "")
    text_obj = payload.get("text") or {}
    text = str(text_obj.get("body") or "") if isinstance(text_obj, dict) else ""
    return sender, text


async def _audit(
    conn: asyncpg.Connection,
    event: asyncpg.Record,
    conversation_id: Any,
    event_type: str,
    from_state: str | None,
    to_state: str | None,
    details: dict[str, Any],
) -> None:
    await conn.execute(
        """
        INSERT INTO audit_logs (
            tenant_id, conversation_id, inbound_event_id, event_type,
            from_state, to_state, details
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
        """,
        event["tenant_id"],
        conversation_id,
        event["id"],
        event_type,
        from_state,
        to_state,
        json.dumps(details, ensure_ascii=False),
    )


async def _apply_transition(
    conn: asyncpg.Connection,
    event: asyncpg.Record,
    conversation_id: Any,
    current: ConversationState,
    target: ConversationState,
    awaiting_info_turns: int,
    details: dict[str, Any],
) -> ConversationState:
    new_state = transition(current, target)  # levanta InvalidStateTransitionError
    await conn.execute(
        """
        UPDATE conversations
        SET state = $2, awaiting_info_turns = $3, updated_at = NOW()
        WHERE id = $1
        """,
        conversation_id,
        new_state.value,
        awaiting_info_turns,
    )
    await _audit(
        conn, event, conversation_id, "STATE_TRANSITION", current.value, new_state.value, details
    )
    return new_state


async def _decide(
    provider: LLMProvider, text: str, awaiting_info_turns: int
) -> tuple[DecisionOutput | None, Outcome, str | None]:
    try:
        raw = await generate_with_retry(provider, text)
        try:
            decision = parse_decision(raw)
        except SchemaValidationError:
            # Exatamente 1 tentativa de correção; repetir mais não resolve erro de schema.
            raw = await generate_with_retry(provider, text, correction=True)
            decision = parse_decision(raw)
    except ProviderFailure as exc:
        return None, Outcome(
            ConversationState.HUMAN_HANDOFF, HandoffReason.LLM_PROVIDER_FAILURE
        ), _sanitize(exc)
    except SchemaValidationError as exc:
        return None, Outcome(
            ConversationState.HUMAN_HANDOFF, HandoffReason.SCHEMA_VALIDATION_FAILURE
        ), _sanitize(exc)

    outcome = decide_outcome(
        action=decision.action,
        confidence=decision.confidence,
        awaiting_info_turns=awaiting_info_turns,
        violation=check_policy(decision),
    )
    return decision, outcome, None


async def _claim_event(
    pool: asyncpg.Pool,
    *,
    tenant_id: str | None,
    claim_token: str,
    lease_seconds: float,
) -> tuple[asyncpg.Record | None, str, str, int, bool]:
    """Tx curta 1: reivindica evento; se conversa já está em HUMAN_HANDOFF, conclui sem LLM."""
    async with pool.acquire() as conn, conn.transaction():
        event = await conn.fetchrow(CLAIM_SQL, tenant_id, lease_seconds, claim_token)
        if event is None:
            return None, "", "", 0, False

        sender, text = _extract_message(event)
        conv = await conn.fetchrow(
            """
            SELECT id, state, awaiting_info_turns
            FROM conversations
            WHERE tenant_id = $1 AND channel = $2 AND external_user_id = $3
            """,
            event["tenant_id"],
            event["channel"],
            sender,
        )
        if conv is not None and conv["state"] == ConversationState.HUMAN_HANDOFF.value:
            await conn.fetchrow(CAS_MARK_PROCESSED_SQL, event["id"], claim_token, None)
            await _audit(
                conn, event, conv["id"], "EVENT_SKIPPED_HANDOFF",
                ConversationState.HUMAN_HANDOFF.value,
                ConversationState.HUMAN_HANDOFF.value,
                {"reason": "conversation in HUMAN_HANDOFF; LLM not called"},
            )
            return event, sender, text, 0, True

        turns = conv["awaiting_info_turns"] if conv is not None else 0
        return event, sender, text, turns, False


async def _persist_outcome(
    pool: asyncpg.Pool,
    *,
    event: asyncpg.Record,
    claim_token: str,
    sender: str,
    text: str,
    decision: DecisionOutput | None,
    outcome: Outcome,
    error: str | None,
) -> str:
    """Tx curta 2: valida posse via CAS antes de gravar transição, handoff, envio e auditoria."""
    async with pool.acquire() as conn, conn.transaction():
        claimed = await conn.fetchrow(
            CAS_MARK_PROCESSED_SQL, event["id"], claim_token, error
        )
        if claimed is None:
            logger.warning("lease lost before persist for inbound_event %s", event["id"])
            return "LEASE_LOST"

        conv = await conn.fetchrow(
            UPSERT_CONVERSATION_SQL, event["tenant_id"], event["channel"], sender
        )
        conv_id = conv["id"]
        state = ConversationState(conv["state"])
        turns = conv["awaiting_info_turns"]

        if state is ConversationState.HUMAN_HANDOFF:
            await _audit(
                conn, event, conv_id, "EVENT_SKIPPED_HANDOFF", state.value, state.value,
                {"reason": "conversation entered HUMAN_HANDOFF before persist"},
            )
            return "SKIPPED_HANDOFF"

        if state in (ConversationState.AWAITING_INFO, ConversationState.RESOLVED):
            state = await _apply_transition(
                conn, event, conv_id, state, ConversationState.OPEN, turns,
                {"trigger": "NEW_INBOUND_MESSAGE"},
            )

        if decision is not None:
            outcome = decide_outcome(
                action=decision.action,
                confidence=decision.confidence,
                awaiting_info_turns=turns,
                violation=check_policy(decision),
            )

        details: dict[str, Any] = {
            "handoff_reason": outcome.handoff_reason.value if outcome.handoff_reason else None,
        }
        if decision is not None:
            details["decision"] = decision.model_dump(exclude={"reply_text"})
        if error is not None:
            details["last_error"] = error
        await _audit(
            conn, event, conv_id, "LLM_FAILURE" if error else "DECISION",
            state.value, outcome.to_state.value, details,
        )

        new_turns = turns + 1 if outcome.to_state is ConversationState.AWAITING_INFO else 0
        await _apply_transition(
            conn, event, conv_id, state, outcome.to_state, new_turns, details
        )

        if outcome.to_state is ConversationState.HUMAN_HANDOFF:
            summary = f"{outcome.handoff_reason.value}: {text[:200]}"
            if decision is not None and decision.handoff_reason:
                summary += f" | {decision.handoff_reason[:200]}"
            # Fecha handoff anterior caso a conversa tenha sido reaberta sem encerrá-lo.
            await conn.execute(
                """
                UPDATE handoffs
                SET status = 'CLOSED'
                WHERE conversation_id = $1 AND status IN ('OPEN', 'ASSIGNED')
                """,
                conv_id,
            )
            await conn.execute(
                """
                INSERT INTO handoffs (
                    conversation_id, inbound_event_id, tenant_id, reason, summary
                )
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (inbound_event_id) DO NOTHING
                """,
                conv_id,
                event["id"],
                event["tenant_id"],
                outcome.handoff_reason.value,
                summary,
            )
            body = SAFE_HANDOFF_MESSAGE
        else:
            body = decision.reply_text

        # Segunda barreira contra envio duplicado.
        await conn.execute(
            """
            INSERT INTO outbound_dispatches (
                inbound_event_id, tenant_id, channel, recipient_id, body
            )
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (inbound_event_id) DO NOTHING
            """,
            event["id"],
            event["tenant_id"],
            event["channel"],
            sender,
            body,
        )
        return outcome.to_state.value


async def _record_failure(
    pool: asyncpg.Pool, event: asyncpg.Record, claim_token: str, exc: Exception
) -> None:
    """Falha inesperada: CAS marca FAILED (sem loop) e registra em audit_logs."""
    last_error = _sanitize(exc)
    is_transition = isinstance(exc, InvalidStateTransitionError)
    valid_states = {s.value for s in ConversationState}
    from_state = exc.from_state if is_transition and exc.from_state in valid_states else None
    to_state = exc.to_state if is_transition and exc.to_state in valid_states else None
    details: dict[str, Any] = {"last_error": last_error}
    if is_transition:
        details["attempted_from_state"] = exc.from_state
        details["attempted_to_state"] = exc.to_state
    async with pool.acquire() as conn, conn.transaction():
        claimed = await conn.fetchrow(
            CAS_MARK_FAILED_SQL, event["id"], claim_token, last_error
        )
        if claimed is None:
            return
        await _audit(
            conn, event, None,
            "INVALID_TRANSITION" if is_transition else "PROCESSING_ERROR",
            from_state,
            to_state,
            details,
        )


async def process_next(
    pool: asyncpg.Pool,
    provider: LLMProvider,
    *,
    tenant_id: str | None = None,
    worker_id: str | None = None,
    lease_seconds: float = WORKER_LEASE_SECONDS,
) -> str | None:
    """Processa no máximo 1 evento disponível com lease curto + CAS. Retorna None se fila vazia."""
    claim_token = _new_claim_token(worker_id)
    event, sender, text, turns, skipped = await _claim_event(
        pool, tenant_id=tenant_id, claim_token=claim_token, lease_seconds=lease_seconds
    )
    if event is None:
        return None
    if skipped:
        return "SKIPPED_HANDOFF"

    try:
        decision: DecisionOutput | None = None
        error: str | None = None
        if is_human_request(text):
            outcome = Outcome(ConversationState.HUMAN_HANDOFF, HandoffReason.USER_REQUESTED_HUMAN)
        else:
            decision, outcome, error = await _decide(provider, text, turns)

        return await _persist_outcome(
            pool,
            event=event,
            claim_token=claim_token,
            sender=sender,
            text=text,
            decision=decision,
            outcome=outcome,
            error=error,
        )
    except Exception as exc:
        logger.exception("failed to process inbound_event %s", event["id"])
        await _record_failure(pool, event, claim_token, exc)
        return "FAILED"


async def run_forever(poll_interval: float = 1.0) -> None:
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    provider = get_provider()
    try:
        while True:
            try:
                result = await process_next(pool, provider)
            except Exception:
                logger.exception("worker iteration failed")
                result = None
            if result is None:
                await asyncio.sleep(poll_interval)
    finally:
        await pool.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_forever())
