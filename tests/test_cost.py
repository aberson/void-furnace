"""Tests for void_furnace.cost."""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from void_furnace.cost import (
    INPUT_USD_PER_MTOK,
    OUTPUT_USD_PER_MTOK,
    CostLedger,
    synth_usd_signal,
)


def test_synth_usd_signal_uses_rate_card() -> None:
    # 1M input + 0 output = exactly INPUT_USD_PER_MTOK
    assert synth_usd_signal(1_000_000, 0) == INPUT_USD_PER_MTOK
    # 0 input + 1M output = exactly OUTPUT_USD_PER_MTOK
    assert synth_usd_signal(0, 1_000_000) == OUTPUT_USD_PER_MTOK
    # Linear combination.
    assert synth_usd_signal(2000, 1000) == (
        2000 * INPUT_USD_PER_MTOK / 1_000_000 + 1000 * OUTPUT_USD_PER_MTOK / 1_000_000
    )


def test_synth_usd_signal_with_provider_uses_pricing_lookup() -> None:
    """Phase M Step M0: when provider+model_id are supplied,
    synth_usd_signal dispatches via models.pricing.lookup."""
    # Sonnet via provider path matches the rate-card constants.
    assert synth_usd_signal(1_000_000, 0, "anthropic_cli", "claude-sonnet-4-6") == 3.0
    # DeepSeek per pricing table.
    assert synth_usd_signal(1_000_000, 0, "deepseek", "deepseek-chat") == 0.14
    assert synth_usd_signal(0, 1_000_000, "deepseek", "deepseek-chat") == 0.28
    # Ollama is zero regardless of model.
    assert synth_usd_signal(1_000_000, 1_000_000, "ollama", "llama3.1:8b") == 0.0


def test_synth_usd_signal_unknown_provider_model_falls_back_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unknown (provider, model_id) falls back to Sonnet rate via
    pricing.lookup's warning path -- runaway-loop guard stays armed."""
    caplog.set_level(logging.WARNING, logger="void_furnace.models.pricing")
    rate = synth_usd_signal(1_000_000, 0, "unknown_provider", "unknown-model")
    assert rate == 3.0  # Sonnet input rate
    assert any("unknown_model" in rec.getMessage() for rec in caplog.records)


def test_record_persists_provider_and_model_id(tmp_path: Path) -> None:
    """Phase M Step M0: when provider+model_id are passed to record(),
    they land on the JSONL row AND drive the pricing lookup."""
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=10.0)
    row = cl.record(
        role="triage",
        run_id="r_pm",
        usage={"input_tokens": 1_000_000, "output_tokens": 0, "cache_read_tokens": 0},
        provider="deepseek",
        model_id="deepseek-chat",
    )
    assert row["provider"] == "deepseek"
    assert row["model_id"] == "deepseek-chat"
    # usd_signal computed via deepseek's rate (0.14/Mtok input, 0 output).
    assert row["usd_signal"] == 0.14
    persisted = json.loads(ledger_path.read_text(encoding="utf-8").strip().splitlines()[0])
    assert persisted["provider"] == "deepseek"
    assert persisted["model_id"] == "deepseek-chat"


def test_record_omits_provider_when_not_supplied(tmp_path: Path) -> None:
    """Backward-compat: pre-Phase-M callers that omit provider/model_id
    get no such fields on the persisted row -- mirrors iteration_id's
    'only persist populated fields' policy."""
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=10.0)
    cl.record(
        role="triage",
        run_id="r_nopm",
        usage={"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0},
    )
    persisted = json.loads(ledger_path.read_text(encoding="utf-8").strip().splitlines()[0])
    assert "provider" not in persisted
    assert "model_id" not in persisted


def test_record_writes_ledger_and_per_run_cost(tmp_path: Path) -> None:
    ledger_path = tmp_path / "telemetry" / "cost_ledger.jsonl"
    runs_dir = tmp_path / "runs"
    cl = CostLedger(ledger_path, runs_dir, daily_budget_usd=10.0)
    row = cl.record(
        role="triage",
        run_id="01H123",
        usage={
            "input_tokens": 500,
            "output_tokens": 300,
            "cache_read_tokens": 0,
            "source": "claude_json",
        },
    )
    assert ledger_path.exists()
    lines = [line for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["role"] == "triage"
    assert parsed["run_id"] == "01H123"
    assert parsed["input_tokens"] == 500
    assert parsed["output_tokens"] == 300
    assert "usd_signal" in parsed
    assert parsed["usd_signal"] == row["usd_signal"]
    # cost.json snapshot.
    cost_json = runs_dir / "01H123" / "cost.json"
    assert cost_json.exists()
    snap = json.loads(cost_json.read_text(encoding="utf-8"))
    assert snap["usd_signal"] == parsed["usd_signal"]


def test_budget_exceeded_today_only(tmp_path: Path) -> None:
    ledger_path = tmp_path / "cost_ledger.jsonl"
    runs_dir = tmp_path / "runs"
    cl = CostLedger(ledger_path, runs_dir, daily_budget_usd=1.0)

    # Yesterday's huge spend should NOT count.
    yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    today = datetime.now(UTC).isoformat()
    rows = [
        {
            "ts": yesterday,
            "run_id": "old",
            "role": "coder",
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "usd_signal": 100.0,
        },
        {
            "ts": today,
            "run_id": "new",
            "role": "triage",
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "usd_signal": 0.5,
        },
    ]
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    today_date = datetime.now(UTC).date()
    assert cl.today_total(today_date) == 0.5
    assert cl.budget_exceeded(today_date) is False

    # Add another row pushing today over budget.
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ts": today,
                    "run_id": "another",
                    "role": "coder",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "usd_signal": 0.6,
                }
            )
            + "\n"
        )
    assert cl.budget_exceeded(today_date) is True


