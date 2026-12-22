CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS inbound_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id VARCHAR(128) NOT NULL,
    channel VARCHAR(64) NOT NULL,
    provider_message_id VARCHAR(255) NOT NULL,
    idempotency_key CHAR(64) NOT NULL,
    payload JSONB NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'RECEIVED',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ,
    CONSTRAINT uq_inbound_events_idempotency_key UNIQUE (idempotency_key),
    CONSTRAINT chk_inbound_events_status CHECK (
        status IN ('RECEIVED', 'QUEUED', 'PROCESSED', 'FAILED')
    )
);

CREATE INDEX IF NOT EXISTS idx_inbound_events_tenant_status_created
    ON inbound_events (tenant_id, status, created_at);

CREATE TABLE IF NOT EXISTS outbound_dispatches (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    inbound_event_id UUID NOT NULL REFERENCES inbound_events(id) ON DELETE CASCADE,
    tenant_id VARCHAR(128) NOT NULL,
    channel VARCHAR(64) NOT NULL,
    recipient_id VARCHAR(255) NOT NULL,
    body TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_outbound_dispatches_inbound_event UNIQUE (inbound_event_id)
);

CREATE OR REPLACE FUNCTION set_inbound_events_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_inbound_events_updated_at ON inbound_events;
CREATE TRIGGER trg_inbound_events_updated_at
BEFORE UPDATE ON inbound_events
FOR EACH ROW
EXECUTE FUNCTION set_inbound_events_updated_at();
