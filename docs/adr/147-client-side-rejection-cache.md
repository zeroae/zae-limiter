# ADR-147: Reject from the last bucket state seen, never admit from it

Status: Accepted

DynamoDB charges for a conditional write even when its condition is false (#695). So a 429 costs a
write, and a client that loops on 429s uses up the write throughput of its partition. Those writes
debit nothing, not even `wcu`, the reserved limit that drives write sharding. Yet a speculative
write already returns the bucket's state, whether it succeeds or fails.

So the repository keeps the last state that it saw of each shard for `rejection_cache_ttl` seconds,
1 by default. Before a fast-path write, the limiter projects that state to now, with the arithmetic
of a fast rejection. When every shard is known to be too short for the request, it raises
`RateLimitExceeded` without calling DynamoDB. When only some shards are, the write goes to a random
one of the others ([ADR-134](134-random-shard-selection.md)). A soft limit never makes a shard
short, and a bypassed bucket is not kept ([ADR-151](151-non-enforcing-limits.md)). An
`acquire(limits=...)` does not use the cache.

The cache must never be the reason that a request is admitted. It may reject a request, or choose
the shard that a write goes to. It does not build the write that admits one. The fast path of
[ADR-154](154-fill-instant-fast-path.md) keeps a separate image of each shard, to choose which
conditional write to send. DynamoDB still decides that write.

For a child whose own cached state says that the resource cascades, the parent's shards are checked
by the same rule. Such a child is rejected for its own shortfall only while its parent is known not
to be disabled, because a disabled parent must answer with `ResourceDisabled`
([ADR-125](125-resource-disable.md)).

The [design note](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-10-06-rejection-cache-design.md)
has the numbered decisions that the code cites. The rule for cascades is its phase 2.

## Considered Options

- **Admit through one write built from the cached state (phase 3).** We built this (#700), and
  withdrew it before a release, because we reproduced ten over-admissions. Each came from a change
  or an input that the write's condition did not cover. It also saved little. The
  [withdrawal record](https://github.com/zeroae/zae-limiter/blob/main/docs/plans/2026-10-07-adr147-phase3-withdrawn.md)
  lists them, and says what a new proposal must show.
- **Trust the state with no age limit.** One refund that the process did not see could then block a
  quota until its next reset.
- **Reject when the shard that was drawn is short.** Another shard may still hold the tokens.
- **Read the bucket before writing.** A rejection would cost a read in place of a write, but every
  admission would pay for that read too.

## Consequences

- Each process can refuse a request for up to `rejection_cache_ttl` after tokens came back in a way
  that it cannot see, such as another process's refund, a limit raised elsewhere or an operator's
  reset.
- For the same time, a resource that another process disabled can answer with a 429 instead of
  `ResourceDisabled`. The request is refused in both cases.
- The cache belongs to one process. It saves nothing when a process sees an exhausted entity less
  than once per `rejection_cache_ttl`.
- A client that retries a 429 at once is no longer slowed by a round trip, so it can spin on its
  CPU. Callers should wait for `retry_after_seconds`.
