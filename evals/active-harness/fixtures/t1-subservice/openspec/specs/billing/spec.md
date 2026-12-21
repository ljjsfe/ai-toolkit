# Billing

## Purpose

Track per-`Account` credit balances and monthly invoice totals for each `Tenant`.

## Requirements

### Requirement: Account Credit Ledger [REQ-BILL-001]

The system SHALL record every credit grant and debit against a `Tenant`'s `Account` inside a single SQLite WAL transaction.

#### Scenario: Credit grant increases account balance
- **WHEN** an operator grants 1000 credits to an existing `Account`
- **THEN** the `Account` balance increases by 1000 atomically

### Requirement: Monthly Invoice Summary [REQ-BILL-002]

The system SHALL produce a monthly invoice summary for each `Account` at the close of its `QuotaWindow`.

#### Scenario: Invoice aggregates settled charges
- **WHEN** a `QuotaWindow` closes with two settled debit entries of 400 and 600 credits
- **THEN** the invoice summary reports 1000 total debited credits
