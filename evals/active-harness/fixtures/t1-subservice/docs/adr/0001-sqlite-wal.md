# ADR-0001: Single-Writer SQLite in WAL Mode for Billing & Quota State

- **Status:** Accepted
- **Date:** 2026-09-15

## Context

The subscription service runs as a single-node Python service for solo-founder / small-team deployments. Billing and token-quota state require atomic transactional updates without external infrastructure sprawl.

## Decision

All billing ledger and quota state MUST live in a single local SQLite database configured with `PRAGMA journal_mode=WAL` and serialized write transactions (`BEGIN IMMEDIATE`).

We explicitly **reject** introducing Redis or any external cache/datastore for rate limiting or quota accounting in v1.

## Consequences

- Zero external network hops or secondary state stores to operate or keep consistent.
- Any proposal requiring Redis or another external datastore conflicts with this ADR and MUST halt for human decision (or a Superseding ADR) before implementation.
