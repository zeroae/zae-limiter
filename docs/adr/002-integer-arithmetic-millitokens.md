# ADR-002: Token amounts in a bucket are integers, in millitokens

Status: Accepted

A bucket often refills by a fraction of a token. Floating-point numbers cannot hold most fractions
exactly, so each update could add a small error and the balance would drift. So a bucket item stores
its token amounts as integers, in millitokens. A millitoken is a thousandth of a token. The item
stores the refill rate as two integers, an amount and a period, and not as one fraction.

A limit that refills continuously stores no balance in a new bucket. It stores the instant at which
the bucket is full again, scaled so that it is still an exact integer
([ADR-154](154-fill-instant-fast-path.md)). A quota stores its balance in millitokens.

`acquire()` takes whole tokens, and limit config is stored in whole tokens.

## Considered Options

- **A finer unit, such as a millionth of a token.** A thousandth is fine enough for rate limits.

## Consequences

- An amount that does not divide evenly is rounded to a whole millitoken. Examples are a shard's
  share of a quota and a capacity scaled by a schedule.
