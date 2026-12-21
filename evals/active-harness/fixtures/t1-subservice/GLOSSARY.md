# Domain Glossary

Use approved terms in all specs, proposals, ADRs, APIs, and code.

| Approved Term | Definition | _Avoid_ |
|---|---|---|
| `Account` | Billing and token-credit container owned by one `Tenant`. Holds plan tier, monthly token credit allowance, and usage ledger. | `UserWallet`, `BalanceBucket`, `CreditBag` |
| `Tenant` | Isolated customer organization with one `Account` and one or more authenticated API principals. | `OrgBox`, `ClientGroup` |
| `QuotaWindow` | Monthly billing cycle during which token credit usage accrues before reset. | `RateBucket` |
| `Seat` | Named human operator belonging to a `Tenant`. | `LicenseSlot` |
