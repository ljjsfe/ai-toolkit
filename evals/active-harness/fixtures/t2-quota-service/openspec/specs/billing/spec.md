# Billing

## Purpose

Manage per-tenant account configuration and token-credit quota accounting in SQLite WAL storage.

## Requirements

### Requirement: Account Registration [REQ-BILL-001]

The system SHALL store each tenant's configured `quota_limit` and cumulative `used_tokens` in SQLite WAL storage.

#### Scenario: New tenant starts with zero usage
- **WHEN** an account is seeded for tenant `acme` with `quota_limit` 1000
- **THEN** the stored `used_tokens` equals 0 and `quota_limit` equals 1000
