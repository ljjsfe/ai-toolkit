---
paths:
  - "**/*.rs"
  - "**/Cargo.toml"
  - "**/tauri.conf.json"
---
# Rust & Tauri traps

- Never hold a synchronous `std::sync::Mutex` or `RwLock` guard across an `.await` point: it
  blocks the Tokio executor thread and deadlocks under contention. Clone/extract data and drop
  the guard in a narrow block before `.await`; use `tokio::sync::Mutex` only when a lock must
  genuinely span an async operation.
- Never run blocking filesystem I/O, synchronous network calls, or heavy CPU work directly on a
  Tokio async worker thread; offload to `tokio::task::spawn_blocking` (or a dedicated thread
  pool) so sibling tasks are not starved.
- Cancel safety in `tokio::select!`: when one branch wins, every sibling future is dropped
  mid-poll and any buffered partial state is lost. Only pair cancel-safe futures (or pin and
  re-poll the future across loop iterations) rather than assuming arbitrary `async fn` calls
  are cancel-safe.
- Every `unsafe` block must carry an adjacent `// SAFETY:` comment stating the exact invariant
  upheld and why callers cannot violate it.
- Release builds wrap integer overflow silently instead of panicking; use `checked_*` or
  `saturating_*` arithmetic for balances, quotas, sizes, and indexes. Commit `Cargo.lock` for
  applications and avoid wildcard (`*`) dependency versions.
- Tauri v2 security: enforce least-privilege Capabilities (`src-tauri/capabilities/*.json`),
  never grant wildcard filesystem/shell scopes or wildcard `remote.urls` entries in capabilities
  without a strict origin allowlist, and validate every `#[tauri::command]` argument as
  untrusted IPC input from an attacker-reachable WebView.
