# ADR-005: Exceptions are grouped by the kind of failure

Status: Accepted

A caller could not handle one kind of failure with one `except`. Infrastructure errors had no common
class, and `EntityNotFoundError` was a `RateLimitError`. So the public exceptions now derive from
`ZAELimiterError`, and most of them from a group below it: rate limits, infrastructure, entities,
versions or invalid input. A caller can catch a group or a single exception.

Two exceptions are not where a reader may expect them:

- `RateLimiterUnavailable` is an `InfrastructureError`. So `except RateLimitError` does not catch an
  outage.
- `ResourceDisabled` is in no group. Waiting does not help, so it is not a `RateLimitError`
  ([ADR-125](125-resource-disable.md)).

## Consequences

- Some errors are not a `ZAELimiterError`. For example, `Limit` raises `ValueError` for a capacity
  of zero.
