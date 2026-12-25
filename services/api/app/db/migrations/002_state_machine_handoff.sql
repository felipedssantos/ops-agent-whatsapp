-- TASK-002: estado de conversa, handoff humano e trilha de auditoria.
-- Idempotente: pode ser reaplicada sem erro sobre um banco que já tenha a 001.

-- Permite FKs compostas (id, tenant_id) que impedem referência cruzada entre tenants.
CREATE UNIQUE INDEX IF NOT EXISTS uq_inbound_events_id_tenant
    ON inbound_events (id, tenant_id);

CREATE TABLE IF NOT EXISTS conversations (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id VARCHAR(128) NOT NULL,
    channel VARCHAR(64) NOT NULL,
    external_user_id VARCHAR(255) NOT NULL,
    state VARCHAR(32) NOT NULL DEFAULT 'OPEN',
    awaiting_info_turns INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_conversations_tenant_channel_user
        UNIQUE (tenant_id, channel, external_user_id),
    CONSTRAINT uq_conversations_id_tenant UNIQUE (id, tenant_id),
    CONSTRAINT chk_conversations_state CHECK (
        state IN ('OPEN', 'AWAITING_INFO', 'HUMAN_HANDOFF', 'RESOLVED')
    ),
    CONSTRAINT chk_conversations_awaiting_info_turns CHECK (awaiting_info_turns >= 0)
);

CREATE TABLE IF NOT EXISTS handoffs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id UUID NOT NULL,
    inbound_event_id UUID NOT NULL,
    tenant_id VARCHAR(128) NOT NULL,
    reason VARCHAR(64) NOT NULL,
    summary TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'OPEN',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT fk_handoffs_conversation_tenant
        FOREIGN KEY (conversation_id, tenant_id)
        REFERENCES conversations (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT fk_handoffs_inbound_event_tenant
        FOREIGN KEY (inbound_event_id, tenant_id)
        REFERENCES inbound_events (id, tenant_id) ON DELETE CASCADE,
    CONSTRAINT uq_handoffs_inbound_event UNIQUE (inbound_event_id),
    CONSTRAINT chk_handoffs_status CHECK (status IN ('OPEN', 'ASSIGNED', 'CLOSED')),
    CONSTRAINT chk_handoffs_reason CHECK (
        reason IN (
            'USER_REQUESTED_HUMAN',
            'POLICY_EXCEPTION',
            'LOW_CONFIDENCE',
            'GUARDRAIL_VIOLATION',
            'SCHEMA_VALIDATION_FAILURE',
            'LLM_PROVIDER_FAILURE',
            'AWAITING_INFO_LIMIT'
        )
    )
);

-- No máximo um handoff ativo por conversa.
CREATE UNIQUE INDEX IF NOT EXISTS uq_handoffs_active_per_conversation
    ON handoffs (conversation_id)
    WHERE status IN ('OPEN', 'ASSIGNED');

CREATE INDEX IF NOT EXISTS idx_handoffs_tenant_status_created
    ON handoffs (tenant_id, status, created_at);

CREATE TABLE IF NOT EXISTS audit_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id VARCHAR(128) NOT NULL,
    conversation_id UUID,
    inbound_event_id UUID,
    event_type VARCHAR(64) NOT NULL,
    from_state VARCHAR(32),
    to_state VARCHAR(32),
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- Sem ON DELETE CASCADE: a trilha de auditoria não some junto com a conversa/evento.
    CONSTRAINT fk_audit_logs_conversation_tenant
        FOREIGN KEY (conversation_id, tenant_id)
        REFERENCES conversations (id, tenant_id),
    CONSTRAINT fk_audit_logs_inbound_event_tenant
        FOREIGN KEY (inbound_event_id, tenant_id)
        REFERENCES inbound_events (id, tenant_id),
    CONSTRAINT chk_audit_logs_event_type CHECK (
        event_type IN (
            'STATE_TRANSITION',
            'INVALID_TRANSITION',
            'DECISION',
            'LLM_FAILURE',
            'EVENT_SKIPPED_HANDOFF',
            'PROCESSING_ERROR'
        )
    ),
    CONSTRAINT chk_audit_logs_from_state CHECK (
        from_state IS NULL
        OR from_state IN ('OPEN', 'AWAITING_INFO', 'HUMAN_HANDOFF', 'RESOLVED')
    ),
    CONSTRAINT chk_audit_logs_to_state CHECK (
        to_state IS NULL
        OR to_state IN ('OPEN', 'AWAITING_INFO', 'HUMAN_HANDOFF', 'RESOLVED')
    )
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_conversation_created
    ON audit_logs (tenant_id, conversation_id, created_at);

CREATE INDEX IF NOT EXISTS idx_audit_logs_inbound_event
    ON audit_logs (inbound_event_id);

CREATE OR REPLACE FUNCTION set_conversations_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_conversations_updated_at ON conversations;
CREATE TRIGGER trg_conversations_updated_at
BEFORE UPDATE ON conversations
FOR EACH ROW
EXECUTE FUNCTION set_conversations_updated_at();
