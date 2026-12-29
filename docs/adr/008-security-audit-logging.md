# ADR-008: Audit events are stored in the limiter's own table

Status: Accepted

Limits decide how much each user may use a system. So an operator needs to see who changed a limit
or an entity, and when. The library writes an audit event when a call to it changes a stored limit
or an entity, or resets or tops up a bucket. The event names the principal that made the change,
when the principal is known. The events are in the same table as the rest, so users need no other
service to store or read them.

An event expires after 90 days by default. A stack with the default settings then copies it to an S3
bucket.

## Considered Options

- **CloudTrail alone, the AWS log of API calls.** It leaves out the values that a call writes, so it
  does not show the new limits.
- **An external audit service.** Users would depend on another service and pay for it.

## Consequences

- Most events are written after the change, in a separate request. When that request fails, or the
  call raises between the two (#990), the change stands without an event. A reset and a top-up write
  both in one transaction ([ADR-149](149-reset-and-top-up.md)).
- Limits applied from a manifest write no event (#980).
- A retention period other than 90 days reaches only the process that sets it (#981).
- Nothing sends an alert when an event is written.
