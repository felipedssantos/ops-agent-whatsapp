import asyncio
import hashlib
import os
import uuid
from typing import Any

import asyncpg
import httpx
import pytest
import pytest_asyncio

DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://ops:ops_dev_password@localhost:5432/ops_agent",
)
API_BASE_URL = os.getenv("TEST_API_BASE_URL", "http://localhost:8000")


def compute_idempotency_key(channel: str, tenant_id: str, provider_message_id: str) -> str:
    raw = f"{channel}:{tenant_id}:{provider_message_id}".encode()
    return hashlib.sha256(raw).hexdigest()


def build_whatsapp_payload(
    *,
    tenant_id: str,
    provider_message_id: str,
    from_number: str = "5531999990000",
    text: str = "Qual o prazo de reembolso?",
) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "id": provider_message_id,
                                    "from": from_number,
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


@pytest_asyncio.fixture
async def db_pool() -> asyncpg.Pool:
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
    try:
        yield pool
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_concurrent_duplicate_webhooks_produce_single_job(db_pool: asyncpg.Pool) -> None:
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    provider_message_id = f"wamid.{uuid.uuid4().hex}"
    payload = build_whatsapp_payload(
        tenant_id=tenant_id,
        provider_message_id=provider_message_id,
    )

    async with httpx.AsyncClient(base_url=API_BASE_URL, timeout=10.0) as client:
        tasks = [
            client.post("/webhooks/whatsapp", json=payload)
            for _ in range(10)
        ]
        responses = await asyncio.gather(*tasks)

    assert all(r.status_code in (200, 202) for r in responses)
    bodies = [r.json() for r in responses]
    assert sum(b["accepted"] for b in bodies) == 10
    assert sum(b["queued"] for b in bodies) == 1
    assert sum(b["deduplicated"] for b in bodies) == 9

    idem_key = compute_idempotency_key("whatsapp", tenant_id, provider_message_id)

    async with db_pool.acquire() as conn:
        event_count = await conn.fetchval(
            "SELECT COUNT(*) FROM inbound_events WHERE idempotency_key = $1",
            idem_key,
        )
        event_row = await conn.fetchrow(
            "SELECT id, status FROM inbound_events WHERE idempotency_key = $1",
            idem_key,
        )
        dispatch_count = await conn.fetchval(
            "SELECT COUNT(*) FROM outbound_dispatches WHERE inbound_event_id = $1",
            event_row["id"],
        )

    assert event_count == 1
    assert event_row["status"] == "QUEUED"
    assert dispatch_count <= 1


@pytest.mark.asyncio
async def test_same_message_id_different_tenants_are_isolated(db_pool: asyncpg.Pool) -> None:
    shared_message_id = f"wamid.{uuid.uuid4().hex}"
    tenant_a = f"tenant-a-{uuid.uuid4().hex[:6]}"
    tenant_b = f"tenant-b-{uuid.uuid4().hex[:6]}"

    payload_a = build_whatsapp_payload(
        tenant_id=tenant_a,
        provider_message_id=shared_message_id,
    )
    payload_b = build_whatsapp_payload(
        tenant_id=tenant_b,
        provider_message_id=shared_message_id,
    )

    async with httpx.AsyncClient(base_url=API_BASE_URL, timeout=10.0) as client:
        resp_a, resp_b = await asyncio.gather(
            client.post("/webhooks/whatsapp", json=payload_a),
            client.post("/webhooks/whatsapp", json=payload_b),
        )

    assert resp_a.status_code in (200, 202)
    assert resp_b.status_code in (200, 202)

    key_a = compute_idempotency_key("whatsapp", tenant_a, shared_message_id)
    key_b = compute_idempotency_key("whatsapp", tenant_b, shared_message_id)

    async with db_pool.acquire() as conn:
        count_a = await conn.fetchval(
            "SELECT COUNT(*) FROM inbound_events WHERE idempotency_key = $1",
            key_a,
        )
        count_b = await conn.fetchval(
            "SELECT COUNT(*) FROM inbound_events WHERE idempotency_key = $1",
            key_b,
        )

    assert count_a == 1
    assert count_b == 1
    assert key_a != key_b


@pytest.mark.asyncio
async def test_unsupported_channel_returns_404() -> None:
    async with httpx.AsyncClient(base_url=API_BASE_URL, timeout=10.0) as client:
        resp = await client.post("/webhooks/telegram", json={"tenant_id": "t1"})

    assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        b"[]",
        b"null",
        b"{}",
        b'{"tenant_id": "t1", "entry": "invalid"}',
        b'{"tenant_id": "t1", "entry": [{"changes": [{"value": {"messages": [{"id": "", "from": "5511"}]}}]}]}',
    ],
)
async def test_invalid_payloads_return_400(body: bytes) -> None:
    async with httpx.AsyncClient(base_url=API_BASE_URL, timeout=10.0) as client:
        resp = await client.post(
            "/webhooks/whatsapp",
            content=body,
            headers={"content-type": "application/json"},
        )

    assert resp.status_code == 400
