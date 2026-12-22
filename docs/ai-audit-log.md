# AI Audit Log

Registro de revisão humana e ajustes sobre código/artefatos gerados para o repositório.

## AUD-001 — TASK-001 (Ingestão de Webhook e Idempotência)

- **Data:** 2026-12-22
- **Spec:** `specs/TASK-001-webhook-idempotency.md`
- **Arquivos revisados/criados:**
  - `services/api/app/main.py`
  - `services/api/app/adapters/mock_whatsapp.py`
  - `services/api/app/db/migrations/001_init_idempotency.sql` (inalterado)
  - `services/api/Dockerfile`
  - `services/api/requirements.txt`
  - `services/api/app/__init__.py`
  - `services/api/app/adapters/__init__.py`
  - `services/api/tests/conftest.py`
  - `services/api/tests/test_webhook_idempotency.py`
  - `artifacts/trace-retry-dedup.json`

### Achados e decisões
1. **Conflito de status HTTP (`202` vs `200`):**
   - `receive_webhook` (`services/api/app/main.py`) retorna sempre `202 Accepted`, inclusive quando a mensagem é deduplicada (`queued=0, deduplicated=1`).
   - A spec permite `200` ou `202`, e `test_webhook_idempotency.py` aceita `(200, 202)`.
   - **Decisão:** mantido `202` para preservar o contrato atual da spec sem alterar `main.py` fora do escopo.
2. **Payload vazio em `messages`:**
   - `MockWhatsAppAdapter.parse_webhook` (`services/api/app/adapters/mock_whatsapp.py`) retorna lista vazia (`[]`) quando `entry`, `changes` ou `messages` estão vazios.
   - `receive_webhook` ainda responde `202` com `{"accepted": 0, "queued": 0, "deduplicated": 0, "event_ids": []}` sem distinguir evento sem mensagem de erro de payload.
   - **Decisão:** registrado para revisão futura caso webhooks de status precisem de filtro explícito; não alterado nesta entrega.
3. **Proteção de ambiente em testes (`TEST_DATABASE_URL` e `TEST_ENV=docker`):**
   - `services/api/tests/conftest.py` valida `TEST_DATABASE_URL` em `pytest_configure` com `pytest.UsageError` (exit code `4`) para schemes inválidos ou hosts não-locais.
   - Hosts permitidos por padrão: `localhost`, `127.0.0.1`, `::1`.
   - Host `postgres` é liberado **apenas** quando `TEST_ENV=docker` está explicitamente definido; sem `TEST_ENV=docker`, `postgres` continua bloqueado (exit code `4`).
   - Validado dentro do container `api`:
     - `TEST_DATABASE_URL=...postgres:5432...` sem `TEST_ENV=docker`: bloqueado (`postgres_no_env_exit=4`).
     - `TEST_DATABASE_URL=...remote.example.com:5432...` com `TEST_ENV=docker`: bloqueado (`remote_with_docker_env_exit=4`).
4. **Correção de fixture assíncrona em `test_webhook_idempotency.py`:**
   - Com `pytest-asyncio==1.5.0` em `mode=Mode.STRICT`, `@pytest.fixture` em `async def db_pool()` falhava no setup com erro de fixture assíncrona não suportada.
   - **Ajuste:** substituído por `@pytest_asyncio.fixture` (`import pytest_asyncio`) em `services/api/tests/test_webhook_idempotency.py`.
5. **Healthcheck do container da API e ambiente Docker:**
   - `docker-compose.yml` verifica `/health` com `curl`; `services/api/Dockerfile` instala `curl` em `python:3.12-slim`.
   - Container pré-existente `postgres` (`65003bb3685b`) ocupava a porta `5432` e foi parado com aprovação do usuário; após falha inicial de bind que deixou `ops-agent-whatsapp-postgres-1` fora da rede, `docker compose down` + `docker compose up -d --wait postgres api` recriou a rede e ambos subiram `Healthy`.
6. **Fixture de concorrência:**
   - `artifacts/trace-retry-dedup.json` mantém `source="synthetic-fixture"` e campo `note` explícito informando ser uma fixture sintética sanitizada (`10` requests concorrentes, `queued=1`, `deduplicated=9`, `1` `event_id`) até coleta de trace real em container.

