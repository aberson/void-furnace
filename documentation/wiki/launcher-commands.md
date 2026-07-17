# Launcher commands

Plain-language reference for every operator-launcher button, grouped by category.
The launcher shows each explanation as a hover tooltip on the **ⓘ** icon between a
command's title and its command text.

> **Format is parsed by the launcher.** Each bullet must read
> `` - **<Title>** (`<id>`) — <plain-language explanation> ``. The launcher keys
> off the `` `<id>` `` and shows the text after the em-dash. Keep this file in
> sync with `operator-launcher/catalog.yaml`; the `/vf-launcher-organize` skill
> refreshes it.

## Autoresearch

- **Run autoresearch propose** (`autoresearch-propose`) — Kicks off one autoresearch cycle: the factory drafts a candidate tweak to its own prompts, benchmarks it, and parks the result for your review.
- **Approve autoresearch proposal** (`autoresearch-approve`) — Approves a parked (deferred) proposal by its ID and promotes it, creating a new harness version and pointing the factory at it.
- **Reject autoresearch proposal** (`autoresearch-reject`) — Rejects a parked proposal by its ID, recording the reason you give.
- **Pause autoresearch** (`autoresearch-pause`) — Pauses autoresearch: new propose cycles are refused until you resume.
- **Resume autoresearch** (`autoresearch-resume`) — Resumes autoresearch after a pause (also clears a stuck lock).
- **Autoresearch status** (`autoresearch-status`) — Shows whether autoresearch is paused, today's spend versus the $5/day cap, and how many proposals are waiting for you.

## Cleanup & reset

- **Reset target — preview** (`substrate-reset-target-dry`) — Previews a target reset: shows which issues would close and which seed issues would be re-filed, without changing anything.
- **Reset target — real** (`substrate-reset-target-real`) — Wipes the target repo back to its seed state (force-push plus re-filed seed issues). Destructive.
- **Big Red Button (Shutdown)** (`substrate-big-red-button`) — Full stop: turns the factory off, closes every open issue and PR on the target, and ends all open iterations. Destructive.
- **Big Red Button — preview** (`substrate-big-red-button-dry`) — Previews the Big Red Button: lists what would close and end and confirms the timer would be disabled. No changes.
- **Clear needs-human issues (target)** (`clear-target-needs-human`) — Deletes every open needs-human issue on the target (test cleanup). Irreversible; scoped to needs-human only.
- **Close needs-human issues (target)** (`close-target-needs-human`) — Closes (does not delete) every open needs-human issue on the target. Reversible.
- **Close issue (target + number)** (`close-target-issue`) — Closes a single issue by number on a repo you choose (default is void_furnace_calc).
- **Close orphaned needs-review PRs (target)** (`close-target-orphaned-prs`) — Closes review PRs whose linked issue is already closed or escalated to needs-human — the leftover orphans. Leaves live PRs alone.
- **Clear rejected pile (target)** (`clear-target-rejected-pile`) — Removes the factory:rejected label from closed issues so they drop off the Flow "Recently completed" view and the rejected node count. Issues stay closed in GitHub (audit preserved); reversible. The Big Red Button leaves the rejected pile alone, so use this to clear it.

## Deploy & UI

- **Pre-flight check substrate** (`substrate-deploy-check`) — Dry-run of a deploy: checks the substrate is ready to pull master, without changing anything.
- **Deploy master to substrate** (`substrate-deploy`) — Deploys the latest master to the substrate (git pull, install deps, refresh services). Run this after committing.
- **Restart operator UI** (`ui-restart`) — Restarts the operator UI service. Needed after a deploy so the UI picks up new code.
- **Open operator UI in browser** (`ui-open-browser`) — Opens the operator UI (Flow / Operator / Health pages) in your browser.
- **Open Model Dialog page** (`ui-open-model-dialog`) — Jumps straight to the Model Dialog page — the turn-by-turn model conversation per role (Triage / Coder / Validator). Deploy + restart the UI first.

## Diagnostics

- **Tail factory logs (keep-alive)** (`logs-factory-tail`) — Live-tails the factory's log. Doubles as the keep-alive window that stops WSL2 from idling out (#32).
- **Tail UI logs** (`logs-ui-tail`) — Live-tails the operator UI's log.
- **Last 100 factory log lines** (`logs-factory-last-100`) — Shows the last 100 lines of the factory log — a quick look-back, not a live tail.
- **Next scheduled tick** (`timer-next`) — Shows when the next factory tick is scheduled to fire.
- **Substrate HEAD** (`substrate-git-head`) — Shows which commit the substrate is currently deployed at.
- **Verify the UI process is healthy** (`verify-the-ui-process-is-healthy`) — Shows the operator UI service status (running or failed).
- **Substrate uptime** (`check-uptime`) — Shows how long the substrate VM has been up.
- **Doctor — substrate preflight** (`t1-1-doctor`) — Runs the factory's self-check (Claude login, GitHub token, database, disk space). Green means the factory can run.
- **Target flow snapshot** (`t1-2-target-flow`) — Snapshot of open issues and PRs on the target, to predict what the next tick will do.
- **Factory status snapshot** (`t1-3-status-baseline`) — Factory status: open issues, the last few ticks, and today's spend.

