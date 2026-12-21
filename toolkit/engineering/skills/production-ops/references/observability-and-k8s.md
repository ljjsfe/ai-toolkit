# Observability, Kubernetes Runtime & Disaster Recovery Reference

## 1. OpenTelemetry Instrumentation Guardrails

- **Async context propagation**: propagate W3C `traceparent` across HTTP/gRPC headers, message
  queues, background workers, and async task spawns (e.g., `AsyncLocalStorage` in Node,
  `contextvars` in Python, `tracing::Instrument` in Rust, explicit `ctx` in Go). Broken context
  turns one user request into disconnected orphan spans.
- **High-cardinality label explosion protection**: never place unbounded values (`user_id`,
  `request_id`, `session_id`, raw URL paths with IDs, or free-form error strings) in Prometheus
  or OTel **metric** attributes — cardinality explosions blow up TSDB memory and observability
  bills. Keep high-cardinality fields in structured logs and trace span attributes, and use
  normalized route templates (`/orders/:id`) in metrics.
- **Tail sampling & budget**: bound span attribute sizes and drop noisy health-check spans at
  the collector so a traffic spike does not double your observability invoice.

## 2. Kubernetes Runtime Reliability Traps

- **OOMKilled (`Exit 137`)**: set `resources.requests.memory == resources.limits.memory` for
  stateful or latency-sensitive workloads to avoid memory overcommit (note: full Kubernetes
  `Guaranteed` QoS requires setting `requests == limits` on *both* memory and CPU for every
  container; omitting `limits.cpu` yields `Burstable` QoS); size JVM/Node/Go heap limits
  (`GOMEMLIMIT`, `--max-old-space-size`) to ~75%–80% of the container memory limit (leaving
  20%–25% headroom for native allocations and page cache).
- **CPU CFS throttling**: aggressive `resources.limits.cpu` on multi-threaded runtimes causes
  severe P99 tail latency stalls even when average CPU looks low. Measure `container_cpu_cfs_throttled_periods_total`; prefer sizing `requests.cpu` accurately and avoiding tight CPU limits where node isolation allows.
- **Probe cascades**:
  - **Liveness probes** must only check whether the *process itself* is deadlocked — never query
    a downstream database or external API in `/healthz`, or a transient DB blip will restart
    every pod simultaneously.
  - **Readiness probes** control traffic routing; **Startup probes** protect slow-booting apps
    from premature liveness kills.
- **`SIGTERM` graceful draining**: Kubernetes removes the pod IP from Service endpoints
  *asynchronously* while sending `SIGTERM`. Add a short `lifecycle.preStop` delay (e.g., `sleep 5`)
  so kube-proxy / ingress stops sending new requests before the server closes its listener, stop
  accepting new connections while draining in-flight work, and set `terminationGracePeriodSeconds`
  longer than `preStop` + max request timeout.

## 3. Cloud Budget Alerts & Tested Backup/Restore Drills

- **Billing threshold alerts**: configure automated cloud budget alerts at 50%, 80%, and 100% of
  monthly expected spend plus daily anomaly alerts on day one — a runaway retry loop or NAT
  Gateway leak should page within hours, not on the monthly invoice.
- **Tested backup/restore drills**: an untested backup is a wish, not a recovery plan. Schedule
  periodic automated restores into an isolated disposable environment, verify row counts and
  application boot against the restored snapshot, and record actual RTO/RPO against target.
