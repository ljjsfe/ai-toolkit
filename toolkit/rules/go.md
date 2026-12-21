---
paths:
  - "**/*.go"
  - "**/go.mod"
---
# Go traps

- Never use `http.DefaultClient` or package-level `http.Get`/`http.Post` in production: the
  default client has zero timeout and hangs forever on stalled peers. Construct an explicit
  `&http.Client{Timeout: ...}` (with `Transport` dial/TLS/header timeouts), pass a bounded
  `context.Context`, and always `resp.Body.Close()`.
- Prevent goroutine leaks on context cancellation: sending to an unbuffered channel without
  `select { case ch <- v: case <-ctx.Done(): return }` leaks the goroutine forever once the
  receiver exits. Tie every spawned goroutine's lifetime to `ctx.Done()` or an explicit
  shutdown channel and `sync.WaitGroup`.
- `defer` executes when the enclosing function returns, not at the end of a `for` loop block:
  never `defer f.Close()` or `defer rows.Close()` inside a loop (exhausts file descriptors or
  DB connections). Extract the loop body into a small helper function.
- Typed-nil interface trap: returning a typed nil pointer (`var err *MyError = nil; return err`)
  yields a non-nil `error` interface (`err != nil` is true). Always return an explicit untyped
  `nil` when returning an interface value.
- Wrap errors with `fmt.Errorf("...: %w", err)` and inspect with `errors.Is` / `errors.As`
  rather than `==` or substring checks.
- Slice aliasing and concurrency: `append` on a sub-slice mutates the shared backing array
  unless clipped with a full-slice expression (`s[:n:n]`) or copied (`slices.Clone`). Never
  copy `sync.Mutex` or `sync.WaitGroup` by value, and run `go test -race ./...` before shipping.
