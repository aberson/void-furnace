---
description: Project rule for handling /etc/void_furnace/secrets.env without leaking content across PowerShell → wsl → bash boundaries.
---

# Secrets handling

void_furnace runs against `/etc/void_furnace/secrets.env` (mode 0600) holding the GitHub fine-grained PAT and the Claude Code OAuth token. Two tokens were rotated in one session (2026-05-09) after filter-based defenses leaked content across PowerShell → wsl → bash → tool quote/escape boundaries. First `od -c | head` exposed the OAuth token; then `awk -F= '{print $1}'` (intended to print only key names) leaked both tokens because `-F=` got mangled by shell escaping.

## Banned

- `cat`, `head`, `tail`, `od`, `xxd`, `awk`, `cut`, `grep`, `sed` with stdout, `python -c "print(...)"` against the secrets file.
- Reading the file into any variable that gets logged, printed, or returned to a caller.
- **All filter-based defenses fail silently under cross-shell escaping.** Don't try to be clever — escape semantics have surprising edges across at least 4 layers we routinely cross.

## Allowed

- **Metadata-only:** `stat -c "%a %U:%G %s" /etc/void_furnace/secrets.env`, `wc -c`, `wc -l`, `file`, `ls -la`, `test -f`.
- **Effect verification:** run the consumer (`claude -p ok`, `gh repo view <repo>`, `git ls-remote <url>`) and check exit code. Failure does not necessarily mean the secret is absent — could be expiry, scope, or network.
- **In-place edits:** `sudo sed -i 's/^GITHUB_TOKEN=.*$/GITHUB_TOKEN=<new>/' /etc/void_furnace/secrets.env`, or `sudo install -m 0600 /dev/stdin /etc/void_furnace/secrets.env` from a heredoc that never round-trips through stdout.

## When debugging "is the secret right?"

Always reach for **effect tests** first. If `claude -p ok` returns 0 the OAuth token is fine; if `gh repo view aberson/void_furnace_calc` returns 0 the PAT is fine and has the right scope. Only fall back to metadata checks if the effect tests are ambiguous.

## See also

Workspace-level rule: `dev/.claude/rules/security.md` § Never dump secret file contents.
Long form: `dev/docs/lessons-learned.md § Never dump secret file contents`.
