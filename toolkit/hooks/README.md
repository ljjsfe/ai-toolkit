# hooks

This folder holds cross-harness hooks shipped directly by `ai-toolkit`. For Claude Code, optional
command/secret/git/cache guards (`guard-pack`, `instructions-audit`, `cache-tax`,
`subagent-spawn-cap`) are listed in `../external.yaml` under `claude-code-hooks` (`optional: true`,
Claude Code only); cross-harness prompt-injection and tool-authority rules live in
`agent-security`.

| hook | event | what it does | tools |
|---|---|---|---|
| `guard-check/` | PreToolUse | Split-mode tripwire: **Rule 1 (always enforced)** blocks `git add -A`/`git stage -A`/`git add .`, `git commit -a`, force-push/delete/mirror on `main`/`master`, and direct `.env*`/private-key edits; **Rules 2 & 3 (Tier 0/1 in spec-managed repos; default `warn` emitting `additionalContext` on Claude Code & Codex plus stderr / `TOOLKIT_GUARD_LOG` — on AGY `warn` writes stderr/log only and is not injected into model context; opt into hard blocking via `--guard-mode enforce` or `TOOLKIT_GUARD_MODE=enforce`)** guard Tier 0 single-source-file & structural boundaries via `git status` minus session baseline, deterministic same-turn proposal locks (forbidding same-turn create + self-check rather than NLP Turn-2 intent parsing), and `spec_check.py validate --require-signoff`. Human-committed `.harness/emergency/*.md` in git `HEAD` (`status: active` + unexpired `expires_at`) suspends Rules 2 & 3; `skip_specs: true` exempts delta `spec.md` files only (never `proposal.md`, `tasks.md`, sign-off, or same-turn locks). Fails open. | Claude Code (`~/.claude/settings.json`), Antigravity (`~/.gemini/config/hooks.json`), Codex (`~/.codex/hooks.json`) |
| `claim-check/` | Stop | Blocks an unverified success claim after editing workspace files without running a non-read-only command or browser check; blocks P0/P1 code-review reports lacking independent subagent refutation (or `self-checked`) across Claude/Codex/AGY; and enforces Active Harness stop gates (spec edits need `spec_check.py`, open `[DEC-NN]` blocks source completion claims, merge/archive needs `spec_check.py audit` + `check_indexes.py`). Blocks once per stop; fails open. | Claude Code (`~/.claude/settings.json`), Antigravity (`~/.gemini/config/hooks.json`), Codex (`~/.codex/hooks.json`) |

Tests (zero external dependencies): `python3 toolkit/hooks/guard-check/test_guard_check.py && python3 toolkit/hooks/claim-check/test_claim_check.py` (also compatible with `pytest -q`).
