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

## AUD-002 — TASK-002 (Máquina de Estados, Handoff Humano e Fallback de LLM)

- **Data:** 2026-12-25
- **Spec:** `specs/TASK-002-state-machine-handoff.md`
- **Arquivos revisados/criados:**
  - `services/api/app/db/migrations/002_state_machine_handoff.sql` (novo)
  - `services/api/app/db/migrations/001_init_idempotency.sql` (inalterado)
  - `services/api/app/domain/state_machine.py`
  - `services/worker/Dockerfile`, `services/worker/requirements.txt`
  - `services/worker/worker/{__init__,schemas,llm_provider,guardrails,consumer}.py`
  - `services/worker/tests/test_state_machine_handoff.py`
  - `services/worker/tests/conftest.py` (fora da lista da spec; ver item 2)
  - `docker-compose.yml` (fora da lista da spec; ver item 1)
  - `services/api/app/main.py` / contrato `POST /webhooks/{channel}` (inalterados)

### Achados e decisões
1. **Build context do worker (`docker-compose.yml`, área sensível):**
   - O worker importa `app.domain.state_machine`, que vive em `services/api`. Com `context: ./services/worker` o Dockerfile não enxerga `../api`.
   - **Decisão (aprovada pelo usuário):** `context: ./services` + `dockerfile: worker/Dockerfile`; a imagem copia `api/app/domain` para `/app/app/domain`.
   - O serviço `eval-runner` usa o mesmo Dockerfile e recebeu a mesma troca de context; sem isso o build dele quebraria.
2. **Guard de `TEST_DATABASE_URL` no worker:** criado `services/worker/tests/conftest.py` duplicando o guard da API (imagens separadas, sem import cruzado). Validado: host `postgres` sem `TEST_ENV=docker` -> `exit 4`.
3. **Retry:** interpretado "no máximo 2 tentativas com backoff 0.2s/0.5s" como 1 chamada + 2 retries (3 chamadas no total). Erros não transitórios (ex.: HTTP 500, exceção genérica) não têm retry e vão direto para `LLM_PROVIDER_FAILURE`.
4. **Correção de schema:** exatamente 1 nova chamada com `correction=True`; falhando de novo -> `SCHEMA_VALIDATION_FAILURE`. `DecisionOutput` usa `extra="forbid"` e `strict=True`.
5. **Pedido explícito de humano:** regra determinística por palavra-chave (`atendente`, `humano`, `suporte`) aplicada antes do LLM; o LLM não é chamado.
6. **Precedência de motivos em `decide_outcome`:** `action=HANDOFF` -> `POLICY_EXCEPTION`; depois `confidence < 0.70` -> `LOW_CONFIDENCE`; depois violação de guardrail/política; depois `ASK_INFO` (limite de 3 turns) ou `RESOLVED`.
7. **Isolamento de tenant no banco:** FKs compostas `(id, tenant_id)` em `handoffs` e `audit_logs` para `conversations` e `inbound_events`. Exigiu `CREATE UNIQUE INDEX uq_inbound_events_id_tenant` sobre `inbound_events` dentro da 002 (a 001 não foi editada).
8. **Constraints explícitas:** `CHECK` de estados, status/motivos de handoff e `event_type` de auditoria; `UNIQUE (inbound_event_id)` em `handoffs`; índice parcial único de 1 handoff ativo por conversa. `audit_logs` sem `ON DELETE CASCADE` para preservar a trilha.
9. **`process_next(..., tenant_id=None)`:** filtro opcional por tenant no claim, usado pelos testes para não consumir eventos `QUEUED` deixados pelos testes da TASK-001 no mesmo banco.
10. **Falha inesperada (banco/transição inválida):** rollback da transação; em transação nova o evento vai para `FAILED` (sem loop) e grava `PROCESSING_ERROR` ou `INVALID_TRANSITION` em `audit_logs` com `last_error` sanitizado (300 chars, sem quebras de linha).
11. **Ajuste na revisão:** `details` da auditoria sobrescrevia `handoff_reason` determinístico com o texto livre do LLM; a decisão do LLM passou para a chave `details.decision`.
12. **Ajuste na revisão:** ordem de imports em `consumer.py` corrigida (I001 apontado pelo ruff).

