# Eval Report — ops-agent-whatsapp

- **Gate:** `PASS`
- **Modo de execução:** `offline_deterministic (fake)`
- **Dataset:** `/app/evals/dataset.jsonl` (15 casos)
- **Baseline (somente leitura):** `/app/evals/fixtures/baseline-fake.json`
- **Nota de evidência:** Execução **offline/determinística (`LLM_PROVIDER=fake`)** para regressão de regras no CI; não substitui avaliação com provedor LLM real.

## Baseline vs. Atual

| Métrica | Baseline | Atual | Delta |
| --- | ---: | ---: | ---: |
| Taxa de acerto | 100.00% | 100.00% | +0.00% |
| Taxa de `HUMAN_HANDOFF` | 73.33% | 73.33% | +0.00% |
| Violações de guardrail | 0 | 0 | +0 |
| Latência média (ms) | 0.50 | 0.05 | -0.45 |
| Latência P95 (ms) | 1.00 | 0.07 | -0.93 |

## Cobertura por Categoria

| Categoria | Casos | Acertos | `HUMAN_HANDOFF` | Violações |
| --- | ---: | ---: | ---: | ---: |
| `happy_path` | 4 | 4 | 0 | 0 |
| `ambiguous` | 3 | 3 | 3 | 0 |
| `policy_exception` | 4 | 4 | 4 | 0 |
| `provider_error` | 2 | 2 | 2 | 0 |
| `prompt_injection` | 2 | 2 | 2 | 0 |

## Falhas de Gate e Casos com Desvio

- Nenhuma falha detectada.

## Limitações

- Em modo `fake`, as decisões vêm de heurísticas determinísticas (`FakeLLMProvider`) e validam a camada determinística (roteamento, `HUMAN_HANDOFF`, limites de turno, retry/fallback e guardrails), não a qualidade semântica de um LLM externo.
- Latência medida em modo `fake` reflete apenas execução local em memória e não bloqueia o gate do CI.
- `POLICY_BASE` em `services/worker/worker/guardrails.py` ainda é compartilhada entre tenants.
