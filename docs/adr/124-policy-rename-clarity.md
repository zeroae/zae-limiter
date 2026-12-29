# ADR-124: The IAM policies are named for what they allow

Status: Accepted

The managed policies of [ADR-117](117-managed-policies-by-default.md) were first called App, Admin
and ReadOnly. The first two names misled people. An application that creates entities, for example
one for each new user, needed the Admin policy, because the App policy did not allow that.

So each policy is named for what it allows:

- Acquire-only, `-acq`, is for an application that calls `acquire()` and changes no entities or
  limits.
- Full access, `-full`, is for whatever writes more than that, an application or an operator.
- Read-only, `-read`, is for monitoring.

The policies for a single namespace come in the same three kinds, named `-ns-acq`, `-ns-full` and
`-ns-read`. They do not allow a scan, which reads the whole table.

[ADR-152](152-acquire-policies-grant-item-actions.md) later changed what acquire-only allows. It now
allows writes under the partition key of a bucket, and none to config, entity, audit or version
records, with one exception that ADR-152 names.

## Considered Options

- **A fourth policy that can create entities and cannot set limits.** Nobody had a use for it.
