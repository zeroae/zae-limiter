"""Version tracking and compatibility checking for zae-limiter infrastructure."""

from __future__ import annotations

import re
from dataclasses import dataclass

# Current schema version - increment when schema changes
# 0.7.0: Composite bucket items (ADR-114) + ADD-based writes (ADR-115)
# 0.8.0: Composite limit config items (ADR-114 for configs)
# 0.9.0: Bucket PK migration (GHSA-76rv) - per-(entity, resource, shard) partition keys
# 0.10.0: Local Secondary Indexes (ADR-123) - 5 LSI slots, odd=ALL / even=KEYS_ONLY
# 0.11.0: Fill instants (ADR-154) - dripping limits store `b_{name}_fi`, converted lazily
CURRENT_SCHEMA_VERSION = "0.11.0"

# The first release whose readers understand a `reset_after` limit (ADR-141).
# A client predating it cannot enforce one: the config is stored under `w_`
# (ADR-142), which it does not scan, so it enforces the level's other limits
# and ignores the session limit. The aggregator predating it over-admits (its
# shard clone mints a fresh share per new shard). Writers refuse
# to store one until the stack's `lambda_version` reaches it, and raise the
# record's `client_min_version` to it when they do (#638).
MIN_READER_VERSION_FOR_RESET_AFTER = "0.15.0"

# The first release whose readers understand a per-resource cascade policy
# (ADR-146), gated the same way. A limits provisioner predating it rebuilds a
# config item from the manifest without `cascade`, so its next apply erases a
# policy; a client predating it decides cascade from the entity's META and
# stamps that on the buckets it creates, undoing the policy there.
MIN_READER_VERSION_FOR_CASCADE_POLICY = "0.16.0"

# The first release whose readers keep soft limits and bypass (#467, #311,
# ADR-151). Gated like the cascade policy: a provisioner predating it erases
# the flags on its next full-replace apply.
MIN_READER_VERSION_FOR_NON_ENFORCING = "0.17.0"
# The first release whose writers carry the parent generation (`pgen`) on
# every bucket write of an entity's `parent_id` (ADR-150), gated the same way.
# A client predating it can owner-stamp the old parent onto a bucket after a
# move, with no generation pin, and a bucket that then only takes the fast path
# keeps debiting the old parent forever; a limits provisioner predating it can
# do the same from its cascade fan-out.
MIN_READER_VERSION_FOR_PARENT_MOVE = "0.17.0"

# The first release whose readers keep a quota top-up above the plan (ADR-149),
# gated the same way. A client or aggregator predating it clamps a quota shard
# to `C // gc` on its next pass, destroying the purchased `b_{name}_tu`
# allowance (under-admission of paid credit, never over-admission).
MIN_READER_VERSION_FOR_TOP_UP = "0.17.0"

# The first release whose clients guard a shard N>0 create on shard 0's count
# and bucket generation, and whose aggregator does the same for its clones and
# raises (ADR-157). A collapse lowers `shard_count`; a reader that predates the
# guard can still recreate a drained shard at the count it cached. Gated like
# the others, and `client_min_version` ratchets so such clients are refused at
# `open()`; a process already running is the documented hole (restart it).
MIN_READER_VERSION_FOR_COLLAPSE = "0.19.0"


@dataclass(frozen=True, order=False)
class ParsedVersion:
    """Parsed semantic version components."""

    major: int
    minor: int
    patch: int
    prerelease: str | None = None

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            return f"{base}-{self.prerelease}"
        return base

    def __lt__(self, other: ParsedVersion) -> bool:
        # Compare major.minor.patch first
        if (self.major, self.minor, self.patch) != (other.major, other.minor, other.patch):
            return (self.major, self.minor, self.patch) < (other.major, other.minor, other.patch)
        # Prerelease versions are less than release versions
        if self.prerelease and not other.prerelease:
            return True
        if not self.prerelease and other.prerelease:
            return False
        # Both have prerelease, compare lexically
        return (self.prerelease or "") < (other.prerelease or "")

    def __le__(self, other: ParsedVersion) -> bool:
        return self == other or self < other

    def __gt__(self, other: ParsedVersion) -> bool:
        return not self <= other

    def __ge__(self, other: ParsedVersion) -> bool:
        return not self < other


