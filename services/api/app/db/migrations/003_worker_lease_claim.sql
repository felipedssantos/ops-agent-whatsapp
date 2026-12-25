-- TASK-002 follow-up: lease/claim curto em inbound_events para evitar lock longo durante chamada LLM.
-- Idempotente: segura para reaplicação e para initdb em volume zerado (após 001 e 002).

ALTER TABLE inbound_events
    DROP CONSTRAINT IF EXISTS chk_inbound_events_status;

ALTER TABLE inbound_events
    ADD CONSTRAINT chk_inbound_events_status CHECK (
        status IN ('RECEIVED', 'QUEUED', 'PROCESSING', 'PROCESSED', 'FAILED')
    );

ALTER TABLE inbound_events
    ADD COLUMN IF NOT EXISTS locked_by VARCHAR(128),
    ADD COLUMN IF NOT EXISTS locked_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_inbound_events_claim
    ON inbound_events (status, locked_at, created_at)
    WHERE status IN ('QUEUED', 'PROCESSING');
