# ADR-116: An IAM role is named after its stack and a short component

Status: Accepted

AWS allows 64 characters for the name of an IAM role. Each of the stack's roles used to have
`-aggregator-role` in its name, whatever the role was for, and some had another suffix after it. The
stack's name and `role_name_format` were checked one by one and not together. So a valid stack name
could still give a role name that was too long.

Now a role is named `<stack>-<component>`. The components are `aggr` for the aggregator, `prov` for
the provisioner, and `app`, `admin` and `read` for the roles that people and applications use. When
`role_name_format` is set, this name is put into it, and the result is checked before anything is
deployed.

A component has at most eight characters. The name of a stack has at most 55, so with a hyphen
between them the two always fit in 64. With the default role names, a component that a later release
adds will fit too, for every stack that exists by then.

## Considered Options

- **Number the roles, as in `role-1`.** An operator could not tell from the name what a role is for.

## Consequences

- With a `role_name_format` the eight characters are no guarantee. The check knows the components of
  today, and a longer one that is added later can make a name too long.
- The name of a component cannot change for stacks that exist. A new name means a new role, and
  `zae-limiter upgrade` refuses a template that replaces a resource.
