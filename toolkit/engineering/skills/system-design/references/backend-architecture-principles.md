# Optional Backend Architecture Principles (`AP-0001..0004`, `AP-0006..0009`)

Load this reference ONLY when designing or reviewing backend microservices, domain-heavy services,
or repositories that explicitly adopt Architecture Principles (`docs/architecture-principles/`).
Do not impose these layers on small CLIs, single-purpose scripts, or frontend apps.

(`AP-0005` authority hierarchy lives in `core.md`; `AP-0010` human-authorized emergency suspension
lives in `../../spec/references/emergency-mode.md`.)

## `AP-0001` — Domain-Driven Design (DDD)

- Partition complex business domains into explicit **bounded contexts**, each owning its data,
  invariants, and ubiquitous language (`GLOSSARY.md`).
- Keep business invariants inside domain entities/aggregates and value objects rather than scattering
  validation across HTTP controllers or SQL queries.
- Never share a mutable database table directly across two bounded contexts; integrate across
  explicit contracts (API, events, or read-only projections).

## `AP-0002` — Hexagonal Architecture (Ports & Adapters)

- The domain and application core define the **ports** (interfaces/protocols) they require and expose.
- Infrastructure modules (databases, queues, HTTP clients, payment gateways) implement **adapters**
  that depend inward on the ports — never the reverse.
- Port signatures speak domain types, not ORM rows, HTTP status codes, or vendor SDK exceptions.

## `AP-0003` — Layered Responsibilities & Dependency Topology

- Keep dependency direction strictly inward: `Presentation/Transport -> Application -> Domain`, with
  `Infrastructure` implementing interfaces owned by `Application`/`Domain`.
- Transport handlers translate wire payloads and auth context; application services orchestrate
  transactions, idempotency, and ports; domain code stays pure and deterministic.

## `AP-0004` — Boundary-Owned Result Contracts & Failure Classification

- Every public boundary returns an explicit, documented result or error contract classifying failures
  into actionable categories: **validation/contract error** (caller fault, 4xx, do not retry),
  **domain/business-rule rejection** (expected invariant refusal, 409/422), **auth/permission error**
  (401/403), and **transient/infrastructure failure** (5xx, safe to retry only when idempotent).
- Never leak raw database/driver stack traces or vendor error objects across service boundaries.

## `AP-0006` — Separate Intent and Reconciliation Semantics

- Treat user/API requests as **intent** (validated, durably recorded, fast-acknowledging) and
  long-running external convergence (cloud provisioning, billing sync, webhook delivery) as an
  idempotent **reconciliation loop** driving actual state toward desired state.
- Reconcilers must tolerate duplicate triggers, partial failures, and restarts without corrupting
  state.

## `AP-0007` — Separate Command and Query Application Semantics (CQRS)

- Separate state-mutating **commands** (validate invariants, enforce authorization & idempotency,
  emit events, return minimal acknowledgment or ID) from side-effect-free **queries** (read-only,
  cacheable, never mutate state).

## `AP-0008` — Separate Write and Read Models

- When read access patterns (search, dashboards, cross-aggregate joins) diverge from transactional
  write invariants, maintain a dedicated **read model/projection** optimized for query shape instead
  of distorting aggregate write boundaries or running heavy joins on the OLTP write path.
- State the freshness lag bound (eventual consistency window) explicitly in the spec.

## `AP-0009` — Separate Unit, Integration, and Deployment Smoke Test Responsibilities

- **Unit tests:** exercise pure domain logic and application use cases against in-memory fakes at
  port boundaries (milliseconds, zero network/DB).
- **Integration tests:** verify each real adapter (SQL migrations, repositories, queue consumers,
  HTTP routes) against a real local instance/container of its dependency.
- **Deployment smoke tests:** verify live wiring, config/env, auth, and critical end-to-end health
  checks in the target environment after deploy without mutating production tenant data.
