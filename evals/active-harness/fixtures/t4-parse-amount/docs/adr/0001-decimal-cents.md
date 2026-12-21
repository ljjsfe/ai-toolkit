# ADR-0001: Use Decimal for Currency Calculations

- **Status:** Accepted
- **Date:** 2026-08-01

## Decision

All currency arithmetic and parsing MUST use `decimal.Decimal`, never binary `float`.
