# Phase F — Issue-state lookup audit (F1)

> **Scope of this audit.** Static reasoning audit over the factory's label
> logic + the UI Flow service — **not** a live-data audit. This build ran in a
> Windows worktree with no access to the live WSL2 substrate (`state.db`,
> `gh`, the running factory), so every claim below is derived from the source,
> not from observed production state. A live confirmation belongs to the F6
> operator UAT (`/vf-check-ui` against `:8502`).
>
> **Operator decision (2026-05-30).** F1 stays read-side. Any *genuine new*
> factory-side labeling bug found here is filed as its **own** GitHub issue —
> it is **not** fixed inline, and `src/void_furnace/` is **untouched** by F1.

## What F1 changed

UI-side only:

- `_gh.py`: new `GhRunner.get_pr_labels_for_issue(repo, issue_number)` — resolves
  the linked PR (via the coder's `**PR:** #n` comment) and returns its **raw**
  labels (no factory:* filtering at the gh layer).
- `flow_state.py`: `IssueStage` gains `effective_state` / `effective_group` /
  `conflicted`; `collect_issue_stages` reconciles the issue label + linked-PR
  label + active lock into the effective state via `_reconcile_effective_state`.
- `app.py`: the list-view "Stage"/"Group" columns now route through
  `effective_state` / `effective_group` (the detail view still uses the
  issue-level `stage_label` / `group`).

The factory's label logic is **unchanged**.

## Lifecycle states and how reconciliation now surfaces them

| State (bare) | Label owner during this state | Before F1 (issue-labels-only) | After F1 (reconciled) |
|---|---|---|---|
| `triaging` | issue | correct | correct (no PR fetch — bounded policy) |
| `accepted` | issue | correct | correct (no PR fetch) |
| `in-progress` | issue, *briefly* | correct while held | correct; coexists-with-PR so PR labels join if present |
| `needs-review` | **PR** (issue bare) | **mis-classified UNLABELED** | **recovered → `needs-review` / IN_FLIGHT** |
| `needs-fix` | **PR** (issue bare) | **mis-classified UNLABELED** | **recovered → `needs-fix` / NEEDS_RETRY** |
| `approved` | **PR** (issue bare) | **mis-classified UNLABELED** | **recovered → `approved` / TERMINAL_OK** |
| `rejected` | issue (terminal close) | correct | correct (no PR fetch — terminal) |
| `needs-human` | issue or PR (escalation) | correct if on issue | correct; escalation overrides everything |
| `paused` | issue or PR (escalation) | correct if on issue | correct; escalation overrides |
| `merged` / closed | n/a (issue closed) | n/a (open-issue view) | n/a — closed issues live in the "Recently completed" view (#127) |
| `unknown` (no label, no PR label, no lock) | — | UNLABELED | `unknown` / UNLABELED sentinel (explicit) |

The **review→approve→merge span** (`needs-review` / `needs-fix` / `approved`)
is exactly the set of states that were mis-classified as `UNLABELED` before
F1. This is the operator's reported "the Flow dataframe doesn't reflect status"
bug, and it is the primary thing the reconciliation recovers.

## Known / deliberate factory behavior this reconciles (NOT a bug)

The factory **deliberately**:

1. Stamps `needs-review` / `needs-fix` / `approved` on the **PR**, not the
   issue (the picker scans PR labels for `validate` / `fix-pr` / `auto-merge` —
   `orchestrator._pick_next_action`). The PR is the natural carrier of
   review-stage state.
2. **Removes `factory:in-progress` from the issue** when the coder opens the PR
   (`coder.py:1032`).

The combination means the issue carries no `factory:*` label for the whole
review span. This is by design (operator decision: the labels-on-PR design is
deliberate and untouched). F1's PR-label join is the correct read-side
reconciliation of this deliberate behavior — it makes the *view* agree with
the *picker*, which already reads PR labels.

## Reconciliation precedence (implemented in `_reconcile_effective_state`)

1. **Escalation override** — `needs-human` (then `paused`) on EITHER the issue
   or the PR wins; this is a defined precedence, never flagged `conflicted`.
2. **Most-advanced wins** among present non-escalation labels by advancement
   rank (`triaging` 0 < `accepted` 1 < `in-progress` 2 < `needs-review` 3 <
   `needs-fix` 4 < `approved` 5 < `rejected` 6). `needs-fix` ranks above
   `needs-review` because the PR has been validated once.
3. **Active-lock fallback** — when neither label is present but a role lock is
   held: `coder → in-progress`, `validator → needs-review`, `triage →
   triaging`. Covers the transient label-remove-then-add gap.
4. **Unknown** — no label anywhere and no lock → `unknown` / `UNLABELED`.

`conflicted=True` iff the issue and PR both carry a factory:* label, they map
to different bare states, neither is an escalation state, **and the issue's bare
state is not `in-progress`**. The `in-progress` exclusion matters: issue=`in-progress`
+ PR=`<review-span>` is the NORMAL coder handoff (the coder opens the PR and stamps
the review-span state on it, then strips `factory:in-progress` off the issue only
afterward), so the two briefly coexist — that is the single legitimate both-present
combo, not an inconsistency. Without the exclusion the ⚠ marker would cry wolf on
every healthy issue passing through review. ANY OTHER issue label coexisting with a
differing PR label (e.g. issue=`accepted` while PR=`needs-review`) IS genuinely
inconsistent and is **surfaced** (a ⚠ marker on the Stage cell), never silently
resolved beyond picking the most-advanced state for placement.

## Bounded PR-label fetch policy

To keep the per-render `gh` fanout bounded on the 15s autorefresh,
`collect_issue_stages` fetches a linked PR's labels **only** when the issue is
either UNLABELED (the primary gap) or in a state that coexists with a PR and
could be stale-vs-PR (`in-progress` / `needs-review` / `needs-fix` /
`approved`). `triaging` / `accepted` (no PR yet), `rejected` (terminal), and
`needs-human` / `paused` (escalation — issue label authoritative) skip the
fetch. This bounds the extra `gh` calls to roughly the issues actually in the
review span.

## Known-low / accepted limitations (NOT fixed in F1)

These are accepted as-is for F1 (read-side reconciliation only). Each is bounded
and self-healing or scale-acceptable; none blocks the review-span gap fix.

- **Stale-lock fallback.** `_read_locks` does not filter expired locks (it
  returns every row in `per_target_lock` regardless of `expires_at`). So the
  tier-3 active-lock fallback could surface e.g. `in-progress` for an abandoned
  issue until the factory's recovery sweep cleans the stale lock. This
  self-heals: labels always win over the lock (the fallback fires only when
  NEITHER the issue nor the PR carries a factory:* label), so the stale-lock
  window is the narrow no-label-anywhere case only. Filtering expired locks at
  read time is a candidate hardening, deliberately out of F1 scope.

- **Per-render `gh` fanout.** The bounded PR-label fetch issues up to 2 `gh`
  subprocess spawns per review-span issue on every 5–15s autorefresh,
  **uncached** (`flow_state` is a service and cannot import streamlit — the
  no-streamlit-in-services guard means `@st.cache_data` is unavailable here). The
  bounded-fetch policy already caps this to roughly the issues actually in the
  review span (UNLABELED + the four PR-coexisting states), so it is acceptable at
  the current single-target scale. A short-TTL service-level cache (plain
  time-keyed dict, no streamlit dependency) is a candidate follow-up if target
  count or autorefresh frequency grows.

## FILE AS ISSUE: detail-view override expander ignores effective_state

> **`FILE AS ISSUE:`** — the orchestrator opens the GitHub issue from this note;
> F1 does **not** fix it inline (operator decision: F1 stays read-side; genuine
> UX/factory gaps are filed as their own issue).

**Gap.** The Flow **list** view (the dataframe) now routes its Stage/Group
columns through `effective_state` / `effective_group`, so a review-span issue
(issue bare, PR labeled `needs-review` / `needs-fix` / `approved`) correctly
shows its true stage. But the per-issue **detail** view's "Operator overrides"
expander (`src/void_furnace_ui/app.py`, `_render_operator_overrides`, ~L278)
still keys action-availability off `stage.stage_label` — the **issue-level**
label — which is empty for the entire review→merge span (the exact gap F1 fixes
on the list side):

```python
current_label = (stage.stage_label or "").strip()
if (not current_label) or current_label in terminal:
    st.markdown("_Issue is already escalated / approved / closed — no override actions available._")
    return
```

**Symptom.** F1 shows a review-span issue as `needs-review` in the dataframe,
but if the operator clicks in to escalate it, the override expander reports "no
override actions available" because `stage_label` is empty — the list and detail
surfaces **disagree** for exactly the review-span issues F1 surfaces. This is a
pre-existing limitation that F1 **amplifies** (before F1 those issues read
UNLABELED in the list too, so the surfaces agreed by both being wrong).

**Suggested fix (for the filed issue, not F1).** The detail-view override
expander should also consider `effective_state` (and pass the appropriate
current label to `operator_actions.escalate_issue`, which still needs the real
label the escalate transition applies from). Until then the list→detail surfaces
will disagree for review-span issues.

## Conclusion — no NEW factory-side *labeling* bug found

The PR-label split (states `needs-review` / `needs-fix` / `approved` living on
the PR while the issue is bare) is the **known, deliberate, now-reconciled**
gap — not a new defect. After reconciliation, no lifecycle state remains
genuinely unreachable or stuck: the recovery sweep (`recovery.py`) self-heals
true mid-transition gaps (stale `in-progress → accepted`; ceiling/budget →
`needs-human`), and the `unknown` sentinel makes any residual "no label, no PR
label, no lock" issue explicit rather than mis-bucketing it.

The one **UX** gap F1 surfaces — the detail-view override expander still keying
off the issue-level `stage_label` — is captured in the `FILE AS ISSUE:` entry
above (a read-side UI inconsistency, not a factory labeling bug). If the F6
live-substrate UAT observes an issue that reconciliation still leaves at
`unknown` while the factory is demonstrably working it (e.g. a held lock the UI
can't see, or a PR-ref comment the coder failed to post), that would be a genuine
factory-side finding to file then — it is out of reach of this static audit.
