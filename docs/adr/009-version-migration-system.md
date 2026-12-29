# ADR-009: A version record in the table tells a client whether it fits

Status: Accepted

The client library, the Lambda functions and the stored data are upgraded at different times. When
nothing records what is deployed, a client cannot tell that it does not fit, and it may read or
write data wrongly without an error. So the table has a version record with the schema version, the
version of the Lambda code and the lowest client version allowed.

`Repository.open()`, `Repository.connect()` and `Repository.builder().build()` read the record. They
refuse a client below the lowest version allowed, and a client whose major version is not that of
the schema. When the Lambda code is older than the client, `open()` and `build()` update it unless
told not to, and `connect()` refuses.

This tracking does not by itself keep an older client out. It compares only the major version of the
schema, so it refuses no 0.x client. A writer that stores something an older client would misread
can raise the lowest version allowed. [ADR-141](141-reset-after-version-gate.md) does that for
limits with `reset_after`.

Changes to stored data are registered as migrations. Nothing in the library runs them by itself. An
operator calls `apply_migrations()`.

## Considered Options

- **Version tags on the stack alone.** The stack has them too, but an application needs
  CloudFormation permissions to read them. The policies that the library creates do not grant those.
- **A parameter in AWS Systems Manager.** An application would need one more service and permissions
  for it.

## Consequences

- The version is checked when a repository is opened. A process that is already running is not
  refused until it opens a repository again.
- A `Repository` made with its deprecated constructor does not run this check.