### Evidência de execução
- `docker compose config -q` -> `exit 0`.
- Migration 002 aplicada 2x via `psql -v ON_ERROR_STOP=1 -f /docker-entrypoint-initdb.d/002_state_machine_handoff.sql` -> `apply_1_exit=0`, `apply_2_exit=0` (idempotente, apenas NOTICEs de `already exists`).
- `pytest tests/test_state_machine_handoff.py -v` no container `worker` (`TEST_ENV=docker`) -> `38 passed in 1.56s`.
- Regressão TASK-001: `pytest tests/test_webhook_idempotency.py -q` no container `api` -> `9 passed in 0.35s`.
- Guard: worker com `TEST_DATABASE_URL=...@postgres...` sem `TEST_ENV=docker` -> `exit 4`.
- Duplicidade: `SELECT inbound_event_id, COUNT(*) FROM outbound_dispatches GROUP BY 1 HAVING COUNT(*)>1` -> 0 linhas.
- `ruff check worker tests app` dentro da imagem do worker -> `All checks passed!`; `ruff check services/api` -> `All checks passed!`.

### Riscos / não verificado
- **Transação aberta durante a chamada ao LLM:** o lock `FOR UPDATE SKIP LOCKED` fica retido até ~15.7s no pior caso (3 x 5s de timeout + 0.7s de backoff). Aceitável no volume atual; revisar se a latência do provedor real crescer.
- **`ruff check .` na raiz:** acusa 3 I001 em `services/worker` porque `app` é classificado como third-party na raiz e first-party no container. Não foi adicionada configuração de ruff (fora do escopo). EXE002 aparece apenas por permissões de arquivo do bind mount Windows.
- **`python -m worker.eval_runner`:** módulo inexistente (fora do escopo da TASK-002); verificação do AGENTS.md não executada.
- **`PytestDeprecationWarning` de `asyncio_default_fixture_loop_scope`:** o worker não tem `pytest.ini` (a API tem); não criado por estar fora da lista da spec.
- **Base de políticas única** (`POLICY_BASE` em `guardrails.py`) para todos os tenants; marcado como `shortcut:` no código.
- **CI:** `.github/workflows/verify.yml` não roda os testes do worker; não alterado (área sensível, não solicitado).
- **Context `./services` sem `.dockerignore`:** se `services/simulator-ui/node_modules` existir, o build do worker envia esse diretório ao daemon (mais lento, sem impacto funcional).
- Provedores LLM reais não implementados; `LLM_PROVIDER` diferente de `fake` levanta `ValueError` no startup do worker.

### Ajustes pós-auditoria (PR TASK-002)
- **`_record_failure` seguro contra `CHECK` de `audit_logs` (`services/worker/worker/consumer.py`):** grava `from_state`/`to_state` apenas se pertencerem a `ConversationState` (caso contrário `NULL`) e preserva `attempted_from_state`/`attempted_to_state` em `details`, evitando rollback e loop em `QUEUED`.
- **Reabertura com handoff pendente (`services/worker/worker/consumer.py`):** ao transicionar para `HUMAN_HANDOFF`, encerra (`status = 'CLOSED'`) qualquer handoff anterior ainda `OPEN`/`ASSIGNED` da conversa antes de inserir o novo (com `ON CONFLICT (inbound_event_id) DO NOTHING`), evitando `UniqueViolationError` em `uq_handoffs_active_per_conversation`.
- **Match por fronteira de palavra (`services/api/app/domain/state_machine.py`):** `is_human_request` trocado de substring (`in`) para regex `\b(...)\b`, eliminando falsos positivos como `"suportei"` e `"superhumano"`.
- **Trigger `updated_at` (`services/api/app/db/migrations/002_state_machine_handoff.sql`):** adicionado `trg_conversations_updated_at` (idempotente) espelhando `001_init_idempotency.sql`.
- **Cobertura de testes (`services/worker/tests/test_state_machine_handoff.py`) e spec (`specs/TASK-002-state-machine-handoff.md`):** adicionados 7 testes (falsos positivos de keyword, limite de 3 turns em `AWAITING_INFO`, reabertura `RESOLVED -> OPEN`, `GUARDRAIL_VIOLATION` ponta a ponta, reabertura com handoff aberto e `_record_failure` com estado desconhecido); checklist e status da spec atualizados para `Done`.
- **Nova evidência de execução:** `docker compose config -q` (`exit 0`), migration 002 reaplicada 2x (`exit 0`), `ruff check worker tests app` (`All checks passed!`), `pytest tests/test_state_machine_handoff.py -v` -> `45 passed` e regressão API -> `9 passed`.

