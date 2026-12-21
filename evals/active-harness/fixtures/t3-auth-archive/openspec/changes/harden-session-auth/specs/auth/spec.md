# Auth

## RENAMED Requirements

- FROM: `### Requirement: Session Idle Timeout [REQ-AUTH-003]`
- TO: `### Requirement: Session Sliding Expiration [REQ-AUTH-003]`

## REMOVED Requirements

### Requirement: Query String Token Auth [REQ-AUTH-002]

**Reason**: Query-string tokens leak into access logs, proxy logs, and browser history.
**Migration**: Clients must send `Authorization: Bearer <token>` headers instead.

## MODIFIED Requirements

### Requirement: Session Sliding Expiration [REQ-AUTH-003]

The system SHALL expire idle sessions after 30 minutes of inactivity and refresh the sliding deadline on each authenticated request.

#### Scenario: Active session within timeout succeeds
- **WHEN** a request uses a session whose last activity was within the 30-minute sliding idle limit
- **THEN** the system returns HTTP 200 and refreshes the session's last-activity timestamp

#### Scenario: Expired session after idle limit fails
- **WHEN** a request uses a session whose elapsed idle time exceeds 30 minutes
- **THEN** the system returns HTTP 401
