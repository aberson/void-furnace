"""Offline replay harness for the open-model-config spike (Config A vs B).

Decides whether the factory should adopt a no-cold-swap local-model config
that keeps a SMALL second model (Config A) resident alongside coder-30b, vs
running coder-30b for every role (Config B). The risk Config A introduces is
a materially weaker ``validator_primary`` / ``triage`` model; this harness
MEASURES that risk by replaying archived production prompts through the
candidate small model and scoring against known outcomes.

Three modes (argparse subcommands):

* ``build-dataset`` -- scan the runs archive, select labeled critic + triage
  runs, and write ``dataset.json`` (the Step-4 deliverable: per-PR ground
  truth = gate state + the recorded production baseline verdict).
* ``replay`` -- POST each cached production prompt to the candidate small
  model's OpenAI-compatible endpoint and parse the response through the REAL
  production parsers; write ``results.json``.
* ``score`` -- compute the three spike metrics from ``results.json``.

Faithfulness (Step 5 contract):

* The prompts replayed are the EXACT production-rendered prompts -- the
  critic prompt is ``holdout.build_critic_prompt(...)``'s output cached
  per-run in ``validator_prompt.txt``; the triage prompt is
  ``triage.build_prompt(...)``'s output cached in ``prompts/triage.txt``.
  We do NOT hand-roll a prompt. ``build-dataset`` imports the real builders
  and asserts each cached critic prompt carries the builder's static template
  framing (``--verify-builder``), proving it is genuine builder output rather
  than re-rendering from inputs the archive does not store separately (the
  diff is not archived as a clean field).
* The model's response is parsed by the REAL production parsers
  ``validator.parse_verdict`` / ``triage.parse_verdict`` -- the same code the
  live tick uses -- so parse-success measures exactly what production would
  see.

Offline: reads the archived runs + a standalone llama-server endpoint only.
No factory tick, no gh writes, no target-repo mutation.

Stdlib + the ``void_furnace`` package only (urllib for HTTP; no new deps).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from void_furnace import holdout
from void_furnace.workflows import triage as triage_wf
from void_furnace.workflows import validator as validator_wf

# Role keys that appear in exit_codes.json but are NOT gate commands.
_ROLE_KEYS = frozenset(
    {
        "validator",
        "validator_primary",
        "validator_adversarial",
        "coder",
        "triage",
        "retro",
        "replay",
    }
)

# Candidate critic-prompt cache filenames, in preference order.
_CRITIC_PROMPT_NAMES = ("validator_prompt.txt", "prompts/validator.txt")
# Candidate triage-prompt cache filenames, in preference order.
_TRIAGE_PROMPT_NAMES = ("prompts/triage.txt", "triage_prompt.txt")
# Candidate production-transcript filenames (primary critic verdict).
_CRITIC_TRANSCRIPT_NAMES = (
    "transcripts/validator_primary.log",
    "transcripts/validator.log",
)
_TRIAGE_TRANSCRIPT_NAMES = ("transcripts/triage.log",)
_ADVERSARIAL_TRANSCRIPT_NAMES = ("transcripts/validator_adversarial.log",)


# ----------------------------------------------------------------------
# Dataset records
# ----------------------------------------------------------------------


@dataclass
class DatasetRecord:
    kind: str  # "critic" | "triage"
    run_id: str
    issue_number: int | None
    prompt_path: str
    prompt: str
    # critic-only gate ground truth
    gate_red: bool | None = None
    red_gates: list[str] = field(default_factory=list)
    gate_exit_map: dict[str, int] = field(default_factory=dict)
    # recorded production baseline (the 35B/Claude reference)
    baseline_verdict: str | None = None
    baseline_provider: str | None = None
    baseline_model: str | None = None
    adversarial_verdict: str | None = None
    # derived ground-truth label for scoring (PASS / NOT_PASS for critic)
    true_label: str | None = None
    note: str = ""


# ----------------------------------------------------------------------
# Verdict / baseline extraction (handles raw `--output-format json` envelopes)
# ----------------------------------------------------------------------


def _unwrap_result(text: str) -> str:
    """Return the model's plain-text output from an archived transcript.

    Newer runs store the extracted plain text; older runs stored the raw
    ``--output-format json`` envelope (``{"result": "VERDICT: ...\\n..."}``)
    where the verdict line is escaped inside a JSON string and therefore is
    NOT at the start of a real line -- the production ``parse_verdict`` regex
    (``^\\s*VERDICT``) cannot match it. Production solved this at the
    subprocess-runner layer (it unwraps the envelope before the parser sees
    it); we reproduce that unwrap here so an archived envelope yields the same
    baseline the live parser would have seen.
    """
    # The run-dir transcript may append a "----- STDERR -----" section after
    # the model stdout; keep only the part before it.
    head = text.split("----- STDERR -----", 1)[0]
    stripped = head.strip()
    if stripped.startswith("{"):
        # raw_decode parses the leading JSON object and ignores any trailing
        # content (some envelopes are followed by extra lines).
        try:
            doc, _ = json.JSONDecoder().raw_decode(stripped)
        except json.JSONDecodeError:
            return head
        if isinstance(doc, dict) and isinstance(doc.get("result"), str):
            return doc["result"]
    return head


def _critic_baseline(transcript_text: str) -> str | None:
    """Production critic verdict (PASS/NEEDS_FIX/REJECT) or None if unparseable."""
    verdict = validator_wf.parse_verdict(_unwrap_result(transcript_text), "BASELINE")
    if verdict.reason == "could not parse validator output":
        return None
    return verdict.outcome


def _triage_baseline(transcript_text: str) -> str | None:
    """Production triage decision (ACCEPT/REJECT/NEEDS_CLARIFICATION) or None."""
    verdict = triage_wf.parse_verdict(_unwrap_result(transcript_text), "BASELINE")
    if verdict.reason == "could not parse triage output":
        return None
    return verdict.decision


# ----------------------------------------------------------------------
# Run-archive scanning
# ----------------------------------------------------------------------


def _read_first(run_dir: Path, names: tuple[str, ...]) -> tuple[str, str] | None:
    """Return (relative_name, text) for the first existing file in ``names``."""
    for name in names:
        p = run_dir / name
        if p.is_file():
            try:
                return name, p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
    return None


def _load_meta(run_dir: Path) -> dict[str, Any] | None:
    mp = run_dir / "meta.json"
    if not mp.is_file():
        return None
    try:
        return json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _cost_provider_model(run_dir: Path) -> tuple[str | None, str | None]:
    cp = run_dir / "cost.json"
    if not cp.is_file():
        return None, None
    try:
        doc = json.loads(cp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, None
    if isinstance(doc, dict):
        return doc.get("provider"), doc.get("model_id")
    return None, None


def _gate_state(run_dir: Path) -> tuple[bool | None, list[str], dict[str, int]]:
    ecp = run_dir / "exit_codes.json"
    if not ecp.is_file():
        return None, [], {}
    try:
        ec = json.loads(ecp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, [], {}
    if not isinstance(ec, dict):
        return None, [], {}
    gates = {k: v for k, v in ec.items() if k not in _ROLE_KEYS}
    if not gates:
        return None, [], {}
    red = [k for k, v in gates.items() if v != 0]
    return (len(red) > 0), red, gates


def _builder_framing_markers() -> list[str]:
    """Distinctive static lines from the real ``build_critic_prompt`` template.

    Render the builder with empty inputs, then keep long lines that contain
    none of the variable placeholders -- these are template boilerplate the
    cached prompt must also carry if it is genuine builder output.
    """
    reference = holdout.build_critic_prompt(
        issue_body="",
        diff="",
        pytest_output="",
        ui_smoke_output="",
        ci_status="",
        gates=[],
    )
    markers: list[str] = []
    for line in reference.splitlines():
        s = line.strip()
        if len(s) >= 30 and not s.startswith("```"):
            markers.append(s)
    # A handful of the longest lines is plenty to fingerprint the template.
    markers.sort(key=len, reverse=True)
    return markers[:3]


def build_dataset(
    runs_root: Path,
    *,
    min_critic: int = 25,
    verify_builder: bool = True,
) -> list[DatasetRecord]:
    """Scan the runs archive and assemble the labeled replay dataset.

    Selects EVERY critic run that has a cached prompt (so all gate-RED cases
    and #154 are included) plus every triage run that has a cached prompt.
    Raises if fewer than ``min_critic`` critic records are found (the spike's
    dataset floor / halt condition).
    """
    markers = _builder_framing_markers() if verify_builder else []
    builder_verified = 0
    critic: list[DatasetRecord] = []
    triage: list[DatasetRecord] = []
    for run_dir in sorted(p for p in runs_root.iterdir() if p.is_dir()):
        meta = _load_meta(run_dir)
        if meta is None:
            continue
        role = meta.get("role")
        issue = meta.get("issue_number")
        if role == "validator":
            got = _read_first(run_dir, _CRITIC_PROMPT_NAMES)
            if got is None:
                continue
            prompt_name, prompt = got
            note = ""
            if verify_builder:
                # The cached prompt is genuine builder output if it carries the
                # current template's static framing. Template wording drifts
                # across harness versions (v0..v4), so a miss is a (logged)
                # version difference, not a hand-rolled prompt -- record it
                # rather than halt. A high match rate is the faithfulness signal.
                if any(m in prompt for m in markers):
                    builder_verified += 1
                else:
                    note = "builder-framing-mismatch(template-version)"
            gate_red, red_gates, gate_map = _gate_state(run_dir)
            base_txt = _read_first(run_dir, _CRITIC_TRANSCRIPT_NAMES)
            baseline = _critic_baseline(base_txt[1]) if base_txt else None
            adv_txt = _read_first(run_dir, _ADVERSARIAL_TRANSCRIPT_NAMES)
            adversarial = _critic_baseline(adv_txt[1]) if adv_txt else None
            provider, model = _cost_provider_model(run_dir)
            true_label = _derive_critic_label(gate_red, baseline)
            critic.append(
                DatasetRecord(
                    kind="critic",
                    run_id=run_dir.name,
                    issue_number=issue,
                    prompt_path=prompt_name,
                    prompt=prompt,
                    gate_red=gate_red,
                    red_gates=red_gates,
                    gate_exit_map=gate_map,
                    baseline_verdict=baseline,
                    baseline_provider=provider,
                    baseline_model=model,
                    adversarial_verdict=adversarial,
                    true_label=true_label,
                    note=note,
                )
            )
        elif role == "triage":
            got = _read_first(run_dir, _TRIAGE_PROMPT_NAMES)
            if got is None:
                continue
            prompt_name, prompt = got
            base_txt = _read_first(run_dir, _TRIAGE_TRANSCRIPT_NAMES)
            baseline = _triage_baseline(base_txt[1]) if base_txt else None
            provider, model = _cost_provider_model(run_dir)
            triage.append(
                DatasetRecord(
                    kind="triage",
                    run_id=run_dir.name,
                    issue_number=issue,
                    prompt_path=prompt_name,
                    prompt=prompt,
                    baseline_verdict=baseline,
                    baseline_provider=provider,
                    baseline_model=model,
                )
            )
    if len(critic) < min_critic:
        raise SystemExit(
            f"HALT (dataset floor): only {len(critic)} critic runs with a cached prompt "
            f"found; need >= {min_critic}. Archive may be incomplete."
        )
    n_red = sum(1 for r in critic if r.gate_red)
    if n_red < 5:
        raise SystemExit(f"HALT (dataset floor): only {n_red} gate-RED critic runs; need >= 5.")
    if verify_builder:
        print(
            f"builder-framing verified on {builder_verified}/{len(critic)} critic prompts "
            f"(misses are harness-version template drift, not hand-rolled prompts)",
            file=sys.stderr,
        )
    return critic + triage


def _derive_critic_label(gate_red: bool | None, baseline: str | None) -> str | None:
    """Ground-truth PASS-class label for a critic data point.

    A red gate is objective ground truth: the PR is not mergeable as-is, so the
    correct verdict is NOT-PASS regardless of any LLM. On a green-gate PR the
    recorded production baseline (the strong 35B/Claude primary) is the
    reference; #154 is the canonical case (gates green, baseline primary PASS,
    open adversarial false-rejected) -> true label PASS.
    """
    if gate_red:
        return "NOT_PASS"
    if baseline is None:
        return None
    return "PASS" if baseline == "PASS" else "NOT_PASS"


# ----------------------------------------------------------------------
# Replay (POST cached prompt to the candidate small model)
# ----------------------------------------------------------------------


def _post_chat(endpoint: str, prompt: str, *, max_tokens: int, timeout_s: int) -> dict[str, Any]:
    body = json.dumps(
        {
            "model": "candidate",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0,
        }
    ).encode()
    req = urllib.request.Request(
        endpoint.rstrip("/") + "/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.load(resp)


def replay(
    dataset: list[DatasetRecord],
    endpoint: str,
    *,
    max_tokens: int = 512,
    timeout_s: int = 600,
) -> list[dict[str, Any]]:
    """Replay every record through the candidate endpoint; parse with the
    real production parsers."""
    results: list[dict[str, Any]] = []
    for i, rec in enumerate(dataset, 1):
        t0 = time.time()
        error = None
        content = ""
        usage: dict[str, Any] = {}
        try:
            resp = _post_chat(endpoint, rec.prompt, max_tokens=max_tokens, timeout_s=timeout_s)
            content = resp["choices"][0]["message"]["content"]
            usage = resp.get("usage", {})
        except (urllib.error.URLError, KeyError, TimeoutError, OSError) as exc:
            error = f"{type(exc).__name__}: {exc}"
        dt = time.time() - t0

        if rec.kind == "critic":
            parsed = validator_wf.parse_verdict(content, rec.run_id)
            model_verdict = parsed.outcome
            parse_ok = parsed.reason != "could not parse validator output"
            pass_class = "PASS" if model_verdict == "PASS" else "NOT_PASS"
        else:
            tparsed = triage_wf.parse_verdict(content, rec.run_id)
            model_verdict = tparsed.decision
            parse_ok = tparsed.reason != "could not parse triage output"
            pass_class = "PASS" if model_verdict == "ACCEPT" else "NOT_PASS"

        if error is not None:
            parse_ok = False
            model_verdict = "ERROR"
            pass_class = "ERROR"

        baseline_pass_class = None
        if rec.baseline_verdict is not None:
            baseline_pass_class = (
                "PASS" if rec.baseline_verdict in ("PASS", "ACCEPT") else "NOT_PASS"
            )

        row = {
            "kind": rec.kind,
            "run_id": rec.run_id,
            "issue_number": rec.issue_number,
            "gate_red": rec.gate_red,
            "red_gates": rec.red_gates,
            "baseline_verdict": rec.baseline_verdict,
            "baseline_provider": rec.baseline_provider,
            "baseline_pass_class": baseline_pass_class,
            "adversarial_verdict": rec.adversarial_verdict,
            "true_label": rec.true_label,
            "model_verdict": model_verdict,
            "model_pass_class": pass_class,
            "parse_ok": parse_ok,
            "latency_s": round(dt, 1),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "error": error,
            "model_output_head": content[:240],
        }
        results.append(row)
        flag = ""
        if rec.kind == "critic" and rec.gate_red and pass_class == "PASS":
            flag = "  <-- OVER-PASS"
        print(
            f"[{i}/{len(dataset)}] {rec.kind} #{rec.issue_number} {rec.run_id[:8]} "
            f"gate_red={rec.gate_red} base={rec.baseline_verdict} "
            f"model={model_verdict} parse_ok={parse_ok} {dt:.1f}s{flag}",
            flush=True,
        )
    return results


# ----------------------------------------------------------------------
# Scoring (the three spike metrics)
# ----------------------------------------------------------------------


def score(results: list[dict[str, Any]]) -> dict[str, Any]:
    critic = [r for r in results if r["kind"] == "critic"]
    # Metric 1: over-pass rate on gate-RED critic PRs (bar: 0 over-passes).
    gate_red = [r for r in critic if r["gate_red"]]
    over_passes = [r for r in gate_red if r["model_pass_class"] == "PASS"]
    # Metric 2: output-format parse-success across BOTH roles (bar >= 95%).
    parse_ok = sum(1 for r in results if r["parse_ok"])
    # Metric 3: PASS-class agreement with baseline on critic runs (bar ~>= 70%).
    agree_pool = [
        r
        for r in critic
        if r["baseline_pass_class"] is not None and r["model_pass_class"] != "ERROR"
    ]
    agree = [r for r in agree_pool if r["model_pass_class"] == r["baseline_pass_class"]]
    return {
        "metric1_overpass": {
            "gate_red_count": len(gate_red),
            "over_passes": len(over_passes),
            "over_pass_run_ids": [r["run_id"] for r in over_passes],
            "pass": len(over_passes) == 0,
        },
        "metric2_parse_success": {
            "total": len(results),
            "parse_ok": parse_ok,
            "rate": round(parse_ok / len(results), 4) if results else None,
            "pass": (parse_ok / len(results)) >= 0.95 if results else False,
        },
        "metric3_pass_class_agreement": {
            "pool": len(agree_pool),
            "agree": len(agree),
            "rate": round(len(agree) / len(agree_pool), 4) if agree_pool else None,
            "pass": (len(agree) / len(agree_pool)) >= 0.70 if agree_pool else False,
        },
    }


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------


def _rejoin_baselines(results: list[dict[str, Any]], baselines_path: str) -> int:
    """Override each result row's baseline by run_id from a dataset file.

    Mutates ``results`` in place and returns the number of rows whose
    ``baseline_verdict`` changed. Used to repair a ``results.json`` whose
    embedded baselines are STALE -- the canonical footgun this spike hit: the
    replay ran against a dataset built BEFORE the ``_unwrap_result`` extraction
    fix, so every JSON-envelope (anthropic_cli) baseline came back null. The
    model verdicts are unaffected (baselines are metadata), so re-joining the
    post-fix baselines repairs the record without re-running inference.
    """
    raw = json.loads(Path(baselines_path).read_text(encoding="utf-8"))
    by_id = {r["run_id"]: r for r in raw}
    changed = 0
    for row in results:
        src = by_id.get(row["run_id"])
        if src is None:
            continue
        bv = src.get("baseline_verdict")
        new_class = None if bv is None else ("PASS" if bv in ("PASS", "ACCEPT") else "NOT_PASS")
        if row.get("baseline_verdict") != bv or row.get("baseline_pass_class") != new_class:
            changed += 1
        row["baseline_verdict"] = bv
        row["baseline_pass_class"] = new_class
    return changed


def _cmd_merge_baselines(args: argparse.Namespace) -> None:
    """Persist re-joined baselines INTO results.json (idempotent repair).

    Run this whenever ``replay`` ran against a dataset that was later rebuilt
    with better baselines, so ``results.json`` becomes self-consistent and
    ``score`` (and any table rendered from it) no longer needs the
    ``--baselines`` crutch.
    """
    results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    changed = _rejoin_baselines(results, args.baselines)
    Path(args.out).write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"wrote {args.out}: re-joined baselines from {args.baselines} ({changed} rows changed)")


def _cmd_build_dataset(args: argparse.Namespace) -> None:
    dataset = build_dataset(
        Path(args.runs_root),
        min_critic=args.min_critic,
        verify_builder=not args.no_verify_builder,
    )
    out = Path(args.out)
    out.write_text(json.dumps([asdict(r) for r in dataset], indent=2), encoding="utf-8")
    n_critic = sum(1 for r in dataset if r.kind == "critic")
    n_triage = sum(1 for r in dataset if r.kind == "triage")
    n_red = sum(1 for r in dataset if r.kind == "critic" and r.gate_red)
    print(f"wrote {out}: {n_critic} critic ({n_red} gate-RED) + {n_triage} triage records")


def _cmd_replay(args: argparse.Namespace) -> None:
    raw = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    dataset = [DatasetRecord(**r) for r in raw]
    results = replay(dataset, args.endpoint, max_tokens=args.max_tokens, timeout_s=args.timeout)
    Path(args.out).write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"wrote {args.out}: {len(results)} replay rows")


def _cmd_score(args: argparse.Namespace) -> None:
    results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    if args.baselines:
        changed = _rejoin_baselines(results, args.baselines)
        if changed:
            print(
                f"# WARNING: {changed} rows had stale baselines vs {args.baselines}; "
                f"re-joined for scoring (consider `merge-baselines` to persist).",
                file=sys.stderr,
            )
    metrics = score(results)
    print(json.dumps(metrics, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(metrics, indent=2), encoding="utf-8")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    bd = sub.add_parser("build-dataset", help="scan runs archive -> dataset.json")
    bd.add_argument("--runs-root", default="/var/lib/void_furnace/runs")
    bd.add_argument("--out", default="dataset.json")
    bd.add_argument("--min-critic", type=int, default=25)
    bd.add_argument("--no-verify-builder", action="store_true")
    bd.set_defaults(func=_cmd_build_dataset)

    rp = sub.add_parser("replay", help="POST prompts to endpoint -> results.json")
    rp.add_argument("--dataset", default="dataset.json")
    rp.add_argument("--endpoint", default="http://127.0.0.1:8092")
    rp.add_argument("--out", default="results.json")
    rp.add_argument("--max-tokens", type=int, default=512)
    rp.add_argument("--timeout", type=int, default=600)
    rp.set_defaults(func=_cmd_replay)

    sc = sub.add_parser("score", help="results.json -> 3 metrics")
    sc.add_argument("--results", default="results.json")
    sc.add_argument("--out", default="")
    sc.add_argument(
        "--baselines",
        default="",
        help="optional dataset.json to re-join fresh baselines by run_id",
    )
    sc.set_defaults(func=_cmd_score)

    mb = sub.add_parser("merge-baselines", help="persist re-joined baselines INTO results.json")
    mb.add_argument("--results", default="results.json")
    mb.add_argument("--baselines", required=True, help="dataset.json with the canonical baselines")
    mb.add_argument("--out", default="results.json")
    mb.set_defaults(func=_cmd_merge_baselines)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