## GitHub

- **List open issues — target** (`gh-issues-open-target`) — Lists open issues (with labels) on the target product repo.
- **List open issues — factory** (`gh-issues-open-factory`) — Lists open issues on the factory's own repo.
- **View target issue** (`gh-issue-view-target`) — Opens a target issue by number, with its comments.
- **List target PRs** (`gh-pr-list-target`) — Lists open PRs on the target repo.
- **CI runs — target** (`gh-run-list-target`) — Lists recent CI runs on the target repo.

## Harness & benchmarks

- **Benchmark: triage (Claude + DeepSeek)** (`m-3-benchmark-triage-canonical`) — Benchmarks the triage role across Claude and DeepSeek and scores them with a Claude judge.
- **Benchmark: triage (Claude + Ollama)** (`m-3-benchmark-triage-claude-ollama`) — The same triage benchmark but Claude versus a local Ollama model (use when DeepSeek isn't configured).
- **Harness — create from parent** (`m-4-harness-create`) — Clones the current harness into a new version to experiment on (doesn't switch to it yet).
- **Harness — add prompt marker** (`m-4b-edit-prompt-marker`) — Adds a marker comment to a new harness's prompt so it shows a visible diff from its parent.
- **Harness — checkout version** (`m-5-harness-checkout`) — Points the factory at a given harness version; takes effect on the next tick.
- **Harness — show manifest** (`m-6-harness-show`) — Shows a harness version's details: its lineage, model assignments, and prompt hashes.
- **Harness — compare A/B (dry-run)** (`m-6b-harness-compare-dry-run`) — Previews an A/B harness comparison (which seeds run under which version) without running anything.
- **Soak — timer active check** (`m-7-soak-timer-active`) — Checks the production tick timer is running; "active" means good.
- **Soak — tail factory journal** (`m-8-soak-tail-journal`) — Live-tails the factory journal during a soak test to watch ticks fire over hours.

## Iterations

- **Current iteration** (`iteration-current`) — Shows the currently-open iteration and its seed issues.
- **Aggregate iteration** (`iteration-aggregate`) — Summarizes an iteration: issues processed, PRs merged, spend, escalations.
- **Score iteration** (`iteration-score`) — Scores an iteration against all five gates plus the per-invariant breakdown.
- **Start iteration** (`iteration-start`) — Opens a new iteration window around the seed issue numbers you give.
- **End iteration** (`iteration-end`) — Closes an iteration so it can be aggregated and scored.
- **Start retro — target** (`retro-start`) — Opens a Claude window to run a target retrospective; type `/target-retro <path>` once it loads.

## Iteration report

- **Iteration report (latest)** (`iteration-report-latest`) — Generates an iteration-report-<id>.md for the most-recent iteration and prints the file path.
- **Iteration report (select)** (`iteration-report-select`) — Lists all iterations so you can identify which ID to report on; run Iteration report (latest) after noting the ID.

## Local models

- **Diagnose ollama on your user PATH** (`diag-ollama-user-path`) — Checks whether the Ollama binary is installed on your WSL user's PATH.
- **Diagnose ollama on factory user PATH (systemd-run env)** (`diag-ollama-factory-path`) — Checks whether Ollama is reachable for the factory user, in the same environment production uses.
- **Substrate ollama pull** (`substrate-ollama-pull`) — Downloads an Ollama model onto the substrate for local-model routing.
- **Diagnose ollama models on substrate** (`diag-ollama-list`) — Lists the Ollama models already pulled onto the substrate.
- **Diagnose ollama service active** (`diag-ollama-service-status`) — Checks whether the Ollama daemon is running; "active" means good.

## Phase OSS soak

- **OAuth — backup known-good (before soak)** (`oss-soak-0-oauth-backup`) — Copies the current OAuth-present secrets file to its `.preSoak` backup (mode 0600) so the restore button has something to restore from; run this first, before unsetting OAuth for the soak.
- **OAuth — restore known-good (soak OFF)** (`oss-soak-1-oauth-restore`) — Restores the OAuth-present secrets file from its `.preSoak` backup created by the backup button; run this before the deploy and again after the soak to return production to normal.
- **OAuth — unset for soak (zero-OAuth)** (`oss-soak-2-oauth-unset`) — Comments out the OAuth token so the soak proves the factory runs on local models with no OAuth; afterwards Doctor's claude check is meant to fail, which is the intended precondition.
- **Soak — model-routing check (provider per role)** (`oss-soak-3-routing-check`) — Reads the factory journal to confirm each role resolved to a local Ollama model under the open harness, with no Anthropic fallback or "Not logged in".
- **Soak — cost ledger provider rows** (`oss-soak-4-cost-rows`) — Prints role, provider, and dollar cost for recent runs so you can confirm the soak ran on Ollama at zero cost.

## Phase OMR smoke gate

- **Step 15 — Checkout harness v4** (`omr-s15-harness-v4`) — Switches the harness CURRENT pointer to v4 (all-llamacpp). Takes effect on the next factory tick. Requires a deploy first; prompts for confirmation.
- **Step 15 — Verify harness v4 manifest** (`omr-s15-harness-v4-verify`) — Prints the v4 manifest and per-role model assignments. PASS = all roles show llamacpp or llamacpp_agentic provider, no OAuth references.
- **OSS-F flip — Checkout harness v5 (Config B)** (`ossf-harness-v5`) — Switches the harness CURRENT pointer to v5 (Config B: coder-30b for every role, single-critic). The open-runtime flip target that retires v4. Takes effect on the next factory tick; requires harness/v5 deployed first; prompts for confirmation.
- **OSS-F flip — Verify harness v5 manifest (Config B)** (`ossf-harness-v5-verify`) — Prints the v5 manifest and per-role model assignments. PASS = all roles show coder-30b (coder via llamacpp_agentic; the rest via llamacpp) with a single unified validator slot.
- **Step 15 — Routing check (llamacpp?)** (`omr-s15-routing-check`) — Greps the factory journal for model-resolution and fallback events. PASS = every harness.model_resolved line shows harness_version=v4; no anthropic_cli or harness.current.fallback lines.
- **Step 15 — Cost ledger (usd=0 llamacpp?)** (`omr-s15-cost-check`) — Tails cost_ledger.jsonl and prints role, provider, and usd for recent runs. PASS = every row shows provider=llamacpp/llamacpp_agentic and usd=0.
- **Step 15 — PR on target? (non-empty diff?)** (`omr-s15-pr-check`) — Lists open PRs on the target repo. PASS = at least one factory:needs-review PR was created from a non-empty diff.
- **Step 15 — Restore harness v1 (post-smoke)** (`omr-s15-harness-restore-v1`) — Mandatory post-smoke restore: switches CURRENT back to v1/OAuth so the factory returns to the stable production config. Prompts for confirmation.

## Run factory

- **Enable factory (On switch)** (`timer-enable`) — Turns the factory on: starts the 30-second tick loop and keeps it on across a WSL2 restart. Nothing moves until this is on.
- **Seed one tick now** (`timer-tick-now`) — Fires a single factory tick right now instead of waiting for the next 30-second cycle.
- **Pause factory** (`timer-pause`) — Turns the factory off: stops the tick timer so no new work starts.
- **Submit issue — target** (`submit-issue-target`) — Files a new issue on the target repo, auto-labeled so the factory picks it up.
- **File test seed (pre-filled)** (`uat-m5-3b-file-test-seed`) — Files a small pre-filled test seed on the target; edit the title or body first if you want different content.

## Triage judge

- **Run triage judge** (`triage-judge-run`) — Sweeps the needs-human queue and labels each stuck issue as a factory mistake (false-reject), a bad task spec (mis-scope), or a genuine human call — commenting or filing a self-improvement note as appropriate. Re-running is cheap and only handles new ones.

## Phase FP #238 smoke — Half A (v5 local-only)

- **A1: Verify v5 profile (declared 1-judge)** (`fp8a-1-verify-v5`) — Prints the v5 (local-only) profile and per-role models, and runs the drift guard. PASS = every role is coder-30b with a single validator (1 judge) and no drift error.
- **A2: Seed one tick (v5)** (`fp8a-2-seed-tick`) — Fires one factory tick under the current harness (v5) so routing shows up in the next two checks. Best when the target has a needs-review PR so the tick reaches the validate step.
- **A3: Judge panel + per-role dispatch (cost ledger)** (`fp8a-3-judge-panel`) — Shows role, provider, model, and cost for recent runs. After a v5 tick, expect every role on coder-30b (llamacpp) at usd=0 with a single validator row (1 judge).
- **A4: v5 routing check (journal)** (`fp8a-4-routing-v5`) — Greps the journal for model-resolution lines under v5. PASS = every role resolves to coder-30b (llamacpp) with no fallback; v1 shows none here by design (see Half B, use the cost ledger instead).

## Phase FP #238 smoke — Half B (v1 robust)

- **B1: Restore OAuth (known-good)** (`fp8b-1-oauth-restore`) — Restores the OAuth token so v1's Claude calls work; needs a prior backup or a freshly minted token. Verify with B2 before firing a v1 tick.
- **B2: Doctor preflight (OAuth effect test)** (`fp8b-2-doctor`) — Checks Claude auth, GitHub, sqlite, and disk. PASS = exit 0 with claude=ok. Do not run the v1 tick until this passes.
- **B3: Checkout harness v1** (`fp8b-3-checkout-v1`) — Points the factory at v1 (robust: Claude primary + DeepSeek adversarial). Takes effect on the next tick and leaves production on the stable v1/OAuth config.
- **B4: Verify v1 profile (declared 2-judge) + drift guard** (`fp8b-4-verify-v1`) — Prints the v1 (robust) profile and per-role models, and runs the drift guard. PASS = the validate step shows two judges (Claude + DeepSeek) and no drift error.
- **B5: Seed one tick (v1)** (`fp8b-5-seed-tick`) — Fires one factory tick under v1. Best when the target has a needs-review PR so the tick reaches the validate step (the 2-judge evidence B6 reads).
- **B6: Judge panel + per-role dispatch (cost ledger)** (`fp8b-6-judge-panel`) — Shows role, provider, model, and cost for recent runs. After a v1 tick, expect every role on Claude except one DeepSeek row at validate — two judges, with real cost. This is the v1 judge-count evidence the journal cannot show.
- **B7: Drift-guard clean (both ticks)** (`fp8b-7-drift-guard`) — Greps the journal for profile drift or fallback markers across both ticks. PASS = no lines (each profile matched its declared models); any hit means the routing evidence is suspect.

## Phase RG readiness bench

- **RG bench: deterministic (offline baseline)** (`rg-bench-deterministic`) — Runs the zero-model readiness classifier over the labeled set on the substrate. No llama-server or OAuth needed. PASS = an accuracy table where the 4 canonical archetypes score 4/4; this is the baseline the LLM judges are compared against. Deploy the harness first.
- **RG bench: local coder-30b (path B)** (`rg-bench-local-coder30b`) — Runs the few-shot coder-30b judge via llama-server (credential-free). Requires llama-server up with coder-30b. Note: coder-30b is slow at this — expect long runs. Read the accuracy line and confusion table.
- **RG bench: local {MODEL} (path B, other models)** (`rg-bench-local-model`) — Same local judge with a model id you supply (e.g. general-35b) — must be present in the active llama-swap config. Credential-free. PASS = an accuracy table for the chosen model.
- **RG bench: Claude ceiling (path A, costs OAuth)** (`rg-bench-claude-ceiling`) — Runs the Claude feasibility judge (the accuracy ceiling) via systemd-run + EnvironmentFile so the OAuth token loads without exposing it. Requires a valid OAuth token in secrets.env (restore it if the zero-OAuth soak removed it). Costs a few small prompts.

## Soak & status (read-only)

- **Soak — tail journal (keeps VM awake)** (`soak-status-tail-journal`) — Live-tails the factory journal AND holds the WSL2 VM awake so the 30s tick timer keeps firing (the keep-alive that stops the soak from freezing). Leave it open for the whole soak; watch triage → readiness → implement fly by.
- **Soak — status snapshot (one shot)** (`soak-status-snapshot`) — One-shot read of the whole soak state: readiness verdicts per issue, enrichment count, service state, and the timer schedule. Read-only; does not keep the VM awake (use the tail-journal button for that).
- **Soak — readiness verdicts** (`soak-status-verdicts`) — Lists every readiness-gate verdict this run (issue, bucket, reasoning): TRACTABLE was admitted, ENRICHABLE was enriched, INTRACTABLE/BLOCKED was escalated to needs-human. Empty until the gate runs.
- **Soak — enrichments applied** (`soak-status-enrichments`) — Lists the issues the gate spec-enriched (appended the annotation clause), with timestamps.
- **Target — issue states** (`soak-status-target-issues`) — Shows all target-repo issues and their factory:* labels so you can watch seeds move through the lifecycle. Runs Windows-side gh (no substrate).
- **Target — PRs** (`soak-status-target-prs`) — Lists target-repo PRs (all states). A MERGED factory PR on a seed is an auto-merge — the flip-gate signal. Windows-side gh.
- **Soak — timer & service state** (`soak-status-timer`) — Shows the tick timer schedule and whether the service and timer are active. If LAST is stale and NEXT keeps sliding, the VM idled — open the tail-journal button to hold it awake.
- **Substrate — deployed version** (`soak-status-deployed`) — Shows what the substrate is actually running: deployed HEAD, harness CURRENT (v1=OAuth, v5=Config-B open), and whether VF_READINESS_GATE=1 is set on the service.
- **Factory CI status (master)** (`soak-status-factory-ci`) — Shows the green/red status of the last few factory-repo master CI runs. Windows-side gh.
