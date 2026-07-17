# Sonnet-Window Fixes Plan — void_furnace

**Status:** DONE — all 6 steps shipped + pushed (origin/master `2d94401`, 2026-06-17); 2198 tests pass
**Created:** 2026-06-17
**Owner:** operator + Opus session
**Source:** the needs-fix items found by [`sonnet-window-revisit-plan.md`](sonnet-window-revisit-plan.md) (the 2026-06-17 Opus re-review of the Sonnet-contamination-window commits)

## Why this exists

The Sonnet-window re-review (`sonnet-window-revisit-plan.md`) re-reviewed every commit
landed while the main-loop model was silently downgraded Opus→Sonnet (Jun 4–17). It found
**8 needs-fix items, 0 reverts**. This plan builds the **6 functional/cleanup items** that
are clearly code-build work. Two of the 8 are deliberately **excluded** (tracked in the
revisit report, not here):

- **#2 VL UI-judge (39a01c2)** — a design decision (rework image delivery as a real
  `image` content block, vs disable the judge), not a mechanical fix. Author its own plan
  once the design is chosen.
- **#7 v3 selection doc (2b8d185)** — a doc-only caveat edit to the Step-11 selection
  writeup; no code. Fold into a docs pass.

## Context for a fresh builder

- **void_furnace is the factory** (private). It transforms GitHub issues into PRs on a
  separate target repo via a Planner→Coder→Critic pipeline. These fixes are all in the
  **factory machinery**, not the target product.
- **None of these 6 are in the live production path.** `harness/CURRENT` = `v1` (OAuth);
  the live loop resolves every role byte-identically to hardcoded `_*_ASSIGNMENT`
  constants. The defects live in the not-yet-flipped open-model machinery (`v3`/`v4`
  configs, llamacpp/ollama agentic adapters, the factory judges) and operator-launcher
  tooling. So there is **no production urgency** — but two items gate a future flip (see
  below).
- **Flip gate:** Step 2 (the `harness checkout v0` rollback) must be fixed before anyone
  relies on `harness checkout v0`/`v3`. (The other flip-blocker — re-benchmark the v3
  coder on the diff metric — is excluded item #7's sibling and lives in the revisit
  report; it is a re-benchmark task, not a code fix.)
- **Holdout principle (load-bearing):** the critic/judge organs never see coder artifacts,
  enforced by function signature + a unit test. Step 4 (governance judge) must preserve
  this — do not pass coder transcripts/prompts into any judge.
- **Glossary (project labels used below):** *M5* = the model-routing wiring step (role
  workflows resolve their model from `harness.current()` via `resolve_assignment`). *R8
  fallback / R8 catastrophe* = the safety contract where role resolution degrades to the
  hardcoded `_*_ASSIGNMENT` constants when the harness config is missing/unreadable/CURRENT=v1.
  *v0/v1/v3/v4* = harness config versions under `harness/` (`CURRENT` = `v1`, the live OAuth
  config; `v0` = the all-Claude single-critic rollback; `v3`/`v4` = open-model configs).
- **Secrets rule:** never dump bytes of `/etc/void_furnace/secrets.env`; in-place root
  edits only, no stdout round-trip (`.claude/rules/secrets-handling.md`). Relevant to
  Step 6.

## Build/test commands

```powershell
uv sync --extra ui --extra playwright   # deps (both extras needed for the mypy src gate)
uv run pytest -q                        # full suite (baseline ~2188 pass on Linux/CI)
uv run ruff check .                     # lint
uv run ruff format --check .            # format
uv run mypy src                         # type check
```

> Two coder-integration tests fail on the Windows dev box (real subprocess spawn) but pass
> on Linux CI — not a regression. Verify "suite green" against CI, not the local Windows
> run. (See memory `reference_windows_coder_integration_tests_spurious_fail`.)

## Build steps

### Step 1: llamacpp recovered tool-calls carry `type:"function"`

- **Problem:** In the llamacpp agentic coder adapter, tool calls recovered from narrated
  text (the flaky-7B-parser fallback path) are re-injected into the assistant message with
  only an `id` backfilled, never the OpenAI-required `tool_calls[].type:"function"` field.
  Structured calls from llama-server already carry `type`; recovered ones don't — so on the
  next turn the assistant message is re-sent to llama-server's strict OpenAI
  `/v1/chat/completions` parser missing a required field, which can 400 the turn. This is
  the primary (not edge) path precisely because recovery only fires when the parser is
  flaky. Invisible to the test suite because every test mocks the transport.
- **Type:** code
- **Issue:** #219
- **Files:** `src/void_furnace/models/llamacpp_agentic.py` (the tool-call normalization
  loop, ~lines 479–487, where `tc_dict["id"]` is set), `tests/test_models/test_llamacpp_agentic.py`
