# ADR-117: The stack creates managed policies by default, and roles only on request

Status: Accepted

The stack used to create IAM roles for its users by default, with the permissions written into each
role. An operator who wanted to give those permissions to a role, a user or a group of their own had
to copy them out of the template.

So the stack creates managed policies, which can be attached to any of these. There are three for
the whole table, named `<stack>-acq`, `<stack>-full` and `<stack>-read`. Three more,
`<stack>-ns-acq`, `<stack>-ns-full` and `<stack>-ns-read`, are for a single namespace.
`policy_name_format` can change the names. [ADR-124](124-policy-rename-clarity.md) says what the
three kinds allow.

The roles are still there for a simple deployment. The library and the CLI create them only on
request, with `create_iam_roles` or `--create-iam-roles`. The exported template creates them by
default (#993). Each role attaches one of the policies for the whole table
([ADR-107](107-iam-roles-for-application-access.md)).

Some accounts do not let an operator create IAM resources. With `--no-iam` the stack creates no
policies and no roles. The Lambda functions need a role, so this also leaves both of them out. With
`--aggregator-role-arn` the aggregator is deployed after all, with a role that exists already. The
provisioner has no such option.

## Considered Options

- **Roles by default.** We did this, and dropped it because a role is of use only to what can take
  on that role. A policy can be attached to anything.
- **The policy documents as outputs of the stack.** The operator would have to copy JSON out of them
  and create the policy by hand.
