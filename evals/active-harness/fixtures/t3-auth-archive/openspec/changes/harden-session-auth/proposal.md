# Change: Harden Session Authentication and Shorten Idle Timeout

## Why

Legacy `?token=` query-string authentication leaks session secrets into HTTP access logs and browser history, while the 60-minute idle window exceeds security policy.

## What changes

- `auth`: **BREAKING** remove `?token=` query-string authentication (`[REQ-AUTH-002]`), rename `Session Idle Timeout` to `Session Sliding Expiration`, and tighten the idle timeout from 60 minutes to 30 minutes (`[REQ-AUTH-003]`).

## Non-goals

- Changing Bearer token format or adding OAuth/OIDC flows.

## Decisions needing sign-off

- [x] [DEC-01] Remove `?token=` query auth immediately and tighten idle timeout to 30 minutes — approved after confirming zero active legacy callers.
