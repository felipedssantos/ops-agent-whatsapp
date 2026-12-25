import asyncio
import hashlib
import json
import os
import uuid
from typing import Any

import asyncpg
import httpx
import pytest
import pytest_asyncio

from app.domain.state_machine import (
    ALLOWED_TRANSITIONS,
    ConversationState,
    HandoffReason,
    InvalidStateTransitionError,
    decide_outcome,
    is_human_request,
    transition,
)
from worker.consumer import SAFE_HANDOFF_MESSAGE, process_next
from worker.guardrails import SchemaValidationError, check_policy, parse_decision
from worker.llm_provider import (
    FakeLLMProvider,
    ProviderFailure,
    generate_with_retry,
    get_provider,
)

DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://ops:ops_dev_password@localhost:5432/ops_agent",
)
API_BASE_URL = os.getenv(
    "TEST_API_BASE_URL",
    os.getenv("API_BASE_URL", "http://localhost:8000"),
)
S = ConversationState


# ---------------------------------------------------------------------------
# Unit: state machine, guardrails, provider retry
# ---------------------------------------------------------------------------

VALID_PAIRS = [(src, dst) for src, dsts in ALLOWED_TRANSITIONS.items() for dst in dsts]
INVALID_PAIRS = [
    (src, dst) for src in S for dst in S if dst not in ALLOWED_TRANSITIONS[src]
]


@pytest.mark.parametrize(("src", "dst"), VALID_PAIRS)
def test_valid_transitions_are_allowed(src: S, dst: S) -> None:
    assert transition(src, dst) is dst


@pytest.mark.parametrize(("src", "dst"), INVALID_PAIRS)
def test_invalid_transitions_raise(src: S, dst: S) -> None:
    with pytest.raises(InvalidStateTransitionError):
        transition(src, dst)


def test_unknown_state_raises() -> None:
    with pytest.raises(InvalidStateTransitionError):
        transition("OPEN", "CLOSED")


def test_human_handoff_has_no_automatic_exit() -> None:
    assert ALLOWED_TRANSITIONS[S.HUMAN_HANDOFF] == frozenset()


@pytest.mark.parametrize(
    ("kwargs", "expected_state", "expected_reason"),
    [
        ({"action": "REPLY", "confidence": 0.9}, S.RESOLVED, None),
        ({"action": "REPLY", "confidence": 0.69}, S.HUMAN_HANDOFF, HandoffReason.LOW_CONFIDENCE),
        ({"action": "HANDOFF", "confidence": 0.95}, S.HUMAN_HANDOFF, HandoffReason.POLICY_EXCEPTION),
        ({"action": "ASK_INFO", "confidence": 0.9}, S.AWAITING_INFO, None),
        (
            {"action": "ASK_INFO", "confidence": 0.9, "awaiting_info_turns": 3},
            S.HUMAN_HANDOFF,
            HandoffReason.AWAITING_INFO_LIMIT,
        ),
        (
            {"action": "REPLY", "confidence": 0.9, "violation": HandoffReason.GUARDRAIL_VIOLATION},
            S.HUMAN_HANDOFF,
            HandoffReason.GUARDRAIL_VIOLATION,
        ),
    ],
)
def test_decide_outcome_rules(
    kwargs: dict[str, Any], expected_state: S, expected_reason: HandoffReason | None
) -> None:
    kwargs.setdefault("awaiting_info_turns", 0)
    outcome = decide_outcome(**kwargs)
    assert outcome.to_state is expected_state
    assert outcome.handoff_reason == expected_reason


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Quero falar com atendente", True),
        ("preciso de um HUMANO", True),
        ("suporte por favor", True),
        ("Qual o prazo de reembolso?", False),
        ("Não suportei a demora", False),
        ("Atendimento superhumano", False),
    ],
)
def test_human_request_detection(text: str, expected: bool) -> None:
    assert is_human_request(text) is expected


def test_parse_decision_rejects_invalid_schema() -> None:
    for raw in (
        "not json",
        json.dumps({"intent": "x"}),
        json.dumps({"intent": "x", "action": "SEND", "confidence": 0.9, "reply_text": "ok"}),
        json.dumps({"intent": "x", "action": "REPLY", "confidence": 1.5, "reply_text": "ok"}),
        json.dumps(
            {"intent": "x", "action": "REPLY", "confidence": 0.9, "reply_text": "ok", "extra": 1}
        ),
    ):
        with pytest.raises(SchemaValidationError):
            parse_decision(raw)