def parse_version(version_str: str) -> ParsedVersion:
    """
    Parse a semantic version string.

    Handles formats like:
    - "1.2.3"
    - "1.2.3-dev"
    - "1.2.3.dev123+gabcdef"
    - "0.1.0"
    - PEP 440 pre-releases, as hatch-vcs writes them: "0.15.0rc1", "0.15.0a2",
      "0.15.0b1", "0.15.0rc1.dev3+gabcdef" (#638) — the prerelease is "rc1",
      "a2", "b1", "rc1-dev"
    - a PEP 440 local label on a release: "0.15.0+d20260926" (dropped)
    - a **two-part** release, as hatch-vcs writes it when the checkout carries
      no tags at all (#655): "0.1.dev1+ge76be3284". hatch-vcs's fallback
      version is the bare ``fallback_version`` (``"0.1"`` for this project),
      so the release part here has only two components where every tagged
      build has three. Treated as ``X.Y.0`` — the missing component is filled
      with ``0``, the same reading PEP 440 itself gives an elided release
      segment. This also accepts a bare two-part release with no dev/pre
      suffix ("0.1"), which falls out of the same relaxed grammar rather than
      needing a special case, and is never worse than rejecting it outright.
      A two-part release combined with a PEP 440 pre-release tag directly
      ("0.15rc1", no third component) is **not** covered by this relaxation
      and still raises — the pre-release rewrite above only fires on a
      three-part release, and hatch-vcs's tagless fallback never carries one
      of these anyway. The distance number in a ``.devN`` suffix is not part
      of the result: every dev build of the same release compares equal
      regardless of ``N`` (``0.1.dev1+g...`` == ``0.1.dev999+g...``), since
      only the "dev" tag itself becomes the prerelease field.

    Args:
        version_str: Version string to parse

    Returns:
        ParsedVersion tuple

    Raises:
        ValueError: If version string is invalid
    """
    # Remove leading 'v' if present
    if version_str.startswith("v"):
        version_str = version_str[1:]

    # PEP 440 local label ("+gabcdef", "+unknown"): build metadata, not ordering.
    version_str = version_str.split("+", 1)[0]

    # Handle PEP 440 dev versions (e.g., "0.1.0.dev123+gabcdef")
    # Convert to semver-like format
    version_str = re.sub(r"\.dev\d+$", "-dev", version_str)

    # PEP 440 pre-release segment ("0.15.0rc1", "0.15.0rc1-dev") -> semver prerelease
    version_str = re.sub(r"^(\d+\.\d+\.\d+)(a|b|rc)(\d+)", r"\1-\2\3", version_str)

    # Match standard semver with optional prerelease. The patch component is
    # optional (#655): a tagless hatch-vcs build's release part has only two
    # numbers ("0.1-dev" after the .dev rewrite above), and a missing patch
    # is read as 0.
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:-(.+))?$", version_str)
    if not match:
        raise ValueError(f"Invalid version string: {version_str}")

    return ParsedVersion(
        major=int(match.group(1)),
        minor=int(match.group(2)),
        patch=int(match.group(3)) if match.group(3) is not None else 0,
        prerelease=match.group(4),
    )


@dataclass
class InfrastructureVersion:
    """Version information for deployed infrastructure."""

    schema_version: str
    lambda_version: str | None
    template_version: str | None
    client_min_version: str

    @classmethod
    def from_record(cls, record: dict[str, str | None]) -> InfrastructureVersion:
        """Create from a version record dictionary."""
        return cls(
            schema_version=record.get("schema_version") or "1.0.0",
            lambda_version=record.get("lambda_version"),
            template_version=record.get("template_version"),
            client_min_version=record.get("client_min_version") or "0.0.0",
        )


@dataclass
class CompatibilityResult:
    """Result of a version compatibility check."""

    is_compatible: bool
    requires_schema_migration: bool = False
    requires_lambda_update: bool = False
    requires_template_update: bool = False
    requires_client_upgrade: bool = False
    message: str = ""


