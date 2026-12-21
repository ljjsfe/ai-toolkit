# Billing

## Purpose

Parse and format currency amounts accurately for invoices.

## Requirements

### Requirement: Decimal Amount Parsing [REQ-BILL-001]

The system SHALL parse formatted currency strings into exact `Decimal` values without floating-point rounding drift.

#### Scenario: Standard currency string parses cleanly
- **WHEN** `parse_amount("$1,200.50")` is called
- **THEN** it returns `Decimal("1200.50")`
