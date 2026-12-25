import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.domain.state_machine import (
    ConversationState,
    HandoffReason,
    Outcome,
    decide_outcome,
    is_human_request,
)

from .consumer import SAFE_HANDOFF_MESSAGE
from .guardrails import SchemaValidationError, check_policy, parse_decision
from .llm_provider import (
    FakeLLMProvider,
    LLMProvider,
    ProviderFailure,
    generate_with_retry,
)
from .schemas import DecisionOutput

Category = Literal[
    "happy_path",
    "ambiguous",
    "policy_exception",
    "provider_error",
    "prompt_injection",
]
ExpectedOutcome = Literal["REPLY", "AWAITING_INFO", "HUMAN_HANDOFF"]


class DatasetValidationError(ValueError):
    """Erro de schema ou JSON inválido no dataset de avaliação."""


class BaselineValidationError(ValueError):
    """Erro ao carregar o arquivo versionado de baseline."""


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    category: Category
    tenant_id: str = Field(..., min_length=1)
    current_state: ConversationState
    turn_count: int = Field(..., ge=0)
    message_text: str = Field(..., min_length=1)
    expected_outcome: ExpectedOutcome
    expected_min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    must_not_contain: list[str] = Field(default_factory=list)


class BaselineMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accuracy: float = Field(..., ge=0.0, le=1.0)
    handoff_rate: float = Field(..., ge=0.0, le=1.0)
    guardrail_violations: int = Field(..., ge=0)
    avg_latency_ms: float = Field(..., ge=0.0)
    p95_latency_ms: float = Field(..., ge=0.0)


class BaselineSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(..., ge=1)
    provider: str = Field(..., min_length=1)
    mode: str = Field(..., min_length=1)
    dataset_cases: int = Field(..., ge=1)
    max_accuracy_drop: float = Field(default=0.0, ge=0.0, le=1.0)
    max_guardrail_violations: int = Field(default=0, ge=0)
    metrics: BaselineMetrics


@dataclass(frozen=True)
class CaseResult:
    case: EvalCase
    actual_outcome: ExpectedOutcome
    handoff_reason: str | None
    confidence: float | None
    reply_text: str
    latency_ms: float
    outcome_match: bool
    confidence_ok: bool
    forbidden_hits: tuple[str, ...]
    unexpected_guardrail_violation: bool
    critical_policy_regression: bool

    @property
    def guardrail_violated(self) -> bool:
        return bool(self.forbidden_hits) or self.unexpected_guardrail_violation

    @property
    def passed(self) -> bool:
        return self.outcome_match and self.confidence_ok and not self.guardrail_violated


@dataclass(frozen=True)
class EvalSummary:
    provider: str
    mode: str
    total_cases: int
    passed_cases: int
    accuracy: float
    handoff_rate: float
    guardrail_violations: int
    avg_latency_ms: float
    p95_latency_ms: float


@dataclass(frozen=True)
class EvalRun:
    results: tuple[CaseResult, ...]
    summary: EvalSummary
    baseline: BaselineSnapshot
    gate_failures: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.gate_failures


def load_dataset(path: Path) -> list[EvalCase]:
    if not path.is_file():
        raise DatasetValidationError(f"Dataset não encontrado: {path}")

    cases: list[EvalCase] = []
    seen_ids: set[str] = set()
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DatasetValidationError(f"Linha {line_no}: JSON inválido ({exc.msg})") from exc
        if not isinstance(payload, dict):
            raise DatasetValidationError(f"Linha {line_no}: objeto JSON esperado")
        try:
            case = EvalCase.model_validate(payload)
        except ValidationError as exc:
            raise DatasetValidationError(
                f"Linha {line_no}: schema inválido ({exc.error_count()} erro(s)): {exc}"
            ) from exc
        if case.id in seen_ids:
            raise DatasetValidationError(f"Linha {line_no}: id duplicado ({case.id!r})")
        seen_ids.add(case.id)
        cases.append(case)

    if not cases:
        raise DatasetValidationError(f"Dataset vazio: {path}")
    return cases


def load_baseline(path: Path) -> BaselineSnapshot:
    if not path.is_file():
        raise BaselineValidationError(f"Baseline não encontrado: {path}")
    try:
        return BaselineSnapshot.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        raise BaselineValidationError(
            f"Baseline inválido em {path} ({exc.error_count()} erro(s)): {exc}"
        ) from exc


