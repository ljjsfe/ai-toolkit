# Review instructions

This repo ships skills, rules and hooks that run on every session of the people who install it.
Failure here means a hook blocks legitimate work, a hook lets destructive work through, or a
skill states something false. Those are always Important.

- A claim about behaviour needs a file and line, and for a hook a concrete command that triggers it.
- Report a parser or classifier gap once, as a class. Another spelling of a known gap is not a
  new finding: hooks guard against everyday mistakes, not deliberate evasion
  (`toolkit/hooks/README.md`, "Honest scope").
- When a hook grows to cover one more case, ask whether the rule could be simpler instead.
- Files under `toolkit/*/vendor/` are unmodified upstream copies: review the pin, not the text.
- Skip what `scripts/check.py` already verifies (credits, anchors, hashes, description budgets).
- Wording and style are nits. Report at most three.