- **Done when:** the normalization loop sets `tc_dict["type"] = "function"` alongside the
  `id` backfill; a new test asserts that a recovered-from-text tool call, after
  re-injection into the assistant message, has `type == "function"` (and keeps its
  `tool_call_id` linkage); full suite green; ruff/format/mypy clean.
- **Flags:** --reviewers code
- **Status:** DONE (2026-06-17)

### Step 2: honor the unified `validator` slot so `harness checkout v0` rollback works (flip-blocker)

- **Problem:** The M5 model-routing wiring left the documented `harness checkout v0`
  rollback silently broken. v0/models.toml uses the **unified `validator` slot**, but the
  validator workflow resolves only the **split** slots `validator_primary` /
  `validator_adversarial` (`validator.py` ~1063–1068). With v0 checked out, both
  `resolve_assignment` calls miss and fall back to the hardcoded `deepseek` constant — so
  the adversarial critic still dispatches to DeepSeek. v0 is documented in two places as
  the all-Claude / DeepSeek-outage escape hatch (the `MissingProviderCredential` message
  at `models/config.py:122` and `documentation/runbook.md:419-422`). In the literal outage
  case (DEEPSEEK_API_KEY still set), the escape hatch fails to escape. **Second defect
  (fail-safe):** `resolve_assignment`→`current()` does not catch `ConfigValidationError`
  (it subclasses `ModelsConfigError(RuntimeError)`, not `ValueError`, so `loader.py:446`'s
  `except (FileNotFoundError, ValueError)` misses it) — a malformed/hand-edited checked-out
  models.toml crashes the tick instead of degrading to the R8 fallback snapshot.
- **Type:** code
- **Issue:** #220
- **Files:** `src/void_furnace/workflows/validator.py`, `src/void_furnace/harness/loader.py`,
  `src/void_furnace/models/config.py`, `harness/v0/models.toml` (read-only reference),
  `documentation/runbook.md` (read-only reference), `tests/` (validator + harness loader tests)
- **Done when:** (a) when the checked-out snapshot supplies a unified `validator` slot (and
  no split slots), the validator workflow runs in single-critic mode driven by that slot —
  i.e. `harness checkout v0` produces an all-Claude validator with **no DeepSeek dispatch**
  even when DEEPSEEK_API_KEY is set — proven by a new test; (b) a malformed checked-out
  models.toml resolves to the R8 fallback (no tick crash), proven by a test that widens
  `current()`'s except to catch `ConfigValidationError`/`ModelsConfigError`; (c) the live
  `v1`/CURRENT path remains byte-identical (existing v1-identity tests still pass);
  holdout invariant untouched; full suite green; ruff/format/mypy clean. If single-critic
  routing proves out of scope, the acceptable alternative is to reconcile v0 + the runbook
  + the `MissingProviderCredential` message to the split-only contract — but the default is
  to fix the consumer so the documented rollback works.
- **Flags:** --reviewers code
- **Status:** DONE (2026-06-17)

### Step 3: stop the iteration-report validator section reading a non-existent table

- **Problem:** `iteration_report._get_validator_verdict_snippets` runs
  `SELECT … FROM validator_verdicts`, but no such table exists — `state.py` defines only
  `triage_verdicts`, `ui_verdicts`, `governance_verdicts`. Validator verdicts in this
  codebase are parsed from PR-comment markers (`judges/context.py:140` `_validator_verdicts`),
  never persisted to SQLite. So the query always raises `OperationalError` (swallowed →
  `[]`), and the report's "Validator verdicts" section is **permanently empty in
  production**. No test catches it (render tests inject a pre-built list; the assemble
  happy-path test never asserts the section is populated).
- **Type:** code
- **Issue:** #221
- **Files:** `src/void_furnace/iteration_report.py`, `tests/test_iteration_report.py`,
  and the README/wiki line that advertises validator-verdict snippets (update or remove the
  claim to match)
- **Done when:** the validator-verdict section is **either** populated from the real source
  (PR-comment validator markers, via the existing `_validator_verdicts` path) — preferred
  if cheap, with a test asserting non-empty output given seeded markers — **or** the field
  + section are removed and the docs claim updated; no silently-empty section remains;
  full suite green; ruff/format/mypy clean.
- **Flags:** --reviewers code
- **Status:** DONE (2026-06-17) — removed (assemble is DB-only; wiring the PR-comment source = scope creep)

### Step 4: restore the llamacpp credential-free regression test

