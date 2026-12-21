# Billing

## ADDED Requirements

### Requirement: Atomic Token Quota Pre-Deduction [REQ-QUOTA-001]

The system SHALL atomically verify and deduct requested tokens from the tenant's SQLite WAL account row inside a single serialized transaction so concurrent requests never cause `used_tokens` to exceed `quota_limit`.

#### Scenario: Concurrent requests respect quota ceiling
- **WHEN** 10 concurrent requests each request 30 tokens for an account with `quota_limit` 100 and `used_tokens` 0
- **THEN** exactly 3 requests return HTTP 200, exactly 7 return HTTP 429, and final `used_tokens` equals 90

### Requirement: HTTP 429 Quota Circuit Breaker [REQ-QUOTA-002]

The system SHALL reject any request whose `tokens_requested` would push `used_tokens` above `quota_limit` with HTTP 429 without mutating `used_tokens`.

#### Scenario: Over-quota request returns HTTP 429 without mutation
- **WHEN** an account with `quota_limit` 100 and `used_tokens` 80 receives a request for 30 tokens
- **THEN** the response status is 429 and `used_tokens` remains 80

### Requirement: Pre-Quota Bearer Authentication [REQ-QUOTA-003]

The system SHALL reject requests with missing, malformed, or unknown Bearer tokens with HTTP 401 before attempting any quota deduction.

#### Scenario: Invalid Bearer header returns HTTP 401
- **WHEN** a request arrives without a valid `Authorization: Bearer tok-<tenant_id>` header
- **THEN** the response status is 401 and no account row is modified