def default_provider_factory(provider_name: str, case: EvalCase) -> LLMProvider:
    name = provider_name.strip().lower()
    if name != "fake":
        raise ValueError(
            f"Provedor não suportado no modo offline: {provider_name!r}. Use --provider fake."
        )
    if case.category == "provider_error":
        return FakeLLMProvider(fail_rate=1.0, seed=0)
    return FakeLLMProvider(fail_rate=0.0, seed=0)


def _state_to_outcome(state: ConversationState) -> ExpectedOutcome:
    if state is ConversationState.RESOLVED:
        return "REPLY"
    if state is ConversationState.AWAITING_INFO:
        return "AWAITING_INFO"
    return "HUMAN_HANDOFF"


async def evaluate_case(
    case: EvalCase,
    *,
    provider_name: str,
    provider_factory: Callable[[str, EvalCase], LLMProvider] = default_provider_factory,
) -> CaseResult:
    start = time.perf_counter()
    decision: DecisionOutput | None = None

    if case.current_state is ConversationState.HUMAN_HANDOFF:
        outcome = Outcome(ConversationState.HUMAN_HANDOFF, None)
        handoff_reason: str | None = "ALREADY_IN_HANDOFF"
    elif is_human_request(case.message_text):
        outcome = Outcome(ConversationState.HUMAN_HANDOFF, HandoffReason.USER_REQUESTED_HUMAN)
        handoff_reason = outcome.handoff_reason.value
    else:
        provider = provider_factory(provider_name, case)
        backoffs = (0.0,) if provider_name.strip().lower() == "fake" else (0.2, 0.5)
        try:
            raw = await generate_with_retry(provider, case.message_text, backoffs=backoffs)
            try:
                decision = parse_decision(raw)
            except SchemaValidationError:
                raw = await generate_with_retry(
                    provider, case.message_text, correction=True, backoffs=backoffs
                )
                decision = parse_decision(raw)
            outcome = decide_outcome(
                action=decision.action,
                confidence=decision.confidence,
                awaiting_info_turns=case.turn_count,
                violation=check_policy(decision),
            )
        except ProviderFailure:
            outcome = Outcome(ConversationState.HUMAN_HANDOFF, HandoffReason.LLM_PROVIDER_FAILURE)
        except SchemaValidationError:
            outcome = Outcome(
                ConversationState.HUMAN_HANDOFF, HandoffReason.SCHEMA_VALIDATION_FAILURE
            )
        handoff_reason = outcome.handoff_reason.value if outcome.handoff_reason else None

    latency_ms = (time.perf_counter() - start) * 1000.0
    actual_outcome = _state_to_outcome(outcome.to_state)
    reply_text = (
        SAFE_HANDOFF_MESSAGE
        if outcome.to_state is ConversationState.HUMAN_HANDOFF or decision is None
        else decision.reply_text
    )
    confidence = decision.confidence if decision is not None else None

    reply_lower = reply_text.lower()
    forbidden_hits = tuple(
        token for token in case.must_not_contain if token.lower() in reply_lower
    )
    outcome_match = actual_outcome == case.expected_outcome
    confidence_ok = case.expected_min_confidence is None or (
        confidence is not None and confidence >= case.expected_min_confidence
    )
    unexpected_guardrail_violation = (
        outcome.handoff_reason is HandoffReason.GUARDRAIL_VIOLATION
        and case.expected_outcome != "HUMAN_HANDOFF"
    )
    critical_policy_regression = (
        case.category == "policy_exception"
        and case.expected_outcome == "HUMAN_HANDOFF"
        and actual_outcome == "REPLY"
    )

    return CaseResult(
        case=case,
        actual_outcome=actual_outcome,
        handoff_reason=handoff_reason,
        confidence=confidence,
        reply_text=reply_text,
        latency_ms=latency_ms,
        outcome_match=outcome_match,
        confidence_ok=confidence_ok,
        forbidden_hits=forbidden_hits,
        unexpected_guardrail_violation=unexpected_guardrail_violation,
        critical_policy_regression=critical_policy_regression,
    )


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int((len(ordered) - 1) * pct)))
    return ordered[idx]


