# Factory profiles

What a "factory profile" is, the two the project runs (**robust** vs **local-only**), how the profile is *assembled* from the existing harness inputs (not a new file format), and the load-time drift guard that keeps a manifest's declared identity honest.

## What a factory profile is

A **`FactoryProfile`** is the single, exhaustive, in-memory descriptor of "which factory am I running, and what does it do at every step?" — its steps, per-step roles/models/code, judge panel, provider class, reject/escalation behavior, topology, prompts (by hash), and quality gates.

Before Phase FP that information was latent and scattered: critic topology was *inferred* from the `models.toml` slot shape (`resolve_validator_slots`), the steps→roles→code map lived in the UI module, the lifecycle topology lived in `build_state_graph()`, and version metadata lived in `manifest.json`. There was no single object that answered "which factory, and what does it do?" The profile joins those inputs into one authoritative description.

Key design choice: the profile is **assembled**, not a new on-disk file. `assemble_profile(snapshot)` ([`src/void_furnace/harness/profile.py`](../../src/void_furnace/harness/profile.py)) reads the *existing* declarations — `STEP_PROVENANCE`, `models.toml`, `build_state_graph()`, `manifest.json` — and references them; it never re-authors them. This avoids a risky migration of the whole harness corpus while still delivering one exhaustive descriptor.

## The two factories

The project runs two factories that differ only in their **judge panel** and **provider mix**:

| | **robust** (`harness/v1`) | **local-only** (`harness/v5`, Config B) |
|---|---|---|
| Judge panel | dual-critic — `validator_primary` + `validator_adversarial` (2) | single-critic — unified `validator` (1) |
| Providers | Claude (`anthropic_cli`) primary + DeepSeek (`deepseek`) adversarial | coder-30b (`llamacpp`) for every role |
| Provider class | **paid** (metered API) | **local** ($0 marginal — credential-free llama.cpp) |
| Auth posture | subscription OAuth (`CLAUDE_CODE_OAUTH_TOKEN`) + DeepSeek key | none — fully local runtime |
| Use | the live, proven dev/test bridge (`harness/CURRENT` = v1) | the open-runtime flip target (soak-gated) |

Both factories share the **same state machine, the same reject policy, and the same prompts** — only the judge panel + provider mix differ. That is exactly the distinction the profile abstraction names and guards.

The `#judges` is *not* about reject authority. Both profiles share the same **intended** reject policy: `factory:rejected` set by triage, the validator never terminally rejecting a built PR. That triage-only invariant is enforced by **PR #229** (OPEN at time of writing: it downgrades any model REJECT → NEEDS_FIX for all providers); **until #229 lands the validator can still route a REJECT verdict to `factory:rejected`**. A richer local **multi-judge panel** (a Switchboard-backed adversarial panel of local models) is the deferred Phase 3 direction — not a change to who can reject.

## All six versions

Every `harness/v*/manifest.json` carries a declared `profile` block (`name` + `provider_class` + `judges`). The classification:

| Version | Profile name | Provider class | Judges | Shape |
|---|---|---|---|---|
| `v0` | `claude-solo` | paid | 1 (`validator`) | single-critic all-Claude (the DeepSeek-outage rollback) |
| `v1` | `robust` | paid | 2 (split) | Claude primary + DeepSeek adversarial — **CURRENT** |
| `v2` | `open-noncoder` | paid | 2 (split) | open non-coder roles; Claude coder + DeepSeek adversarial (a paid hybrid) |
| `v3` | `all-ollama` | local | 2 (split) | every role on ollama / ollama_agentic |
| `v4` | `all-llamacpp` | local | 2 (split) | every role on llama.cpp; coder-30b + general-35b (cold-swap) |
| `v5` | `local-only` | local | 1 (`validator`) | coder-30b for every role, single-critic (retires v4's cold-swap) |

A profile `name` is **descriptive, not load-bearing** for the non-CURRENT versions — it is a human handle over the small backing descriptor (`provider_class` + judge panel).

## How the profile is assembled

`assemble_profile(snapshot)` joins the existing inputs:

- **Steps + judge panel** — for each dispatched action in `STEP_PROVENANCE` (`triage` / `implement` / `validate` / `fix-pr` / `auto-merge`), the roles that *actually* run it = the action's `candidate_roles` **∩** the slots present in `snapshot.models`, each resolved to its provider/model. The judge panel *falls out of this join for free*: the `validate` step's candidate roles enumerate all three possible validator slots (`validator` / `validator_primary` / `validator_adversarial`), and a harness declares **either** the unified slot (single-critic) **or** the split pair (dual-critic) — never both — so the intersection yields exactly 1 or 2.
- **Provider class** — `local` iff every role's provider is a credential-free local runtime (`ollama` / `ollama_agentic` / `llamacpp` / `llamacpp_agentic`); otherwise `paid`. The paid/local partition is pinned to `protocol.KNOWN_PROVIDERS` by a drift test, so a newly-registered provider forces an explicit classification.
- **Topology** — the canonical lifecycle edges `(from, to, action)` from `build_state_graph()` (moved factory-side into [`factory_spec.py`](../../src/void_furnace/factory_spec.py) in Phase FP so the assembler reaches it without a factory→UI import).
- **Metadata** — the declared `name` + `provider_class` come from the manifest's `profile` block; `prompt_hashes` from its `fingerprint` block.

The active profile is `current_profile()` = `current().profile` — it re-reads `harness/CURRENT` on every call, so a `harness checkout` changes which profile is live on the next tick without a restart.

## The consistency guard

The manifest *declares* the profile; the loader *assembles* the reality; a guard *asserts they agree*. This pairs the config with a startup safety check (configs drift, docs don't enforce).

`validate_profile(profile, snapshot)` checks the declared block against the assembled reality — a non-empty `name`, `declared provider_class == assembled`, and `declared judges == assembled panel` — accumulating every disagreement into one raise. It is wired into `loader.load()`, so a mis-described harness fails loudly:

- On **inspection** (`harness show <v>`, tests), a drifted manifest raises **`ProfileDriftError`** with the stable, greppable code **`VF_PROFILE_DRIFT`**.
- On the **live tick**, `ProfileDriftError` subclasses `ValueError`, which `current()` already catches to degrade to the **R8 catastrophe fallback** (the known-good all-Claude single-critic) + a warning carrying the code. So a mis-described harness fails **safe**, never crashing the tick or silently running a config that lies about itself.

A manifest with *no* `profile` block (or a shape-wrong non-dict block) is **not** drift — it is simply undeclared (e.g. an autoresearch fork that didn't stamp a block), so the guard skips it.

`harness show <v>` prints the assembled profile alongside the declared block, flagging agreement or `DRIFT`:

```
## profile (assembled)
  name: robust
  provider_class: paid (assembled)
  declared_provider_class: paid (agrees)
  judges (2): validator_primary=anthropic_cli/claude-sonnet-4-6, validator_adversarial=deepseek/deepseek-chat
```

## Where it surfaces

- **Flow page** (operator UI `:8502`) — a headline caption above the deployed-version banner + per-step table: `🏭 Factory profile: <name> — <provider_class> · <N> judge(s) per validate step`, sourced from the assembled profile (tracks a `harness checkout` live).
- **`harness show <v>`** — the `## profile (assembled)` section (above).

## Rollout (descriptive-first)

Phase FP lands the profile **descriptive-first**: Phase 1 (Steps 1–6) assembles the profile + the drift guard + the UI surface as the authoritative *description* — dispatch is unchanged, now cross-checked. Phase 2 (Step 7) flips dispatch (`resolve_validator_slots` / `resolve_assignment`) to read the assembled profile as the *authority*, byte-identical for v1/v5. Phase 3 (deferred) adds the Switchboard-backed local multi-judge panel.

## See also

- [`factory-architecture.md`](factory-architecture.md) — the pipeline the profile describes.
- [`holdout-principle.md`](holdout-principle.md) — the critic-never-sees-coder-artifacts invariant, shared by both profiles.
- [`../master_plan.md`](../master_plan.md) — the authoritative architectural reference.
- `src/void_furnace/harness/profile.py` — `FactoryProfile`, `assemble_profile`, `validate_profile`.
- `src/void_furnace/factory_spec.py` — `STEP_PROVENANCE` + the state-machine data layer the profile assembles from.
- `documentation/open-model-config-spike-results.md` — the Config B (v5 / local-only) decision.