### Evidência de execução
- `.env` criado localmente a partir de `.env.example` (não versionar segredos).
- `docker compose config -q`: exit code `0`.
- Migration `services/api/app/db/migrations/001_init_idempotency.sql` aplicada via `psql -v ON_ERROR_STOP=1`: `CREATE EXTENSION`, `CREATE TABLE` (2), `CREATE INDEX`, `CREATE FUNCTION`, `DROP TRIGGER`, `CREATE TRIGGER` (`migration_exit=0`).
- `docker compose exec -T -e TEST_ENV=docker -e TEST_DATABASE_URL=postgresql://ops:ops_dev_password@postgres:5432/ops_agent -e TEST_API_BASE_URL=http://localhost:8000 api pytest tests/test_webhook_idempotency.py -v`:
  - `tests/test_webhook_idempotency.py::test_concurrent_duplicate_webhooks_produce_single_job PASSED [ 50%]`
  - `tests/test_webhook_idempotency.py::test_same_message_id_different_tenants_are_isolated PASSED [100%]`
  - `2 passed in 0.28s` (`integration_pytest_exit=0`).

### Checagens de segurança/invariantes
- `001_init_idempotency.sql` preservado sem modificações (`UNIQUE (idempotency_key)` e `uq_outbound_dispatches_inbound_event` intactos).
- `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING id` verificado em `main.py` (sem race condition de `SELECT` + `INSERT` e sem `500` em duplicata).
- `tenant_id` incluído na composição de `idempotency_key`.

### Riscos / não verificado
- `python -m worker.eval_runner --dataset evals/dataset.jsonl --provider fake --out /tmp/eval-check.md` não executado (fora do escopo de `TASK-001`; serviço `worker` isolado em `profiles: ["future"]`).
- Container pré-existente `postgres` (`65003bb3685b`) foi parado para liberar a porta `5432` e permanece parado.

### Ajustes pós-auditoria (PR TASK-001)
- **Validação de payload malformado (`400` em vez de `500`):** `MockWhatsAppAdapter.parse_webhook` (`services/api/app/adapters/mock_whatsapp.py`) passou a validar tipos (`dict`/`list`) e rejeitar `id`/`from` vazios; `receive_webhook` (`services/api/app/main.py`) passou a capturar `UnicodeDecodeError`.
- **Cobertura de testes ampliada:** `services/api/tests/test_webhook_idempotency.py` agora valida os totais de resposta (`accepted=10`, `queued=1`, `deduplicated=9`), `status == 'QUEUED'` no banco, canal não suportado (`404`) e 6 payloads malformados (`400`).
- **Configuração de pytest sem warnings:** adicionado `services/api/pytest.ini` (`asyncio_default_fixture_loop_scope = function`) e copiado no `services/api/Dockerfile`.
- **Docker Compose e CI:** `docker-compose.yml` monta `./services/api/app/db/migrations:/docker-entrypoint-initdb.d:ro` e isola `worker` e `simulator-ui` em `profiles: ["future"]`; criado `.github/workflows/verify.yml` com `ruff check services/api`, `docker compose config -q`, `docker compose up -d --build --wait postgres api` e `pytest`.
- **Trace real de concorrência:** `artifacts/trace-retry-dedup.json` atualizado com captura real contra o container `api` (`source="local-container-run"`, 10 requests concorrentes, `queued_total=1`, `deduplicated_total=9`, `inbound_events_count=1`, `outbound_dispatches_count=0`).
- **Documentação e Git:** preenchido `README.md`, atualizado status/checklists de `specs/TASK-001-webhook-idempotency.md` e criado `.gitignore`.
- **Nova evidência de execução:** `ruff check services/api` (`All checks passed!`), `docker compose config -q` (`exit 0`), `docker compose up -d --build --wait` (`postgres` e `api` `Healthy`) e `pytest tests/test_webhook_idempotency.py -v` dentro do container `api` -> `9 passed in 0.38s` (0 warnings).
