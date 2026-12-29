# ADR-108: A storage backend is any class with the methods of `RepositoryProtocol`

Status: Accepted

`RateLimiter` once built its own DynamoDB repository. A test could not replace it, and a second
storage backend would have needed changes inside the limiter. So storage and infrastructure are now
the job of a separate object, the repository, which is passed to `RateLimiter`. `RepositoryProtocol`
lists the methods a repository has. It is a Python `typing.Protocol`, so a class satisfies it by
having those methods, with no base class to inherit from.

Audit events and usage snapshots were first left out of the protocol as optional. They are in it
now. [ADR-109](109-backend-capability-matrix.md) says what a backend may still leave out.

The sync limiter has a protocol of its own, `SyncRepositoryProtocol`. It is generated from the async
one ([ADR-121](121-native-sync-unasync.md)).

## Considered Options

- **An abstract base class.** Every backend and every test double would have to inherit from it.
- **One protocol for async and sync.** We did this while the sync limiter wrapped the async one, and
  dropped it when the sync code became code of its own.

## Consequences

- The protocol is not frozen before version 1.0.0 (#260). A release can add a method or a keyword
  that `RateLimiter` needs, as version 0.17.0 did, and a backend without it then fails.
- The protocol was written around DynamoDB, and some of its members, such as `table_name` and
  `transact_write()`, have DynamoDB's names.
- A backend in another package still imports types from `zae_limiter`, such as `Limit` and
  `BucketState`.
- `isinstance()` with the protocol checks that the members exist, and not what arguments they take.