### Follow-up AUD-002 — Higiene, Lease/CAS, E2E e `initdb`
- **Higiene e config (`pyproject.toml`, `services/worker/pytest.ini`, `.gitignore`):**
  - Verificado `.gitignore`: `.env`, `.pytest_cache/`, `.ruff_cache/`, `.venv/`, `.spannercg/`, `spannercg.json` e `__pycache__/` já ignorados (`git status --ignored --short`).
  - Criado `pyproject.toml` na raiz com `known-first-party = ["app", "worker"]` (elimina os 3 `I001` na raiz) e `asyncio_default_fixture_loop_scope = "function"`.
  - Criado `services/worker/pytest.ini` (copiado no `services/worker/Dockerfile`), zerando `PytestDeprecationWarning` dentro da imagem do worker.
- **Lease/claim + CAS (`services/api/app/db/migrations/003_worker_lease_claim.sql`, `services/worker/worker/consumer.py`):**
  - Migration incremental `003_worker_lease_claim.sql` adiciona status `PROCESSING`, colunas `locked_by`/`locked_at` e índice parcial `idx_inbound_events_claim` (sem alterar `001_init_idempotency.sql`).
  - `consumer.py` dividido em 2 transações curtas: (1) claim com `FOR UPDATE SKIP LOCKED` gravando `status='PROCESSING'`, `locked_by`, `locked_at` e liberando o lock antes da chamada LLM; (2) persistência protegida por CAS (`WHERE id = $1 AND status = 'PROCESSING' AND locked_by = $2`) em `inbound_events` antes de gravar transição, `handoffs`, `outbound_dispatches` e `audit_logs`.
  - **Trade-off:** libera conexão/lock do Postgres durante inferência/retries (~15,7s no pior caso) e permite recuperação após crash via expiração de lease (`WORKER_LEASE_SECONDS=30.0`). Em troca, se um worker travar além do lease, outro pode reprocessar o evento (duplicando chamada ao LLM, mas nunca duplicando `outbound_dispatches`, `handoffs` ou `audit_logs` graças ao CAS + constraints únicas).
- **Testes E2E e validação `initdb`:**
  - Adicionados `test_lease_expiry_and_cas_prevents_duplicate_persist` e `test_e2e_webhook_to_worker_reply_and_handoff` (`POST /webhooks/whatsapp` -> Postgres -> `worker` -> `outbound_dispatches` / `HUMAN_HANDOFF`) em `services/worker/tests/test_state_machine_handoff.py` (`httpx>=0.27.0` adicionado em `services/worker/requirements.txt`).
  - `initdb` validado em container `postgres:16-alpine` com volume zerado: executou `001_init_idempotency.sql` -> `002_state_machine_handoff.sql` -> `003_worker_lease_claim.sql` sem erros, criando as 5 tabelas, `PROCESSING` em `chk_inbound_events_status` e `locked_by`/`locked_at`.
- **Débitos técnicos mantidos explicitamente (fora de escopo):**
  - `POLICY_BASE` única para todos tenants em `services/worker/worker/guardrails.py` (`shortcut:`).
  - `python -m worker.eval_runner` inexistente (fora do escopo da TASK-002).
  - `.github/workflows/verify.yml` ainda não executa a suíte do worker.
- **Evidência de execução:**
  - `docker compose config -q` -> `exit 0`.
  - `initdb` em `postgres:16-alpine` zerado (`001` -> `002` -> `003`) -> `exit 0`, 5 tabelas + `locked_by`/`locked_at` + `PROCESSING`.
  - `003_worker_lease_claim.sql` aplicada 2x no banco existente -> `exit 0` nas duas vezes.
  - `ruff check . --ignore EXE002` (raiz no container Linux sobre mount Windows) -> `All checks passed!` (0 erros `I001`/`SIM117`; `EXE002` decorre apenas do bit `+x` do mount Windows).
  - `pytest tests/test_webhook_idempotency.py -v` (container `api`) -> `9 passed in 0.62s` (0 warnings).
  - `pytest tests/test_state_machine_handoff.py -v` (container `worker`, `TEST_ENV=docker`, `TEST_API_BASE_URL=http://api:8000`) -> `47 passed in 2.33s` (0 warnings).
  - Consulta de `outbound_dispatches` duplicados -> 0 linhas.


## AUD-003 — TASK-003 (Eval Runner, Dataset Versionado e Gate de CI)