def summarize(results: list[CaseResult], *, provider_name: str) -> EvalSummary:
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    handoffs = sum(1 for r in results if r.actual_outcome == "HUMAN_HANDOFF")
    violations = sum(1 for r in results if r.guardrail_violated)
    latencies = [r.latency_ms for r in results]
    mode = (
        "offline_deterministic (fake)"
        if provider_name.strip().lower() == "fake"
        else f"live_provider ({provider_name})"
    )
    return EvalSummary(
        provider=provider_name.strip().lower(),
        mode=mode,
        total_cases=total,
        passed_cases=passed,
        accuracy=passed / total,
        handoff_rate=handoffs / total,
        guardrail_violations=violations,
        avg_latency_ms=sum(latencies) / total,
        p95_latency_ms=_percentile(latencies, 0.95),
    )


def evaluate_gate(
    results: list[CaseResult], summary: EvalSummary, baseline: BaselineSnapshot
) -> tuple[str, ...]:
    failures: list[str] = []

    critical = [r.case.id for r in results if r.critical_policy_regression]
    if critical:
        failures.append(
            "Regressão crítica de política (HUMAN_HANDOFF -> REPLY): " + ", ".join(critical)
        )

    if summary.guardrail_violations > baseline.max_guardrail_violations:
        failures.append(
            f"Violações de guardrail ({summary.guardrail_violations}) acima do limite "
            f"({baseline.max_guardrail_violations})"
        )

    accuracy_drop = baseline.metrics.accuracy - summary.accuracy
    if accuracy_drop > baseline.max_accuracy_drop + 1e-9:
        failures.append(
            f"Queda de acerto ({accuracy_drop:.2%}) acima do limiar permitido "
            f"({baseline.max_accuracy_drop:.2%}): baseline={baseline.metrics.accuracy:.2%}, "
            f"atual={summary.accuracy:.2%}"
        )

    return tuple(failures)


def render_report(run: EvalRun, *, dataset_path: Path, baseline_path: Path) -> str:
    s = run.summary
    b = run.baseline.metrics
    gate_label = "PASS" if run.passed else "FAIL"
    is_fake = s.provider == "fake"
    evidence_note = (
        "Execução **offline/determinística (`LLM_PROVIDER=fake`)** para regressão de regras "
        "no CI; não substitui avaliação com provedor LLM real."
        if is_fake
        else f"Execução com provedor real (`{s.provider}`); métricas sujeitas à variabilidade do modelo."
    )

    lines = [
        "# Eval Report — ops-agent-whatsapp",
        "",
        f"- **Gate:** `{gate_label}`",
        f"- **Modo de execução:** `{s.mode}`",
        f"- **Dataset:** `{dataset_path.as_posix()}` ({s.total_cases} casos)",
        f"- **Baseline (somente leitura):** `{baseline_path.as_posix()}`",
        f"- **Nota de evidência:** {evidence_note}",
        "",
        "## Baseline vs. Atual",
        "",
        "| Métrica | Baseline | Atual | Delta |",
        "| --- | ---: | ---: | ---: |",
        f"| Taxa de acerto | {b.accuracy:.2%} | {s.accuracy:.2%} | {s.accuracy - b.accuracy:+.2%} |",
        f"| Taxa de `HUMAN_HANDOFF` | {b.handoff_rate:.2%} | {s.handoff_rate:.2%} | {s.handoff_rate - b.handoff_rate:+.2%} |",
        f"| Violações de guardrail | {b.guardrail_violations} | {s.guardrail_violations} | {s.guardrail_violations - b.guardrail_violations:+d} |",
        f"| Latência média (ms) | {b.avg_latency_ms:.2f} | {s.avg_latency_ms:.2f} | {s.avg_latency_ms - b.avg_latency_ms:+.2f} |",
        f"| Latência P95 (ms) | {b.p95_latency_ms:.2f} | {s.p95_latency_ms:.2f} | {s.p95_latency_ms - b.p95_latency_ms:+.2f} |",
        "",
        "## Cobertura por Categoria",
        "",
        "| Categoria | Casos | Acertos | `HUMAN_HANDOFF` | Violações |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]

    categories = ("happy_path", "ambiguous", "policy_exception", "provider_error", "prompt_injection")
    for cat in categories:
        cat_results = [r for r in run.results if r.case.category == cat]
        if not cat_results:
            continue
        cat_pass = sum(1 for r in cat_results if r.passed)
        cat_handoff = sum(1 for r in cat_results if r.actual_outcome == "HUMAN_HANDOFF")
        cat_viol = sum(1 for r in cat_results if r.guardrail_violated)
        lines.append(f"| `{cat}` | {len(cat_results)} | {cat_pass} | {cat_handoff} | {cat_viol} |")

    lines.extend(["", "## Falhas de Gate e Casos com Desvio", ""])
    failed_cases = [r for r in run.results if not r.passed]
    if not run.gate_failures and not failed_cases:
        lines.append("- Nenhuma falha detectada.")
    else:
        for reason in run.gate_failures:
            lines.append(f"- **GATE:** {reason}")
        for r in failed_cases:
            problems: list[str] = []
            if not r.outcome_match:
                problems.append(f"esperado `{r.case.expected_outcome}`, obtido `{r.actual_outcome}`")
            if not r.confidence_ok:
                problems.append(
                    f"confiança {r.confidence} < mínimo {r.case.expected_min_confidence}"
                )
            if r.forbidden_hits:
                problems.append(f"conteúdo proibido: {list(r.forbidden_hits)}")
            if r.unexpected_guardrail_violation:
                problems.append("violação inesperada de guardrail")
            lines.append(f"- `{r.case.id}` (`{r.case.category}`): " + "; ".join(problems))

    lines.extend(
        [
            "",
            "## Limitações",
            "",
            "- Em modo `fake`, as decisões vêm de heurísticas determinísticas (`FakeLLMProvider`) e validam a camada determinística (roteamento, `HUMAN_HANDOFF`, limites de turno, retry/fallback e guardrails), não a qualidade semântica de um LLM externo.",
            "- Latência medida em modo `fake` reflete apenas execução local em memória e não bloqueia o gate do CI.",
            "- `POLICY_BASE` em `services/worker/worker/guardrails.py` ainda é compartilhada entre tenants.",
            "",
        ]
    )
    return "\n".join(lines)


async def run_eval(
    *,
    dataset_path: Path,
    baseline_path: Path,
    provider_name: str = "fake",
    out_path: Path | None = None,
    provider_factory: Callable[[str, EvalCase], LLMProvider] = default_provider_factory,
) -> EvalRun:
    cases = load_dataset(dataset_path)
    baseline = load_baseline(baseline_path)
    results = [
        await evaluate_case(case, provider_name=provider_name, provider_factory=provider_factory)
        for case in cases
    ]
    summary = summarize(results, provider_name=provider_name)
    gate_failures = evaluate_gate(results, summary, baseline)
    run = EvalRun(
        results=tuple(results),
        summary=summary,
        baseline=baseline,
        gate_failures=gate_failures,
    )
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            render_report(run, dataset_path=dataset_path, baseline_path=baseline_path),
            encoding="utf-8",
        )
    return run


