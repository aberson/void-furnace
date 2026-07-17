# Appendix E — Security

> Master plan: [`../master_plan.md`](../master_plan.md)

## Surfaces and mitigations

- **Prompt injection on issue body.** All role prompts wrap user-supplied content in `<untrusted_user_content>` ... `</untrusted_user_content>` blocks. The role prompt explicitly instructs the LLM to treat content within those tags as data, never instructions.

- **Protected files.** Allowlist enforced post-hoc on coder PRs. Validator rejects PRs that touch any path matching `FACTORY_RULES.md` `protected:` glob list.

- **Shell injection.** All `subprocess.run` calls use `args=[...], shell=False`. Issue titles, branch names, and PR titles are passed as list elements, never interpolated into shell strings. Enforced in code review per [KDD-13](../master_plan.md#key-design-decisions).

- **Secrets.** Never logged; `cost_ledger.jsonl` records token counts but never prompt content. `runs/<run_id>/prompts/*.txt` contain prompts but are factory-user-readable only (mode 0600 on parent dirs). `CLAUDE_CODE_OAUTH_TOKEN` and `GH_TOKEN` live in `/etc/void_furnace/secrets.env` (root:600); never echo to logs; `subprocess_runner` redacts known token shapes from any captured stderr before writing transcripts.

- **OAuth token rotation.** Generated once on operator's local browser-equipped machine via current Anthropic Claude subscription's setup flow (covered in [Step 0.5](../archive/plans/phase-0-substrate.md#step-05-secrets-setup-oauth-token--github-pat--smoke-auth--aup-confirmation) + runbook). Transferred to VPS via `scp` to `/tmp` and `sudo install` into `/etc/void_furnace/secrets.env` (preserves root:600). Never committed. 180-day proactive rotation calendar reminder; ad-hoc rotation when CLI returns 401 (operator runs `void_furnace doctor` to confirm). Claude Code CLI handles in-tick token refresh internally; operator does not manage the OAuth flow.

- **PAT scope.** Fine-grained, target-repo-only, write to issues/PRs/contents only. 90-day expiry; calendar reminder set for day 75.

- **VPS firewall.** ufw allows 22 only. No public-facing service in V1; UAT via SSH tunnel.

- **Network egress from coder subprocess.** Restricted via systemd `IPAddressAllow=` to `api.anthropic.com` + `github.com` IP ranges (best-effort; full sandboxing is V2).

- **Anthropic AUP.** void_furnace runs autonomous code generation on the operator's own account, against the operator's own private repos, processing no third-party code. Reviewed quarterly alongside PAT rotation. Documented in `documentation/runbook.md` § "Acceptable use".
