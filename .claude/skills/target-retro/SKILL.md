---
name: target-retro
description: After a void_furnace iteration on a target product, check whether the produced code meets MISSION.md intent, walk the user through what was built to collect unstructured feedback, then write a dated retrospective markdown to C:\Users\abero\dev\void_furnace\documentation\retrospectives\ with target governance edits and improvement notes for void_furnace itself. Print a short screen summary citing the saved path. Use after a build phase or PR merge, not on a fresh scaffold.
user-invocable: true
---

# Target Retro

Every iteration the factory ships, the gap between MISSION intent and produced code can widen — Hard Invariants get half-tested, conventions drift, the Critic accepts PRs that technically pass gates but miss the spirit. This skill catches that gap by reviewing the just-produced output with the operator, then routes findings to two places: the target's three-doc constitution, and void_furnace's own machinery for the next iteration.

## When to use

Run this after void_furnace ships something against a target — merged PR, closed issue, completed phase. Not for fresh scaffolds (see Phase 1 — if the target has no implementation yet, stop and tell the operator).

## Inputs

Target repo path. If not given, ask once.

## Phase 1 — Intent check

Read in order, no shortcuts: `MISSION.md`, `FACTORY_RULES.md`, `CLAUDE.md`, `src/<pkg>/`, `tests/`, `scripts/`. Then classify each Hard Invariant:

- **Met** — implementation exists, test exists, test asserts the invariant.
- **Partial** — some coverage but a named gap.
- **Missing** — no implementation OR no test.
- **Intent gap** — code exists and tests pass, but doesn't match what MISSION meant.

Every HI row's Status MUST be exactly one of those four strings — `Met`, `Partial`, `Missing`, or `Intent gap`. No other word (`Done`, `OK`, `Pass`, `Fail`, `n/a`, etc.) is permitted in the Status column; an HI with no implementation yet is `Missing`, never `n/a`.

Return a compact table: `HI | Status | Note`. Note is **one line max** — file pointers only when the gap isn't obvious from the HI text. If every HI is Missing, stop — this is a scaffold.

## Phase 2 — Hands-on

Write the operator a 2–3 sentence summary of what shipped, then **launch or set up the produced artifact** so they react to it directly, not to a file listing. Pick by artifact type:

- **UI** — start the app in the background (`uv run streamlit run ...` for Streamlit, equivalent for other frameworks), capture and print the URL, then list a 4–8 step test matrix exercising each HI (happy + error paths).
- **CLI** — list 4–8 concrete `uv run python -m <pkg> ...` invocations the operator can paste; expected output next to each.
- **Library only** — 4–8 example REPL calls (import, call, expected result/error).

After they've used it, ask the three open questions:
- Anything missing you expected?
- Anything that feels off?
- Anything not to taste?

If the operator front-loads dense feedback, skip the questions and confirm what you heard. Don't pad.

## Phase 3 — Synthesize into two buckets

Combine Phase 1 findings + Phase 2 feedback into:

**TARGET edits** — changes to the target's MISSION.md / FACTORY_RULES.md / CLAUDE.md. Label each edit one of two kinds so stakes are clear:

- **[SHARPENING]** — same intent, more testable wording. Prevents the same drift next iteration without changing the product. Safe to apply mid-build.
- **[INTENT UPDATE]** — operator changed their mind after seeing real output (new requirement, scope shift, UX direction change). Significant — typically invalidates work in flight and forces replanning. Must explicitly call out which merged PRs, open PRs, or open issues are invalidated.

Use `REPLACE` / `APPEND` markers. Skip a doc if nothing warrants change.

**FACTORY notes** — observations for void_furnace itself: Planner prompts that produced vague code, Critic checks that missed something, gate commands that let drift through, seed-issue patterns that recur. Frame as actionable bullets, not abstract advice. The operator will decide where these land (planner prompt, critic rules, plan.md item, seed issue).

Rules:
- Don't invent feedback the operator didn't give or you didn't observe.
- Don't propose changes that contradict the three-doc constitution principle (target governance docs stay operator-controlled — the skill never edits MISSION.md / FACTORY_RULES.md / CLAUDE.md in the target).
- The skill writes exactly one file: the retrospective markdown under `C:\Users\abero\dev\void_furnace\documentation\retrospectives\`. No edits to any target file.

## Phase 4 — Output

Write a markdown retrospective to disk, then print a short screen summary citing the saved path.

**Path:** `C:\Users\abero\dev\void_furnace\documentation\retrospectives\<YYYY-MM-DD>-<target>.md`. Use today's date and the target's repo directory name. Create the parent directory if missing. If a file already exists for the same date+target, append `-<HHMM>` so prior retros aren't overwritten.

**File contents:**

```text
# Target Retro — <target> — <YYYY-MM-DD>

## Context
- Target: <repo name + absolute path>
- Iteration: <PRs merged / issues retroed at this point>

## Intent check
[the Phase 1 table — HI | Status | Note]

## Hands-on
[2–3 sentence summary of what was launched/run; bulleted list of operator feedback paraphrased or quoted]

## Target edits
[labeled REPLACE / APPEND blocks for the three target docs. Each prefixed
 [SHARPENING] or [INTENT UPDATE], with rationale. [INTENT UPDATE] edits
 list invalidated PRs / issues / files.]

## Factory notes
[bullet list of actionable observations with file pointers]

## Sequencing
[1–2 sentences on what order to apply edits, what to pause in flight]
```

**Screen summary** (5–8 lines): saved path, HI counts (Met / Partial / Missing / Intent-gap), TARGET edit counts broken down by label (e.g. "2 INTENT UPDATE, 2 SHARPENING"), FACTORY note count, one-line headline of the highest-stakes finding. Do not re-print the file's contents.

**Convention:** List all retro'd PRs in `## Context` as `PR #<N>` (used by the operator UI's ripe-for-retro detection).

## Quality bar before replying

- The retrospective file exists at the cited path, has all six sections, and the path appears in the screen summary.
- Every TARGET edit is labeled `[SHARPENING]` or `[INTENT UPDATE]` and cites an HI or specific operator concern as its source.
- Every `[INTENT UPDATE]` edit names the merged PRs / open PRs / open issues / files it invalidates.
- Every FACTORY note ties to evidence (a file, a behavior, a quote) — no abstract advice.
- No target file written. Only the retrospective markdown is created.
- Screen summary fits in one screen and does not duplicate the file's contents.