def check_compatibility(
    client_version: str,
    infra_version: InfrastructureVersion,
) -> CompatibilityResult:
    """
    Check compatibility between client and infrastructure versions.

    Rules:
    - Major version mismatch in schema: Always incompatible (requires migration)
    - Client version < client_min_version: Incompatible (client too old)
    - Lambda version < client version: Lambda update available
    - Patch version differences: Always compatible

    Args:
        client_version: The client library version (e.g., "1.2.3")
        infra_version: The infrastructure version information

    Returns:
        CompatibilityResult with compatibility status and details
    """
    try:
        client = parse_version(client_version)
    except ValueError:
        return CompatibilityResult(
            is_compatible=False,
            message=f"Invalid client version: {client_version}",
        )

    try:
        schema = parse_version(infra_version.schema_version)
    except ValueError:
        return CompatibilityResult(
            is_compatible=False,
            message=f"Invalid schema version: {infra_version.schema_version}",
        )

    try:
        min_version = parse_version(infra_version.client_min_version)
    except ValueError:
        min_version = ParsedVersion(0, 0, 0)

    # Check if client meets minimum version requirement
    if client < min_version:
        return CompatibilityResult(
            is_compatible=False,
            requires_client_upgrade=True,
            message=(
                f"Client version {client_version} is below minimum required "
                f"version {infra_version.client_min_version}. Please upgrade."
            ),
        )

    # Check schema compatibility (major version must match)
    if client.major != schema.major:
        return CompatibilityResult(
            is_compatible=False,
            requires_schema_migration=True,
            message=(
                f"Schema version mismatch: client major version {client.major} "
                f"!= schema major version {schema.major}. "
                "Schema migration required."
            ),
        )

    # Check if Lambda needs update
    requires_lambda_update = False
    if infra_version.lambda_version:
        try:
            lambda_v = parse_version(infra_version.lambda_version)
            # Lambda update needed if client is newer (ignoring prerelease for comparison)
            client_release = ParsedVersion(client.major, client.minor, client.patch)
            lambda_release = ParsedVersion(lambda_v.major, lambda_v.minor, lambda_v.patch)
            requires_lambda_update = lambda_release < client_release
        except ValueError:
            # If Lambda version is invalid, suggest update
            requires_lambda_update = True

    if requires_lambda_update:
        return CompatibilityResult(
            is_compatible=True,  # Can still work, but update available
            requires_lambda_update=True,
            message=(
                f"Lambda update available: {infra_version.lambda_version} -> {client_version}"
            ),
        )

    # Fully compatible
    return CompatibilityResult(
        is_compatible=True,
        message="Client and infrastructure versions are compatible.",
    )


def _release(version: ParsedVersion) -> ParsedVersion:
    """The version with its prerelease tag dropped (``0.15.0-rc1`` -> ``0.15.0``)."""
    return ParsedVersion(version.major, version.minor, version.patch)


def reads_reset_after(
    lambda_version: str | None,
    own_version: str,
    minimum: str = MIN_READER_VERSION_FOR_RESET_AFTER,
) -> bool:
    """Whether a stack stamped ``lambda_version`` reads ``reset_after`` limits (#638).

    ``minimum`` names the release that introduced the feature; it defaults to
    ``reset_after``'s, and the cascade-policy gate (ADR-146) passes its own.

    True when the deployed Lambdas are at least
    :data:`MIN_READER_VERSION_FOR_RESET_AFTER`, compared on the release part
    only (a ``0.15.0`` release candidate counts, as it does for
    ``check_compatibility``'s Lambda comparison). Also true when the Lambdas
    are **exactly** the calling build: a build running this function
    understands ``reset_after`` by construction, and that is the only way a
    development build (``0.14.1.dev99+g…``, numbered below the release that
    introduces the feature) can prove it.

    A missing or unparseable ``lambda_version`` proves nothing, so it is False.
    """
    if lambda_version is None:
        return False
    if lambda_version == own_version:
        return True
    try:
        deployed = parse_version(lambda_version)
    except ValueError:
        return False
    return _release(deployed) >= parse_version(minimum)


