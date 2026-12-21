# Controlled Engineering Writing

Read when authoring or updating durable engineering artifacts (`specs/`, `changes/`, ADRs,
`AGENTS.md`, `GLOSSARY.md`). These rules keep machine- and human-read contracts unambiguous.

## Authority order

When style rules collide, follow this order strictly:

1. **Technical authority** (accepted ADRs, architecture principles, exact API/protocol/schema names)
2. **`GLOSSARY.md` terms and `_Avoid_` bans** (one domain term per concept; never use forbidden synonyms)
3. **ASD-STE100 simplified technical prose** (below)

## Core ASD-STE100 rules for specs and ADRs

- **Conclusion first.** Open every section and requirement with the observable rule or decision,
  then list conditions and exceptions.
- **One instruction or obligation per sentence.** Split compound requirements into separate
  `### Requirement:` blocks or `#### Scenario:` cases rather than chaining clauses with "and also".
- **Active voice, concrete subject.** Write "The service SHALL reject expired tokens with HTTP 401"
  rather than "Expired tokens should not be allowed to proceed".
- **Zero synonym rotation.** If the domain noun is `Account`, write `Account` every time — never
  alternate between `Account`, `Wallet`, `Profile`, and `UserBalance`.
- **Zero marketing or filler qualifiers.** Cut "seamless", "robust", "best-in-class", "smart",
  "simple", "clean", "easily". Replace with measurable thresholds or observable outcomes.
- **Sequential readability.** Write prerequisites before actions, triggers (`WHEN`) before outcomes
  (`THEN`), and verify no forward reference depends on a concept introduced later.
- **No invented specifics.** Every number, date, identifier, or citation in a spec or ADR must come
  from the codebase, an accepted decision, or an explicit user input (verify prose diffs with
  `writing`'s `new_specifics.py` when summarizing notes or meetings).
