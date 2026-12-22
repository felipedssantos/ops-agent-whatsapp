import hashlib
import json
import os
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
from fastapi import FastAPI, Header, HTTPException, Request, status

from .adapters.mock_whatsapp import MockWhatsAppAdapter

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://ops:ops_dev_password@localhost:5432/ops_agent",
)

adapter = MockWhatsAppAdapter()


def compute_idempotency_key(channel: str, tenant_id: str, provider_message_id: str) -> str:
    raw = f"{channel}:{tenant_id}:{provider_message_id}".encode()
    return hashlib.sha256(raw).hexdigest()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
    try:
        yield
    finally:
        await app.state.db_pool.close()


app = FastAPI(title="ops-agent-whatsapp API", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhooks/{channel}", status_code=status.HTTP_202_ACCEPTED)
async def receive_webhook(
    channel: str,
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, Any]:
    if channel != adapter.channel_name:
        raise HTTPException(status_code=404, detail="Unsupported channel")

    raw_body = await request.body()
    if not adapter.verify_signature(raw_body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        normalized = adapter.parse_webhook(payload)
    except (UnicodeDecodeError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    inserted_ids: list[str] = []
    deduplicated_count = 0

    async with request.app.state.db_pool.acquire() as conn:
        for msg in normalized:
            idem_key = compute_idempotency_key(
                msg.channel, msg.tenant_id, msg.provider_message_id
            )
            row = await conn.fetchrow(
                """
                INSERT INTO inbound_events (
                    tenant_id, channel, provider_message_id, idempotency_key, payload, status
                )
                VALUES ($1, $2, $3, $4, $5::jsonb, 'QUEUED')
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id
                """,
                msg.tenant_id,
                msg.channel,
                msg.provider_message_id,
                idem_key,
                json.dumps(msg.raw_payload),
            )
            if row:
                inserted_ids.append(str(row["id"]))
            else:
                deduplicated_count += 1

    return {
        "accepted": len(normalized),
        "queued": len(inserted_ids),
        "deduplicated": deduplicated_count,
        "event_ids": inserted_ids,
    }
