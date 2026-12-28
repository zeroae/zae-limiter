# ADR-013: Code and docs change together

Status: Accepted

Code and docs drift apart. A new option is missing from the reference, or a page describes an API
that was never built, and users find out when an example fails. So whoever changes the code updates
the docs that describe it, and whoever changes the docs checks them against the code. The rule covers
the whole project. `.claude/rules/docs-parity.md` says which changes need it, and
`.claude/agents/docs-updater.md` says which pages go with each kind of change.

## Considered Options

- **A rule for the CloudFormation template and its page alone.** We did this, and dropped it because
  contributors had to guess which pages went with any other change.
- **Docs generated from the CloudFormation template.** The template does not hold the explanations
  and the customization examples, so the page would lose them.