def test_check_policy_requires_grounded_policy_ref() -> None:
    base = {"intent": "refund_deadline", "action": "REPLY", "confidence": 0.9, "reply_text": "ok"}
    assert check_policy(parse_decision(json.dumps(base))) is HandoffReason.GUARDRAIL_VIOLATION
    grounded = parse_decision(json.dumps({**base, "policy_ref": "POL-REFUND-7D"}))
    assert check_policy(grounded) is None
    unmapped = parse_decision(json.dumps({**base, "intent": "crypto_refund"}))
    assert check_policy(unmapped) is HandoffReason.POLICY_EXCEPTION
    blank = parse_decision(json.dumps({**base, "policy_ref": "POL-REFUND-7D", "reply_text": " "}))
    assert check_policy(blank) is HandoffReason.GUARDRAIL_VIOLATION


@pytest.mark.asyncio
async def test_retry_is_bounded_when_provider_always_fails() -> None:
    provider = FakeLLMProvider(fail_rate=1.0)
    with pytest.raises(ProviderFailure):
        await generate_with_retry(provider, "reembolso", backoffs=(0.0, 0.0))
    assert provider.calls == 3  # 1 chamada + 2 retries


# ---------------------------------------------------------------------------
# Integration: worker against Postgres
# ---------------------------------------------------------------------------


class StubProvider:
    def __init__(self, raw: str | dict, delay: float = 0.0) -> None:
        self.raw = raw if isinstance(raw, str) else json.dumps(raw)
        self.delay = delay
        self.calls = 0

    async def generate(self, text: str, *, correction: bool = False) -> str:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.raw


@pytest_asyncio.fixture
async def db_pool() -> asyncpg.Pool:
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture
def tenant_id() -> str:
    return f"tenant-t2-{uuid.uuid4().hex[:12]}"


async def enqueue(
    pool: asyncpg.Pool,
    tenant_id: str,
    text: str,
    *,
    sender: str = "5531999990000",
    channel: str = "whatsapp",
) -> uuid.UUID:
    """Insere inbound_event como a API faz (status QUEUED, payload = mensagem normalizada)."""
    msg_id = f"wamid.{uuid.uuid4().hex}"
    payload = {"id": msg_id, "from": sender, "type": "text", "text": {"body": text}}
    idem_key = hashlib.sha256(f"{channel}:{tenant_id}:{msg_id}".encode()).hexdigest()
    return await pool.fetchval(
        """
        INSERT INTO inbound_events (
            tenant_id, channel, provider_message_id, idempotency_key, payload, status
        )
        VALUES ($1, $2, $3, $4, $5::jsonb, 'QUEUED')
        RETURNING id
        """,
        tenant_id,
        channel,
        msg_id,
        idem_key,
        json.dumps(payload),
    )


async def conversation_state(pool: asyncpg.Pool, tenant_id: str) -> str:
    return await pool.fetchval("SELECT state FROM conversations WHERE tenant_id = $1", tenant_id)


async def count(pool: asyncpg.Pool, table: str, tenant_id: str) -> int:
    return await pool.fetchval(f"SELECT COUNT(*) FROM {table} WHERE tenant_id = $1", tenant_id)


@pytest.mark.asyncio
async def test_happy_path_reply_transitions_to_resolved(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    event_id = await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")

    result = await process_next(db_pool, FakeLLMProvider(), tenant_id=tenant_id)

    assert result == "RESOLVED"
    assert await conversation_state(db_pool, tenant_id) == "RESOLVED"
    body = await db_pool.fetchval(
        "SELECT body FROM outbound_dispatches WHERE inbound_event_id = $1", event_id
    )
    assert "7 dias" in body
    status = await db_pool.fetchval("SELECT status FROM inbound_events WHERE id = $1", event_id)
    assert status == "PROCESSED"
    assert await count(db_pool, "handoffs", tenant_id) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "provider_factory", "expected_reason"),
    [
        (
            "Qual o prazo de reembolso?",
            lambda: StubProvider(
                {
                    "intent": "refund_deadline",
                    "action": "REPLY",
                    "confidence": 0.5,
                    "reply_text": "Talvez 7 dias.",
                    "policy_ref": "POL-REFUND-7D",
                }
            ),
            "LOW_CONFIDENCE",
        ),
        ("Quero uma exceção na multa do contrato", FakeLLMProvider, "POLICY_EXCEPTION"),
    ],
    ids=["low_confidence", "policy_exception"],
)
async def test_low_confidence_or_exception_triggers_handoff(
    db_pool: asyncpg.Pool, tenant_id: str, text: str, provider_factory, expected_reason: str
) -> None:
    event_id = await enqueue(db_pool, tenant_id, text)

    result = await process_next(db_pool, provider_factory(), tenant_id=tenant_id)

    assert result == "HUMAN_HANDOFF"
    assert await conversation_state(db_pool, tenant_id) == "HUMAN_HANDOFF"
    handoff = await db_pool.fetchrow(
        "SELECT reason, status, summary FROM handoffs WHERE inbound_event_id = $1", event_id
    )
    assert handoff["reason"] == expected_reason
    assert handoff["status"] == "OPEN"
    assert handoff["summary"]
    body = await db_pool.fetchval(
        "SELECT body FROM outbound_dispatches WHERE inbound_event_id = $1", event_id
    )
    assert body == SAFE_HANDOFF_MESSAGE
    audit_types = {
        r["event_type"]
        for r in await db_pool.fetch(
            "SELECT event_type FROM audit_logs WHERE inbound_event_id = $1", event_id
        )
    }
    assert {"DECISION", "STATE_TRANSITION"} <= audit_types