- **Data:** 2026-12-25
- **Spec:** `specs/TASK-003-eval-runner-and-ci.md`
- **Arquivos revisados/criados:**
  - `evals/dataset.jsonl` (15 casos cobrindo `happy_path`, `ambiguous`, `policy_exception`, `provider_error`, `prompt_injection`)
  - `evals/fixtures/baseline-fake.json` (acréscimo aprovado pelo usuário; referência versionada somente leitura)
  - `evals/latest-report.md` (relatório gerado pelo runner em modo `fake`)
  - `services/worker/worker/eval_runner.py`
  - `services/worker/tests/test_eval_runner.py`
  - `.github/workflows/verify.yml`
  - `docker-compose.yml` (ajuste apenas no serviço `eval-runner`: removidos `DATABASE_URL` e `depends_on: postgres`, adicionado `--provider fake`)
  - `docs/ai-audit-log.md` (este registro)
  - Migrations `001`/`002`/`003` e contrato `POST /webhooks/{channel}` inalterados.

### Achados e decisões
1. **Baseline versionado externo (`evals/fixtures/baseline-fake.json`):**
   - Não constava explicitamente na lista "Arquivos no escopo" da spec (apenas citado como exemplo na invariante 2); criado com aprovação explícita do usuário.
   - `eval_runner.py` lê o baseline em modo somente leitura (`load_baseline`) e nunca o sobrescreve durante execução local ou no CI (verificado em `test_eval_runner.py`).
2. **Desacoplamento de banco e segredos (`docker-compose.yml` e `eval_runner.py`):**
   - Removidos `DATABASE_URL` e `depends_on: postgres` do serviço `eval-runner` no `docker-compose.yml`; o runner opera 100% offline com `LLM_PROVIDER=fake` sem exigir banco ou chaves externas.
   - Para a categoria `provider_error` em modo `fake`, o runner injeta `FakeLLMProvider(fail_rate=1.0, seed=0)` com `backoffs=(0.0,)` para validar o fallback determinístico `LLM_PROVIDER_FAILURE -> HUMAN_HANDOFF` sem alterar `llm_provider.py` (fora de escopo).
3. **Gate de regressão (`evaluate_gate`):**
   - Falha com exit code `1` em: (a) regressão crítica `policy_exception` mudando de `HUMAN_HANDOFF` para `REPLY` (mesmo que `max_accuracy_drop` fosse tolerante), (b) `guardrail_violations > max_guardrail_violations`, ou (c) queda de `accuracy` acima de `max_accuracy_drop` (`0.0`).
   - Latência (`avg_latency_ms` e `p95_latency_ms`) é exibida na tabela `Baseline vs. Atual`, mas não bloqueia o gate para evitar flakiness por variação de CPU no CI.
   - Dataset ou baseline inválido retorna exit code `2` (`DatasetValidationError`/`BaselineValidationError`).
4. **Honestidade de evidência:**
   - O relatório `evals/latest-report.md` identifica explicitamente o modo `offline_deterministic (fake)` e lista limitações (heurística determinística não substitui avaliação com LLM real).
5. **Ajuste de revisão (lint):**
   - `ruff check . --ignore EXE002` apontou `I001` na linha de import de `.llm_provider` em `services/worker/worker/eval_runner.py`; ajustado para import multilinha e revalidado com 0 erros.

### Evidência de execução
- `docker compose config -q` -> `exit 0`.
- `ruff check . --ignore EXE002` (container `ghcr.io/astral-sh/ruff:latest`) -> `All checks passed!` (`exit 0`).
- `pytest tests/test_webhook_idempotency.py -v` (container `api`, `TEST_ENV=docker`) -> `9 passed in 0.32s` (0 warnings).
- `pytest tests/ -v` (container `worker`, `TEST_ENV=docker`, `TEST_API_BASE_URL=http://api:8000`) -> `54 passed in 2.43s` (0 warnings; 7 testes novos em `test_eval_runner.py` + 47 de `test_state_machine_handoff.py`).
- `docker compose --profile evals run --rm eval-runner` (`python -m worker.eval_runner --dataset /app/evals/dataset.jsonl --provider fake --out /app/evals/latest-report.md`) -> `[PASS] provider=fake mode=offline_deterministic (fake) accuracy=100.00% (15/15) handoff_rate=73.33% violations=0 report=/app/evals/latest-report.md` (`exit 0`).

### Riscos / não verificado
- Workflow `.github/workflows/verify.yml` validado localmente pelos comandos equivalentes via Docker Compose; execução real no runner `ubuntu-latest` do GitHub Actions será confirmada na abertura da PR.
- Modo com provedores LLM reais (OpenAI/Gemini) segue fora de escopo; passar `--provider` diferente de `fake` retorna exit code `2`.
- `POLICY_BASE` em `services/worker/worker/guardrails.py` continua única para todos os tenants (débito técnico mantido fora de escopo).
