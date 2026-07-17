# Why void_furnace exists

Settles the question planners and reviewers should be able to answer in one read: what is this project actually betting on, and what's a "good" decision against that bet?

## The straw-man

> Why not just write a really big prompt and ask Claude to build a calculator?

If the goal is a calculator, the straw-man wins. One model in one context window can build a Decimal-precision calculator library + CLI + Streamlit UI in a single pass, and the operator can read the diff in five minutes.

void_furnace is not for that goal.

## What the goal actually is

The calculator (`void_furnace_calc`) is a **benchmark scaffold**, not the product.

The product is **the loop**: a substrate that takes "make the next iteration better than the last" as a measurable claim and runs *unattended* against it. The bet is that compounding small, reviewable, governance-constrained iterations against a fixed mission produces something a one-shot prompt cannot — not because the model is smarter on iteration N, but because the *machinery* around the model accumulates structure (retros, governance edits, harness versions, judge panels) that the model alone cannot.

Two consequences:

1. **Artifact quality matters only as a thesis test.** A good Phase 1.8 PR is one that proves the factory can ship cleanly under load, not one that ships a clever calculator feature. A weak retrospective is one that doesn't change anything about the next iteration, even if it produces beautiful prose.

2. **Meta-improvements compound; artifact polish does not.** A harness version that lets two models adversarially critique each other (Phase M) is worth more than a hand-tuned prompt that produces one better PR, because the harness applies to every future iteration and every future target.

## What a one-shot prompt cannot give you

Five things the factory has that a 2000-token "build me a calculator" prompt does not. None of these are calculator-specific.

### 1. A closed feedback loop

V2 wires retros → governance-edit PRs → reseeded next iteration. Quality is measurable across iterations (5 gates + HI checks + `iteration_aggregates`), and the governance docs the factory builds toward (`MISSION.md` / `FACTORY_RULES.md` / target `CLAUDE.md`) are themselves edited by what previous iterations got wrong. A prompt produces one output; void_furnace produces a series whose quality is *measured and acted on* across time.

### 2. Adversarial structure

The holdout principle (`src/void_furnace/holdout.py`) makes it structurally impossible for coder narration to influence the critic's verdict — enforced by function signature, AST-checked in CI. Phase M's default critic mode adds a second adversarial axis: Claude and DeepSeek both judge, disagreement is surfaced. Neither property can be faked inside one model's context.

See: [`holdout-principle.md`](holdout-principle.md), [`../plans/v2-phase-m-multi-model.md`](../archive/plans/v2-phase-m-multi-model.md).

### 3. Bounded autonomy on real substrate

systemd timer, real PRs, real CI gates, real merge conflicts, real cost ledger, real failure modes that only surface in production seams. The four V1 substrate-only bugs (subprocess envelope, `claude -p` permissions, `deploy.sh` git auth, `Type=oneshot` SIGKILL) were invisible to 176 unit tests + 4-pass code review and surfaced only against the live substrate. Operator wakes up to PRs, not to "here's a tarball, now wire it up."

See: [`substrate.md`](substrate.md), [`../../.claude/rules/substrate-testing.md`](../../.claude/rules/substrate-testing.md).

### 4. An audit trail that survives the session

`runs/<ulid>/` transcripts, `cost_ledger.jsonl`, `iterations.jsonl`, postmortems, harness/vN versioning. "Why did iter-4 fail" is answerable in six months. A prompt transcript is not.

See: [`monitoring.md`](monitoring.md).

### 5. A meta-improvement substrate

The factory machinery can improve itself. Phase M's harness versioning lets us A/B different orchestration shapes against frozen benchmark suites; retros propose governance edits via auto-PRs; judge panels (V2 Phase 3) close the loop on the factory's own decisions. The artifact-vs-machinery split is the whole point — `void_furnace_calc` is incidental scaffolding for testing whether the *factory* compounds improvements.

See: [`../archive/v2-self-improving-factory.md`](../archive/v2-self-improving-factory.md), [`../plans/v2-phase-m-multi-model.md`](../archive/plans/v2-phase-m-multi-model.md).

## What this means when planning

Use these as scoping questions on every plan, every step, every gate:

- **Does this work compound, or does it polish?** A new prompt or a one-time governance edit polishes. A new gate, a new judge, a new harness version, a new benchmark seed compounds.
- **Is the artifact change a side effect of a thesis test, or the goal?** "The calculator should now support hex inputs" is polish. "Iter-5 should demonstrate that the factory handles a feature requiring three-file coordination without escalation" is a thesis test.
- **Would a one-shot prompt have produced this artifact?** If yes, do not count it as evidence the factory is working. The interesting evidence is artifacts a one-shot prompt could *not* have produced: cumulative refinements from retros; cross-iteration consistency; recovery from a class of bug that surfaced in iter-N-1.
- **Is operator attention being asked for?** Every operator-time gate trades against the autonomy thesis. Justify it or remove it.

## The failure mode to watch for

If after N iterations the calculator that comes out is no better than what a 2000-token prompt's first draft would have produced, **the project has failed at its thesis**. The benchmark suite shipped in Phase M (M7/M8: 5 frozen seed-issue suites scored by a judge) exists to measure exactly this: harness vN vs. harness v(N-1) on identical seeds, scored independently.

Two ways the failure could be real but invisible without the benchmark:

- **Survivorship bias.** Only iterations that produced "interesting" artifacts get cited in retros. Boring iterations get forgotten. The harness looks good in narrative but its quality distribution may not be improving.
- **Sunk-cost machinery.** A complex harness with many gates can produce no-worse output than a simple harness with one gate, while costing 10x the engineering investment. If we cannot show the gates are doing work, the gates are scenery.

Both are reasons the benchmark suite is the thesis-test of record, not any one iteration's retrospective.

## See also

- [`../master_plan.md` § What this is](../master_plan.md) — V1 substrate thesis (a clean, auditable, safety-property-preserving harness around Claude Code subprocesses).
- [`../archive/v2-self-improving-factory.md` § Thesis](../archive/v2-self-improving-factory.md) — V2 spine (closes the loop from retro to governance to reseed).
- [`holdout-principle.md`](holdout-principle.md) — the structural property that makes adversarial review credible.
- [`target-separation.md`](target-separation.md) — why the target is a separate repo (the benchmark/scaffold/product distinction at the repo level).
- [`../plans/v2-phase-m-multi-model.md`](../archive/plans/v2-phase-m-multi-model.md) — harness versioning + frozen benchmark suites (the thesis-test of record).
