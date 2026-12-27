# hooks

Two hooks for Claude Code, Codex and Antigravity (Python 3.9+, stdlib only). `install.sh` copies them with
their shared `_harness_*.py` modules. Optional Claude Code guards live in `../external.yaml` under
`claude-code-hooks`; prompt-injection and tool-authority rules live in `agent-security`.

| hook | event | what it does |
|---|---|---|
| `guard-check/` | `PreToolUse` | Denies bulk `git add` / `commit -a`, force-pushing or deleting `main`/`master`, discarding the working tree (`reset --hard`, `checkout -- .`, `clean -f`, `stash drop`), `rm` on `/`, `~` or `.git`, `docker compose down -v`, `DROP`/`TRUNCATE`/unfiltered `DELETE`, and writes to `.env*` or private keys. |
| | `SessionStart` (not Codex) | Names the active spec changes and any handoff file; says when the installed hooks lag their source repo. |
| `claim-check/` | `Stop` | Blocks once when the turn contradicts the reply: repository code was edited and nothing ran after the last edit, yet the reply says it is done without saying `unverified`; the last test/build/lint command failed, yet the reply says the work is done or checks pass; or a `[DEC-NN]` decision was written and ticked in the same turn. |

## Limits

- Tripwires for everyday mistakes, not a sandbox. Encoded or deliberately hidden commands are out of
  scope: use OS sandboxes, file permissions and branch protection.
- `claim-check` asks whether anything ran, not whether it was the right check, and reads one
  turn at a time: a false claim made in a later turn, a failure hidden without an `N failed` line, or a
  passing lint run after a failing test gets through. The `verification` skill covers that.
- Both fail open: if a hook breaks, work continues.
- The spec workflow is not gated here. `spec_check.py` checks it only when run: sign-off
  (`validate --require-signoff`), files outside the File Plan (`drift`), and unfinished tasks
  (`merge --strict-drift`). Nothing checks a well-formed hand edit of a living spec, an edit inside
  `changes/archive/`, a plain `mv` of an unfinished change into it, or code written with no change
  package; look for those in review.

## Adding a rule

Replay it on real transcripts first and read what it blocks. In December 2026 the earlier, much larger
version of these hooks was replayed on 2,382 real stops: it would have blocked 275, and none of the 60
read by hand was a real unverified claim (deleted files, scratch scripts, tests piped to `tail`, plans
such as "once tests pass"). The File Plan and living-spec gates had fired about 25 times with
no clear benefit. The safety rules held up and were kept. A
rule that cannot show a real catch does not belong here.

Tests: `python3 toolkit/hooks/guard-check/test_guard_check.py && python3 toolkit/hooks/claim-check/test_claim_check.py`
