# ADR-152: Acquire policies grant the item actions they write with

Status: Accepted

AWS checks each item of a DynamoDB transaction against that item's own action, such as `PutItem` or
`UpdateItem`. IAM defines no action for the transaction itself. The acquire policies were first
written as if `TransactWriteItems` covered the writes. So an application that held only
`AcquireOnlyPolicy` could not write a bucket at all, and one that held only `NamespaceAcquirePolicy`
could not create one (#750).

So an acquire policy grants every item action that `acquire()` uses. These are the reads,
`ConditionCheckItem` for the owner check of [ADR-150](150-move-entity-to-new-parent.md), and
`PutItem` and `UpdateItem`. The two write actions are granted only where the partition key looks
like a bucket's (#756). Every item that `acquire()` writes is a bucket item, and a condition on the
partition key works also in a policy that covers all namespaces. So an application's role cannot
write config, entity records, audit events or the version record, apart from the gap named below
(#995).

Each namespace policy grants the item actions of its table-wide counterpart inside the principal's
namespace, without the table-wide `Scan` and `DescribeTable`. All three can also read the shared
prefix `_/`, and the full-access one can write there. No policy lists `TransactWriteItems`. The
policy names are those of [ADR-124](124-policy-rename-clarity.md), and the CloudFormation template
has the actions of each.

## Considered Options

- **Grant the two write actions on every item.** This was our first choice, because we believed that
  a policy for the whole table could not single out buckets. It would let an application's role
  write config and the version record.
- **Send every write of `acquire()` as a transaction.** The items would still need the same actions,
  and every write would cost twice as much.

## Consequences

- A principal that holds only an acquire policy cannot create entities, set limits, reset or top up
  a bucket, or run the first `Repository.open()`, which registers the namespace. Those need
  `FullAccessPolicy` or `NamespaceFullAccessPolicy`.
- This is least privilege, not a security boundary. A principal that may acquire can write its own
  bucket items, so it can raise their balances with a direct write.
- The operation records of [ADR-149](149-reset-and-top-up.md) share a bucket's partition key, so the
  grant reaches them too. A principal can write a false one, and a later reset or top-up with that
  key then does nothing.
- The table-wide policy allows the two write actions under every partition key with `/BUCKET#` in
  it. So the items of an entity whose ID contains this are within reach, its limits and audit events
  among them (#995).
- moto and LocalStack do not evaluate IAM. Only a test on real AWS shows that a policy grants too
  little.