- **Problem:** The Step-6 cleanup commit deleted `test_invoke_does_not_read_any_api_key_env`
  from `tests/test_models/test_llamacpp.py` under a "test hygiene" label. That test was the
  credential-free regression guard — it set all four API-key env vars and asserted the
  llamacpp adapter ignores them. The retained `test_invoke_sends_no_authorization_header`
  does **not** set those env vars, so it would not catch a regression where the adapter
  starts reading `ANTHROPIC_API_KEY`. Phase OSS's entire premise is zero-paid-API, so this
  guard is load-bearing, not hygiene.
- **Type:** code
- **Issue:** #222
- **Files:** `tests/test_models/test_llamacpp.py`
- **Done when:** a test sets `ANTHROPIC_API_KEY` (+ the other three API-key env vars) and
  asserts the llamacpp adapter's `invoke` neither reads them nor emits an auth header /
  credentialed request; full suite green; ruff/format clean.
- **Flags:** --reviewers code
- **Status:** DONE (2026-06-17)

### Step 5: governance judge sources the protected-files list from `policy` (one source of truth)

- **Problem:** The governance-compliance judge prompt hardcodes the protected-files list
  (`MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`, `scripts/ui-smoke.sh`, `.github/`) in its
  markdown prompt instead of sourcing it from `policy.PROTECTED_FILES` /
  `policy.PROTECTED_PREFIXES` (`policy.py:59-67`). It matches today but will drift silently
  when the allowlist changes, and no test asserts parity — exactly the "one source of truth
  for data-shape constants" failure mode.
- **Type:** code
- **Issue:** #223
- **Files:** `src/void_furnace/judges/governance_compliance.py`, the governance-judge prompt
  file it reads (`_CONFIG_NAME = "governance_compliance.md"`, `governance_compliance.py:59` —
  resolved via the judge's config-loading path), `src/void_furnace/policy.py` (read-only
  reference), `tests/` (governance judge + holdout tests)
- **Done when:** **either** the prompt's protected-files list is injected from
  `policy.PROTECTED_FILES`/`PROTECTED_PREFIXES` at build time (a test asserts the rendered
  prompt contains exactly the policy list) **or** a parity test fails when the prompt list
  and the policy constants diverge; the holdout invariant is preserved (the judge still
  receives no coder artifacts — existing holdout test still passes); full suite green;
  ruff/format/mypy clean.
- **Flags:** --reviewers code
- **Status:** DONE (2026-06-17) — chose inject (sentinel tokens from policy)

### Step 6: harden the OSS-soak launcher buttons (unguarded JSON parse + missing backup)

- **Problem:** Two operator-launcher bugs shipped with the Phase OSS Step 13 soak buttons.
  (1) `oss-soak-4-cost-rows` (in `operator-launcher/catalog.yaml`, ~line 913) does
  `map(json.loads, filter(None, …))` with **no per-line try/except** — a single torn/
  malformed JSONL line crashes it (exit 1 + traceback) even though the production reader
  (`cost.py:185-189`) and the later sibling button guard exactly this. (2)
  `oss-soak-1-oauth-restore` restores OAuth from `/etc/void_furnace/secrets.env.preSoak`,
  but **no launcher entry creates that backup** — the restore is a dangling reference while
  the destructive `oss-soak-2-oauth-unset` half is fully packaged with `confirm: true`.
- **Type:** code
- **Issue:** #224
- **Files:** `operator-launcher/catalog.yaml`, `tests/test_void_furnace_launcher/` (catalog
  validation tests)
- **Done when:** (1) `oss-soak-4-cost-rows`'s inline parse skips torn lines via a per-line
  try/except (no crash on a malformed line); (2) a new `oss-soak-0` backup entry creates
  `/etc/void_furnace/secrets.env.preSoak` at mode 0600 via the secrets-safe pattern
  (`wsl -u root` + `systemd-run`/in-place `install`/`cp` as root, **no stdout round-trip**
  per `.claude/rules/secrets-handling.md`), and the `oss-soak-1-oauth-restore` description
  cross-references it; `catalog.yaml` parses as valid YAML; launcher catalog tests pass;
  ruff/format clean.
- **Flags:** --reviewers code
- **Status:** DONE (2026-06-17) — torn-line guard via brace-completeness filter (per-line try/except is unworkable in the nested YAML→PS→bash→python one-liner); oss-soak-0 uses `install -m 0600`

## Out of scope (tracked elsewhere)

- VL UI-judge image-delivery rework (revisit-report needs-fix #2) — design decision, own plan.
- v3 selection doc caveats (revisit-report needs-fix #7) — doc-only, fold into a docs pass.
- Re-benchmark the v3 coder on the diff metric — a benchmark run, not a code fix; the other
  half of the flip gate. Do before any `harness checkout v3`.