def test_today_total_tolerates_partial_last_line(tmp_path: Path) -> None:
    ledger_path = tmp_path / "cost_ledger.jsonl"
    runs_dir = tmp_path / "runs"
    cl = CostLedger(ledger_path, runs_dir, daily_budget_usd=1.0)
    today = datetime.now(UTC).isoformat()
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("w", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "ts": today,
                    "run_id": "ok",
                    "role": "triage",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "usd_signal": 0.1,
                }
            )
            + "\n"
        )
        # Write a partial trailing line (truncated mid-JSON).
        f.write('{"ts": "20')
    today_date = datetime.now(UTC).date()
    # Should not crash; partial line is ignored.
    assert cl.today_total(today_date) == 0.1


def test_record_field_is_usd_signal_not_usd(tmp_path: Path) -> None:
    """Belt-and-braces: the field name must be `usd_signal`, never `usd`/`usd_est`."""
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=1.0)
    cl.record("triage", "rid", {"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0})
    obj = json.loads(ledger_path.read_text(encoding="utf-8").strip().splitlines()[0])
    assert "usd_signal" in obj
    assert "usd" not in obj
    assert "usd_est" not in obj


def test_today_total_is_zero_when_ledger_missing(tmp_path: Path) -> None:
    ledger_path = tmp_path / "missing.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=1.0)
    assert cl.today_total(date.today()) == 0.0


def test_record_writes_iteration_id_when_supplied(tmp_path: Path) -> None:
    """V2 Phase A: when ``iteration_id`` is passed, it lands on both
    the JSONL row AND the per-run cost.json snapshot. Same field name,
    int type."""
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=1.0)
    cl.record(
        "triage",
        "rid42",
        {"input_tokens": 10, "output_tokens": 20, "cache_read_tokens": 0},
        iteration_id=7,
    )
    line = ledger_path.read_text(encoding="utf-8").strip().splitlines()[0]
    obj = json.loads(line)
    assert obj["iteration_id"] == 7
    # Per-run cost.json mirrors the row.
    snap = json.loads((tmp_path / "runs" / "rid42" / "cost.json").read_text(encoding="utf-8"))
    assert snap["iteration_id"] == 7


def test_record_omits_iteration_id_when_not_supplied(tmp_path: Path) -> None:
    """V2 Phase A backward-compat: omitting ``iteration_id`` writes NO
    such field on the JSONL row (matches `cost.py`'s convention of
    only persisting populated fields and keeps pre-Phase-A rows
    byte-comparable with new no-iteration rows)."""
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=1.0)
    cl.record(
        "triage",
        "rid43",
        {"input_tokens": 10, "output_tokens": 20, "cache_read_tokens": 0},
    )
    line = ledger_path.read_text(encoding="utf-8").strip().splitlines()[0]
    obj = json.loads(line)
    assert "iteration_id" not in obj


def test_record_local_model_usage_marks_usd_signal_zero(tmp_path: Path) -> None:
    """R5: when ``usage["source"]`` starts with ``"ollama"`` the recorded
    ``usd_signal`` is forced to ``0.0``, regardless of token counts.

    Local-model (Ollama) runs carry no marginal API cost; the
    runaway-loop guard must NOT charge them. Token counts are still
    persisted for telemetry continuity.
    """
    ledger_path = tmp_path / "ledger.jsonl"
    runs_dir = tmp_path / "runs"
    cl = CostLedger(ledger_path, runs_dir, daily_budget_usd=10.0)
    row = cl.record(
        role="retro",
        run_id="01H_RETRO",
        usage={
            "input_tokens": 500_000,
            "output_tokens": 300_000,
            "cache_read_tokens": 0,
            "source": "ollama-unreported",
        },
    )
    assert row["usd_signal"] == 0.0
    # Token counts still persisted.
    assert row["input_tokens"] == 500_000
    assert row["output_tokens"] == 300_000
    # Round-trip via JSONL.
    persisted = json.loads(ledger_path.read_text(encoding="utf-8").strip().splitlines()[0])
    assert persisted["usd_signal"] == 0.0
    assert persisted["input_tokens"] == 500_000
    # Per-run snapshot mirrors the row.
    snap = json.loads((runs_dir / "01H_RETRO" / "cost.json").read_text(encoding="utf-8"))
    assert snap["usd_signal"] == 0.0