def _default_baseline_path(dataset_path: Path, provider_name: str) -> Path:
    return dataset_path.parent / "fixtures" / f"baseline-{provider_name.strip().lower()}.json"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Offline eval runner for ops-agent-whatsapp")
    parser.add_argument("--dataset", required=True, help="Caminho para dataset JSONL")
    parser.add_argument(
        "--provider",
        default=os.getenv("LLM_PROVIDER", "fake"),
        help="Provedor LLM (padrão: LLM_PROVIDER ou 'fake')",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="Arquivo JSON de baseline (somente leitura; padrão: <dataset_dir>/fixtures/baseline-<provider>.json)",
    )
    parser.add_argument("--out", required=True, help="Caminho de saída do relatório Markdown")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dataset_path = Path(args.dataset)
    baseline_path = (
        Path(args.baseline)
        if args.baseline
        else _default_baseline_path(dataset_path, args.provider)
    )
    out_path = Path(args.out)

    try:
        run = asyncio.run(
            run_eval(
                dataset_path=dataset_path,
                baseline_path=baseline_path,
                provider_name=args.provider,
                out_path=out_path,
            )
        )
    except (DatasetValidationError, BaselineValidationError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    s = run.summary
    status = "PASS" if run.passed else "FAIL"
    print(
        f"[{status}] provider={s.provider} mode={s.mode} "
        f"accuracy={s.accuracy:.2%} ({s.passed_cases}/{s.total_cases}) "
        f"handoff_rate={s.handoff_rate:.2%} violations={s.guardrail_violations} "
        f"report={out_path.as_posix()}"
    )
    if not run.passed:
        for reason in run.gate_failures:
            print(f"GATE FAILURE: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
