# ADR-109: A storage backend declares which extra features it has

Status: Accepted

Storage backends differ. A SQLite backend would have no stack to deploy, and one that keeps
everything in memory would have no stream of changes. If every feature were required, a backend
would have to build some that make no sense for it. So `BackendCapabilities` has a flag for each of
five features that a backend may lack: audit logging, usage snapshots, infrastructure management,
change streams and batch operations.

Everything else in `RepositoryProtocol` ([ADR-108](108-repository-protocol.md)) is required, not
gated by a flag, unless its description there says it is optional. Parents and cascade are required,
for example.

The capability matrix has one row, because DynamoDB is the only backend that exists:

| Backend | Audit logging | Usage snapshots | Infrastructure management | Change streams | Batch operations |
|---|---|---|---|---|---|
| DynamoDB | yes | yes | yes | yes | yes |

## Considered Options

- **A separate protocol for each group of features.** One protocol with flags is simpler to use and
  to implement.

## Consequences

- `RateLimiter` reads only the flag for batch operations. Without it, the limiter reads the entity
  and its bucket in separate calls. The other four flags only inform a caller. The methods for audit
  events and usage snapshots are in the protocol all the same, so a backend without these features
  still has to define them.
