# TASK-002 — Máquina de Estados, Handoff Humano e Fallback de LLM

* **Status:** Done
* **Camada:** Híbrida (Worker + Postgres + Regras determinísticas de transição + Inferência validada)
* **Arquivos no escopo:**
  * `services/api/app/db/migrations/002_state_machine_handoff.sql`
  * `services/api/app/domain/state_machine.py`
  * `services/worker/Dockerfile`
  * `services/worker/requirements.txt`
  * `services/worker/worker/__init__.py`
  * `services/worker/worker/schemas.py`
  * `services/worker/worker/llm_provider.py`
  * `services/worker/worker/guardrails.py`
  * `services/worker/worker/consumer.py`
  * `services/worker/tests/test_state_machine_handoff.py`
* **Fora do escopo:**
  * Interface web do `simulator-ui`
  * Integração real com `MetaCloudApiAdapter`
  * Execução completa do `eval-runner` em CI

---

## Contexto e problema

Após a `TASK-001`, eventos de entrada chegam de forma idempotente em `inbound_events` com status `QUEUED`. Sem uma máquina de estados explícita e regras determinísticas de contenção no `worker`:

* O sistema pode tentar responder automaticamente em casos de exceção, risco ou baixa confiança.
* Erros `429`, `504`, *timeout* ou saídas malformadas do LLM podem travar o `worker` em loop infinito de *retry*.
* Dois *workers* concorrentes podem processar o mesmo evento `QUEUED` e gerar efeitos colaterais duplicados.

---

## Máquina de estados da conversa

### Estados válidos (`conversations.state`)

* `OPEN`: conversa ativa apta para processamento automático.
* `AWAITING_INFO`: agente solicitou dado obrigatório faltante ao usuário antes de concluir a triagem.
* `HUMAN_HANDOFF`: conversa escalada para atendimento humano; o agente **não** envia novas respostas automáticas até reabertura explícita.
* `RESOLVED`: atendimento encerrado com resposta ancorada em política ou resolução confirmada.

### Transições permitidas

| De | Para | Gatilho | Natureza |
| :--- | :--- | :--- | :--- |
| `OPEN` | `AWAITING_INFO` | Dados obrigatórios ausentes para aplicar a política | Determinística / Inferência validada |
| `OPEN` | `RESOLVED` | Política cobre a dúvida + confiança >= limiar + schema válido | Híbrida |
| `OPEN` | `HUMAN_HANDOFF` | Critério de *handoff* acionado ou fallback de falha esgotado | Determinística |
| `AWAITING_INFO` | `OPEN` | Nova mensagem recebida do usuário com contexto adicional | Determinística |
| `AWAITING_INFO` | `HUMAN_HANDOFF` | Critério de *handoff* acionado ou limite de tentativas atingido | Determinística |
| `RESOLVED` | `OPEN` | Nova mensagem recebida após encerramento | Determinística |
| `HUMAN_HANDOFF` | *(nenhuma automática)* | Bloqueado para automação até intervenção humana | Determinística |

Qualquer transição fora desta tabela deve lançar `InvalidStateTransitionError` e registrar o evento em `audit_logs` sem alterar o estado atual.

---

## Critérios determinísticos de `HUMAN_HANDOFF`

O *worker* deve acionar escalonamento para `HUMAN_HANDOFF` (e gravar registro em `handoffs` com `reason` e `summary`) sempre que ocorrer **qualquer** uma das condições abaixo:

1. **Pedido explícito do usuário:** detecção de intenção ou palavra-chave de atendimento humano (ex.: `"falar com atendente"`, `"humano"`, `"suporte"`).
2. **Exceção de política / fora de escopo:** intenção não mapeada na base de políticas do `tenant_id` ou solicitação de exceção comercial/contratual.
3. **Baixa confiança do modelo:** campo `confidence < 0.70` na saída estruturada do LLM.
4. **Violação de guardrail de saída:** schema Pydantic inválido após 1 tentativa de correção, resposta vazia ou ausência de citação de regra (`policy_ref`) quando exigido.
5. **Falha operacional do provedor:** `timeout`, `429` ou `5xx` após esgotar a política de *retry* / fallback.
6. **Limite de *turns* sem resolução:** conversa permaneceu em `AWAITING_INFO` por mais de 3 iterações consecutivas.

---

## Contrato de saída do LLM e fallback

### Schema estrito (`DecisionOutput` em `schemas.py`)

```python
from typing import Literal
from pydantic import BaseModel, Field

class DecisionOutput(BaseModel):
    intent: str = Field(..., min_length=1, max_length=64)
    action: Literal["REPLY", "ASK_INFO", "HANDOFF"]
    confidence: float = Field(..., ge=0.0, le=1.0)
    reply_text: str = Field(..., min_length=1)
    policy_ref: str | None = None
    handoff_reason: str | None = None
```

