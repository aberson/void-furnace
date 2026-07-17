# Troubleshooting

Common failures + fixes. **Status: stub — fill in as new failure modes surface.**

## `reset-target.sh` skips seed issues

**Symptom:** Dry-run output includes `[reset-target] issue with title '...' already exists (#N); skipping` for some or all of the 4 seed issues.

**Cause:** The dedup check matches issue titles across all states (open + closed). Closed historical issues from prior iterations carry the same titles as new seed-issues files.

**Fix:** Append a unique suffix to the colliding titles in `seed-issues/0[1-4]-*.md` (e.g. `— iter-3`), commit, push, deploy, re-run dry-run.

## `iteration score` returns provisional on a CLEAN run

**Symptom:** Factory ran 4 issues to merge, but `iteration score <id>` exits 1 with `"provisional": true` and `"hi_compliance_ratio": null`.

**Cause:** The analyzer (`mission_artifacts.analyze_iteration`) found no HI references in the merged PR bodies/diffs. Either:
- The PR descriptions don't cite `HI-N` (factory's coder agent didn't pick it up from the issue body)
- The seed issues themselves don't reference HIs
- `MISSION.md` on the target uses a label format the analyzer's `_HI_LABEL_RE` doesn't match (current: `HI-N` hyphenated)

**Fix:** Check the merged PR bodies on `void_furnace_calc`. If they cite HI labels, check MISSION.md uses `HI-N` (not `HI N` or `HI_N`).

## WSL VM dies mid-iteration with no journal output

**Symptom:** Factory was ticking, then stops. No `Deactivated successfully` line — just silence. UI page also unresponsive.

**Cause:** Issue #32 — WSL host-side idle-shutdown killed the VM. Happens ~30-60s after the last foreground `wsl.exe` session closes.

**Fix during M1:** keep a foreground `journalctl -fu void_furnace.service` open in a WSL terminal for the entire iteration. **Long-term:** see Issue #32 mitigation plans.

## "user not found" when invoking `wsl -u factory`

**Symptom:**
```
wsl -d Ubuntu -u factory -- bash -lc '...'
# Error: User factory not found in WSL distribution
```

**Cause:** Factory user not provisioned on the substrate.

**Fix:** Substrate setup hasn't been run. See [substrate.md](substrate.md) (TODO).

## `deploy.sh --check-only` shows commits ahead but real deploy hangs

**Symptom:** First deploy after a `deploy.sh` script edit appears to hang or fail mid-way.

**Cause:** Issue #41 — bash had the OLD `deploy.sh` loaded in memory when you invoked it; `git pull` rewrote the file but the running process is still executing the old version.

**Fix:** Re-run the deploy command. Second run uses the new script.

## `gh issue list` returns nothing in PowerShell but works in WSL

**Symptom:** `gh -R aberson/void_furnace_calc issue list` returns empty from Windows PowerShell but works from inside WSL.

**Cause:** Different `gh` auth states between the Windows-installed `gh.exe` and the WSL-side `gh`. The Windows gh may need a fresh `gh auth login`.

**Fix:** `gh auth status` from PowerShell. If unauthenticated, `gh auth login`.

## `sudo` prompts for password operator doesn't remember

**Symptom:** `abero@Apex:~$ sudo bash <script>` prompts for a password.

**Cause:** Wrong invocation — substrate commands should run via PowerShell `wsl -d Ubuntu -u root --` form (uses Windows-trust, no password). See [`../../.claude/rules/substrate-invocation.md`](../../.claude/rules/substrate-invocation.md).

**Fix:** Cancel the sudo prompt with Ctrl+C, switch to a Windows PowerShell window, use the `wsl -u root --` form.

## TODO

- Recovery sweep stuck at case N
- factory:needs-human escalation triage
- `iteration aggregate` returns zeros for prs_merged
- holdout signature drift (very unlikely; would surface in test_holdout.py)
- mypy fails with "cannot find streamlit" (use `uv run --extra ui mypy src`)
