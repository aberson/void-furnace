---
description: void_furnace correctness depends on Python ↔ claude CLI ↔ git ↔ gh ↔ systemd seams; unit tests + 4-pass review are necessary but not sufficient.
---

# Substrate testing

The V1 manifest landed with 176 unit tests + 4-pass code review all green. Tier 1+2 testing on the live WSL2 substrate immediately surfaced FOUR substrate-only bugs that had survived every gate:

1. **`deploy.sh` git-auth gap** — plain `git pull` against the private-repo URL hangs in non-interactive context; the factory's clone has the URL as plain HTTPS post-Step-0.5. Tests mocked git operations.
2. **`subprocess_runner` returned the raw `--output-format json` envelope** — workflow verdict-parsers regex-scanned the envelope, found `VERDICT:` preceded by JSON `"result":"` (not start-of-line), regex never matched. Test stubs returned plain text directly, never the actual envelope shape.
3. **claude `-p` default permission-mode prompts before Write/Edit/Bash** — non-interactive context auto-rejects; coder writes silently fail; claude returns its plan as prose. No test exercised the real claude CLI.
4. **`Type=oneshot` + systemd 255 + WSL2 6.6** kills the tick at 14-17s with no log. `systemd-analyze verify` was clean.

All four bugs live in the seam between the Python factory and its environment (real `gh`, real `claude`, real `systemd`). Unit tests mock the seam; code review reads the code but doesn't run it.

## Rule

**"All gates green + 4-pass PASS" is a necessary but not sufficient condition for declaring a phase shippable.** The sufficient condition is "ran end-to-end against the real substrate." No exceptions for "this phase is just refactor" or "this phase is just docs" — both still touch the substrate via CI / install scripts / runbook updates.

## Required Tier 1 gate before marking any phase DONE

Live WSL2 substrate smoke: `doctor` + `install-systemd.sh` + watch one tick of a noop run. ~30 minutes of operator attention. Catches wiring errors before any wall-clock-expensive Tier 2 run.

## Mocking guidance

When stubbing subprocess output, paste a **real capture** from a previous live run (e.g. `runs/<ulid>/<role>_stdout.txt`) rather than inventing what the binary "would" emit. Invented shapes diverge from `--output-format json` envelopes, `gh --json` field lists, and systemd journal formats.

For shell scripts that touch auth, secrets, or system-level config: write at least one "run the real thing in dry-run mode" integration check. Manually-triggered is fine; the point is to exercise the live binary at least once before declaring done.

For systemd units: `systemd-analyze verify` is a syntax check only. Run `systemctl start <unit>` and watch a real invocation in `journalctl -fu <unit>` before marking the unit done.

## Why this matters specifically for void_furnace

Correctness depends on Python ↔ claude CLI ↔ git ↔ gh CLI ↔ systemd timing all working together. Every one of those interactions is a substrate-only-bug surface. The V1 sign-off reproducibility requirement (two clean runs) means a bug at any layer kills the whole iteration.

## See also

Workspace-level analogue: `dev/.claude/rules/code-quality.md` § New components require an integration test through the production caller.
