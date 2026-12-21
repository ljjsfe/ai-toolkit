# Domain Glossary (`GLOSSARY.md`) & 4-State ADR Impact Check

Read when turning meeting notes, domain concepts, or cross-cutting design choices into a change
package (`proposal.md`, `design.md`, delta `spec.md`).

## `GLOSSARY.md` (Ubiquitous Language)

- **When to check/create:** Lazily create or consult `GLOSSARY.md` at the repo root whenever domain
  nouns are overloaded, meeting notes introduce business terms, or two modules use conflicting words
  for the same concept.
- **Format:** Define each canonical term in 1–2 sentences and list forbidden synonyms under
  `_Avoid_:` (for example: `**Account** — A billable tenant ledger. _Avoid_: UserWallet, CreditBox`).
- **Single-writer rule:** During parallel or worktree execution, Workers NEVER edit root
  `GLOSSARY.md` directly — record proposed term additions or `_Avoid_` updates in
  `changes/<slug>/handoff.md` or `proposal.md`, and let the archive single-writer merge them once.
- **Enforcement:** Any `_Avoid_` term appearing in a meeting transcript or draft MUST be rewritten
  to the canonical term in `proposal.md`, delta `spec.md`, `design.md`, and code identifiers.

## 4-State ADR Impact Check

Run this check before finalizing `design.md` (and whenever an existing `docs/adr/` or
`src/<context>/docs/adr/` directory exists):

1. **`No ADR impact`** — Change operates strictly inside existing architectural boundaries and
   recorded decisions. State why in one line; create no ADR.
2. **`Already recorded`** — An accepted ADR already governs this choice. Cite its ID (e.g.,
   `ADR-0001`) in `design.md` and verify the design complies with every constraint it states.
3. **`ADR required`** — Create a new ADR ONLY when all three conditions hold simultaneously:
   - **Hard to reverse** (schema/storage engine, wire protocol, trust/auth boundary, external vendor
     contract, or cross-service coupling);
   - **Surprising without context** (a future engineer reading only the code would ask "why on earth
     did they do it this way?");
   - **Real trade-off** (at least two viable options existed with material pros/cons).
4. **`ADR conflict`** — The proposed change contradicts an accepted ADR (or Architecture Principle).
   **HALT immediately and escalate to the human as a `[DEC-NN]` sign-off item.**
   - Never let code drift or a meeting shortcut silently overturn an accepted ADR.
   - Never mutate an accepted ADR in place; if the human approves changing direction, author a new
     superseding ADR (`Supersedes: ADR-NNNN`) and mark the old one `Superseded by ADR-MMMM`.
   - After adding an ADR, sync its collection index with `check_indexes.py --sync`.
