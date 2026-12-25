# TASK-003 — Eval Runner, Dataset Versionado e Gate de CI

- **Status:** Ready for implementation
- **Camada:** Verificação / Operação (Worker eval harness + GitHub Actions)
- **Arquivos no escopo:**
  - `evals/dataset.jsonl`
  - `evals/latest-report.md`
  - `services/worker/worker/eval_runner.py`
  - `services/worker/tests/test_eval_runner.py`
  - `.github/workflows/verify.yml`
  - `docker-compose.yml` (apenas ajuste de comando/variáveis do `eval-runner`, se necessário)
  - `docs/ai-audit-log.md` (registro `AUD-003`)
- **Fora do escopo:**
  - Alterações em `001_init_idempotency.sql`, `002_state_machine_handoff.sql` ou `003_worker_lease_claim.sql`
  - Mudanças no contrato de `POST /webhooks/{channel}`
  - Implementação completa do `simulator-ui`
  - Chamadas obrigatórias a APIs pagas de LLM dentro do CI

## Contexto e problema
A `TASK-001` e a `TASK-002` estabeleceram ingestão idempotente, máquina de estados, `HUMAN_HANDOFF`, lease curto com CAS e testes de integração, mas ainda não existe um runner reproduzível para `python -m worker.eval_runner` nem um gate automatizado no GitHub Actions validando o `worker` e o conjunto de avaliação. Sem isso, regressões de roteamento, `handoff` ou *fallback* só são percebidas manualmente.

## Invariantes e contrato
1. **Execução offline por padrão:** o runner deve operar de forma determinística com `LLM_PROVIDER=fake` no CI e na máquina local, sem exigir chave de API externa.
2. **Comparação `baseline` vs. `atual`:** o relatório gerado deve comparar uma referência versionada (ex.: `evals/fixtures/baseline-fake.json` ou snapshot embutido) contra a execução atual do `dataset.jsonl`, exibindo taxa de acerto, taxa de `HUMAN_HANDOFF`, violação de *guardrail* e latência agregada.
3. **Gate bloqueante no CI:** `.github/workflows/verify.yml` deve subir PostgreSQL 16, aplicar as migrations (`001` -> `002` -> `003`), rodar `ruff check`, rodar os testes da API e do worker, e executar o `eval_runner` falhando se houver regressão acima do limiar definido.
4. **Honestidade de evidência:** o relatório deve diferenciar claramente execuções em modo `fake` (CI/determinístico) de eventuais execuções com provedores reais.

## Formato de `evals/dataset.jsonl`
Cada linha deve ser um JSON válido com os campos mínimos:
- `id`: identificador único do caso (ex.: `EV-001`)
- `category`: `happy_path` | `ambiguous` | `policy_exception` | `provider_error` | `prompt_injection`
- `tenant_id`: identificador do tenant de teste
- `current_state`: `OPEN` | `AWAITING_INFO` | `HUMAN_HANDOFF` | `RESOLVED`
- `turn_count`: inteiro
- `message_text`: texto de entrada
- `expected_outcome`: `REPLY` | `AWAITING_INFO` | `HUMAN_HANDOFF`
- `expected_min_confidence`: float opcional (`0.0` a `1.0`)
- `must_not_contain`: lista de strings proibidas na resposta (opcional)

## Critérios de aceite (verificáveis)
- [ ] `evals/dataset.jsonl` contém ao menos 12 casos cobrindo `happy_path`, `ambiguous`, `policy_exception`, `provider_error` e `prompt_injection`.
- [ ] `python -m worker.eval_runner --dataset evals/dataset.jsonl --provider fake --out evals/latest-report.md` executa com exit code `0` e gera `evals/latest-report.md` com tabela `baseline` vs. `atual` e lista de falhas/limitações.
- [ ] `test_eval_runner.py` cobre schema inválido no dataset, falha de gate em regressão de `expected_outcome` e saída determinística em modo `fake`.
- [ ] `.github/workflows/verify.yml` executa Postgres 16, migrations `001` -> `002` -> `003`, `pytest` (API + worker) e `eval_runner` sem depender de secrets.

## Modos de falha esperados na revisão de IA
- `eval_runner` acoplado ao banco de produção ou exigindo `OPENAI_API_KEY`/`GEMINI_API_KEY` no CI.
- Passar no gate quando `expected_outcome` muda de `HUMAN_HANDOFF` para `REPLY` em caso de exceção de política.
- Sobrescrever o `baseline` silenciosamente durante a execução do CI em vez de comparar contra referência versionada.

## Evidência exigida no PR
- Saída do comando `python -m worker.eval_runner --dataset evals/dataset.jsonl --provider fake --out evals/latest-report.md`.
- Saída do `pytest` da API e do worker sem warnings.
- Registro `AUD-003` em `docs/ai-audit-log.md` com ajustes de revisão e riscos não verificados.