def test_record_local_model_token_count_source_also_zero(tmp_path: Path) -> None:
    """R5: the other ollama source tag (``ollama-token-count``) likewise
    pins usd_signal to 0.0 -- any source string starting with "ollama"
    is treated as local-model.
    """
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=1.0)
    row = cl.record(
        "retro",
        "rid_otc",
        {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_tokens": 0,
            "source": "ollama-token-count",
        },
    )
    assert row["usd_signal"] == 0.0


def test_record_llamacpp_source_marks_usd_signal_zero(tmp_path: Path) -> None:
    """Phase OMR Step 3 (R5 extension): a usage dict tagged
    ``source="llamacpp"`` (the local llama.cpp ``llama-server`` adapter)
    likewise pins ``usd_signal`` to ``0.0`` -- any source string starting
    with "ollama" OR "llamacpp" is treated as a zero-cost local model.

    Token counts are still persisted for telemetry continuity. Mirrors
    the ollama local-zero test.
    """
    ledger_path = tmp_path / "ledger.jsonl"
    runs_dir = tmp_path / "runs"
    cl = CostLedger(ledger_path, runs_dir, daily_budget_usd=10.0)
    row = cl.record(
        role="coder",
        run_id="01H_LLAMACPP",
        usage={
            "input_tokens": 400_000,
            "output_tokens": 200_000,
            "cache_read_tokens": 0,
            "source": "llamacpp",
        },
    )
    assert row["usd_signal"] == 0.0
    # Token counts still persisted.
    assert row["input_tokens"] == 400_000
    assert row["output_tokens"] == 200_000
    # Round-trip via JSONL + per-run snapshot.
    persisted = json.loads(ledger_path.read_text(encoding="utf-8").strip().splitlines()[0])
    assert persisted["usd_signal"] == 0.0
    snap = json.loads((runs_dir / "01H_LLAMACPP" / "cost.json").read_text(encoding="utf-8"))
    assert snap["usd_signal"] == 0.0


def test_record_claude_usage_unchanged(tmp_path: Path) -> None:
    """R5 sanity: the existing Claude-pricing path is byte-identical to
    the pre-R5 behavior. A usage dict with source="claude_json" still
    computes ``usd_signal`` via ``synth_usd_signal``.
    """
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=10.0)
    row = cl.record(
        role="triage",
        run_id="01H_CLAUDE",
        usage={
            "input_tokens": 2000,
            "output_tokens": 1000,
            "cache_read_tokens": 0,
            "source": "claude_json",
        },
    )
    # Expected via the rate-card math (unchanged path).
    expected = synth_usd_signal(2000, 1000)
    assert row["usd_signal"] == expected
    assert expected > 0  # sanity: rate card produces nonzero for nonzero tokens


def test_record_with_autoresearch_iteration_id(tmp_path: Path) -> None:
    """Phase N Step N3: when ``autoresearch_iteration_id`` is supplied,
    it lands on both the JSONL row AND the per-run cost.json snapshot
    as an int."""
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=10.0)
    row = cl.record(
        "proposer",
        "rid_ar",
        {"input_tokens": 10, "output_tokens": 20, "cache_read_tokens": 0},
        autoresearch_iteration_id=42,
    )
    assert row["autoresearch_iteration_id"] == 42
    persisted = json.loads(ledger_path.read_text(encoding="utf-8").strip().splitlines()[0])
    assert persisted["autoresearch_iteration_id"] == 42
    snap = json.loads((tmp_path / "runs" / "rid_ar" / "cost.json").read_text(encoding="utf-8"))
    assert snap["autoresearch_iteration_id"] == 42


def test_record_without_autoresearch_iteration_id(tmp_path: Path) -> None:
    """Phase N Step N3 backward-compat: omitting
    ``autoresearch_iteration_id`` writes NO such field on the JSONL row
    (matches cost.py's convention of only persisting populated fields).
    Factory-tick rows stay byte-comparable with their pre-Phase-N
    counterparts."""
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=10.0)
    cl.record(
        "triage",
        "rid_noar",
        {"input_tokens": 10, "output_tokens": 20, "cache_read_tokens": 0},
    )
    persisted = json.loads(ledger_path.read_text(encoding="utf-8").strip().splitlines()[0])
    assert "autoresearch_iteration_id" not in persisted


def test_record_unknown_source_falls_back_to_claude_pricing(tmp_path: Path) -> None:
    """R5 defensive: a usage dict with an unrecognized ``source`` (or
    missing entirely) keeps the original Claude-pricing behavior --
    only the "ollama"-prefix branch is special-cased.
    """
    ledger_path = tmp_path / "ledger.jsonl"
    cl = CostLedger(ledger_path, tmp_path / "runs", daily_budget_usd=10.0)
    row_no_source = cl.record(
        "triage",
        "rid_nosrc",
        {"input_tokens": 100, "output_tokens": 100, "cache_read_tokens": 0},
    )
    assert row_no_source["usd_signal"] == synth_usd_signal(100, 100)
    row_estimated = cl.record(
        "triage",
        "rid_est",
        {
            "input_tokens": 100,
            "output_tokens": 100,
            "cache_read_tokens": 0,
            "source": "estimated",
        },
    )
    assert row_estimated["usd_signal"] == synth_usd_signal(100, 100)