def reset_after_refusal(record_found: bool, lambda_version: str | None) -> tuple[str, bool]:
    """The message and ``can_auto_update`` for a refused ``reset_after`` write (#638).

    One wording for the client and the provisioner. ``zae-limiter upgrade``
    (and ``Repository.open(auto_update=True)``) pushes new code to every Lambda
    the stack has and skips one it was deployed without (#644), so it is the
    remedy whether or not the stack has an aggregator or a provisioner.

    ``can_auto_update`` is True only for a known, old ``lambda_version``: that
    is the one case ``Repository.open(auto_update=True)`` repairs by itself.
    """
    minimum = MIN_READER_VERSION_FOR_RESET_AFTER
    if not record_found:
        return (
            "Refusing to store a reset_after limit: the stack has no version record, "
            f"so nothing proves its aggregator reads reset_after (added in {minimum}). "
            f"Re-run 'zae-limiter deploy' from {minimum} or later, which writes it.",
            False,
        )
    if lambda_version is None:
        return (
            "Refusing to store a reset_after limit: the version record does not say "
            "which Lambda code is deployed (it was initialized by a client that "
            "deployed none), so nothing proves the aggregator reads reset_after "
            f"(added in {minimum}). Run 'zae-limiter upgrade' to deploy it.",
            False,
        )
    return (
        "Refusing to store a reset_after limit: the deployed Lambdas predate "
        f"{minimum} and would misread it (the aggregator over-admits it). Run "
        "'zae-limiter upgrade' first, or open the stack with Repository.open() "
        "and auto_update=True.",
        True,
    )


def cascade_policy_refusal(record_found: bool, lambda_version: str | None) -> tuple[str, bool]:
    """The message and ``can_auto_update`` for a refused cascade-policy write (ADR-146).

    The ``reset_after_refusal`` contract, for the cascade policy.
    """
    minimum = MIN_READER_VERSION_FOR_CASCADE_POLICY
    if not record_found:
        return (
            "Refusing to store a cascade policy: the stack has no version record, so "
            f"nothing proves its limits provisioner keeps one (added in {minimum}). "
            f"Re-run 'zae-limiter deploy' from {minimum} or later, which writes it.",
            False,
        )
    if lambda_version is None:
        return (
            "Refusing to store a cascade policy: the version record does not say which "
            "Lambda code is deployed, so nothing proves the limits provisioner keeps "
            f"one (added in {minimum}). Run 'zae-limiter upgrade' to deploy it.",
            False,
        )
    return (
        f"Refusing to store a cascade policy: the deployed Lambdas predate {minimum} "
        "(the limits provisioner would erase it on its next apply). Run "
        "'zae-limiter upgrade' first, or open the stack with Repository.open() "
        "and auto_update=True.",
        True,
    )


def non_enforcing_refusal(record_found: bool, lambda_version: str | None) -> tuple[str, bool]:
    """The message and ``can_auto_update`` for a refused soft-limit or bypass write.

    The ``reset_after_refusal`` contract, for ADR-151 (#467, #311).
    """
    minimum = MIN_READER_VERSION_FOR_NON_ENFORCING
    if not record_found:
        return (
            "Refusing to store a soft limit or bypass: the stack has no version record, "
            f"so nothing proves its limits provisioner keeps one (added in {minimum}). "
            f"Re-run 'zae-limiter deploy' from {minimum} or later, which writes it.",
            False,
        )
    if lambda_version is None:
        return (
            "Refusing to store a soft limit or bypass: the version record does not say "
            "which Lambda code is deployed, so nothing proves the limits provisioner "
            f"keeps one (added in {minimum}). Run 'zae-limiter upgrade' to deploy it.",
            False,
        )
    return (
        f"Refusing to store a soft limit or bypass: the deployed Lambdas predate {minimum} "
        "(the limits provisioner would erase it on its next apply). Run "
        "'zae-limiter upgrade' first, or open the stack with Repository.open() "
        "and auto_update=True.",
        True,
    )


def parent_move_refusal(record_found: bool, lambda_version: str | None) -> tuple[str, bool]:
    """The message and ``can_auto_update`` for a refused move to a new parent (ADR-150).

    The ``reset_after_refusal`` contract, for ``set_parent``.
    """
    minimum = MIN_READER_VERSION_FOR_PARENT_MOVE
    if not record_found:
        return (
            "Refusing to move an entity to a new parent: the stack has no version record, "
            f"so nothing proves its limits provisioner keeps the move (added in {minimum}). "
            f"Re-run 'zae-limiter deploy' from {minimum} or later, which writes it.",
            False,
        )
    if lambda_version is None:
        return (
            "Refusing to move an entity to a new parent: the version record does not say "
            "which Lambda code is deployed, so nothing proves the limits provisioner keeps "
            f"the move (added in {minimum}). Run 'zae-limiter upgrade' to deploy it.",
            False,
        )
    return (
        "Refusing to move an entity to a new parent: the deployed Lambdas predate "
        f"{minimum} (the limits provisioner could stamp the old parent back). Run "
        "'zae-limiter upgrade' first, or open the stack with Repository.open() "
        "and auto_update=True.",
        True,
    )