### Política de *timeout*, *retry* e fallback (`llm_provider.py`)

* **Timeout por chamada:** máximo de `5.0s` (configurável via `LLM_TIMEOUT_SECONDS`).
* **Retry:** no máximo `2` tentativas com *backoff* exponencial curto (`0.2s`, `0.5s`) apenas para erros transitórios (`429`, `502`, `503`, `504`, `TimeoutError`).
* **Fallback determinístico:** esgotadas as tentativas ou ocorrendo erro de schema/validação:
  * Não lançar exceção não tratada que trave o loop do `worker`.
  * Transicionar a conversa para `HUMAN_HANDOFF` com `reason="LLM_PROVIDER_FAILURE"` (ou `"SCHEMA_VALIDATION_FAILURE"`).
  * Gravar resposta segura padrão em `outbound_dispatches` (ex.: `"Estou transferindo seu atendimento para um especialista."`).
  * Marcar `inbound_events.status = 'PROCESSED'` e registrar `last_error` sanitizado em `audit_logs`.
* **Modo `LLM_PROVIDER=fake`:** deve suportar `LLM_FAIL_RATE` (`0.0` a `1.0`) para simular `429`/timeout de forma reproduzível em testes locais.

---

## Concorrência no consumo (`consumer.py`)

* O *worker* deve reivindicar eventos pendentes usando `FOR UPDATE SKIP LOCKED` no Postgres:

  ```sql
  SELECT id, tenant_id, channel, provider_message_id, payload
  FROM inbound_events
  WHERE status = 'QUEUED'
  ORDER BY created_at ASC
  LIMIT 1
  FOR UPDATE SKIP LOCKED;
  ```
* A gravação em `outbound_dispatches` continua protegida por `uq_outbound_dispatches_inbound_event` (`ON CONFLICT DO NOTHING`) como segunda barreira contra envio duplicado.
* Se a conversa já estiver em `HUMAN_HANDOFF`, o evento é marcado como `PROCESSED` sem chamar o LLM e sem inserir novo registro em `outbound_dispatches`.

---

## Migration `002_state_machine_handoff.sql`

Deve criar:

* `conversations`: `id`, `tenant_id`, `channel`, `external_user_id`, `state`, `awaiting_info_turns`, `updated_at`, `created_at` com constraint `UNIQUE (tenant_id, channel, external_user_id)` e `CHECK` dos 4 estados válidos.
* `handoffs`: `id`, `conversation_id`, `inbound_event_id`, `tenant_id`, `reason`, `summary`, `status` (`OPEN`, `ASSIGNED`, `CLOSED`), `created_at`.
* `audit_logs`: `id`, `tenant_id`, `conversation_id`, `inbound_event_id`, `event_type`, `from_state`, `to_state`, `details` (`JSONB`), `created_at`.

---

## Critérios de aceite (verificáveis)

* \[x\] Transições inválidas em `state_machine.py` levantam `InvalidStateTransitionError`.
* \[x\] Teste `test_happy_path_reply_transitions_to_resolved`: mensagem coberta por política em `LLM_PROVIDER=fake` gera `outbound_dispatches` e move conversa para `RESOLVED`.
* \[x\] Teste `test_low_confidence_or_exception_triggers_handoff`: confiança `< 0.70` ou pedido de exceção move para `HUMAN_HANDOFF`, cria linha em `handoffs` e registra `audit_logs`.
* \[x\] Teste `test_messages_after_handoff_do_not_call_llm`: evento recebido com conversa em `HUMAN_HANDOFF` é marcado como `PROCESSED` sem acionar o `LLMProvider` nem gerar nova resposta automática.
* \[x\] Teste `test_llm_failure_triggers_deterministic_fallback`: com `LLM_FAIL_RATE=1.0`, o *worker* não entra em loop, esgota o retry, aciona `HUMAN_HANDOFF` com `reason="LLM_PROVIDER_FAILURE"` e envia mensagem segura de transferência.
* \[x\] Teste `test_invalid_schema_output_triggers_handoff`: saída fora do schema Pydantic resulta em `HUMAN_HANDOFF` com `reason="SCHEMA_VALIDATION_FAILURE"`.

---

## Modos de falha esperados na revisão

* Chamar `LLMProvider` mesmo quando a conversa já está em `HUMAN_HANDOFF`.
* Fazer *retry* infinito em erro `429` ou erro de schema (que não se resolve repetindo a mesma chamada).
* Esconder exceção de banco ou de validação sem gravar em `audit_logs`.
* Não usar `FOR UPDATE SKIP LOCKED`, causando disputa entre dois *workers*.

## Evidência exigida no PR

* Saída do `pytest services/worker/tests/test_state_machine_handoff.py -v`.
* Registro `AUD-002` em `docs/ai-audit-log.md` listando qualquer ajuste feito na revisão do código gerado.