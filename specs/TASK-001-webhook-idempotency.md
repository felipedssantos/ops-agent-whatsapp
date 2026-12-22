# TASK-001 — Ingestão de Webhook e Idempotência Sob Concorrência

- **Status:** Implemented (ready for PR)
- **Camada:** Determinística (API + Postgres + Worker consumer contract)
- **Arquivos no escopo:**
  - `services/api/app/db/migrations/001_init_idempotency.sql`
  - `services/api/app/adapters/base.py`
  - `services/api/app/adapters/mock_whatsapp.py`
  - `services/api/app/main.py`
  - `services/api/tests/test_webhook_idempotency.py`
  - `artifacts/trace-retry-dedup.json`
- **Fora do escopo:**
  - Chamada real a LLMs (`openai`, `gemini`, `anthropic`)
  - Lógica de `HUMAN_HANDOFF` (pertence à `TASK-002`)
  - Interface do `simulator-ui`

## Contexto e problema
Provedores de mensageria reenviam webhooks em timeouts de rede e entregam eventos duplicados em paralelo. Sem chave única persistida no banco e contenção de concorrência, o sistema duplica mensagens na fila, dispara respostas repetidas e infla custo de inferência.

## Invariantes e contrato
1. **Chave de idempotência:** `idempotency_key = sha256(f"{channel}:{tenant_id}:{provider_message_id}")` com constraint `UNIQUE` no Postgres.
2. **Resposta HTTP:** `POST /webhooks/{channel}` valida assinatura (quando aplicável), persiste/deduplica o evento e retorna `200` ou `202` em menos de 300 ms em condições normais, sem bloquear esperando o LLM.
3. **Concorrência:** `N` requisições simultâneas com o mesmo `provider_message_id` e `tenant_id` devem resultar em:
   - Exatamente `1` registro em `inbound_events`
   - Exatamente `1` job enfileirado/processado
   - `0` chamadas duplicadas ao `ChannelAdapter` de saída
4. **Isolamento:** dois `tenant_id` distintos com o mesmo `provider_message_id` não colidem.

## Critérios de aceite (verificáveis)
- [x] Migration `001_init_idempotency.sql` cria `inbound_events` com índice único em `idempotency_key` e coluna `status` (`RECEIVED`, `QUEUED`, `PROCESSED`, `FAILED`).
- [x] `MockWhatsAppAdapter.parse_webhook()` normaliza payload compatível com estrutura da Cloud API para `NormalizedMessage`.
- [x] Teste de integração `test_concurrent_duplicate_webhooks_produce_single_job` dispara 10 requests concorrentes idênticos via `asyncio.gather` / `ThreadPoolExecutor` e valida `count == 1` no banco e no log de jobs.
- [x] Teste `test_same_message_id_different_tenants_are_isolated` valida `count == 2`.
- [x] Fixture sanitizada salva em `artifacts/trace-retry-dedup.json` demonstrando deduplicação.

## Modos de falha esperados na revisão de IA
- Usar `SELECT` seguido de `INSERT` sem constraint única (race condition).
- Retornar `500` em duplicata em vez de tratar conflito de forma idempotente.
- Esquecer `tenant_id` na composição da chave de idempotência.

## Evidência exigida no PR
- Saída do `pytest services/api/tests/test_webhook_idempotency.py -v`.
- Registro `AUD-001` em `docs/ai-audit-log.md` listando qualquer ajuste feito no código gerado pelo harness.
