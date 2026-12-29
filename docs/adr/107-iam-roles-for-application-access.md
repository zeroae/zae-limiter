# ADR-107: The stack can create one IAM role for each kind of access

Status: Accepted

Those who use the table need different permissions. An application calls `acquire()`, an operator
changes config, and monitoring only reads. When each user had to write the policies, some of them
allowed too much and others missed an action that was needed. So the stack can create three roles:
app, admin and read-only. Each has the managed policy that fits it, which the stack creates anyway
([ADR-117](117-managed-policies-by-default.md)): acquire-only, full access or read-only
([ADR-124](124-policy-rename-clarity.md)).

The library and the CLI create the roles only on request, with `create_iam_roles=True` or
`--create-iam-roles`. The exported template creates them by default (#993). The roles give access to
the whole table. There is no role for the policies that are limited to one namespace.

## Considered Options

- **The three roles by default.** We did this, and dropped it because many users have roles of their
  own and need only the policies ([ADR-117](117-managed-policies-by-default.md)).
- **One role for every use.** An application would then have the right to delete config.