def top_up_refusal(record_found: bool, lambda_version: str | None) -> tuple[str, bool]:
    """The message and ``can_auto_update`` for a refused top-up above the plan (ADR-149).

    The ``reset_after_refusal`` contract, for a quota top-up that raises a
    shard's ceiling (``b_{name}_tu``).
    """
    minimum = MIN_READER_VERSION_FOR_TOP_UP
    if not record_found:
        return (
            "Refusing to top up a quota above its plan: the stack has no version record, "
            f"so nothing proves its aggregator keeps the top-up (added in {minimum}). "
            f"Re-run 'zae-limiter deploy' from {minimum} or later, which writes it.",
            False,
        )
    if lambda_version is None:
        return (
            "Refusing to top up a quota above its plan: the version record does not say "
            "which Lambda code is deployed, so nothing proves the aggregator keeps the "
            f"top-up (added in {minimum}). Run 'zae-limiter upgrade' to deploy it.",
            False,
        )
    return (
        f"Refusing to top up a quota above its plan: the deployed Lambdas predate {minimum} "
        "(the aggregator would clamp the purchased allowance away). Run "
        "'zae-limiter upgrade' first, or open the stack with Repository.open() "
        "and auto_update=True.",
        True,
    )


def collapse_refusal(record_found: bool, lambda_version: str | None) -> tuple[str, bool]:
    """The message and ``can_auto_update`` for a refused shard collapse (ADR-157).

    The ``reset_after_refusal`` contract, for ``Repository.collapse_shards``.
    """
    minimum = MIN_READER_VERSION_FOR_COLLAPSE
    if not record_found:
        return (
            "Refusing to collapse shards: the stack has no version record, so nothing "
            f"proves its aggregator guards shard creation (added in {minimum}). "
            f"Re-run 'zae-limiter deploy' from {minimum} or later, which writes it.",
            False,
        )
    if lambda_version is None:
        return (
            "Refusing to collapse shards: the version record does not say which Lambda "
            f"code is deployed, so nothing proves the aggregator guards shard creation "
            f"(added in {minimum}). Run 'zae-limiter upgrade' to deploy it.",
            False,
        )
    return (
        f"Refusing to collapse shards: the deployed Lambdas predate {minimum} (the "
        "aggregator could recreate a drained shard from a late stream record). Run "
        "'zae-limiter upgrade' first, or open the stack with Repository.open() "
        "and auto_update=True.",
        True,
    )


def ratcheted_client_min_version(
    stored: str | None,
    own_version: str,
    minimum: str = MIN_READER_VERSION_FOR_RESET_AFTER,
) -> str | None:
    """The ``client_min_version`` a ``reset_after`` write must leave behind (#638 C).

    ``minimum`` is the feature's release; the cascade-policy gate (ADR-146)
    passes its own.

    Returns the new value to store, or None when the stored minimum is already
    high enough. **Never lowers it**: a stored minimum above the target is kept.

    The target is :data:`MIN_READER_VERSION_FOR_RESET_AFTER`, capped at the
    writer's own version. The cap matters only for a development build numbered
    below the release (``0.14.1.dev99``): raising the minimum above the writer
    would make the writer's own next ``open()`` refuse to start. An unparseable
    own version is not a floor anyone can compare against, so nothing is raised.
    """
    try:
        own = parse_version(own_version)
    except ValueError:
        return None
    target = minimum if own >= parse_version(minimum) else own_version
    try:
        current = parse_version(stored or "0.0.0")
    except ValueError:
        current = ParsedVersion(0, 0, 0)
    if parse_version(target) <= current:
        return None
    return target


def get_schema_version() -> str:
    """Get the current schema version."""
    return CURRENT_SCHEMA_VERSION
