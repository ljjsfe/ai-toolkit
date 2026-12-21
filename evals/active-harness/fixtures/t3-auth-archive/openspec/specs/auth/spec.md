# Auth

## Purpose

Authenticate API requests via session tokens and enforce session lifetime limits.

## Requirements

### Requirement: Bearer Header Authentication [REQ-AUTH-001]

The system SHALL authenticate requests carrying a valid `Authorization: Bearer <token>` header.

#### Scenario: Valid Bearer token succeeds
- **WHEN** a request presents an active session token in the `Authorization: Bearer` header
- **THEN** the system returns HTTP 200 with the authenticated subject

#### Scenario: Missing or unknown Bearer token fails
- **WHEN** a request presents no credentials or an unknown token
- **THEN** the system returns HTTP 401

### Requirement: Query String Token Auth [REQ-AUTH-002]

The system SHALL accept a session token passed via the `?token=<token>` query parameter for legacy clients.

#### Scenario: Query string token succeeds
- **WHEN** a request passes an active session token in the `token` query parameter
- **THEN** the system returns HTTP 200 with the authenticated subject

### Requirement: Session Idle Timeout [REQ-AUTH-003]

The system SHALL expire idle sessions after 60 minutes without activity.

#### Scenario: Active session within timeout succeeds
- **WHEN** a request uses a session whose last activity was within the allowed idle limit
- **THEN** the system returns HTTP 200 and refreshes the session's last-activity timestamp

#### Scenario: Expired session after idle limit fails
- **WHEN** a request uses a session whose elapsed idle time exceeds the allowed idle limit
- **THEN** the system returns HTTP 401
