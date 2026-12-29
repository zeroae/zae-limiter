# ADR-011: A user-facing feature gets an API method and a CLI command

Status: Accepted

Developers call the Python API, and operators use the CLI. Early features were added to one of the
two, and people who used the other one missed them. So a new user-facing feature gets both a method
and a command, with similar names, unless it makes sense in one of them only. `acquire()` has no
command, because an application calls it for each request. Local development, load tests and
template export are commands only, because a person runs them from a terminal.
`.claude/rules/api-cli-parity.md` lists which kinds of feature need which.

## Considered Options

- **A CLI that only wraps API methods.** Some commands have no method to wrap, such as those that
  ask the user questions.

## Consequences

- No test checks the rule, and some features have one side only. `delete_entity()` has no command,
  and `limits plan`, `limits apply` and `limits diff` have no method.
