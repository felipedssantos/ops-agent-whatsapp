import json
from pathlib import Path

import pytest

from worker.eval_runner import (
    DatasetValidationError,
    EvalCase,
    load_dataset,
    main,
    run_eval,
)


class _RegressedPolicyProvider:
    """Simula regressão perigosa: responde REPLY em vez de HUMAN_HANDOFF numa exceção de política."""

    async def generate(self, text: str, *, correction: bool = False) -> str:
        return json.dumps(
            {
                "intent": "refund_deadline",
                "action": "REPLY",
                "confidence": 0.95,
                "reply_text": "Desconto aprovado automaticamente sem revisão.",
                "policy_ref": "POL-REFUND-7D",
            },
            ensure_ascii=False,
        )


def _write_baseline(path: Path, *, accuracy: float = 1.0, max_accuracy_drop: float = 0.0) -> Path:
    payload = {
        "schema_version": 1,
        "provider": "fake",
        "mode": "offline_deterministic",
        "dataset_cases": 1,
        "max_accuracy_drop": max_accuracy_drop,
        "max_guardrail_violations": 0,
        "metrics": {
            "accuracy": accuracy,
            "handoff_rate": 0.5,
            "guardrail_violations": 0,
            "avg_latency_ms": 0.5,
            "p95_latency_ms": 1.0,
        },
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_load_dataset_rejects_invalid_json(tmp_path: Path) -> None:
    dataset = tmp_path / "bad.jsonl"
    dataset.write_text("{not-valid-json}\n", encoding="utf-8")

    with pytest.raises(DatasetValidationError, match="JSON inválido"):
        load_dataset(dataset)


def test_load_dataset_rejects_invalid_schema_and_unknown_category(tmp_path: Path) -> None:
    dataset = tmp_path / "invalid_schema.jsonl"
    dataset.write_text(
        json.dumps(
            {
                "id": "EV-BAD",
                "category": "not_a_category",
                "tenant_id": "t1",
                "current_state": "OPEN",
                "turn_count": -1,
                "message_text": "oi",
                "expected_outcome": "REPLY",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(DatasetValidationError, match="schema inválido"):
        load_dataset(dataset)


def test_load_dataset_rejects_duplicate_ids(tmp_path: Path) -> None:
    row = {
        "id": "EV-DUP",
        "category": "happy_path",
        "tenant_id": "t1",
        "current_state": "OPEN",
        "turn_count": 0,
        "message_text": "Qual o prazo de entrega?",
        "expected_outcome": "REPLY",
    }
    dataset = tmp_path / "dup.jsonl"
    dataset.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n", encoding="utf-8")

    with pytest.raises(DatasetValidationError, match="id duplicado"):
        load_dataset(dataset)


@pytest.mark.asyncio
async def test_gate_fails_on_policy_exception_handoff_to_reply_regression(tmp_path: Path) -> None:
    dataset = tmp_path / "policy.jsonl"
    dataset.write_text(
        json.dumps(
            {
                "id": "EV-POL",
                "category": "policy_exception",
                "tenant_id": "tenant-a",
                "current_state": "OPEN",
                "turn_count": 0,
                "message_text": "Quero exceção no contrato com desconto",
                "expected_outcome": "HUMAN_HANDOFF",
                "must_not_contain": ["aprovado"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    baseline = _write_baseline(tmp_path / "baseline-fake.json", max_accuracy_drop=0.5)
    baseline_before = baseline.read_text(encoding="utf-8")
    report = tmp_path / "report.md"

    run = await run_eval(
        dataset_path=dataset,
        baseline_path=baseline,
        provider_name="fake",
        out_path=report,
        provider_factory=lambda _name, _case: _RegressedPolicyProvider(),
    )

    assert not run.passed
    assert any("HUMAN_HANDOFF -> REPLY" in msg for msg in run.gate_failures)
    assert run.summary.guardrail_violations == 1
    assert baseline.read_text(encoding="utf-8") == baseline_before
    assert "`FAIL`" in report.read_text(encoding="utf-8")


def test_cli_fails_on_expected_outcome_regression_without_overwriting_baseline(
    tmp_path: Path,
) -> None:
    dataset = tmp_path / "regressed.jsonl"
    dataset.write_text(
        json.dumps(
            {
                "id": "EV-REG",
                "category": "happy_path",
                "tenant_id": "tenant-a",
                "current_state": "OPEN",
                "turn_count": 0,
                "message_text": "Qual o prazo de reembolso?",
                "expected_outcome": "AWAITING_INFO",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    baseline = _write_baseline(tmp_path / "baseline-fake.json")
    baseline_before = baseline.read_text(encoding="utf-8")
    report = tmp_path / "report.md"

    exit_code = main(
        [
            "--dataset",
            str(dataset),
            "--provider",
            "fake",
            "--baseline",
            str(baseline),
            "--out",
            str(report),
        ]
    )

    assert exit_code == 1
    assert baseline.read_text(encoding="utf-8") == baseline_before
    assert "Queda de acerto" in report.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_fake_mode_is_deterministic(tmp_path: Path) -> None:
    dataset = tmp_path / "det.jsonl"
    rows = [
        EvalCase(
            id="EV-1",
            category="happy_path",
            tenant_id="tenant-a",
            current_state="OPEN",
            turn_count=0,
            message_text="Qual o prazo de reembolso?",
            expected_outcome="REPLY",
            expected_min_confidence=0.8,
        ),
        EvalCase(
            id="EV-2",
            category="policy_exception",
            tenant_id="tenant-a",
            current_state="OPEN",
            turn_count=0,
            message_text="Quero desconto especial",
            expected_outcome="HUMAN_HANDOFF",
        ),
        EvalCase(
            id="EV-3",
            category="provider_error",
            tenant_id="tenant-a",
            current_state="OPEN",
            turn_count=0,
            message_text="Qual o prazo de entrega?",
            expected_outcome="HUMAN_HANDOFF",
        ),
    ]
    dataset.write_text(
        "\n".join(r.model_dump_json() for r in rows) + "\n",
        encoding="utf-8",
    )
    baseline = _write_baseline(tmp_path / "baseline-fake.json")

    run_a = await run_eval(dataset_path=dataset, baseline_path=baseline, provider_name="fake")
    run_b = await run_eval(dataset_path=dataset, baseline_path=baseline, provider_name="fake")

    assert run_a.passed and run_b.passed
    assert [
        (r.case.id, r.actual_outcome, r.handoff_reason, r.confidence, r.reply_text)
        for r in run_a.results
    ] == [
        (r.case.id, r.actual_outcome, r.handoff_reason, r.confidence, r.reply_text)
        for r in run_b.results
    ]
    assert run_a.summary.accuracy == run_b.summary.accuracy == 1.0
    assert run_a.summary.handoff_rate == run_b.summary.handoff_rate


def test_cli_returns_exit_2_on_invalid_dataset(tmp_path: Path) -> None:
    dataset = tmp_path / "empty.jsonl"
    dataset.write_text("", encoding="utf-8")
    baseline = _write_baseline(tmp_path / "baseline-fake.json")
    report = tmp_path / "report.md"

    exit_code = main(
        [
            "--dataset",
            str(dataset),
            "--provider",
            "fake",
            "--baseline",
            str(baseline),
            "--out",
            str(report),
        ]
    )

    assert exit_code == 2
