"""Cost ledger writer + daily budget checker.

`usd_signal` is a synthesized as-if-API-metered estimate. void_furnace
runs on subscription OAuth (KDD-11) so there is no marginal USD spend
on the Anthropic path; the field exists *solely* as a runaway-loop
guard. Field name is `usd_signal` (never `usd_est` or `usd`) by design.

Rate-card lookup is delegated to :mod:`void_furnace.models.pricing`
(Phase M Step M0) so each provider+model_id pair gets its own real
public-list rate. The legacy module-level constants
:data:`INPUT_USD_PER_MTOK` and :data:`OUTPUT_USD_PER_MTOK` are kept for
back-compat with the pre-Phase-M test surface; they encode the
Sonnet-class fallback used when ``synth_usd_signal`` is called without
explicit provider+model_id args.

R5 local-model handling: when ``usage["source"]`` starts with
``"ollama"`` (``"ollama-token-count"`` or ``"ollama-unreported"`` per
``subprocess_runner.run_role_local``) OR ``"llamacpp"`` (the local
llama.cpp ``llama-server`` adapter, Phase OMR Step 3), the recorded
``usd_signal`` is forced to ``0.0`` and the pricing math is skipped.
Local-model runs contribute zero to the runaway-loop guard while their
token counts are still tracked for telemetry.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from void_furnace.models import pricing

# Sonnet rate-card $/Mtoken (May 2026 public pricing). Used as the
# fallback rate when ``synth_usd_signal`` is called WITHOUT explicit
# provider+model_id args -- the pre-Phase-M test surface threads
# token counts only and expects the Sonnet rate-card semantics. Phase M
# production callers thread provider+model_id and dispatch through
# :func:`void_furnace.models.pricing.lookup` for per-provider rates.
INPUT_USD_PER_MTOK: float = 3.0
OUTPUT_USD_PER_MTOK: float = 15.0


def synth_usd_signal(
    input_tokens: int,
    output_tokens: int,
    provider: str | None = None,
    model_id: str | None = None,
) -> float:
    """Compute the synthetic usd_signal from token counts.

    When ``provider`` AND ``model_id`` are both supplied, dispatches to
    :func:`void_furnace.models.pricing.lookup` for per-provider rates.
    When either is omitted (the pre-Phase-M call shape, still used by
    tests), falls back to the Sonnet rate-card constants
    :data:`INPUT_USD_PER_MTOK` / :data:`OUTPUT_USD_PER_MTOK`.

    The dual shape lets the pre-Phase-M test surface keep working
    without parameter explosion in every test fixture, while production
    code paths route through the per-provider lookup.
    """
    if provider is not None and model_id is not None:
        input_rate, output_rate = pricing.lookup(provider, model_id)
    else:
        input_rate, output_rate = INPUT_USD_PER_MTOK, OUTPUT_USD_PER_MTOK
    return input_tokens * input_rate / 1_000_000.0 + output_tokens * output_rate / 1_000_000.0


class CostLedger:
    """Append-only ledger writer + daily budget checker.

    Writes one row to `cost_ledger.jsonl` *and* one cost.json snapshot
    under `runs/<run_id>/` per `record()` call.
    """

    def __init__(
        self,
        ledger_path: Path,
        runs_dir: Path,
        daily_budget_usd: float,
    ) -> None:
        self.ledger = ledger_path
        self.runs = runs_dir
        self.budget = daily_budget_usd
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.runs.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        role: str,
        run_id: str,
        usage: dict[str, Any],
        iteration_id: int | None = None,
        provider: str | None = None,
        model_id: str | None = None,
        autoresearch_iteration_id: int | None = None,
    ) -> dict[str, Any]:
        """Append one row to the ledger + write per-run cost.json.

        `usage` is the dict from `RoleResult.token_usage` (or an
        equivalent estimated dict). Missing fields default to 0.

        `iteration_id` is the open-iteration id read by the orchestrator
        at tick start (V2 Phase A). When omitted -- i.e. the tick was
        running without an enclosing iteration -- the field is OMITTED
        from the JSONL row (rather than written as ``null``) to match
        cost.py's existing convention of only persisting populated
        fields and to keep older rows (pre-Phase-A) byte-comparable to
        new no-iteration rows. Consumers treat the absent field as
        "no iteration" (None).

        ``provider`` + ``model_id`` (Phase M Step M0) attribute the row
        to a specific (provider, model_id) pair so
        :mod:`void_furnace.models.pricing` can look up the right rate
        card. When BOTH are supplied, they are persisted on the row AND
        threaded into :func:`synth_usd_signal`; when either is omitted
        (pre-Phase-M callers), the Sonnet rate-card fallback is used
        and the fields are not persisted -- mirrors the
        ``iteration_id`` policy of "only persist populated fields".

        ``autoresearch_iteration_id`` (Phase N Step N3) tags rows
        produced inside an autoresearch cycle with the cycle's
        :mod:`void_furnace.autoresearch.cost_attribution` id. When
        omitted (the steady-state factory tick path) the field is
        OMITTED from the JSONL row; ``cost_attribution.daily_spent``
        treats absent rows as factory rows (not autoresearch rows).

        Returns the row written (for tests / inspection).
        """
        input_tokens = int(usage.get("input_tokens", 0) or 0)
        output_tokens = int(usage.get("output_tokens", 0) or 0)
        cache_read_tokens = int(usage.get("cache_read_tokens", 0) or 0)

        # R5: local-model runs carry no marginal API cost. The source tag
        # survives from RoleResult.token_usage; any value that starts with
        # "ollama" (Ollama runtime) OR "llamacpp" (local llama.cpp
        # llama-server, Phase OMR Step 3) pins usd_signal to 0.0 and skips
        # the pricing math. Token counts are still recorded for telemetry
        # continuity.
        source = usage.get("source")
        is_local_model = isinstance(source, str) and source.startswith(("ollama", "llamacpp"))
        if is_local_model:
            usd_signal = 0.0
        else:
            usd_signal = synth_usd_signal(input_tokens, output_tokens, provider, model_id)

        row: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "run_id": run_id,
            "role": role,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read_tokens,
            "usd_signal": usd_signal,
        }
        if iteration_id is not None:
            row["iteration_id"] = int(iteration_id)
        if provider is not None:
            row["provider"] = provider
        if model_id is not None:
            row["model_id"] = model_id
        if autoresearch_iteration_id is not None:
            row["autoresearch_iteration_id"] = int(autoresearch_iteration_id)

        # Append to global ledger.
        with self.ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

        # Write per-run snapshot.
        run_dir = self.runs / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "cost.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
        return row

    def today_total(self, today_utc: date) -> float:
        """Sum today's `usd_signal` from the ledger; tolerates partial last lines."""
        if not self.ledger.exists():
            return 0.0
        total = 0.0
        with self.ledger.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    # Tolerate partial last line per § Corruption protection.
                    continue
                ts = obj.get("ts")
                if not isinstance(ts, str):
                    continue
                try:
                    dt = datetime.fromisoformat(ts)
                except ValueError:
                    continue
                if dt.astimezone(UTC).date() != today_utc:
                    continue
                signal = obj.get("usd_signal")
                if isinstance(signal, int | float):
                    total += float(signal)
        return total

    def budget_exceeded(self, today_utc: date) -> bool:
        return self.today_total(today_utc) >= self.budget
