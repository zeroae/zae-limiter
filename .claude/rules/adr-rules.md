# ADRs

ADRs live in `docs/adr/` and follow [zae's ADR format](https://github.com/zeroae/skills/blob/main/plugins/zae/skills/domain-modeling/ADR-FORMAT.md).

- **Status**: an ADR is Accepted when its work is built, in the pull request that builds it.
- **Code and ADR disagree**: the code is the source of truth for what the app does. The ADR adds why.
- **A decision changes**: write a new ADR that lists the old approach under its Considered Options, and delete the old ADR.
- **Names**: existing file names and numbers stay. A new ADR is named `<milestone>-<nnn>-<slug>.md`.
- **Citations**: code, tests and `CLAUDE.md` cite ADR numbers and the labels inside ADRs ("ADR-145 I3", "ADR-151 decision 8"). Before you rewrite or replace an ADR, search for its number, and keep every cited label findable. Citations of a deleted ADR move to the ADR that replaces it.
