# AGENTS.md — ops-agent-whatsapp

Diretrizes operacionais para alterações neste repositório.

## Fronteiras do sistema
- **Camada determinística:**
  - `services/api/app/adapters/` (assinatura de webhook, validação de schema, resposta rápida).
  - `services/api/app/db/migrations/` (constraints únicas, locks, índices).
  - `services/api/app/domain/state_machine.py` (transições válidas e regras de `HUMAN_HANDOFF`).
  - Idempotência, `rate limit`, isolamento de `tenant_id` e trilha de `audit_logs`.
- **Camada probabilística:**
  - `services/worker/worker/llm_provider.py` e `guardrails.py`.
  - Saídas estruturadas devem passar por validação estrita (Pydantic) com fallback determinístico em erro, timeout ou `429`.

## Áreas sensíveis
- `services/api/app/db/migrations/`
- `.github/workflows/`
- `docker-compose.yml`
- Autenticação, assinatura de webhook e deduplicação

## Regras de execução
1. **Escopo:** altere apenas os arquivos listados na spec ativa (`specs/TASK-XXX-*.md`). Evite refatorações fora do escopo e abstrações sem uso imediato.
2. **Execução local sem segredos obrigatórios:** não faça hardcode de chaves de API. O padrão local mantém `LLM_PROVIDER=fake` e `CHANNEL_ADAPTER=mock_whatsapp`.
3. **Contratos:** mudanças em payloads de webhook, estados ou schema exigem atualização da spec e dos testes no mesmo PR.
4. **Rastreabilidade de falhas:** correções de bugs devem incluir caso de teste ou entrada em `evals/dataset.jsonl` e registro em `docs/ai-audit-log.md`.

## Verificação obrigatória
- `docker compose config -q`
- `pytest -q`
- `ruff check .`
- `python -m worker.eval_runner --dataset evals/dataset.jsonl --provider fake --out /tmp/eval-check.md`

## Formato de notas de PR
- **Spec:** referência em `specs/`
- **Mudança proposta:** resumo em 1 linha
- **Ajustes de revisão:** o que foi alterado ou rejeitado e por quê
- **Evidência:** comandos executados e resultado