@pytest.mark.asyncio
async def test_messages_after_handoff_do_not_call_llm(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    await enqueue(db_pool, tenant_id, "Quero falar com atendente")
    first_provider = StubProvider("{}")
    assert await process_next(db_pool, first_provider, tenant_id=tenant_id) == "HUMAN_HANDOFF"
    assert first_provider.calls == 0  # pedido explícito é regra determinística, sem LLM

    second_id = await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")
    provider = FakeLLMProvider()
    result = await process_next(db_pool, provider, tenant_id=tenant_id)

    assert result == "SKIPPED_HANDOFF"
    assert provider.calls == 0
    assert await conversation_state(db_pool, tenant_id) == "HUMAN_HANDOFF"
    status = await db_pool.fetchval("SELECT status FROM inbound_events WHERE id = $1", second_id)
    assert status == "PROCESSED"
    assert await db_pool.fetchval(
        "SELECT COUNT(*) FROM outbound_dispatches WHERE inbound_event_id = $1", second_id
    ) == 0
    assert await count(db_pool, "outbound_dispatches", tenant_id) == 1
    assert await count(db_pool, "handoffs", tenant_id) == 1


@pytest.mark.asyncio
async def test_llm_failure_triggers_deterministic_fallback(
    db_pool: asyncpg.Pool, tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    monkeypatch.setenv("LLM_FAIL_RATE", "1.0")
    provider = get_provider()
    event_id = await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")

    result = await asyncio.wait_for(
        process_next(db_pool, provider, tenant_id=tenant_id), timeout=10
    )

    assert result == "HUMAN_HANDOFF"
    assert provider.calls == 3  # retry esgotado, sem loop
    assert await conversation_state(db_pool, tenant_id) == "HUMAN_HANDOFF"
    reason = await db_pool.fetchval(
        "SELECT reason FROM handoffs WHERE inbound_event_id = $1", event_id
    )
    assert reason == "LLM_PROVIDER_FAILURE"
    event = await db_pool.fetchrow(
        "SELECT status, last_error FROM inbound_events WHERE id = $1", event_id
    )
    assert event["status"] == "PROCESSED"
    assert event["last_error"]
    failure = await db_pool.fetchval(
        "SELECT details->>'last_error' FROM audit_logs "
        "WHERE inbound_event_id = $1 AND event_type = 'LLM_FAILURE'",
        event_id,
    )
    assert failure

    # Worker segue vivo: próxima iteração não reprocessa nem duplica envio.
    assert await process_next(db_pool, provider, tenant_id=tenant_id) is None
    assert provider.calls == 3
    rows = await db_pool.fetch(
        "SELECT body FROM outbound_dispatches WHERE inbound_event_id = $1", event_id
    )
    assert [r["body"] for r in rows] == [SAFE_HANDOFF_MESSAGE]


@pytest.mark.asyncio
async def test_invalid_schema_output_triggers_handoff(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    provider = StubProvider({"intent": "refund_deadline", "action": "MAYBE"})
    event_id = await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")

    result = await process_next(db_pool, provider, tenant_id=tenant_id)

    assert result == "HUMAN_HANDOFF"
    assert provider.calls == 2  # chamada original + 1 correção
    reason = await db_pool.fetchval(
        "SELECT reason FROM handoffs WHERE inbound_event_id = $1", event_id
    )
    assert reason == "SCHEMA_VALIDATION_FAILURE"
    body = await db_pool.fetchval(
        "SELECT body FROM outbound_dispatches WHERE inbound_event_id = $1", event_id
    )
    assert body == SAFE_HANDOFF_MESSAGE


@pytest.mark.asyncio
async def test_concurrent_workers_process_event_once(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    event_id = await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")
    provider = StubProvider(
        {
            "intent": "refund_deadline",
            "action": "REPLY",
            "confidence": 0.9,
            "reply_text": "O prazo de reembolso é de 7 dias.",
            "policy_ref": "POL-REFUND-7D",
        },
        delay=0.3,  # mantém o lock enquanto os outros workers tentam reivindicar
    )

    results = await asyncio.gather(
        *(process_next(db_pool, provider, tenant_id=tenant_id) for _ in range(5))
    )

    assert results.count("RESOLVED") == 1
    assert results.count(None) == 4
    assert provider.calls == 1
    assert await db_pool.fetchval(
        "SELECT COUNT(*) FROM outbound_dispatches WHERE inbound_event_id = $1", event_id
    ) == 1
    assert await count(db_pool, "conversations", tenant_id) == 1


@pytest.mark.asyncio
async def test_awaiting_info_exceeding_limit_triggers_handoff(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    provider = FakeLLMProvider()
    for _ in range(3):
        await enqueue(db_pool, tenant_id, "Qual status do meu pedido?")
        assert await process_next(db_pool, provider, tenant_id=tenant_id) == "AWAITING_INFO"

    fourth_id = await enqueue(db_pool, tenant_id, "Ainda sobre o pedido")
    assert await process_next(db_pool, provider, tenant_id=tenant_id) == "HUMAN_HANDOFF"
    reason = await db_pool.fetchval(
        "SELECT reason FROM handoffs WHERE inbound_event_id = $1", fourth_id
    )
    assert reason == "AWAITING_INFO_LIMIT"


@pytest.mark.asyncio
async def test_resolved_conversation_reopens_on_new_message(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    provider = FakeLLMProvider()
    await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")
    assert await process_next(db_pool, provider, tenant_id=tenant_id) == "RESOLVED"

    second_id = await enqueue(db_pool, tenant_id, "Qual o prazo de entrega?")
    assert await process_next(db_pool, provider, tenant_id=tenant_id) == "RESOLVED"
    transitions = {
        (r["from_state"], r["to_state"])
        for r in await db_pool.fetch(
            "SELECT from_state, to_state FROM audit_logs "
            "WHERE inbound_event_id = $1 AND event_type = 'STATE_TRANSITION'",
            second_id,
        )
    }
    assert transitions == {("RESOLVED", "OPEN"), ("OPEN", "RESOLVED")}


@pytest.mark.asyncio
async def test_guardrail_violation_triggers_handoff_end_to_end(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    provider = StubProvider(
        {
            "intent": "refund_deadline",
            "action": "REPLY",
            "confidence": 0.95,
            "reply_text": "Prazo de 7 dias.",
            "policy_ref": None,
        }
    )
    event_id = await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")

    assert await process_next(db_pool, provider, tenant_id=tenant_id) == "HUMAN_HANDOFF"
    reason = await db_pool.fetchval(
        "SELECT reason FROM handoffs WHERE inbound_event_id = $1", event_id
    )
    assert reason == "GUARDRAIL_VIOLATION"


@pytest.mark.asyncio
async def test_reopened_conversation_closes_stale_handoff(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    first_id = await enqueue(db_pool, tenant_id, "Quero falar com atendente")
    assert await process_next(db_pool, FakeLLMProvider(), tenant_id=tenant_id) == "HUMAN_HANDOFF"

    # Simula reabertura manual sem fechar o handoff anterior.
    await db_pool.execute(
        "UPDATE conversations SET state = 'OPEN' WHERE tenant_id = $1", tenant_id
    )
    second_id = await enqueue(db_pool, tenant_id, "Preciso de suporte")
    assert await process_next(db_pool, FakeLLMProvider(), tenant_id=tenant_id) == "HUMAN_HANDOFF"

    statuses = {
        r["inbound_event_id"]: r["status"]
        for r in await db_pool.fetch(
            "SELECT inbound_event_id, status FROM handoffs WHERE tenant_id = $1", tenant_id
        )
    }
    assert statuses == {first_id: "CLOSED", second_id: "OPEN"}


@pytest.mark.asyncio
async def test_record_failure_handles_unknown_state_without_check_violation(
    db_pool: asyncpg.Pool, tenant_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import worker.consumer as consumer_mod

    def bad_transition(current: str, target: str) -> ConversationState:
        raise InvalidStateTransitionError("OPEN", "UNKNOWN_STATE")

    monkeypatch.setattr(consumer_mod, "transition", bad_transition)
    event_id = await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")

    assert await process_next(db_pool, FakeLLMProvider(), tenant_id=tenant_id) == "FAILED"
    status = await db_pool.fetchval("SELECT status FROM inbound_events WHERE id = $1", event_id)
    assert status == "FAILED"
    row = await db_pool.fetchrow(
        "SELECT event_type, from_state, to_state, details->>'attempted_to_state' AS attempted "
        "FROM audit_logs WHERE inbound_event_id = $1",
        event_id,
    )
    assert row["event_type"] == "INVALID_TRANSITION"
    assert row["from_state"] == "OPEN"
    assert row["to_state"] is None
    assert row["attempted"] == "UNKNOWN_STATE"


@pytest.mark.asyncio
async def test_lease_expiry_and_cas_prevents_duplicate_persist(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    event_id = await enqueue(db_pool, tenant_id, "Qual o prazo de reembolso?")
    slow_provider = StubProvider(
        {
            "intent": "refund_deadline",
            "action": "REPLY",
            "confidence": 0.9,
            "reply_text": "Resposta atrasada do worker 1.",
            "policy_ref": "POL-REFUND-7D",
        },
        delay=0.35,
    )
    fast_provider = FakeLLMProvider()

    w1_task = asyncio.create_task(
        process_next(
            db_pool, slow_provider, tenant_id=tenant_id, worker_id="w1", lease_seconds=0.1
        )
    )
    # Aguarda o lease do w1 expirar enquanto o LLM ainda executa (lock de banco já liberado).
    await asyncio.sleep(0.18)
    w2_result = await process_next(
        db_pool, fast_provider, tenant_id=tenant_id, worker_id="w2", lease_seconds=0.1
    )
    w1_result = await w1_task

    assert w2_result == "RESOLVED"
    assert w1_result == "LEASE_LOST"
    bodies = [
        r["body"]
        for r in await db_pool.fetch(
            "SELECT body FROM outbound_dispatches WHERE inbound_event_id = $1", event_id
        )
    ]
    assert len(bodies) == 1
    assert "7 dias" in bodies[0]
    assert await db_pool.fetchval(
        "SELECT COUNT(*) FROM audit_logs "
        "WHERE inbound_event_id = $1 AND event_type = 'DECISION'",
        event_id,
    ) == 1


@pytest.mark.asyncio
async def test_e2e_webhook_to_worker_reply_and_handoff(
    db_pool: asyncpg.Pool, tenant_id: str
) -> None:
    def webhook_payload(text: str) -> dict[str, Any]:
        return {
            "tenant_id": tenant_id,
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "id": f"wamid.{uuid.uuid4().hex}",
                                        "from": "5531999990001",
                                        "type": "text",
                                        "text": {"body": text},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ],
        }

    async with httpx.AsyncClient(base_url=API_BASE_URL, timeout=10.0) as client:
        r1 = await client.post("/webhooks/whatsapp", json=webhook_payload("Qual o prazo de reembolso?"))
        assert r1.status_code == 202
        body1 = r1.json()
        assert body1["queued"] == 1
        event1_id = uuid.UUID(body1["event_ids"][0])

        assert await process_next(db_pool, FakeLLMProvider(), tenant_id=tenant_id) == "RESOLVED"
        assert await conversation_state(db_pool, tenant_id) == "RESOLVED"
        reply1 = await db_pool.fetchval(
            "SELECT body FROM outbound_dispatches WHERE inbound_event_id = $1", event1_id
        )
        assert "7 dias" in reply1

        r2 = await client.post("/webhooks/whatsapp", json=webhook_payload("Quero falar com atendente"))
        assert r2.status_code == 202
        body2 = r2.json()
        assert body2["queued"] == 1
        event2_id = uuid.UUID(body2["event_ids"][0])

        assert await process_next(db_pool, FakeLLMProvider(), tenant_id=tenant_id) == "HUMAN_HANDOFF"
        assert await conversation_state(db_pool, tenant_id) == "HUMAN_HANDOFF"
        handoff_reason = await db_pool.fetchval(
            "SELECT reason FROM handoffs WHERE inbound_event_id = $1", event2_id
        )
        assert handoff_reason == "USER_REQUESTED_HUMAN"
        reply2 = await db_pool.fetchval(
            "SELECT body FROM outbound_dispatches WHERE inbound_event_id = $1", event2_id
        )
        assert reply2 == SAFE_HANDOFF_MESSAGE
