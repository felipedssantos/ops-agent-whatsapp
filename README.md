# ops-agent-whatsapp

Serviço de **atendimento e triagem operacional orientada a eventos** para canais de mensageria (compatível com o contrato de webhook da WhatsApp Cloud API), projetado para executar fluxos de decisão com **idempotência, máquina de estados explícita, handoff humano controlado e tolerância a falhas de LLM**.

Na prática, o sistema funciona como uma **camada de orquestração transacional** que recebe eventos assíncronos, impede efeitos colaterais duplicados sob retries concorrentes de rede e separa de forma estrita a camada determinística (ingestão, persistência, locks e estado) da camada probabilística (inferência validada por schema).

---

## Arquitetura e separação de responsabilidades

| Camada | Componentes | Responsabilidade | Natureza |
| :--- | :--- | :--- | :--- |
| **Ingestão e Estado** | `services/api` (FastAPI), `postgres` (PostgreSQL 16) | Validação de assinatura de webhook, normalização via `ChannelAdapter`, deduplicação atômica por `idempotency_key`, isolamento por `tenant_id`, persistência de `inbound_events` e `outbound_dispatches` | Determinística |
| **Orquestração e Decisão** | `services/worker` *(em desenvolvimento)* | Consumo de eventos `QUEUED`, transições da máquina de estados, regras de `HUMAN_HANDOFF`, validação de schema (Pydantic), timeout/fallback | Híbrida |
| **Inferência** | `llm_provider.py` *(em desenvolvimento)* | Classificação de intenção/entidades, resposta ancorada em política e resumo para handoff (`fake` \| `openai` \| `gemini` \| `anthropic`) | Probabilística |
| **Simulação e Avaliação** | `services/simulator-ui`, `eval-runner` *(em desenvolvimento)* | Disparo de payloads Cloud API e suíte de avaliação (`evals/dataset.jsonl`) | Operacional |

---

## Como executar localmente

Modo padrão roda 100% local com `CHANNEL_ADAPTER=mock_whatsapp` e `LLM_PROVIDER=fake` contra PostgreSQL 16 real (sem necessidade de conta Meta ou chaves de API).

```bash
# 1. Criar .env local a partir do exemplo
cp .env.example .env

# 2. Subir PostgreSQL (aplica 001_init_idempotency.sql automaticamente) e API
docker compose up -d --build --wait postgres api

# 3. Rodar testes de integração (concorrência, isolamento multi-tenant e validação)
docker compose exec -T \
  -e TEST_ENV=docker \
  -e TEST_DATABASE_URL=postgresql://ops:ops_dev_password@postgres:5432/ops_agent \
  -e TEST_API_BASE_URL=http://localhost:8000 \
  api pytest tests/test_webhook_idempotency.py -v
```

---

## Estado atual e roadmap

Projeto em desenvolvimento ativo:

- **Disponível:** ingestão de webhook (`POST /webhooks/{channel}`), normalização via `MockWhatsAppAdapter`, migration `001_init_idempotency.sql`, deduplicação atômica sob concorrência, isolamento por `tenant_id`, proteção de host em `conftest.py` e registro de auditoria em `docs/ai-audit-log.md`.
- **Pendente:** consumo assíncrono pelo `worker`, máquina de estados completa (`OPEN`, `AWAITING_INFO`, `HUMAN_HANDOFF`, `RESOLVED`), guardrails de saída e replay de falhas.
