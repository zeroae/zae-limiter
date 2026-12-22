"""Command-line interface for zae-limiter infrastructure management."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, cast

import click

from .infra.lambda_builder import get_package_info, write_lambda_package
from .infra.stack_manager import StackManager, pushed_or_absent, stack_lambdas_current
from .limits_cli import limits
from .loadtest.cli import loadtest
from .local import local
from .models import StackOptions
from .naming import DEFAULT_STACK_NAME

if TYPE_CHECKING:
    from datetime import timedelta

    from .models import Limit
    from .repository import Repository
    from .schedule import ScheduleEntry


def namespace_option(func: Callable[..., Any]) -> Callable[..., Any]:
    """Add --namespace / -N option for data-access commands."""
    return click.option(
        "--namespace",
        "-N",
        default="default",
        help='Namespace within the table (default: "default")',
    )(func)


def soft_option(func: Callable[..., Any]) -> Callable[..., Any]:
    """Add the repeatable ``--soft NAME`` option (#467, ADR-151 D11)."""
    return click.option(
        "--soft",
        "soft_names",
        multiple=True,
        metavar="NAME",
        help="Make the named limit soft: metered and debited, but never a reason to "
        "reject (repeatable). Must name a limit given with -l.",
    )(func)


def _apply_soft(limits: list[Any], soft_names: tuple[str, ...]) -> list[Any]:
    """Mark the limits named by ``--soft`` soft, or exit 1 on a name no ``-l`` gave."""
    from dataclasses import replace

    unknown = sorted(set(soft_names) - {limit.name for limit in limits})
    if unknown:
        click.echo(
            f"Error: --soft names {unknown} that no -l limit declares; "
            f"declared: {sorted(limit.name for limit in limits)}",
            err=True,
        )
        sys.exit(1)
    return [replace(limit, soft=True) if limit.name in soft_names else limit for limit in limits]


def _echo_disabled_status(disabled: bool | str | None) -> None:
    """Show a level's explicit ``disabled`` value (ADR-125, #311); nothing when it inherits."""
    if disabled == "bypass":
        click.echo("Status: BYPASSED")
    elif disabled is True:
        click.echo("Status: DISABLED")
    elif disabled is False:
        click.echo("Status: enabled (explicit override)")


async def _connect(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str = "default",
) -> Repository:
    """Open a repository with namespace resolution.

    Handles ValidationError and NamespaceNotFoundError with user-friendly messages.
    Always returns a valid Repository or exits with an error.

    For commands that intend to write only. This goes through
    ``Repository.open()``, which provisions a missing stack, registers a
    missing namespace and pushes Lambda code when the deployed version is
    behind. Every command that only reads uses :func:`_connect_read_only`
    (or, for ``check``/``version``/``status``, :func:`_open_read_only`) (#648).
    """
    from .exceptions import (
        NamespaceNotFoundError,
        StackOperationError,
        ValidationError,
        VersionMismatchError,
    )
    from .repository import Repository

    try:
        return await Repository.open(
            namespace, stack=name, region=region, endpoint_url=endpoint_url
        )
    except StackOperationError as e:
        # open() pushes Lambda code when the stack is behind; a push that
        # fails (e.g. AccessDenied) is reported with its reason, not as a
        # traceback (#644).
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except VersionMismatchError as e:
        # A client below the stack's client_min_version (#638). Caught here so
        # every command — `upgrade` above all, which would otherwise downgrade
        # the Lambdas the minimum protects — stops with the reason, not a
        # traceback.
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)
    except ValidationError as e:
        click.echo(f"Error: {e.reason}", err=True)
        sys.exit(1)
    except NamespaceNotFoundError:
        click.echo(f"Error: Namespace '{namespace}' not found.", err=True)
        sys.exit(1)


def _open_read_only(name: str, region: str | None, endpoint_url: str | None) -> Repository:
    """A Repository that cannot provision, for every read-only command (#646, #648).

    ``check``, ``version`` and ``status`` use it directly; every other
    read-only command goes through :func:`_connect_read_only`, which builds on it.

    Constructed directly rather than through ``open()``: nothing here resolves
    or registers a namespace, provisions a stack, writes the version record or
    updates a Lambda. With ``stack_options`` left unset, provisioning is
    structurally impossible, and the reporting commands' only I/O is
    :func:`_read_version_record`. Compatibility — including a client below
    ``client_min_version`` (#638) — is judged from that record by the command
    itself, so it is reported rather than acted on.
    """
    from .exceptions import ValidationError
    from .repository import Repository

    try:
        return Repository(name, region, endpoint_url, _skip_deprecation_warning=True)
    except ValidationError as e:
        click.echo(f"Error: {e.reason}", err=True)
        sys.exit(1)


async def _read_version_record(repo: Repository) -> dict[str, Any] | None:
    """The version record, or None when the table (or the record) is missing."""
    from botocore.exceptions import ClientError

    try:
        return await repo.get_version_record()
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            return None
        raise


async def _connect_read_only(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str | None = "default",
    *,
    require_current_lambdas: str | None = None,
) -> Repository:
    """A Repository for every command that does not intend to write (#648).

    ``Repository.connect()`` semantics — never provisions, registers, writes
    the version record or pushes Lambda code — with one difference: a Lambda
    behind the client is not an error for a command that only reads the
    table. ``connect()`` raises on it because an application may need the
    newer Lambda; ``entity get-limits`` does not. Built on
    :func:`_open_read_only`, the mechanism ``check``/``version``/``status``
    use (#646), so there is one read-only path, not two.

    Every refusal prints ``Error: ...`` and exits 1 before anything is read
    from the namespace:

    - **Stack missing** (the table does not exist): names the deploy command.
    - **Client below the stack's ``client_min_version``** (#638), or a
      schema that needs migration: refused, as ``connect()`` does. This
      includes a tagless checkout build (#655): it reads as ``0.1.0-dev``,
      which is a real, comparable version, so a ratcheted minimum (the
      ``reset_after`` gate) refuses it exactly as it refuses an old tagged
      client — fetch tags or use a tagged build, this is not a code fix.
      Nothing else about the versions is refused — a client or schema
      version that genuinely cannot be parsed (garbage, not the tagless
      form) passes, as it does through ``connect()``.
    - **Lambdas behind the client**, only when ``require_current_lambdas``
      names the command (``"plan"``/``"diff"``): those hand the manifest to
      the provisioner, and only a current one applies the reader-version
      gate (#638). An unknown ``lambda_version`` — no version record, or a
      record stamped by a client that deployed no Lambda code — is not
      current either. Plain reads proceed and change nothing.
    - **Namespace missing** (``namespace`` given and not registered): names
      the register command. ``namespace=None`` is for commands that read the
      namespace registry itself and need no namespace.

    Args:
        name: Stack name.
        region: AWS region, or None for the boto3 default.
        endpoint_url: Custom endpoint (e.g. LocalStack).
        namespace: Namespace to resolve, or None to stay at stack level.
        require_current_lambdas: The command to name in the "re-run the ..."
            advice when the stack's Lambdas must be current; None for plain
            reads.
    """
    from botocore.exceptions import ClientError

    from . import __version__
    from .exceptions import VersionMismatchError
    from .version import InfrastructureVersion, check_compatibility

    repo = _open_read_only(name, region, endpoint_url)

    def _refuse(message: str) -> NoReturn:
        click.echo(f"Error: {message}", err=True)
        sys.exit(1)

    try:
        try:
            record = await repo.get_version_record()
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            client = await repo._get_client()
            where = region or client.meta.region_name or "the default region"
            _refuse(
                f"Stack '{name}' not found in {where}. "
                f"Deploy it with 'zae-limiter deploy -n {name}'."
            )

        lambda_version = record.get("lambda_version") if record else None
        lambdas_current = False
        if record is not None:
            repo._remember_lambda_version(lambda_version)
            infra_version = InfrastructureVersion.from_record(record)
            compat = check_compatibility(__version__, infra_version)
            if compat.requires_client_upgrade:
                _refuse(
                    str(
                        VersionMismatchError(
                            client_version=__version__,
                            schema_version=infra_version.schema_version,
                            lambda_version=infra_version.lambda_version,
                            message=compat.message,
                            can_auto_update=False,
                        )
                    )
                )
            if compat.requires_schema_migration:
                _refuse(compat.message)
            # Any other incompatibility is a genuinely unparseable client or
            # schema version (garbage, not the tagless checkout form — since
            # #655 that reads as a real ``0.1.0-dev`` and is refused above by
            # the ``requires_client_upgrade`` branch when it is below the
            # stack's minimum). ``connect()`` accepts a truly unparseable
            # version, and so does a read: nothing here writes, so there is
            # nothing to protect. It stops check_compatibility before it
            # compares the Lambda, so a stamped Lambda reads as current:
            # plan/diff refuse only a Lambda known to be behind, or unknown.
            lambdas_current = lambda_version is not None and not compat.requires_lambda_update

        if require_current_lambdas is not None and not lambdas_current:
            _refuse(
                f"the stack's Lambdas run {lambda_version or 'unknown'}; "
                f"this client is {__version__}. Run 'zae-limiter upgrade -n {name}' first, "
                f"then re-run the {require_current_lambdas}."
            )

        if namespace is not None:
            namespace_id = await repo._resolve_namespace(namespace)
            if namespace_id is None:
                _refuse(
                    f"Namespace '{namespace}' not found. "
                    f"Register it with 'zae-limiter namespace register {namespace}'."
                )
            repo._namespace_id = namespace_id
            repo._namespace_name = namespace
            repo._reinitialize_config_cache(namespace_id)
    except BaseException:
        await repo.close()
        raise

    repo._auto_update = False
    repo._builder_initialized = True
    return repo


@click.group()
@click.version_option()
def cli() -> None:
    """zae-limiter infrastructure management CLI."""
    pass


@cli.command(
    epilog="""\b
Examples:
    \b
    # Basic deployment
    zae-limiter deploy --name my-app --region us-east-1
    \b
    # Production with deletion protection and tracing
    zae-limiter deploy --name prod --region us-east-1 \\
        --enable-deletion-protection --enable-tracing
    \b
    # Without Lambda aggregator (table only)
    zae-limiter deploy --name simple --no-aggregator
    \b
    # LocalStack development
    zae-limiter deploy --name dev \\
        --endpoint-url http://localhost:4566
    \b
    # Enterprise with permission boundary
    zae-limiter deploy --name prod \\
        --permission-boundary arn:aws:iam::aws:policy/PowerUserAccess \\
        --role-name-format "pb-{}-PowerUser"
"""
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Resource identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
@click.option(
    "--snapshot-windows",
    default="hourly,daily",
    help="Comma-separated list of snapshot windows",
)
@click.option(
    "--usage-retention-days",
    default=90,
    type=int,
    help="Number of days to retain usage snapshots",
)
@click.option(
    "--audit-retention-days",
    default=90,
    type=int,
    help="Number of days to retain audit records (default: 90)",
)
@click.option(
    "--enable-aggregator/--no-aggregator",
    default=True,
    help="Deploy Lambda aggregator for usage snapshots",
)
@click.option(
    "--enable-provisioner/--no-provisioner",
    default=True,
    help="Deploy Lambda provisioner for declarative limits",
)
@click.option(
    "--pitr-recovery-days",
    type=int,
    help="Point-in-Time Recovery period in days (1-35, default: AWS default of 35)",
)
@click.option(
    "--log-retention-days",
    default="30",
    type=click.Choice(
        [
            "1",
            "3",
            "5",
            "7",
            "14",
            "30",
            "60",
            "90",
            "120",
            "150",
            "180",
            "365",
            "400",
            "545",
            "731",
            "1096",
            "1827",
            "2192",
            "2557",
            "2922",
            "3288",
            "3653",
        ]
    ),
    help="Number of days to retain Lambda logs (CloudWatch standard retention periods)",
)
@click.option(
    "--lambda-timeout",
    type=click.IntRange(1, 900),
    default=60,
    help="Lambda timeout in seconds (1-900, default: 60)",
)
@click.option(
    "--lambda-memory",
    type=click.IntRange(128, 3008),
    default=256,
    help="Lambda memory size in MB (128-3008, default: 256)",
)
@click.option(
    "--enable-alarms/--no-alarms",
    default=True,
    help="Deploy CloudWatch alarms for monitoring (default: enabled)",
)
@click.option(
    "--alarm-sns-topic",
    type=str,
    default=None,
    help="SNS topic ARN for alarm notifications (optional)",
)
@click.option(
    "--lambda-duration-threshold-pct",
    type=click.IntRange(1, 100),
    default=80,
    help="Lambda duration alarm threshold as percentage of timeout (1-100, default: 80)",
)
@click.option(
    "--wait/--no-wait",
    default=True,
    help="Wait for stack creation to complete",
)
@click.option(
    "--permission-boundary",
    type=str,
    default=None,
    help="IAM permission boundary for Lambda role (policy name or full ARN)",
)
@click.option(
    "--role-name-format",
    type=str,
    default=None,
    help=(
        "Format template for role name. "
        "Use {} as placeholder for default name. "
        "Example: 'pb-{}' produces 'pb-mystack-aggr'."
    ),
)
@click.option(
    "--policy-name-format",
    type=str,
    default=None,
    help=(
        "Format template for managed policy name. "
        "Use {} as placeholder for default name. "
        "Example: 'pb-{}' produces 'pb-mystack-app'."
    ),
)
@click.option(
    "--enable-audit-archival/--no-audit-archival",
    default=True,
    help="Archive expired audit events to S3 (default: enabled)",
)
@click.option(
    "--audit-archive-glacier-days",
    type=click.IntRange(1, 3650),
    default=90,
    help="Days before transitioning audit archives to Glacier Instant Retrieval (default: 90)",
)
@click.option(
    "--enable-tracing/--no-tracing",
    default=False,
    help="Enable AWS X-Ray tracing for Lambda aggregator (default: disabled)",
)
@click.option(
    "--create-iam-roles/--no-create-iam-roles",
    "create_iam_roles",
    default=False,
    help="Create App/Admin/ReadOnly IAM roles (default: disabled). Policies always created.",
)
@click.option(
    "--iam/--no-iam",
    "create_iam",
    default=True,
    help="Create IAM resources (policies, roles). --no-iam skips all IAM.",
)
@click.option(
    "--aggregator-role-arn",
    type=str,
    default=None,
    help="Use existing IAM role ARN for Lambda aggregator (enables aggregator with --no-iam).",
)
@click.option(
    "--enable-deletion-protection/--no-deletion-protection",
    default=False,
    help="Enable DynamoDB table deletion protection (default: disabled)",
)
@click.option(
    "--tag",
    "-t",
    "tags",
    multiple=True,
    help="User-defined tag in KEY=VALUE format. Can be specified multiple times.",
)
def deploy(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    snapshot_windows: str,
    usage_retention_days: int,
    audit_retention_days: int,
    enable_aggregator: bool,
    enable_provisioner: bool,
    pitr_recovery_days: int | None,
    log_retention_days: str,
    lambda_timeout: int,
    lambda_memory: int,
    enable_alarms: bool,
    alarm_sns_topic: str | None,
    lambda_duration_threshold_pct: int,
    wait: bool,
    permission_boundary: str | None,
    role_name_format: str | None,
    policy_name_format: str | None,
    enable_audit_archival: bool,
    audit_archive_glacier_days: int,
    enable_tracing: bool,
    create_iam_roles: bool,
    create_iam: bool,
    aggregator_role_arn: str | None,
    enable_deletion_protection: bool,
    tags: tuple[str, ...],
) -> None:
    """Deploy CloudFormation stack with DynamoDB table and Lambda aggregator.

    Creates or updates infrastructure including DynamoDB table, Lambda aggregator
    for usage snapshots, CloudWatch alarms, and IAM roles. On first deploy, also
    registers the "default" namespace. The stack is idempotent - running deploy
    again updates existing resources.

    \f

    **Examples:**
        ```bash
        # Basic deployment
        zae-limiter deploy --name my-app --region us-east-1

        # Production with deletion protection and tracing
        zae-limiter deploy --name prod --region us-east-1 \\
            --enable-deletion-protection --enable-tracing

        # Without Lambda aggregator (table only)
        zae-limiter deploy --name simple --no-aggregator

        # LocalStack development
        zae-limiter deploy --name dev \\
            --endpoint-url http://localhost:4566

        # Enterprise with permission boundary
        zae-limiter deploy --name prod \\
            --permission-boundary arn:aws:iam::aws:policy/PowerUserAccess \\
            --role-name-format "pb-{}-PowerUser"
        ```
    """
    from .exceptions import ValidationError

    # Validate conflicting flags
    if not create_iam and create_iam_roles:
        click.echo("Error: --create-iam-roles cannot be used with --no-iam", err=True)
        sys.exit(1)

    # Auto-disable aggregator with --no-iam unless external role provided
    effective_enable_aggregator = enable_aggregator
    if not create_iam and enable_aggregator and not aggregator_role_arn:
        click.echo(
            "Note: --no-iam disables aggregator (no IAM role). "
            "Use --aggregator-role-arn to provide an external role."
        )
        effective_enable_aggregator = False

    # Auto-disable provisioner with --no-iam (provisioner Lambda needs an IAM role)
    effective_enable_provisioner = enable_provisioner
    if not create_iam and enable_provisioner:
        click.echo("Note: --no-iam disables the limits provisioner (no IAM role).")
        effective_enable_provisioner = False

    try:
        manager = StackManager(name, region, endpoint_url)
    except ValidationError as e:
        click.echo(f"Error: {e.reason}", err=True)
        sys.exit(1)

    async def _deploy() -> None:
        async with manager:
            # Parse user-defined tags
            user_tags: dict[str, str] | None = None
            if tags:
                user_tags = {}
                for tag_str in tags:
                    if "=" not in tag_str:
                        click.echo(
                            f"Error: Invalid tag format '{tag_str}'. Use KEY=VALUE.",
                            err=True,
                        )
                        sys.exit(1)
                    key, value = tag_str.split("=", 1)
                    user_tags[key] = value

            # Build StackOptions from CLI arguments
            stack_options = StackOptions(
                snapshot_windows=snapshot_windows,
                usage_retention_days=usage_retention_days,
                audit_retention_days=audit_retention_days,
                enable_aggregator=effective_enable_aggregator,
                enable_provisioner=effective_enable_provisioner,
                pitr_recovery_days=pitr_recovery_days,
                log_retention_days=int(log_retention_days),
                lambda_timeout=lambda_timeout,
                lambda_memory=lambda_memory,
                enable_alarms=enable_alarms,
                alarm_sns_topic=alarm_sns_topic,
                lambda_duration_threshold_pct=lambda_duration_threshold_pct,
                permission_boundary=permission_boundary,
                role_name_format=role_name_format,
                policy_name_format=policy_name_format,
                enable_audit_archival=enable_audit_archival,
                audit_archive_glacier_days=audit_archive_glacier_days,
                enable_tracing=enable_tracing,
                create_iam_roles=create_iam_roles,
                create_iam=create_iam,
                aggregator_role_arn=aggregator_role_arn,
                enable_deletion_protection=enable_deletion_protection,
                tags=user_tags,
            )

            click.echo(f"Deploying stack: {manager.stack_name}")
            click.echo(f"  Table name: {manager.table_name}")
            click.echo(f"  Region: {region or 'default'}")
            click.echo(f"  Snapshot windows: {stack_options.snapshot_windows}")
            click.echo(f"  Usage retention days: {stack_options.usage_retention_days}")
            click.echo(f"  Audit retention days: {stack_options.audit_retention_days}")
            click.echo(
                f"  Aggregator: {'enabled' if stack_options.enable_aggregator else 'disabled'}"
            )
            provisioner_status = "enabled" if stack_options.enable_provisioner else "disabled"
            click.echo(f"  Provisioner: {provisioner_status}")
            if stack_options.enable_aggregator:
                click.echo(f"  Lambda timeout: {stack_options.lambda_timeout}s")
                click.echo(f"  Lambda memory: {stack_options.lambda_memory}MB")
                click.echo(
                    f"  X-Ray tracing: {'enabled' if stack_options.enable_tracing else 'disabled'}"
                )
            click.echo(f"  Alarms: {'enabled' if stack_options.enable_alarms else 'disabled'}")
            if stack_options.enable_alarms and stack_options.alarm_sns_topic:
                click.echo(f"  Alarm SNS topic: {stack_options.alarm_sns_topic}")
            click.echo(f"  IAM resources: {'enabled' if stack_options.create_iam else 'disabled'}")
            if stack_options.create_iam:
                click.echo(
                    f"  IAM roles: {'enabled' if stack_options.create_iam_roles else 'disabled'}"
                )
            if stack_options.aggregator_role_arn:
                click.echo(f"  External role: {stack_options.aggregator_role_arn}")
            deletion_protection_status = (
                "enabled" if stack_options.enable_deletion_protection else "disabled"
            )
            click.echo(f"  Deletion protection: {deletion_protection_status}")
            if stack_options.enable_aggregator:
                archival_status = "enabled" if stack_options.enable_audit_archival else "disabled"
                click.echo(f"  Audit archival: {archival_status}")
                if stack_options.enable_audit_archival:
                    click.echo(
                        f"  Glacier transition: {stack_options.audit_archive_glacier_days} days"
                    )
            if stack_options.tags:
                click.echo(f"  Tags: {len(stack_options.tags)} user-defined")
                for k, v in stack_options.tags.items():
                    click.echo(f"    {k}={v}")
            click.echo()

            try:
                # Step 1: Create CloudFormation stack
                result = await manager.create_stack(
                    stack_options=stack_options,
                    wait=wait,
                )

                status = result.get("status", "unknown")
                click.echo(f"✓ Stack {status.lower().replace('_', ' ')}")
                # #638: what this deploy pushed, for the stamp in step 4.
                aggregator_pushed = False
                provisioner_pushed = False

                if result.get("stack_id"):
                    click.echo(f"  Stack ID: {result['stack_id']}")

                # Step 2: Deploy Lambda code if aggregator is enabled
                if stack_options.enable_aggregator and wait:
                    click.echo()
                    click.echo("Deploying Lambda function code...")

                    try:
                        lambda_result = await manager.deploy_lambda_code(wait=True)
                        aggregator_pushed = True

                        if lambda_result.get("status") == "deployed":
                            size_kb = lambda_result.get("size_bytes", 0) / 1024
                            click.echo(f"✓ Lambda code deployed ({size_kb:.1f} KB)")
                            click.echo(f"  Function ARN: {lambda_result['function_arn']}")
                            click.echo(f"  Code SHA256: {lambda_result['code_sha256'][:16]}...")
                            if lambda_result.get("esm_ready"):
                                click.echo("✓ Event Source Mapping ready")
                    except Exception as e:
                        click.echo(f"⚠️  Lambda deployment failed: {e}", err=True)
                        click.echo(
                            "  Stack was created successfully, but Lambda code "
                            "needs manual deployment.",
                            err=True,
                        )
                        sys.exit(1)

                # Step 3: Deploy provisioner Lambda code if the provisioner is enabled
                if stack_options.enable_provisioner and wait:
                    click.echo()
                    click.echo("Deploying provisioner Lambda function code...")

                    try:
                        provisioner_result = await manager.deploy_provisioner_code(wait=True)
                        provisioner_pushed = True

                        if provisioner_result.get("status") == "deployed":
                            size_kb = provisioner_result.get("size_bytes", 0) / 1024
                            click.echo(f"✓ Provisioner code deployed ({size_kb:.1f} KB)")
                            click.echo(f"  Function ARN: {provisioner_result['function_arn']}")
                    except Exception as e:
                        click.echo(f"⚠️  Provisioner deployment failed: {e}", err=True)
                        click.echo(
                            "  Stack was created successfully, but provisioner code "
                            "needs manual deployment.",
                            err=True,
                        )
                        sys.exit(1)

                # Step 4: Initialize version record in DynamoDB
                if wait:
                    from . import __version__
                    from .repository import Repository
                    from .version import get_schema_version

                    click.echo()
                    click.echo("Initializing version record...")

                    repo = Repository(
                        manager.table_name, region, endpoint_url, _skip_deprecation_warning=True
                    )
                    try:
                        lambda_version: str | None = __version__
                        # #638: claim this build only when no Lambda older than
                        # it can remain (stack_lambdas_current); otherwise keep
                        # the stored stamp.
                        if not await stack_lambdas_current(
                            created=result.get("created") is True,
                            aggregator_pushed=aggregator_pushed,
                            provisioner_pushed=provisioner_pushed,
                            aggregator_exists=manager.aggregator_exists,
                            provisioner_exists=manager.provisioner_exists,
                        ):
                            stored = await repo.get_version_record()
                            lambda_version = (stored or {}).get("lambda_version")
                        # client_min_version is left as stored (#638): a
                        # redeploy must never lower a raised minimum.
                        await repo.set_version_record(
                            schema_version=get_schema_version(),
                            lambda_version=lambda_version,
                            updated_by=f"cli:{__version__}",
                        )
                        click.echo(f"✓ Version record initialized (schema {get_schema_version()})")

                        # Step 5: Register "default" namespace
                        await repo.register_namespace("default")
                        click.echo("✓ Default namespace registered")
                    finally:
                        # The enclosing handler calls sys.exit(1), so without this
                        # the client session leaks on any failure in steps 4-5.
                        await repo.close()

                if not wait:
                    click.echo()
                    click.echo("Stack creation initiated. Use 'status' command to check progress.")
                    click.echo(
                        "Note: Lambda code will not be deployed until stack is ready. "
                        "Run 'zae-limiter deploy' again with --wait to deploy Lambda."
                    )

            except Exception as e:
                click.echo(f"✗ Deployment failed: {e}", err=True)
                sys.exit(1)

    asyncio.run(_deploy())


@cli.command(
    epilog="""\b
Examples:
    \b
    # Delete with confirmation prompt
    zae-limiter delete --name my-app --region us-east-1
    \b
    # Skip confirmation (for scripts)
    zae-limiter delete --name my-app --yes
    \b
    # Delete without waiting
    zae-limiter delete --name my-app --no-wait
"""
)
@click.option(
    "--name",
    "-n",
    required=True,
    help="Resource identifier used as the CloudFormation stack name",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
@click.option(
    "--wait/--no-wait",
    default=True,
    help="Wait for stack deletion to complete",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompt",
)
def delete(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    wait: bool,
    yes: bool,
) -> None:
    """Delete CloudFormation stack and all resources.

    Removes the DynamoDB table, Lambda function, IAM roles, and all associated
    resources. This action cannot be undone - all data will be permanently lost.

    With --wait, a stack that ends in DELETE_FAILED is deleted once more before
    the command fails: DynamoDB occasionally answers a table delete with a
    transient internal error that a second attempt clears.

    \f

    **Examples:**
        ```bash
        # Delete with confirmation prompt
        zae-limiter delete --name my-app --region us-east-1

        # Skip confirmation (for scripts)
        zae-limiter delete --name my-app --yes

        # Delete without waiting
        zae-limiter delete --name my-app --no-wait
        ```

    !!! warning "Data Loss"
        Deleting a stack removes the DynamoDB table and all its data.
        This action cannot be undone.
    """
    from .exceptions import ValidationError
    from .naming import normalize_name

    try:
        normalized_name = normalize_name(name)
    except ValidationError as e:
        click.echo(f"Error: {e.reason}", err=True)
        sys.exit(1)

    if not yes:
        click.confirm(
            f"Are you sure you want to delete stack '{normalized_name}'?",
            abort=True,
        )

    async def _delete() -> None:
        async with StackManager(name, region, endpoint_url) as manager:
            click.echo(f"Deleting stack: {manager.stack_name}")

            try:
                await manager.delete_stack(stack_name=manager.stack_name, wait=wait)

                if wait:
                    click.echo(f"✓ Stack '{manager.stack_name}' deleted successfully")
                else:
                    click.echo("Stack deletion initiated. Use 'status' command to check progress.")

            except Exception as e:
                click.echo(f"✗ Deletion failed: {e}", err=True)
                sys.exit(1)

    asyncio.run(_delete())


@cli.command(
    epilog="""\b
Examples:
    \b
    # Export to file
    zae-limiter cfn-template --output template.yaml
    \b
    # Pipe to stdout
    zae-limiter cfn-template > template.yaml
    \b
    # View in pager
    zae-limiter cfn-template | less
"""
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    help="Output file (default: stdout)",
)
def cfn_template(output: str | None) -> None:
    """Export CloudFormation template for custom deployment.

    Outputs the raw CloudFormation YAML template for manual deployment,
    integration with CDK/Terraform, or customization.

    \f

    **Examples:**
        ```bash
        # Export to file
        zae-limiter cfn-template --output template.yaml

        # Pipe to stdout
        zae-limiter cfn-template > template.yaml

        # View in pager
        zae-limiter cfn-template | less
        ```
    """
    try:
        template_path = Path(__file__).parent / "infra" / "cfn_template.yaml"

        if not template_path.exists():
            click.echo(f"✗ Template not found: {template_path}", err=True)
            sys.exit(1)

        content = template_path.read_text()

        if output:
            output_path = Path(output)
            output_path.write_text(content)
            click.echo(f"✓ Template exported to: {output}")
        else:
            click.echo(content)

    except Exception as e:
        click.echo(f"✗ Failed to export template: {e}", err=True)
        sys.exit(1)


@cli.command(
    "lambda-export",
    epilog="""\b
Examples:
    \b
    # Export Lambda package
    zae-limiter lambda-export --output lambda.zip
    \b
    # Show package info without building
    zae-limiter lambda-export --info
    \b
    # Overwrite existing file
    zae-limiter lambda-export --force
""",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    default="lambda.zip",
    help="Output file path (default: lambda.zip)",
)
@click.option(
    "--info",
    is_flag=True,
    help="Show package information without building",
)
@click.option(
    "--force",
    "-f",
    is_flag=True,
    help="Overwrite existing file without prompting",
)
def lambda_export(output: str, info: bool, force: bool) -> None:
    """Export Lambda deployment package for custom deployment.

    Creates a ZIP file containing the Lambda aggregator code for manual
    deployment or inspection. Useful for custom deployment pipelines.

    \f

    **Examples:**
        ```bash
        # Export Lambda package
        zae-limiter lambda-export --output lambda.zip

        # Show package info without building
        zae-limiter lambda-export --info

        # Overwrite existing file
        zae-limiter lambda-export --force
        ```

    **Sample Output (--info):**
        ```
        Lambda Package Information
        ==========================

        Package path:      /path/to/zae_limiter_aggregator
        Python files:      4
        Uncompressed size: 24.5 KB
        Handler:           zae_limiter_aggregator.handler.handler
        Dependencies:      1
          - aws-lambda-powertools
        ```
    """
    try:
        if info:
            # Show package info without building
            pkg_info = get_package_info()
            click.echo()
            click.echo("Lambda Package Information")
            click.echo("=" * 26)
            click.echo()
            click.echo(f"Package path:      {pkg_info['package_path']}")
            click.echo(f"Python files:      {pkg_info['python_files']}")
            size_bytes = pkg_info["uncompressed_size"]
            assert isinstance(size_bytes, int)
            click.echo(f"Uncompressed size: {size_bytes / 1024:.1f} KB")
            click.echo(f"Handler:           {pkg_info['handler']}")
            deps = pkg_info.get("runtime_dependencies", [])
            assert isinstance(deps, list)
            if deps:
                click.echo(f"Dependencies:      {len(deps)}")
                for dep in deps:
                    click.echo(f"  - {dep}")
            click.echo()
            return

        output_path = Path(output)

        # Check if file exists
        if output_path.exists() and not force:
            click.echo(f"File already exists: {output_path}", err=True)
            click.echo("Use --force to overwrite.", err=True)
            sys.exit(1)

        # Build and write the package
        size_bytes = write_lambda_package(output_path)
        size_kb = size_bytes / 1024

        click.echo(f"✓ Exported Lambda package to: {output_path} ({size_kb:.1f} KB)")

    except Exception as e:
        click.echo(f"✗ Failed to export Lambda package: {e}", err=True)
        sys.exit(1)


def _format_size(size_bytes: int | None) -> str:
    """Format size in bytes to human-readable format."""
    if size_bytes is None:
        return "N/A"
    if size_bytes < 1024:
        return f"~{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"~{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"~{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"~{size_bytes / (1024 * 1024 * 1024):.1f} GB"


def _format_count(count: int | None) -> str:
    """Format item count to human-readable format."""
    if count is None:
        return "N/A"
    if count < 1000:
        return f"~{count:,}"
    elif count < 1000000:
        return f"~{count / 1000:.1f}K"
    else:
        return f"~{count / 1000000:.1f}M"


@cli.command(
    epilog="""\b
Examples:
    \b
    zae-limiter status --name my-app --region us-east-1
    \b
    zae-limiter status --name dev --endpoint-url http://localhost:4566
"""
)
@click.option(
    "--name",
    "-n",
    required=True,
    help="Resource identifier used as the CloudFormation stack name",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
def status(name: str, region: str | None, endpoint_url: str | None) -> None:
    """Get comprehensive status of rate limiter infrastructure.

    Shows connectivity, stack status, version compatibility, table metrics,
    and IAM role ARNs. Read-only operation - does not modify any resources.

    \f

    **Examples:**
        ```bash
        zae-limiter status --name my-app --region us-east-1
        zae-limiter status --name dev --endpoint-url http://localhost:4566
        ```

    **Sample Output:**
        ```
        Status: my-app
        ==================================================

        Connectivity
          Available:     ✓ Yes
          Latency:       42ms
          Region:        us-east-1

        Infrastructure
          Stack:         CREATE_COMPLETE
          Table:         ACTIVE
          Aggregator:    Enabled
          Provisioner:   Enabled

        Versions
          Client:        0.6.0
          Schema:        0.6.0
          Lambda:        0.6.0

        Table Metrics
          Items:         1,234
          Size:          256 KB

        ✓ Infrastructure is ready
        ```
    """
    import time

    from . import __version__
    from .exceptions import ValidationError
    from .naming import normalize_name

    try:
        stack_name = normalize_name(name)
    except ValidationError as e:
        click.echo(f"Error: {e.reason}", err=True)
        sys.exit(1)

    async def _status() -> None:
        # Initialize status values
        available = False
        latency_ms: float | None = None
        cfn_status: str | None = None
        table_status: str | None = None
        # None means the stack outputs could not be read, so we cannot tell
        aggregator_enabled: bool | None = None
        provisioner_enabled: bool | None = None
        schema_version: str | None = None
        lambda_version: str | None = None
        table_item_count: int | None = None
        table_size_bytes: int | None = None
        role_arns: dict[str, str] = {}

        # Get CloudFormation stack status and outputs (read-only)
        try:
            async with StackManager(stack_name, region, endpoint_url) as manager:
                cfn_status = await manager.get_stack_status(stack_name)
                # Get stack outputs for role ARNs if stack exists and is complete
                if cfn_status and "COMPLETE" in cfn_status:
                    try:
                        client = await manager._get_client()
                        response = await client.describe_stacks(StackName=stack_name)
                        if response.get("Stacks"):
                            outputs = response["Stacks"][0].get("Outputs", [])
                            output_keys = set()
                            for output in outputs:
                                key = output.get("OutputKey", "")
                                value = output.get("OutputValue", "")
                                output_keys.add(key)
                                if key in ("AppRoleArn", "AdminRoleArn", "ReadOnlyRoleArn"):
                                    role_arns[key] = value
                            # Both function-name outputs are conditioned on their
                            # Deploy*Lambda condition, so an output's presence is
                            # exactly whether CloudFormation created that function.
                            aggregator_enabled = "AggregatorFunctionName" in output_keys
                            provisioner_enabled = "ProvisionerFunctionName" in output_keys
                    except Exception:
                        pass  # Stack outputs unavailable
        except Exception:
            pass  # Stack status unavailable

        # Read-only (#646): open() would deploy a missing stack, register the
        # namespace and push Lambda code before anything is reported.
        repository = _open_read_only(name, region, endpoint_url)

        try:
            # Ping DynamoDB and measure latency
            try:
                start_time = time.time()
                client = await repository._get_client()

                # Use DescribeTable to check connectivity and get table info
                response = await client.describe_table(TableName=stack_name)
                latency_ms = (time.time() - start_time) * 1000
                available = True

                # Extract table information
                table = response.get("Table", {})
                table_status = table.get("TableStatus")
                table_item_count = table.get("ItemCount")
                table_size_bytes = table.get("TableSizeInBytes")

            except Exception:
                pass  # DynamoDB unavailable

            # Get version information from DynamoDB
            if available:
                try:
                    version_record = await repository.get_version_record()
                    if version_record:
                        schema_version = version_record.get("schema_version")
                        lambda_version = version_record.get("lambda_version")
                except Exception:
                    pass  # Version record unavailable

            # Header
            click.echo()
            click.echo(f"Status: {stack_name}")
            click.echo("=" * 50)
            click.echo()

            # Connectivity section
            click.echo("Connectivity")
            available_str = "✓ Yes" if available else "✗ No"
            click.echo(f"  Available:     {available_str}")
            if latency_ms is not None:
                click.echo(f"  Latency:       {latency_ms:.0f}ms")
            else:
                click.echo("  Latency:       N/A")
            click.echo(f"  Region:        {region or 'default'}")
            click.echo()

            # Infrastructure section
            click.echo("Infrastructure")
            click.echo(f"  Stack:         {cfn_status or 'Not found'}")
            click.echo(f"  Table:         {table_status or 'Not found'}")

            def _lambda_state(created: bool | None) -> str:
                if created is None:
                    return "Unknown"
                return "Enabled" if created else "Disabled"

            click.echo(f"  Aggregator:    {_lambda_state(aggregator_enabled)}")
            click.echo(f"  Provisioner:   {_lambda_state(provisioner_enabled)}")
            click.echo()

            # Versions section
            click.echo("Versions")
            click.echo(f"  Client:        {__version__}")
            click.echo(f"  Schema:        {schema_version or 'N/A'}")
            click.echo(f"  Lambda:        {lambda_version or 'N/A'}")
            click.echo()

            # Table Metrics section
            click.echo("Table Metrics")
            click.echo(f"  Items:         {_format_count(table_item_count)}")
            click.echo(f"  Size:          {_format_size(table_size_bytes)}")
            click.echo()

            # IAM Roles section (only if roles exist)
            if role_arns:
                click.echo("IAM Roles")
                if "AppRoleArn" in role_arns:
                    click.echo(f"  App:           {role_arns['AppRoleArn']}")
                if "AdminRoleArn" in role_arns:
                    click.echo(f"  Admin:         {role_arns['AdminRoleArn']}")
                if "ReadOnlyRoleArn" in role_arns:
                    click.echo(f"  ReadOnly:      {role_arns['ReadOnlyRoleArn']}")
                click.echo()

            # Exit with appropriate status code
            if not available:
                click.echo("✗ Infrastructure is not available", err=True)
                sys.exit(1)
            elif cfn_status and ("FAILED" in cfn_status or "ROLLBACK" in cfn_status):
                click.echo("✗ Stack is in failed state", err=True)
                sys.exit(1)
            elif cfn_status and "IN_PROGRESS" in cfn_status:
                click.echo("⏳ Operation in progress...")
            elif cfn_status == "CREATE_COMPLETE":
                click.echo("✓ Infrastructure is ready")

        except Exception as e:
            click.echo(f"✗ Failed to get status: {e}", err=True)
            sys.exit(1)
        finally:
            await repository.close()

    asyncio.run(_status())


@cli.command(
    "list",
    epilog="""\b
Examples:
    \b
    zae-limiter list --region us-east-1
    \b
    zae-limiter list --endpoint-url http://localhost:4566
""",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
def list_limiters(region: str | None, endpoint_url: str | None) -> None:
    """List all deployed rate limiter instances in the region.

    Discovers stacks by CloudFormation tags. Shows name, status, version, and
    creation date for each instance.

    \f

    **Examples:**
        ```bash
        zae-limiter list --region us-east-1
        zae-limiter list --endpoint-url http://localhost:4566
        ```

    **Sample Output:**
        ```
        Rate Limiter Instances (us-east-1)

        Name        Status             Version   Created
        ──────────  ─────────────────  ────────  ──────────
        my-app      CREATE_COMPLETE    0.6.0     2026-01-15
        prod-api    UPDATE_COMPLETE    0.6.0     2026-01-10
        ```
    """
    from datetime import datetime

    from .infra.discovery import InfrastructureDiscovery

    async def _list() -> None:
        try:
            async with InfrastructureDiscovery(
                region=region, endpoint_url=endpoint_url
            ) as discovery:
                limiters = await discovery.list_limiters(stack_type="limiter")

            if not limiters:
                click.echo()
                click.echo("No rate limiter instances found in region.")
                click.echo(f"  Region: {region or 'default'}")
                click.echo()
                click.echo("Deploy a new instance with:")
                click.echo("  zae-limiter deploy --name my-app")
                return

            # Build table data
            click.echo()
            region_display = region or "default"
            click.echo(f"Rate Limiter Instances ({region_display})")
            click.echo()

            headers = ["Name", "Status", "Version", "Created"]
            rows: list[list[str]] = []
            for limiter in limiters:
                # Parse and format creation time (ISO 8601 -> readable)
                try:
                    created = datetime.fromisoformat(limiter.creation_time)
                    created_display = created.strftime("%Y-%m-%d")
                except Exception:
                    created_display = "unknown"

                rows.append(
                    [
                        limiter.user_name,
                        limiter.stack_status,
                        limiter.version or "-",
                        created_display,
                    ]
                )

            from .visualization import TableRenderer

            renderer = TableRenderer()
            click.echo(renderer.render(headers, rows))

            # Summary
            click.echo()
            click.echo(f"Total: {len(limiters)} instance(s)")

            # Show problem summary if any
            failed = [lim for lim in limiters if lim.is_failed]
            in_progress = [lim for lim in limiters if lim.is_in_progress]
            if failed:
                click.echo(f"  {len(failed)} failed")
            if in_progress:
                click.echo(f"  {len(in_progress)} in progress")
            click.echo()

        except Exception as e:
            click.echo(f"✗ Failed to list limiters: {e}", err=True)
            sys.exit(1)

    asyncio.run(_list())


@cli.command(
    "version",
    epilog="""\b
Examples:
    \b
    zae-limiter version --name my-app --region us-east-1
    \b
    zae-limiter version --endpoint-url http://localhost:4566
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Resource identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
def version_cmd(
    name: str,
    region: str | None,
    endpoint_url: str | None,
) -> None:
    """Show infrastructure version information.

    Displays client version, schema version, and deployed infrastructure
    versions. Checks compatibility between client and infrastructure.
    Read-only: reads the version record and reports; never updates the
    Lambda, deploys a stack, or registers a namespace.

    \f

    **Examples:**
        ```bash
        zae-limiter version --name my-app --region us-east-1
        zae-limiter version --endpoint-url http://localhost:4566
        ```

    **Sample Output:**
        ```
        zae-limiter Infrastructure Version
        ====================================

        Client Version:     0.6.0
        Schema Version:     0.6.0

        Infra Schema:       0.6.0
        Lambda Version:     0.6.0
        Min Client Version: 0.5.0

        Status: COMPATIBLE
        ```
    """
    from . import __version__
    from .version import (
        InfrastructureVersion,
        check_compatibility,
        get_schema_version,
    )

    async def _version() -> None:
        repo = _open_read_only(name, region, endpoint_url)
        try:
            click.echo()
            click.echo("zae-limiter Infrastructure Version")
            click.echo("=" * 36)
            click.echo()
            click.echo(f"Client Version:     {__version__}")
            click.echo(f"Schema Version:     {get_schema_version()}")
            click.echo()

            # Get version from DynamoDB
            version_record = await _read_version_record(repo)

            if version_record is None:
                click.echo("Infrastructure:     Not initialized")
                click.echo()
                click.echo("Run 'zae-limiter deploy' to initialize infrastructure.")
                return

            infra_version = InfrastructureVersion.from_record(version_record)

            click.echo(f"Infra Schema:       {infra_version.schema_version}")
            click.echo(f"Lambda Version:     {infra_version.lambda_version or 'unknown'}")
            click.echo(f"Min Client Version: {infra_version.client_min_version}")
            click.echo()

            # Check compatibility
            compat = check_compatibility(__version__, infra_version)

            if compat.is_compatible and not compat.requires_lambda_update:
                click.echo("Status: COMPATIBLE")
            elif compat.requires_lambda_update:
                click.echo("Status: COMPATIBLE (Lambda update available)")
                click.echo()
                click.echo(f"  {compat.message}")
                click.echo()
                click.echo("Run 'zae-limiter upgrade' to update Lambda.")
            elif compat.requires_schema_migration:
                click.echo("Status: INCOMPATIBLE (Schema migration required)", err=True)
                click.echo()
                click.echo(f"  {compat.message}")
                sys.exit(1)
            else:
                click.echo("Status: INCOMPATIBLE", err=True)
                click.echo()
                click.echo(f"  {compat.message}")
                sys.exit(1)

        except Exception as e:
            click.echo(f"✗ Failed to get version info: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_version())


@cli.command(
    epilog="""\b
Examples:
    \b
    # Standard upgrade
    zae-limiter upgrade --name my-app --region us-east-1
    \b
    # Force Lambda update
    zae-limiter upgrade --name my-app --force
"""
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Resource identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
@click.option(
    "--lambda-only",
    is_flag=True,
    help="Only update Lambda code; do not apply the stack template",
)
@click.option(
    "--force",
    is_flag=True,
    help="Force update even if version matches",
)
def upgrade(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    lambda_only: bool,
    force: bool,
) -> None:
    """Upgrade infrastructure to match client version.

    Applies this version's CloudFormation template to the stack (IAM
    policies included), then updates Lambda code and version records to
    match the current client. The template goes through a change set, and a
    change that would replace or remove a resource is refused: nothing is
    applied and no code is pushed. Use --force to update even when versions
    already match, and --lambda-only to skip the template.

    The stack's minimum client version is kept, never lowered, and a client
    below it is refused rather than allowed to downgrade the Lambdas.

    \f

    **Examples:**
        ```bash
        # Standard upgrade
        zae-limiter upgrade --name my-app --region us-east-1

        # Force Lambda update
        zae-limiter upgrade --name my-app --force
        ```
    """
    from . import __version__
    from .version import (
        InfrastructureVersion,
        check_compatibility,
        get_schema_version,
    )

    async def _apply_stack_template(manager: StackManager) -> None:
        """Apply this build's template, or exit 1 having applied nothing (#752)."""
        try:
            applied = await manager.apply_template()
        except Exception as e:
            click.echo(f"✗ Stack template update failed: {e}", err=True)
            sys.exit(1)
        if applied["status"] == "absent":
            click.echo(f"      No CloudFormation stack named {name}, skipped")
        elif applied["status"] == "no_changes":
            click.echo("      Stack template already current")
        else:
            changes = applied["changes"]
            click.echo(f"      Stack template applied ({len(changes)} resource(s) changed)")
            for change in changes:
                click.echo(
                    f"        {change['action']} {change['logical_id']} ({change['resource_type']})"
                )

    async def _upgrade() -> None:
        # Connected without Lambda auto-update (#752): open(auto_update=True)
        # pushed the new code before these steps ran, so the stack ran it under
        # the old IAM, and the steps below then saw nothing behind. The
        # read-only connect still refuses a client below the stack's minimum
        # (it would put older Lambdas back) and a schema needing migration,
        # and never provisions a missing stack. The version record lives in
        # the reserved namespace, so no namespace is resolved.
        repo = await _connect_read_only(name, region, endpoint_url, namespace=None)
        try:
            click.echo()
            click.echo("Checking infrastructure version...")

            version_record = await repo.get_version_record()

            if version_record is None:
                click.echo("Infrastructure not initialized.")
                click.echo("Run 'zae-limiter deploy' first.")
                sys.exit(1)

            infra_version = InfrastructureVersion.from_record(version_record)
            compat = check_compatibility(__version__, infra_version)

            # An unknown lambda_version (#638: the record was initialized by a
            # client that deployed no Lambda code) is not "up to date".
            lambdas_current = bool(
                not force
                and compat.is_compatible
                and not compat.requires_lambda_update
                and infra_version.lambda_version
            )
            if lambdas_current and infra_version.lambda_version != __version__:
                # An older or tagless client also reads as current against
                # newer Lambdas. It must not apply its older template (taking
                # actions away from the newer code) nor write its own version
                # over a newer one, so it changes nothing.
                click.echo()
                click.echo("Lambda code is already up to date.")
                click.echo(f"  Client:   {__version__}")
                click.echo(f"  Lambda:   {infra_version.lambda_version}")
                return

            click.echo()
            click.echo(f"Current: Lambda {infra_version.lambda_version or 'unknown'}")
            click.echo(f"Target:  Lambda {__version__}")
            click.echo()

            async with StackManager(name, region, endpoint_url) as manager:
                # Step 1: Bring the stack's resources (IAM policies included)
                # up to this build's template before its code runs (#752):
                # v0.17.0 code needs actions the v0.16.0 policies lack. A
                # change that would replace or remove a resource is refused,
                # and then no code is pushed either.
                click.echo("[1/5] Applying stack template...")
                if lambda_only:
                    click.echo("      Skipped (--lambda-only)")
                else:
                    await _apply_stack_template(manager)

                if lambdas_current:
                    # This build's code is already running: nothing to push or
                    # stamp. The tags may still be stale (a Lambda update by
                    # open(auto_update=True) leaves them alone).
                    click.echo()
                    click.echo("Lambda code is already up to date.")
                    click.echo(f"  Client:   {__version__}")
                    click.echo(f"  Lambda:   {infra_version.lambda_version}")
                    try:
                        if await manager.ensure_tags(
                            refresh_versions=True,
                            lambda_version=infra_version.lambda_version,
                            wait=True,
                        ):
                            click.echo("  Stack tags updated")
                    except Exception as e:
                        click.echo(f"⚠️  Tag update failed: {e}", err=True)
                    return

                # Step 2: Update Lambda code. A stack without an aggregator
                # (--no-aggregator) or without a provisioner (--no-provisioner,
                # --no-iam) has nothing to push to, and that is skipped (#644).
                click.echo("[2/5] Deploying Lambda code...")
                try:
                    result = await manager.deploy_lambda_code(wait=True, skip_absent=True)

                    if result.get("status") == "deployed":
                        size_kb = result.get("size_bytes", 0) / 1024
                        click.echo(f"      Lambda code deployed ({size_kb:.1f} KB)")
                    elif result.get("status") == "absent":
                        click.echo("      No aggregator Lambda on this stack, skipped")

                except Exception as e:
                    click.echo(f"✗ Lambda deployment failed: {e}", err=True)
                    sys.exit(1)

                # Step 3: Update provisioner Lambda code
                click.echo("[3/5] Deploying provisioner code...")
                try:
                    provisioner_result = await manager.deploy_provisioner_code(
                        wait=True, skip_absent=True
                    )

                    if provisioner_result.get("status") == "deployed":
                        size_kb = provisioner_result.get("size_bytes", 0) / 1024
                        click.echo(f"      Provisioner code deployed ({size_kb:.1f} KB)")
                    elif provisioner_result.get("status") == "absent":
                        click.echo("      No provisioner Lambda on this stack, skipped")

                except Exception as e:
                    click.echo(f"✗ Provisioner deployment failed: {e}", err=True)
                    sys.exit(1)

                # The stamp rule every writer of it shares (#638): each
                # function pushed or absent. Decides the lambda-version tag too.
                aggregator_pushed, aggregator_exists = pushed_or_absent(result)
                provisioner_pushed, provisioner_exists = pushed_or_absent(provisioner_result)
                current = await stack_lambdas_current(
                    created=False,
                    aggregator_pushed=aggregator_pushed,
                    provisioner_pushed=provisioner_pushed,
                    aggregator_exists=aggregator_exists,
                    provisioner_exists=provisioner_exists,
                )

                # Step 4: Update version record
                click.echo("[4/5] Updating version record...")
                # client_min_version is left as stored (#638 C). The stored stamp is
                # unreachable under skip_absent (each is pushed or proven absent); a guard.
                await repo.set_version_record(
                    schema_version=get_schema_version(),
                    lambda_version=__version__ if current else infra_version.lambda_version,
                    updated_by=f"cli:{__version__}",
                )
                click.echo("      Version record updated")

                # Step 5: Refresh discovery and version tags. CloudFormation
                # propagates them to the table and the Lambda functions. The
                # template step kept the stack's tags as they were and waited
                # for its update, so this update cannot collide with it.
                click.echo("[5/5] Updating stack tags...")
                try:
                    tags_updated = await manager.ensure_tags(
                        refresh_versions=True,
                        lambda_version=__version__ if current else None,
                        wait=True,
                    )
                    if tags_updated:
                        click.echo("      Stack tags updated")
                    else:
                        click.echo("      Tags already current")
                except Exception as e:
                    click.echo(f"⚠️  Tag update failed: {e}", err=True)
                    # Non-fatal — the upgrade itself is complete

            click.echo()
            click.echo("✓ Upgrade complete!")

        except Exception as e:
            click.echo(f"✗ Upgrade failed: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_upgrade())


@cli.command(
    epilog="""\b
Examples:
    \b
    zae-limiter check --name my-app --region us-east-1
    \b
    zae-limiter check --endpoint-url http://localhost:4566
"""
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Resource identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
def check(
    name: str,
    region: str | None,
    endpoint_url: str | None,
) -> None:
    """Check infrastructure compatibility without modifying.

    Verifies that the client version is compatible with the deployed
    infrastructure. Read-only operation - does not change anything: a
    Lambda behind the client is reported as an available update (apply it
    with 'upgrade'), and a missing stack is reported as NOT INITIALIZED.

    \f

    **Examples:**
        ```bash
        zae-limiter check --name my-app --region us-east-1
        zae-limiter check --endpoint-url http://localhost:4566
        ```

    **Sample Output:**
        ```
        Compatibility Check
        ====================

        Client:      0.6.0
        Schema:      0.6.0
        Lambda:      0.6.0

        Result: COMPATIBLE

        Client and infrastructure are fully compatible.
        ```
    """
    from . import __version__
    from .version import (
        InfrastructureVersion,
        check_compatibility,
    )

    async def _check() -> None:
        repo = _open_read_only(name, region, endpoint_url)
        try:
            click.echo()
            click.echo("Compatibility Check")
            click.echo("=" * 20)
            click.echo()

            version_record = await _read_version_record(repo)

            if version_record is None:
                click.echo("Result: NOT INITIALIZED")
                click.echo()
                click.echo("Infrastructure has not been deployed yet.")
                click.echo("Run 'zae-limiter deploy' to initialize.")
                sys.exit(1)

            infra_version = InfrastructureVersion.from_record(version_record)
            compat = check_compatibility(__version__, infra_version)

            click.echo(f"Client:      {__version__}")
            click.echo(f"Schema:      {infra_version.schema_version}")
            click.echo(f"Lambda:      {infra_version.lambda_version or 'unknown'}")
            click.echo()

            if compat.is_compatible and not compat.requires_lambda_update:
                click.echo("Result: COMPATIBLE")
                click.echo()
                click.echo("Client and infrastructure are fully compatible.")
            elif compat.requires_lambda_update:
                click.echo("Result: COMPATIBLE (update available)")
                click.echo()
                click.echo(compat.message)
                click.echo()
                click.echo("Run 'zae-limiter upgrade' to update.")
            elif compat.requires_schema_migration:
                click.echo("Result: INCOMPATIBLE", err=True)
                click.echo()
                click.echo(compat.message)
                sys.exit(1)
            else:
                click.echo("Result: INCOMPATIBLE", err=True)
                click.echo()
                click.echo(compat.message)
                sys.exit(1)

        except Exception as e:
            click.echo(f"✗ Check failed: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_check())


# -------------------------------------------------------------------------
# Audit commands
# -------------------------------------------------------------------------


@cli.group()
def audit() -> None:
    """Audit log commands.

    Query audit events for entities. Events track configuration changes
    like limits_set, entity_created, and entity_deleted.
    """
    pass


@audit.command(
    "list",
    epilog="""\b
Examples:
    \b
    zae-limiter audit list --entity-id user-123
    \b
    zae-limiter audit list --entity-id user-123 --limit 10
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Resource identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
@click.option(
    "--entity-id",
    "-e",
    required=True,
    help="Entity ID to query audit events for",
)
@click.option(
    "--limit",
    "-l",
    default=100,
    type=int,
    help="Maximum number of events to return (default: 100)",
)
@click.option(
    "--start-event-id",
    help="Event ID to start after (for pagination)",
)
@namespace_option
def audit_list(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    entity_id: str,
    limit: int,
    start_event_id: str | None,
    namespace: str,
) -> None:
    """List audit events for an entity.

    Shows configuration changes like limits_set, entity_created, entity_deleted.
    Results are ordered by timestamp (newest first).

    \f

    **Examples:**
        ```bash
        zae-limiter audit list --entity-id user-123
        zae-limiter audit list --entity-id user-123 --limit 10
        ```

    **Sample Output:**
        ```
        Audit Events for: user-123

        Timestamp                Action         Principal   Resource
        ───────────────────────  ─────────────  ──────────  ────────
        2026-01-15T10:30:00Z     limits_set     admin       gpt-4
        2026-01-15T10:25:00Z     entity_created admin       -

        Total: 2 events
        ```
    """

    async def _list() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            events = await repo.get_audit_events(
                entity_id=entity_id,
                limit=limit,
                start_event_id=start_event_id,
            )

            if not events:
                click.echo(f"No audit events found for entity: {entity_id}")
                return

            # Build table data
            click.echo()
            click.echo(f"Audit Events for: {entity_id}")
            click.echo()

            headers = ["Timestamp", "Action", "Principal", "Resource"]
            rows: list[list[str]] = []
            for event in events:
                rows.append(
                    [
                        event.timestamp,
                        event.action,
                        event.principal or "-",
                        event.resource or "-",
                    ]
                )

            from .visualization import TableRenderer

            renderer = TableRenderer()
            click.echo(renderer.render(headers, rows))
            click.echo()
            click.echo(f"Total: {len(events)} events")

            if len(events) == limit:
                last_id = events[-1].event_id
                click.echo(f"More events may exist. Use --start-event-id {last_id}")

        except Exception as e:
            click.echo(f"Error: Failed to list audit events: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_list())


# -------------------------------------------------------------------------
# Usage commands
# -------------------------------------------------------------------------


@cli.group()
def usage() -> None:
    """Usage snapshot commands.

    Query historical usage data aggregated by the Lambda aggregator.
    Snapshots track token consumption per entity/resource in hourly and daily windows.
    """
    pass


@usage.command(
    "list",
    epilog="""\b
Examples:
    \b
    zae-limiter usage list --entity-id user-123
    \b
    zae-limiter usage list --resource gpt-4 --window hourly
    \b
    zae-limiter usage list --entity-id user-123 --plot
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Resource identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
@click.option(
    "--entity-id",
    "-e",
    help="Entity ID to query (required unless --resource is provided)",
)
@click.option(
    "--resource",
    "-r",
    help="Resource name filter (required if --entity-id is not provided)",
)
@click.option(
    "--window",
    "-w",
    type=click.Choice(["hourly", "daily"]),
    help="Filter by window type",
)
@click.option(
    "--start",
    help="Start time (ISO format, e.g., 2024-01-01T00:00:00Z)",
)
@click.option(
    "--end",
    help="End time (ISO format, e.g., 2024-01-31T23:59:59Z)",
)
@click.option(
    "--limit",
    "-l",
    default=100,
    type=int,
    help="Maximum number of snapshots to return (default: 100)",
)
@click.option(
    "--plot",
    "-p",
    is_flag=True,
    help="Display as ASCII charts instead of table (requires: pip install 'zae-limiter[plot]')",
)
@namespace_option
def usage_list(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    entity_id: str | None,
    resource: str | None,
    window: str | None,
    start: str | None,
    end: str | None,
    limit: int,
    plot: bool,
    namespace: str,
) -> None:
    """List usage snapshots.

    Query historical token consumption data. Requires either --entity-id or
    --resource. Use --plot for ASCII chart visualization.

    \f

    **Examples:**
        ```bash
        zae-limiter usage list --entity-id user-123
        zae-limiter usage list --resource gpt-4 --window hourly
        zae-limiter usage list --entity-id user-123 --plot
        ```

    !!! note
        Either `--entity-id` or `--resource` must be provided.

    !!! tip "ASCII Charts"
        The `--plot` flag requires the optional `plot` extra:
        `pip install 'zae-limiter[plot]'`

    **Sample Output:**
        ```
        Usage Snapshots

        Window Start          Type    Resource  Entity    Events  Counters
        ────────────────────  ──────  ────────  ────────  ──────  ────────────────
        2026-01-15T10:00:00Z  hourly  gpt-4     user-123  42      tpm=15,000
        2026-01-15T09:00:00Z  hourly  gpt-4     user-123  38      tpm=12,500

        Total: 2 snapshots
        ```
    """
    if entity_id is None and resource is None:
        click.echo("Error: Either --entity-id or --resource must be provided", err=True)
        sys.exit(1)

    async def _list() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            snapshots, next_key = await repo.get_usage_snapshots(
                entity_id=entity_id,
                resource=resource,
                window_type=window,
                start_time=start,
                end_time=end,
                limit=limit,
            )

            if not snapshots:
                click.echo("No usage snapshots found")
                return

            use_table = not plot
            if plot:
                # Use PlotFormatter for ASCII charts
                from .visualization import UsageFormatter, format_usage_snapshots

                try:
                    output = format_usage_snapshots(snapshots, formatter=UsageFormatter.PLOT)
                    click.echo(output)
                except ImportError as e:
                    # Graceful fallback for missing asciichartpy
                    click.echo(f"Warning: {e}", err=True)
                    click.echo("Falling back to table format...", err=True)
                    use_table = True

            if use_table:
                # Use TableRenderer for box-drawing table (auto-sized columns)
                from .visualization import TableRenderer

                click.echo()
                click.echo("Usage Snapshots")
                click.echo()

                headers = ["Window Start", "Type", "Resource", "Entity", "Events", "Counters"]
                rows: list[list[str]] = []
                for snap in snapshots:
                    counters_str = ", ".join(f"{k}={v:,}" for k, v in sorted(snap.counters.items()))
                    rows.append(
                        [
                            snap.window_start,
                            snap.window_type,
                            snap.resource,
                            snap.entity_id,
                            str(snap.total_events),
                            counters_str,
                        ]
                    )

                renderer = TableRenderer()
                click.echo(renderer.render(headers, rows))

            click.echo()
            click.echo(f"Total: {len(snapshots)} snapshots")

            if next_key:
                click.echo()
                click.echo("More snapshots exist. Use pagination to see more.")

        except ValueError as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to list usage snapshots: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_list())


@usage.command(
    "summary",
    epilog="""\b
Examples:
    \b
    zae-limiter usage summary --entity-id user-123
    \b
    zae-limiter usage summary --resource gpt-4 --window daily
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Resource identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help=(
        "AWS endpoint URL "
        "(e.g., http://localhost:4566 for LocalStack, or other AWS-compatible services)"
    ),
)
@click.option(
    "--entity-id",
    "-e",
    help="Entity ID to query (required unless --resource is provided)",
)
@click.option(
    "--resource",
    "-r",
    help="Resource name filter (required if --entity-id is not provided)",
)
@click.option(
    "--window",
    "-w",
    type=click.Choice(["hourly", "daily"]),
    help="Filter by window type",
)
@click.option(
    "--start",
    help="Start time (ISO format, e.g., 2024-01-01T00:00:00Z)",
)
@click.option(
    "--end",
    help="End time (ISO format, e.g., 2024-01-31T23:59:59Z)",
)
@namespace_option
def usage_summary(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    entity_id: str | None,
    resource: str | None,
    window: str | None,
    start: str | None,
    end: str | None,
    namespace: str,
) -> None:
    """Show aggregated usage summary.

    Computes total and average consumption across matching snapshots.
    Useful for billing, reporting, and capacity planning.

    \f

    **Examples:**
        ```bash
        zae-limiter usage summary --entity-id user-123
        zae-limiter usage summary --resource gpt-4 --window daily
        ```

    !!! note
        Either `--entity-id` or `--resource` must be provided.

    **Sample Output:**
        ```
        Usage Summary

        Entity:     user-123
        Resource:   gpt-4
        Snapshots:  24
        Time Range: 2026-01-14T00:00:00Z to 2026-01-15T23:00:00Z

        Limit  Total     Average
        ─────  ────────  ─────────
        rpm        950      39.58
        tpm    450,000  18,750.00
        ```
    """
    if entity_id is None and resource is None:
        click.echo("Error: Either --entity-id or --resource must be provided", err=True)
        sys.exit(1)

    async def _summary() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            summary = await repo.get_usage_summary(
                entity_id=entity_id,
                resource=resource,
                window_type=window,
                start_time=start,
                end_time=end,
            )

            if summary.snapshot_count == 0:
                click.echo("No usage data found matching the criteria")
                return

            # Display summary header
            click.echo()
            click.echo("Usage Summary")
            click.echo()
            if entity_id:
                click.echo(f"Entity:     {entity_id}")
            if resource:
                click.echo(f"Resource:   {resource}")
            if window:
                click.echo(f"Window:     {window}")
            click.echo(f"Snapshots:  {summary.snapshot_count}")
            if summary.min_window_start and summary.max_window_start:
                click.echo(f"Time Range: {summary.min_window_start} to {summary.max_window_start}")
            click.echo()

            # Table of counters
            headers = ["Limit", "Total", "Average"]
            rows: list[list[str]] = []
            for limit_name in sorted(summary.total.keys()):
                total = summary.total[limit_name]
                avg = summary.average.get(limit_name, 0.0)
                rows.append([limit_name, f"{total:,}", f"{avg:,.2f}"])

            from .visualization import TableRenderer

            renderer = TableRenderer(alignments=["l", "r", "r"])
            click.echo(renderer.render(headers, rows))
            click.echo()

        except ValueError as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to get usage summary: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_summary())


# -------------------------------------------------------------------------
# Resource config commands
# -------------------------------------------------------------------------


_PERIOD_UNITS = {"sec": 1, "min": 60, "hour": 3600, "day": 86400}


def _parse_period(period_str: str) -> int:
    """Parse a period string like ``5min``, ``hour``, ``2day`` into seconds."""
    import re

    m = re.match(r"^(\d+)?(sec|min|hour|day)$", period_str)
    if not m:
        raise click.BadParameter(
            f"Invalid period: '/{period_str}'. Use /[N]sec, /[N]min, /[N]hour, or /[N]day"
        )
    n = int(m.group(1)) if m.group(1) else 1
    return n * _PERIOD_UNITS[m.group(2)]


def _format_period(seconds: int) -> str:
    """Format a period in seconds to a human-readable suffix like ``/min`` or ``/5min``."""
    for unit, base in [("day", 86400), ("hour", 3600), ("min", 60), ("sec", 1)]:
        if seconds % base == 0:
            n = seconds // base
            return f"/{n}{unit}" if n != 1 else f"/{unit}"
    raise AssertionError(f"unreachable: {seconds} is not divisible by 1")  # pragma: no cover


def _parse_limit(limit_str: str) -> Limit:
    """Parse a limit string in format ``name:rate[/period][:burst]``.

    Period defaults to ``/min`` (per minute) when omitted, preserving backward compatibility.
    """
    from .models import Limit as LimitModel

    parts = limit_str.split(":")
    if len(parts) < 2:
        raise click.BadParameter(
            f"Invalid limit format: {limit_str}. "
            "Expected 'name:rate[/period]' or 'name:rate[/period]:burst'"
        )

    name = parts[0]
    rate_period = parts[1]
    burst_str = parts[2] if len(parts) > 2 else None

    # Split rate from optional period suffix
    if "/" in rate_period:
        rate_str, period_str = rate_period.split("/", 1)
    else:
        rate_str = rate_period
        period_str = None

    try:
        rate = int(rate_str)
        burst = int(burst_str) if burst_str is not None else None
    except ValueError as e:
        raise click.BadParameter(f"Invalid limit values in '{limit_str}': {e}") from e

    if period_str is not None:
        refill_period = _parse_period(period_str)
    else:
        refill_period = 60  # default: per minute

    capacity = burst if burst is not None else rate
    try:
        return LimitModel(
            name=name,
            capacity=capacity,
            refill_amount=rate,
            refill_period_seconds=refill_period,
        )
    except ValueError as e:
        # `Limit.__post_init__` enforces cross-field rules `_parse_limit` cannot
        # anticipate — most visibly ADR-137's "a zero rate is only valid with a
        # reset_schedule". Those are operator input errors, so they belong inside
        # Click's error boundary as a usage message, not as a traceback.
        raise click.BadParameter(f"Invalid limit '{limit_str}': {e}") from e


def _format_cron_entry(entry: ScheduleEntry) -> str:
    """Render one schedule entry as canonical cron plus its timezone, for display.

    Round-tripped through the compact encoding so weekday and month come back as
    names (``MON-FRI``, not ``1-5``) no matter whether the entry was built in
    process or decoded from storage. Canonical cron is the rule at every
    user-facing boundary; the compact form is storage only.

    Serves both tuples on a ``Limit``. ``encode`` rather than ``encode_reset``
    because it is total over both: the modifier tokens a parameter entry adds
    are ignored by ``to_cron``, and a reset entry carries none to begin with.
    """
    from . import schedule

    compact, tz = schedule.encode((entry,))
    return f'"{schedule.to_cron(compact)}" {tz or entry.tz}'


def _format_schedule_effect(entry: ScheduleEntry) -> str:
    """The gloss after the arrow: what this window does to the limit.

    ``__post_init__`` requires *one of* ``scale`` or the absolute fields — one
    of the **group**, not one field — so ``capacity`` + ``refill_amount`` +
    ``refill_period_seconds`` is a single legal entry and every field it sets
    is named. Reporting only the first would silently drop the rest, and
    collapsing "some absolute field" into one generic word would tell an
    operator nothing about which.

    ``scale`` renders as a percentage with its tenths intact: storage quantises
    it to per-mille (``schedule.encode``), so ``0.125`` is a value the system
    can really hold and a whole-percent format would show it as ``12%``.
    """
    if entry.scale is not None:
        return f"scale {entry.scale * 100:g}%"
    parts = [
        f"{field} {value:,}"
        for field, value in (
            ("capacity", entry.capacity),
            ("refill_amount", entry.refill_amount),
            ("refill_period_seconds", entry.refill_period_seconds),
        )
        if value is not None
    ]
    # Unreachable through `ScheduleEntry`, which rejects an entry that overrides
    # nothing — but this is a display helper and must not raise on a value that
    # reached it some other way.
    return ", ".join(parts) if parts else "no override"


def _format_schedule_lines(limit: Limit, indent: str) -> list[str]:
    """Render a limit's parameter schedule as lines beneath its own line.

    ``indent`` is the indent of the limit's line, not a constant: `system
    get-defaults` nests its limits under a ``Limits:`` header and prints them
    two spaces deeper than `entity get-limits` and `resource get-defaults` do.

    The **reset** schedule is deliberately absent. It is rendered inline by
    :func:`_format_limit`, for the reasons in that function's docstring.

    Renders exactly what this ``Limit`` carries, and resolves nothing. Config
    items store one ``l_{name}_sched`` per limit with no item-level default, so
    a limit that declares no schedule has none to show — and since #541 the
    same is true on bucket items, where an unscheduled limit beside a scheduled
    one is stamped ``BUCKET_SCHED_NONE`` rather than left to inherit.
    """
    if not limit.schedule:
        return []
    block = indent + "  "
    lines = [f"{block}Schedule:"]
    lines.extend(
        f"{block}  {_format_cron_entry(entry)}  → {_format_schedule_effect(entry)}"
        for entry in limit.schedule
    )
    return lines


def _format_duration(td: timedelta) -> str:
    """Render a duration compactly, largest unit first: ``5h``, ``90s``, ``5h30m``.

    Zero components are omitted, so an exact number of hours reads ``5h``
    rather than ``5h0m0s``. ``Limit`` validates ``reset_after`` as a positive
    whole number of seconds, so the seconds component is exact and a non-zero
    duration can never render as ``0s``.
    """
    remaining = int(td.total_seconds())
    parts: list[str] = []
    for suffix, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        count, remaining = divmod(remaining, size)
        if count:
            parts.append(f"{count}{suffix}")
    return "".join(parts) or "0s"


def _format_limit(limit: Limit) -> str:
    """Format a limit for display."""
    if limit.is_quota:
        # A quota does not drip (ADR-137): `refill_amount` is 0 and
        # `refill_period_seconds` is an inert placeholder, so neither belongs on
        # the line. The two facts an operator needs are the whole allowance and
        # the instant it comes back. `capacity` is the allowance, so "burst" —
        # headroom above a sustained rate — is meaningless here too.
        #
        # The reset stays *here*, on the headline, rather than moving into the
        # indented block beside the parameter schedule. This line renders what a
        # limit allows and how it recovers — a rate limit's `/min`, a quota's
        # reset — and the word "quota" and the reset that justifies it belong
        # together. The block is for *modifiers*, whose per-entry gloss differs
        # entry by entry; a reset overrides nothing, so a reset block's only
        # payload would be what this line already carries.
        #
        # A duration window's recovery is a duration (ADR-139), and "after
        # first use" is the part an operator would otherwise get wrong: the
        # obvious misreading of "resets 5h" is "every 5 hours on the clock",
        # which is the calendar form.
        if limit.reset_after is not None:
            return (
                f"{limit.name}: {limit.capacity:,} quota "
                f"(resets {_format_duration(limit.reset_after)} after first use)"
            )
        resets = ", ".join(_format_cron_entry(entry) for entry in limit.reset_schedule)
        return f"{limit.name}: {limit.capacity:,} quota (resets {resets})"
    suffix = _format_period(limit.refill_period_seconds)
    base = f"{limit.name}: {limit.refill_amount:,}{suffix}"
    if limit.capacity != limit.refill_amount:
        return f"{base} (burst: {limit.capacity:,})"
    return base


def _format_limit_line(limit: Limit) -> str:
    """``_format_limit``, marked ``(soft)`` for a soft limit (#467)."""
    line = _format_limit(limit)
    return f"{line} (soft)" if limit.soft else line


def _echo_cascade_policy(policy: bool | None) -> None:
    """Show a level's explicit cascade policy (ADR-146); nothing when it inherits."""
    if policy is not None:
        click.echo(f"Cascade: {'on' if policy else 'off'} (explicit)")


def _echo_limit(limit: Limit, indent: str = "  ") -> None:
    """Print one limit and the schedule block that belongs under it.

    The single place a limit reaches a terminal, so a change to the rendering
    reaches `system`, `resource` and `entity` at once — the property that made
    #542 a one-function fix and that this keeps.
    """
    click.echo(f"{indent}{_format_limit_line(limit)}")
    for line in _format_schedule_lines(limit, indent):
        click.echo(line)


@cli.group()
def resource() -> None:
    """Resource-level default limit configuration.

    Configure default limits for specific resources (e.g., gpt-4, claude-3).
    Resource defaults override system defaults but are overridden by entity limits.
    """
    pass


@resource.command(
    "set-defaults",
    epilog="""\b
Examples:
    \b
    # Set TPM and RPM defaults for gpt-4
    zae-limiter resource set-defaults gpt-4 -l tpm:100000 -l rpm:1000
    \b
    # Set limits with explicit period
    zae-limiter resource set-defaults gpt-4 -l rpm:1000/min -l tph:50000/hour
""",
)
@click.argument("resource_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@click.option(
    "--limit",
    "-l",
    "limits",
    multiple=True,
    required=True,
    help="Limit in 'name:rate[/period]' or 'name:rate[/period]:burst' format (repeatable). "
    "Period: /sec, /min (default), /hour, /day.",
)
@soft_option
@namespace_option
def resource_set_defaults(
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    limits: tuple[str, ...],
    soft_names: tuple[str, ...],
    namespace: str,
) -> None:
    """Set default limits for a resource.

    RESOURCE_NAME is the resource to configure (e.g., 'gpt-4', 'claude-3').
    Resource defaults override system defaults for this specific resource.

    \f

    **Examples:**
        ```bash
        # Set TPM and RPM defaults for gpt-4
        zae-limiter resource set-defaults gpt-4 -l tpm:100000 -l rpm:1000

        # Set limits with explicit period
        zae-limiter resource set-defaults gpt-4 -l rpm:1000/min -l tph:50000/hour
        ```
    """
    from .exceptions import ValidationError
    from .models import Limit as LimitModel

    # Parse limits
    parsed_limits: list[LimitModel] = []
    for limit_str in limits:
        try:
            parsed_limits.append(_parse_limit(limit_str))
        except click.BadParameter as e:
            click.echo(f"Error: {e.message}", err=True)
            sys.exit(1)
    parsed_limits = _apply_soft(parsed_limits, soft_names)

    async def _set() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            await repo.set_resource_defaults(resource_name, parsed_limits)
            click.echo(f"Set {len(parsed_limits)} default(s) for resource '{resource_name}':")
            for limit in parsed_limits:
                _echo_limit(limit)
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to set resource defaults: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_set())


@resource.command(
    "get-defaults",
    epilog="""\b
Examples:
    \b
    zae-limiter resource get-defaults gpt-4
    \b
    zae-limiter resource get-defaults claude-3 --name prod
""",
)
@click.argument("resource_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def resource_get_defaults(
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Get default limits for a resource.

    RESOURCE_NAME is the resource to query (e.g., 'gpt-4', 'claude-3').

    \f

    **Examples:**
        ```bash
        zae-limiter resource get-defaults gpt-4
        zae-limiter resource get-defaults claude-3 --name prod
        ```

    **Sample Output:**
        ```
        Defaults for resource 'gpt-4':
          rpm: 500/min
          tpm: 50000/min
        ```
    """
    from .exceptions import ValidationError

    async def _get() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            limits = await repo.get_resource_defaults(resource_name)
            if not limits:
                click.echo(f"No defaults configured for resource '{resource_name}'")
            else:
                click.echo(f"Defaults for resource '{resource_name}':")
                for limit in limits:
                    _echo_limit(limit)

            # Read the disabled flag regardless of whether limits exist:
            # disable_resource() deliberately works on a resource with no
            # config, producing a stub with `disabled` and no limits (ADR-125).
            disabled = await repo.get_resource_disabled(resource_name)
            _echo_disabled_status(disabled)
            _echo_cascade_policy(await repo.get_resource_cascade(resource_name))
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to get resource defaults: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_get())


@resource.command(
    "delete-defaults",
    epilog="""\b
Examples:
    \b
    # Delete with confirmation prompt
    zae-limiter resource delete-defaults gpt-4
    \b
    # Skip confirmation
    zae-limiter resource delete-defaults gpt-4 --yes
""",
)
@click.argument("resource_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompt",
)
@namespace_option
def resource_delete_defaults(
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    yes: bool,
    namespace: str,
) -> None:
    """Delete default limits for a resource.

    RESOURCE_NAME is the resource to delete defaults from (e.g., 'gpt-4', 'claude-3').

    \f

    **Examples:**
        ```bash
        # Delete with confirmation prompt
        zae-limiter resource delete-defaults gpt-4

        # Skip confirmation
        zae-limiter resource delete-defaults gpt-4 --yes
        ```
    """
    from .exceptions import ValidationError

    if not yes:
        if not click.confirm(f"Delete all defaults for resource '{resource_name}'?"):
            click.echo("Cancelled")
            return

    async def _delete() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            await repo.delete_resource_defaults(resource_name)
            click.echo(f"Deleted defaults for resource '{resource_name}'")
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to delete resource defaults: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_delete())


@resource.command(
    "disable",
    epilog="""\b
Examples:
    \b
    # Turn off a resource for everyone without an entity-level override
    zae-limiter resource disable gpt-4
""",
)
@click.argument("resource_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def resource_disable(
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Disable a resource.

    RESOURCE_NAME is the resource to disable (e.g., 'gpt-4').

    Existing buckets are stamped immediately, so the change takes effect on the
    next request. Entities with an explicit enable override keep their access.

    \f

    **Examples:**
        ```bash
        zae-limiter resource disable gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.disable_resource(resource_name)
            click.echo(f"Disabled resource '{resource_name}' ({count} buckets stamped)")
        except Exception as e:
            click.echo(f"Error: Failed to disable resource: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@resource.command(
    "bypass",
    epilog="""\b
Examples:
    \b
    # Admit every request to a resource without debiting its limits
    zae-limiter resource bypass gpt-4
""",
)
@click.argument("resource_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def resource_bypass(
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Bypass a resource: admit every request, debit nothing, keep counting.

    RESOURCE_NAME is the resource to bypass (e.g., 'gpt-4').

    Consumption is still counted in usage snapshots; only the reserved `wcu`
    limit still gates. Entities with their own explicit value (disable or
    enable) keep it. Lift it with `resource clear-disabled`. Needs the stack's
    Lambdas at 0.17.0 or later.

    \f

    **Examples:**
        ```bash
        zae-limiter resource bypass gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.bypass_resource(resource_name)
            click.echo(f"Bypassed resource '{resource_name}' ({count} buckets stamped)")
        except Exception as e:
            click.echo(f"Error: Failed to bypass resource: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@resource.command(
    "enable",
    epilog="""\b
Examples:
    \b
    # Explicitly enable a resource that is disabled by default
    zae-limiter resource enable gpt-4
""",
)
@click.argument("resource_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def resource_enable(
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Explicitly enable a resource.

    RESOURCE_NAME is the resource to enable (e.g., 'gpt-4'). Stores an explicit
    `disabled: false` at the resource level, which is the same value the
    resource resolves to when nothing sets it; use `clear-disabled` to go back
    to inheriting instead. There is no system-level disable.

    \f

    **Examples:**
        ```bash
        zae-limiter resource enable gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.enable_resource(resource_name)
            click.echo(f"Enabled resource '{resource_name}' ({count} buckets cleared)")
        except Exception as e:
            click.echo(f"Error: Failed to enable resource: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@resource.command(
    "clear-disabled",
    epilog="""\b
Examples:
    \b
    # Revert to inheriting the disabled state
    zae-limiter resource clear-disabled gpt-4
""",
)
@click.argument("resource_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def resource_clear_disabled(
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Clear a resource's explicit disabled flag, reverting to inherit.

    RESOURCE_NAME is the resource to clear (e.g., 'gpt-4'). Removes any explicit
    disable/enable value, so the resource resolves whatever it would inherit
    (currently always enabled, since there is no system-level disable).

    \f

    **Examples:**
        ```bash
        zae-limiter resource clear-disabled gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.clear_resource_disabled(resource_name)
            click.echo(
                f"Cleared disabled flag for resource '{resource_name}' ({count} buckets updated)"
            )
        except Exception as e:
            click.echo(f"Error: Failed to clear resource disabled flag: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@resource.command(
    "set-cascade",
    epilog="""\b
Examples:
    \b
    # Model limits cascade to the org; the shared budget does not
    zae-limiter resource set-cascade gpt-4 on
    zae-limiter resource set-cascade llm off
""",
)
@click.argument("resource_name")
@click.argument("value", type=click.Choice(["on", "off"]))
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def resource_set_cascade(
    resource_name: str,
    value: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Set whether entities cascade to their parent on a resource.

    RESOURCE_NAME is the resource (e.g., 'gpt-4'); VALUE is 'on' or 'off'.
    An entity's own policy for the resource (or its entity-wide one) still
    wins. Existing buckets are restamped immediately. Requires a stack whose
    Lambdas are 0.16.0 or later (run 'zae-limiter upgrade' first if not).

    \f

    **Examples:**
        ```bash
        zae-limiter resource set-cascade gpt-4 on
        zae-limiter resource set-cascade llm off
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.set_resource_cascade(resource_name, value == "on")
            click.echo(
                f"Set cascade {value} for resource '{resource_name}' ({count} buckets stamped)"
            )
        except Exception as e:
            click.echo(f"Error: Failed to set resource cascade: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@resource.command(
    "clear-cascade",
    epilog="""\b
Examples:
    \b
    # Go back to each entity's own cascade setting
    zae-limiter resource clear-cascade llm
""",
)
@click.argument("resource_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def resource_clear_cascade(
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Clear a resource's cascade policy, reverting to inherit.

    RESOURCE_NAME is the resource to clear (e.g., 'llm'). Entities then
    cascade per their own policy, or per the flag they were created with.

    \f

    **Examples:**
        ```bash
        zae-limiter resource clear-cascade llm
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.clear_resource_cascade(resource_name)
            click.echo(
                f"Cleared cascade policy for resource '{resource_name}' ({count} buckets updated)"
            )
        except Exception as e:
            click.echo(f"Error: Failed to clear resource cascade: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@resource.command(
    "list",
    epilog="""\b
Examples:
    \b
    zae-limiter resource list
    \b
    zae-limiter resource list --name prod
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def resource_list(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """List all resources with configured defaults.

    \f

    **Examples:**
        ```bash
        zae-limiter resource list
        zae-limiter resource list --name prod
        ```

    **Sample Output:**
        ```
        Resources with configured defaults:
          gpt-4
          gpt-3.5-turbo
          claude-3
        ```
    """

    async def _list() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            resources = await repo.list_resources_with_defaults()
            if not resources:
                click.echo("No resources with configured defaults")
                return

            click.echo("Resources with configured defaults:")
            for res in resources:
                click.echo(f"  {res}")
        except Exception as e:
            click.echo(f"Error: Failed to list resources: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_list())


# -------------------------------------------------------------------------
# System config commands
# -------------------------------------------------------------------------


@cli.group()
def system() -> None:
    """System-level default limit configuration.

    Configure global defaults that apply to ALL resources unless overridden.
    System defaults are the lowest priority in the hierarchy.
    """
    pass


@system.command(
    "set-defaults",
    epilog="""\b
Examples:
    \b
    # Set global defaults
    zae-limiter system set-defaults -l tpm:10000 -l rpm:100
    \b
    # Set defaults with unavailability behavior
    zae-limiter system set-defaults -l tpm:10000 --on-unavailable allow
    \b
    # Set per-hour limits
    zae-limiter system set-defaults -l tph:100000/hour -l rph:5000/hour
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@click.option(
    "--limit",
    "-l",
    "limits",
    multiple=True,
    required=True,
    help="Limit in 'name:rate[/period]' or 'name:rate[/period]:burst' format (repeatable). "
    "Period: /sec, /min (default), /hour, /day.",
)
@soft_option
@click.option(
    "--on-unavailable",
    type=click.Choice(["allow", "block"]),
    help="Behavior when DynamoDB is unavailable",
)
@namespace_option
def system_set_defaults(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    limits: tuple[str, ...],
    soft_names: tuple[str, ...],
    on_unavailable: str | None,
    namespace: str,
) -> None:
    """Set system-wide default limits.

    System defaults apply to ALL resources unless overridden at resource or entity level.

    \f

    **Examples:**
        ```bash
        # Set global defaults
        zae-limiter system set-defaults -l tpm:10000 -l rpm:100

        # Set defaults with unavailability behavior
        zae-limiter system set-defaults -l tpm:10000 --on-unavailable allow
        ```
    """
    from .exceptions import ValidationError
    from .models import Limit as LimitModel

    # Parse limits
    parsed_limits: list[LimitModel] = []
    for limit_str in limits:
        try:
            parsed_limits.append(_parse_limit(limit_str))
        except click.BadParameter as e:
            click.echo(f"Error: {e.message}", err=True)
            sys.exit(1)
    parsed_limits = _apply_soft(parsed_limits, soft_names)

    async def _set() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            from .models import OnUnavailableAction

            on_unavailable_action: OnUnavailableAction | None = (
                cast(OnUnavailableAction, on_unavailable) if on_unavailable else None
            )
            await repo.set_system_defaults(parsed_limits, on_unavailable=on_unavailable_action)
            n_limits = len(parsed_limits)
            click.echo(f"Set {n_limits} system-wide default(s):")
            for limit in parsed_limits:
                _echo_limit(limit)
            if on_unavailable:
                click.echo(f"  on_unavailable: {on_unavailable}")
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to set system defaults: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_set())


@system.command(
    "get-defaults",
    epilog="""\b
Examples:
    \b
    zae-limiter system get-defaults
    \b
    zae-limiter system get-defaults --name prod
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def system_get_defaults(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Get system-wide default limits and config.

    \f

    **Examples:**
        ```bash
        zae-limiter system get-defaults
        zae-limiter system get-defaults --name prod
        ```

    **Sample Output:**
        ```
        System-wide defaults:
          Limits:
            rpm: 1000/min
            tpm: 100000/min
          on_unavailable: allow
        ```
    """
    from .exceptions import ValidationError

    async def _get() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            limits, on_unavailable = await repo.get_system_defaults()
            if not limits and not on_unavailable:
                click.echo("No system defaults configured")
                return

            click.echo("System-wide defaults:")
            if limits:
                click.echo("  Limits:")
                for limit in limits:
                    _echo_limit(limit, indent="    ")
            if on_unavailable:
                click.echo(f"  on_unavailable: {on_unavailable}")
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to get system defaults: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_get())


@system.command(
    "delete-defaults",
    epilog="""\b
Examples:
    \b
    # Delete with confirmation prompt
    zae-limiter system delete-defaults
    \b
    # Skip confirmation
    zae-limiter system delete-defaults --yes
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompt",
)
@namespace_option
def system_delete_defaults(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    yes: bool,
    namespace: str,
) -> None:
    """Delete all system-wide default limits and config.

    \f

    **Examples:**
        ```bash
        # Delete with confirmation prompt
        zae-limiter system delete-defaults

        # Skip confirmation
        zae-limiter system delete-defaults --yes
        ```
    """
    from .exceptions import ValidationError

    if not yes:
        if not click.confirm("Delete all system-wide defaults?"):
            click.echo("Cancelled")
            return

    async def _delete() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            await repo.delete_system_defaults()
            click.echo("Deleted all system-wide defaults")
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to delete system defaults: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_delete())


# -------------------------------------------------------------------------
# Entity config commands
# -------------------------------------------------------------------------


@cli.group()
def entity() -> None:
    """Entity-level limit configuration.

    Manage entities (users, API keys, projects) and their custom limits.
    Entity limits have highest priority, overriding resource and system defaults.
    """
    pass


@entity.command(
    "create",
    epilog="""\b
Examples:
    \b
    # Create a standalone entity
    zae-limiter entity create user-123
    \b
    # Create with display name
    zae-limiter entity create api-key-abc --display-name "Production API"
    \b
    # Create with parent and cascade
    zae-limiter entity create user-123 --parent org-456 --cascade
""",
)
@click.argument("entity_id")
@click.option(
    "--display-name",
    default=None,
    help="Human-readable name (defaults to entity_id)",
)
@click.option(
    "--parent",
    default=None,
    help="Parent entity ID (for hierarchical limits)",
)
@click.option(
    "--cascade/--no-cascade",
    default=False,
    help="Enable cascade: acquire() also consumes from parent entity",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_create(
    entity_id: str,
    display_name: str | None,
    parent: str | None,
    cascade: bool,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Create a new entity.

    ENTITY_ID is the unique identifier for the entity (e.g., 'user-123', 'api-key-abc').

    \f

    **Examples:**
        ```bash
        # Create a standalone entity
        zae-limiter entity create user-123

        # Create with display name
        zae-limiter entity create api-key-abc --display-name "Production API"

        # Create with parent and cascade
        zae-limiter entity create user-123 --parent org-456 --cascade
        ```
    """

    async def _create() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            entity = await repo.create_entity(
                entity_id=entity_id,
                name=display_name,
                parent_id=parent,
                cascade=cascade,
            )
            click.echo(f"Created entity '{entity.id}'")
            if entity.name and entity.name != entity.id:
                click.echo(f"  Name:    {entity.name}")
            if entity.parent_id:
                click.echo(f"  Parent:  {entity.parent_id}")
            click.echo(f"  Cascade: {entity.cascade}")
        except Exception as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_create())


@entity.command(
    "show",
    epilog="""\b
Examples:
    \b
    zae-limiter entity show user-123
    \b
    zae-limiter entity show api-key-abc --name prod
""",
)
@click.argument("entity_id")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_show(
    entity_id: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Show details for an entity.

    ENTITY_ID is the entity to query (e.g., 'user-123', 'api-key-abc').

    \f

    **Examples:**
        ```bash
        zae-limiter entity show user-123
        zae-limiter entity show api-key-abc --name prod
        ```

    **Sample Output:**
        ```
        Entity: user-123
          Name:       Alice Smith
          Parent:     org-456
          Cascade:    True
          Created:    2026-01-15T10:30:00Z
          Metadata:   {'tier': 'premium'}
        ```
    """

    async def _show() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            entity = await repo.get_entity(entity_id)
            if entity is None:
                click.echo(f"Entity '{entity_id}' not found", err=True)
                sys.exit(1)

            click.echo(f"Entity: {entity.id}")
            if entity.name and entity.name != entity.id:
                click.echo(f"  Name:       {entity.name}")
            click.echo(f"  Parent:     {entity.parent_id or '(none)'}")
            click.echo(f"  Cascade:    {entity.cascade}")
            if entity.created_at:
                click.echo(f"  Created:    {entity.created_at}")
            if entity.metadata:
                click.echo(f"  Metadata:   {entity.metadata}")
        except Exception as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_show())


@entity.command(
    "set-limits",
    epilog="""\b
Examples:
    \b
    # Set premium user limits for gpt-4
    zae-limiter entity set-limits user-premium -r gpt-4 -l tpm:100000 -l rpm:1000
    \b
    # Set limits for claude-3 with per-hour period
    zae-limiter entity set-limits api-key-123 -r claude-3 -l tph:50000/hour
""",
)
@click.argument("entity_id")
@click.option(
    "--resource",
    "-r",
    "resource_name",
    default="_default_",
    help="Resource name (e.g., 'gpt-4', '_default_' for all resources). Default: _default_",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@click.option(
    "--limit",
    "-l",
    "limits",
    multiple=True,
    required=True,
    help="Limit in 'name:rate[/period]' or 'name:rate[/period]:burst' format (repeatable). "
    "Period: /sec, /min (default), /hour, /day.",
)
@soft_option
@namespace_option
def entity_set_limits(
    entity_id: str,
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    limits: tuple[str, ...],
    soft_names: tuple[str, ...],
    namespace: str,
) -> None:
    """Set limits for a specific entity and resource.

    ENTITY_ID is the entity to configure (e.g., 'user-123', 'api-key-abc').
    Entity limits override resource and system defaults.

    \f

    **Examples:**
        ```bash
        # Set premium user limits for gpt-4
        zae-limiter entity set-limits user-premium -r gpt-4 -l tpm:100000 -l rpm:1000

        # Set limits for claude-3 with per-hour period
        zae-limiter entity set-limits api-key-123 -r claude-3 -l tph:50000/hour
        ```
    """
    from .exceptions import ValidationError
    from .models import Limit as LimitModel

    # Parse limits
    parsed_limits: list[LimitModel] = []
    for limit_str in limits:
        try:
            parsed_limits.append(_parse_limit(limit_str))
        except click.BadParameter as e:
            click.echo(f"Error: {e.message}", err=True)
            sys.exit(1)
    parsed_limits = _apply_soft(parsed_limits, soft_names)

    async def _set() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            await repo.set_limits(entity_id, parsed_limits, resource=resource_name)
            click.echo(
                f"Set {len(parsed_limits)} limit(s) for entity '{entity_id}' "
                f"on resource '{resource_name}':"
            )
            for limit in parsed_limits:
                _echo_limit(limit)
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to set entity limits: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_set())


@entity.command(
    "get-limits",
    epilog="""\b
Examples:
    \b
    zae-limiter entity get-limits user-premium --resource gpt-4
    \b
    zae-limiter entity get-limits api-key-123 -r claude-3
""",
)
@click.argument("entity_id")
@click.option(
    "--resource",
    "-r",
    "resource_name",
    default="_default_",
    help="Resource name (e.g., 'gpt-4', '_default_' for all resources). Default: _default_",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_get_limits(
    entity_id: str,
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Get limits for a specific entity and resource.

    ENTITY_ID is the entity to query (e.g., 'user-123', 'api-key-abc').

    \f

    **Examples:**
        ```bash
        zae-limiter entity get-limits user-premium --resource gpt-4
        zae-limiter entity get-limits api-key-123 -r claude-3
        ```

    **Sample Output:**
        ```
        Limits for entity 'user-premium' on resource 'gpt-4':
          rpm: 1000/min
          tpm: 100000/min
        ```
    """
    from .exceptions import ValidationError

    async def _get() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            limits = await repo.get_limits(entity_id, resource=resource_name)
            if not limits:
                click.echo(
                    f"No limits configured for entity '{entity_id}' on resource '{resource_name}'"
                )
            else:
                click.echo(f"Limits for entity '{entity_id}' on resource '{resource_name}':")
                for limit in limits:
                    _echo_limit(limit)

            # Read the disabled flag regardless of whether limits exist:
            # disable_entity() deliberately works on an entity with no config,
            # producing a stub with `disabled` and no limits (ADR-125).
            disabled = await repo.get_entity_disabled(entity_id, resource_name)
            _echo_disabled_status(disabled)
            _echo_cascade_policy(await repo.get_entity_cascade(entity_id, resource_name))
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to get entity limits: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_get())


@entity.command(
    "delete-limits",
    epilog="""\b
Examples:
    \b
    # Delete with confirmation
    zae-limiter entity delete-limits user-premium --resource gpt-4
    \b
    # Skip confirmation
    zae-limiter entity delete-limits user-premium -r gpt-4 --yes
""",
)
@click.argument("entity_id")
@click.option(
    "--resource",
    "-r",
    "resource_name",
    default="_default_",
    help="Resource name (e.g., 'gpt-4', '_default_' for all resources). Default: _default_",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompt",
)
@namespace_option
def entity_delete_limits(
    entity_id: str,
    resource_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    yes: bool,
    namespace: str,
) -> None:
    """Delete limits for a specific entity and resource.

    ENTITY_ID is the entity to delete limits from (e.g., 'user-123', 'api-key-abc').

    \f

    **Examples:**
        ```bash
        # Delete with confirmation
        zae-limiter entity delete-limits user-premium --resource gpt-4

        # Skip confirmation
        zae-limiter entity delete-limits user-premium -r gpt-4 --yes
        ```
    """
    from .exceptions import ValidationError

    if not yes:
        if not click.confirm(
            f"Delete limits for entity '{entity_id}' on resource '{resource_name}'?"
        ):
            click.echo("Cancelled")
            return

    async def _delete() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            await repo.delete_limits(entity_id, resource=resource_name)
            click.echo(f"Deleted limits for entity '{entity_id}' on resource '{resource_name}'")
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to delete entity limits: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_delete())


@entity.command(
    "disable",
    epilog="""\b
Examples:
    \b
    # Disable an entity across all resources
    zae-limiter entity disable user-123
    \b
    # Disable an entity for a specific resource only
    zae-limiter entity disable user-123 --resource gpt-4
""",
)
@click.argument("entity_id")
@click.option(
    "--resource",
    default=None,
    help="Resource to scope to. Omit to apply across all resources for this entity.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_disable(
    entity_id: str,
    resource: str | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Disable an entity.

    ENTITY_ID is the entity to disable (e.g., 'user-123', 'api-key-abc').

    Omit --resource to disable the entity across every resource (targets the
    entity's `_default_` config). Existing buckets are stamped immediately, so
    the change takes effect on the next request.

    \f

    **Examples:**
        ```bash
        zae-limiter entity disable user-123
        zae-limiter entity disable user-123 --resource gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.disable_entity(entity_id, resource=resource)
            click.echo(f"Disabled entity '{entity_id}' ({count} buckets stamped)")
        except Exception as e:
            click.echo(f"Error: Failed to disable entity: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "bypass",
    epilog="""\b
Examples:
    \b
    # Admit every request an entity makes, on every resource
    zae-limiter entity bypass user-123
    \b
    # Only on one resource
    zae-limiter entity bypass user-123 --resource gpt-4
""",
)
@click.argument("entity_id")
@click.option(
    "--resource",
    default=None,
    help="Resource to scope to. Omit to apply across all resources for this entity.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_bypass(
    entity_id: str,
    resource: str | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Bypass an entity: admit every request, debit nothing, keep counting.

    ENTITY_ID is the entity to bypass (e.g., 'user-123', 'api-key-abc').

    Omit --resource to bypass the entity on every resource (targets its
    `_default_` config). Re-admits the entity to a disabled resource too. A
    bypass never extends to the entity's cascade parent. Lift it with
    `entity clear-disabled`. Needs the stack's Lambdas at 0.17.0 or later.

    \f

    **Examples:**
        ```bash
        zae-limiter entity bypass user-123
        zae-limiter entity bypass user-123 --resource gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.bypass_entity(entity_id, resource=resource)
            click.echo(f"Bypassed entity '{entity_id}' ({count} buckets stamped)")
        except Exception as e:
            click.echo(f"Error: Failed to bypass entity: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "enable",
    epilog="""\b
Examples:
    \b
    # Re-admit an entity to a resource that is disabled for everyone else
    zae-limiter entity enable user-123 --resource gpt-4
""",
)
@click.argument("entity_id")
@click.option(
    "--resource",
    default=None,
    help="Resource to scope to. Omit to apply across all resources for this entity.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_enable(
    entity_id: str,
    resource: str | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Explicitly enable an entity, as an override.

    ENTITY_ID is the entity to enable (e.g., 'user-123', 'api-key-abc').

    This is an override: it re-admits one entity to a resource that is
    disabled at the resource level, while everyone else stays blocked. Omit
    --resource to apply the override across every resource for this entity
    (targets the entity's `_default_` config).

    \f

    **Examples:**
        ```bash
        zae-limiter entity enable user-123 --resource gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.enable_entity(entity_id, resource=resource)
            click.echo(f"Enabled entity '{entity_id}' ({count} buckets cleared)")
        except Exception as e:
            click.echo(f"Error: Failed to enable entity: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "clear-disabled",
    epilog="""\b
Examples:
    \b
    # Revert an entity to inheriting the resource's disabled state
    zae-limiter entity clear-disabled user-123 --resource gpt-4
""",
)
@click.argument("entity_id")
@click.option(
    "--resource",
    default=None,
    help="Resource to scope to. Omit to apply across all resources for this entity.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_clear_disabled(
    entity_id: str,
    resource: str | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Clear an entity's explicit disabled flag, reverting to inherit.

    ENTITY_ID is the entity to clear (e.g., 'user-123', 'api-key-abc'). Removes
    any explicit disable/enable value, so the entity resolves whatever it
    would inherit from the resource level (there is no system level). Omit
    --resource to apply across every resource for this entity (targets the
    entity's `_default_` config).

    \f

    **Examples:**
        ```bash
        zae-limiter entity clear-disabled user-123 --resource gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.clear_entity_disabled(entity_id, resource=resource)
            click.echo(f"Cleared disabled flag for entity '{entity_id}' ({count} buckets updated)")
        except Exception as e:
            click.echo(f"Error: Failed to clear entity disabled flag: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "set-cascade",
    epilog="""\b
Examples:
    \b
    # This user's model calls count against its org too
    zae-limiter entity set-cascade user-123 on --resource gpt-4
    \b
    # This user never cascades, on any resource without its own policy
    zae-limiter entity set-cascade user-123 off
""",
)
@click.argument("entity_id")
@click.argument("value", type=click.Choice(["on", "off"]))
@click.option(
    "--resource",
    default=None,
    help="Resource to scope to. Omit to apply across all resources for this entity.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_set_cascade(
    entity_id: str,
    value: str,
    resource: str | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Set whether an entity cascades to its parent.

    ENTITY_ID is the entity (e.g., 'user-123'); VALUE is 'on' or 'off'. Omit
    --resource to set it for every resource that has no policy of its own
    (targets the entity's `_default_` config). Existing buckets are restamped
    immediately. Requires a stack whose Lambdas are 0.16.0 or later (run
    'zae-limiter upgrade' first if not).

    \f

    **Examples:**
        ```bash
        zae-limiter entity set-cascade user-123 on --resource gpt-4
        zae-limiter entity set-cascade user-123 off
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.set_entity_cascade(entity_id, value == "on", resource=resource)
            click.echo(f"Set cascade {value} for entity '{entity_id}' ({count} buckets stamped)")
        except Exception as e:
            click.echo(f"Error: Failed to set entity cascade: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "clear-cascade",
    epilog="""\b
Examples:
    \b
    # Revert an entity to the resource's (or its own creation-time) setting
    zae-limiter entity clear-cascade user-123 --resource gpt-4
""",
)
@click.argument("entity_id")
@click.option(
    "--resource",
    default=None,
    help="Resource to scope to. Omit to apply across all resources for this entity.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_clear_cascade(
    entity_id: str,
    resource: str | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Clear an entity's cascade policy, reverting to inherit.

    ENTITY_ID is the entity to clear (e.g., 'user-123'). Omit --resource to
    clear its entity-wide policy (the entity's `_default_` config).

    \f

    **Examples:**
        ```bash
        zae-limiter entity clear-cascade user-123 --resource gpt-4
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            count = await repo.clear_entity_cascade(entity_id, resource=resource)
            click.echo(f"Cleared cascade policy for entity '{entity_id}' ({count} buckets updated)")
        except Exception as e:
            click.echo(f"Error: Failed to clear entity cascade: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "set-parent",
    epilog="""\b
Examples:
    \b
    # Move a user to another organisation
    zae-limiter entity set-parent user-123 --parent org-b
    \b
    # Make a user a root entity
    zae-limiter entity set-parent user-123 --none
""",
)
@click.argument("entity_id")
@click.option("--parent", "parent_id", default=None, help="The new parent (must exist).")
@click.option("--none", "no_parent", is_flag=True, help="Move the entity to no parent.")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_set_parent(
    entity_id: str,
    parent_id: str | None,
    no_parent: bool,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Move an entity to a new parent, or to no parent.

    ENTITY_ID is the entity to move (e.g., 'user-123'). Give exactly one of
    --parent or --none. Existing buckets are restamped immediately, and every
    process debits the new parent from its next acquire. Usage already charged
    to the old parent stays there. Whether the entity debits its new parent
    follows its cascade policy (see set-cascade). Requires a stack whose
    Lambdas are 0.17.0 or later (run 'zae-limiter upgrade' first if not).

    \f

    **Examples:**
        ```bash
        zae-limiter entity set-parent user-123 --parent org-b
        zae-limiter entity set-parent user-123 --none
        ```
    """
    if (parent_id is None) == (not no_parent):
        click.echo("Error: Give exactly one of --parent or --none.", err=True)
        sys.exit(2)

    async def _run() -> None:
        from .exceptions import FanoutIncomplete

        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            # Strongly consistent: a replica from before an earlier move
            # would name the wrong old parent in the message (ADR-150).
            before = await repo.get_entity(entity_id, consistent_read=True)
            count = await repo.set_parent(entity_id, parent_id)
            old = (before.parent_id if before else None) or "(none)"
            click.echo(
                f"Moved entity '{entity_id}' from {old} to {parent_id or '(none)'} "
                f"({count} buckets stamped)"
            )
        except FanoutIncomplete as e:
            click.echo(
                f"Error: Moved entity '{entity_id}', but only {e.stamped} buckets were "
                f"restamped ({e.cause}). Re-run the same command to finish.",
                err=True,
            )
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to set parent: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


def _shards(count: int) -> str:
    """``1 shard`` / ``N shards``, for the reset and top-up summaries."""
    return f"{count} shard" if count == 1 else f"{count} shards"


@entity.command(
    "reset",
    epilog="""\b
Examples:
    \b
    # Give user-123 its whole gpt-4 allowance back now
    zae-limiter entity reset user-123 --resource gpt-4
    \b
    # Reset only the session quota, leaving the other limits as they are
    zae-limiter entity reset user-123 -r claude --limit session
""",
)
@click.argument("entity_id")
@click.option("--resource", "-r", required=True, help="Resource to reset (one at a time).")
@click.option(
    "--limit",
    "-l",
    "limit_names",
    multiple=True,
    help="Limit to reset (repeatable). Omit to reset every limit on the resource.",
)
@click.option(
    "--idempotency-key",
    default=None,
    help="Name this operation (1-64 of letters, digits, . _ : -) so a retry with the same "
    "key within three days is applied once. Without one, an error leaves the outcome unknown.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_reset(
    entity_id: str,
    resource: str,
    limit_names: tuple[str, ...],
    idempotency_key: str | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Restore an entity's balance on one resource to its full share, now.

    ENTITY_ID is the entity (e.g., 'user-123'). Every shard of the bucket is
    restored in one transaction: a dripping limit to its ceiling (debt is
    forgiven), a calendar quota to its share as a new period, a session quota
    to its share with its window ended, so the next request opens a fresh one.
    The consumption counter, the disabled flag, config and the parent's buckets
    are left alone. A bucket that does not exist yet is left alone too.

    \f

    **Examples:**
        ```bash
        zae-limiter entity reset user-123 --resource gpt-4
        zae-limiter entity reset user-123 -r claude --limit session
        ```
    """

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            result = await repo.reset_bucket(
                entity_id,
                resource,
                limits=list(limit_names) or None,
                idempotency_key=idempotency_key,
            )
            if not result.shards:
                click.echo(f"Nothing to reset: '{entity_id}' has no bucket for '{resource}'")
                return
            restored = ", ".join(f"{k}: {v:+,}" for k, v in sorted(result.amounts.items()))
            click.echo(
                f"Reset '{entity_id}' on '{resource}' ({_shards(result.shards)}; {restored})"
            )
        except Exception as e:
            click.echo(f"Error: Failed to reset bucket: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


def _parse_top_up(value: str) -> tuple[str, int]:
    """Parse one ``--add LIMIT:N`` into ``(limit, whole tokens)``."""
    limit_name, sep, amount = value.rpartition(":")
    if not sep or not limit_name:
        raise click.BadParameter(f"'{value}' is not LIMIT:N (e.g. 'session:5000')")
    try:
        tokens = int(amount.replace(",", "").replace("_", ""))
    except ValueError:
        raise click.BadParameter(f"'{amount}' in '{value}' is not a whole number") from None
    if tokens <= 0:
        raise click.BadParameter(f"'{value}': the amount must be positive")
    return limit_name, tokens


@entity.command(
    "top-up",
    epilog="""\b
Examples:
    \b
    # A purchase: 5,000 more tokens of the session quota, this period only
    zae-limiter entity top-up user-123 -r claude --add session:5000
    \b
    # A plan upgrade from 10,000 to 25,000: set the new plan, then add the difference
    zae-limiter entity set-limits user-123 -r claude ...
    zae-limiter entity top-up user-123 -r claude --add daily:15000
""",
)
@click.argument("entity_id")
@click.option("--resource", "-r", required=True, help="Resource to top up.")
@click.option(
    "--add",
    "-a",
    "additions",
    multiple=True,
    required=True,
    help="LIMIT:N — add N whole tokens to LIMIT (repeatable).",
)
@click.option(
    "--idempotency-key",
    default=None,
    help="Name this operation (1-64 of letters, digits, . _ : -) so a retry with the same "
    "key within three days is applied once. Without one, an error leaves the outcome unknown.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_top_up(
    entity_id: str,
    resource: str,
    additions: tuple[str, ...],
    idempotency_key: str | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Add tokens to an entity's balance on one resource, now.

    ENTITY_ID is the entity (e.g., 'user-123'). A quota gains exactly N, above
    its plan if need be, until its next reset or window end; a session quota
    with no live window opens one. A dripping limit gains at most the room
    below its ceiling. A quota top-up needs a stack whose Lambdas are 0.17.0 or
    later (run 'zae-limiter upgrade' first if not).

    \f

    **Examples:**
        ```bash
        zae-limiter entity top-up user-123 -r claude --add session:5000
        zae-limiter entity top-up user-123 -r gpt-4 --add rpd:100 --add tpd:50000
        ```
    """
    amounts: dict[str, int] = {}
    for value in additions:
        limit_name, tokens = _parse_top_up(value)
        amounts[limit_name] = amounts.get(limit_name, 0) + tokens

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            result = await repo.top_up(
                entity_id, resource, amounts, idempotency_key=idempotency_key
            )
            if not result.shards:
                click.echo(
                    f"Nothing to top up: '{entity_id}' has no bucket for '{resource}', "
                    "and a dripping limit starts full"
                )
            else:
                granted = ", ".join(f"{k}: +{v:,}" for k, v in sorted(result.amounts.items()))
                click.echo(
                    f"Topped up '{entity_id}' on '{resource}' ({_shards(result.shards)}; {granted})"
                )
            short = sorted(k for k, v in result.amounts.items() if v < amounts[k])
            if short:
                click.echo(
                    f"Note: {', '.join(short)} granted less than asked: a dripping limit "
                    "is never topped up past its ceiling.",
                    err=True,
                )
        except Exception as e:
            click.echo(f"Error: Failed to top up bucket: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "list-over-sharded",
    epilog="""\b
Examples:
    \b
    # Find buckets stored past the shard cap (#747)
    zae-limiter entity list-over-sharded
    \b
    # Anything stored above 8 shards, in one namespace
    zae-limiter entity list-over-sharded --threshold 8 -N tenant-alpha
""",
)
@click.option(
    "--threshold",
    type=click.IntRange(min=1),
    default=32,
    show_default=True,
    help="List buckets storing a shard count above this.",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_list_over_sharded(
    threshold: int,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """List buckets whose stored shard count is above a threshold.

    An aggregator older than #745 could walk a bucket past the cap of 32
    shards, leaving the entity almost fully blocked. Each line is
    ``ENTITY_ID  RESOURCE  SHARD_COUNT``, largest first; repair one with
    ``entity collapse-shards``. This scans the whole table (every item is read
    and billed), so run it as an operator, not on a schedule.

    \f

    **Examples:**
        ```bash
        zae-limiter entity list-over-sharded
        zae-limiter entity list-over-sharded --threshold 8 -N tenant-alpha
        ```
    """

    async def _run() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            rows = await repo.list_over_sharded_buckets(threshold)
            for entity_id, resource, count in rows:
                click.echo(f"{entity_id}\t{resource}\t{count}")
            if not rows:
                click.echo(f"No bucket stores more than {threshold} shards")
        except Exception as e:
            click.echo(f"Error: Failed to list over-sharded buckets: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "collapse-shards",
    epilog="""\b
Examples:
    \b
    # Collapse one over-sharded bucket back to a single shard
    zae-limiter entity collapse-shards user-123 -r gpt-4 --yes
    \b
    # Collapse every bucket stored above 32 shards in the namespace
    zae-limiter entity collapse-shards --all --yes
""",
)
@click.argument("entity_id", required=False)
@click.option("--resource", "-r", default=None, help="Resource to collapse (with ENTITY_ID).")
@click.option(
    "--all",
    "collapse_all",
    is_flag=True,
    help="Collapse every bucket in the namespace stored above --threshold shards.",
)
@click.option(
    "--threshold",
    type=click.IntRange(min=1),
    default=32,
    show_default=True,
    help="With --all: collapse buckets storing a shard count above this.",
)
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation.")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option("--region", help="AWS region (default: use boto3 defaults)")
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_collapse_shards(
    entity_id: str | None,
    resource: str | None,
    collapse_all: bool,
    threshold: int,
    yes: bool,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """Collapse an over-sharded bucket back to one shard (ADR-157, #747).

    ENTITY_ID is the entity (e.g., 'user-123'); give --resource with it, or
    --all to find every bucket stored above --threshold shards and collapse
    each. A dripping limit keeps its balance exactly (the shard that remains
    takes in what every other shard held or owed); a quota is reset to a fresh
    period, as ``entity reset`` does, so up to one allowance is granted again.
    While its shards are being closed the bucket answers 429 (retry shortly):
    well under a second for a bucket of a few shards, longer for thousands.
    Running clients adopt the single shard on their next request. Safe to
    repeat: a collapse that stopped part-way is finished by running it again,
    and one stopped while closing leaves the bucket answering 429 until then.

    \f

    **Examples:**
        ```bash
        zae-limiter entity collapse-shards user-123 -r gpt-4 --yes
        zae-limiter entity collapse-shards --all --yes
        ```
    """
    if collapse_all == (entity_id is not None):
        raise click.UsageError("Give either ENTITY_ID with --resource, or --all.")
    if entity_id is not None and not resource:
        raise click.UsageError("--resource is required with ENTITY_ID.")
    if collapse_all and resource:
        raise click.UsageError("--resource cannot be used with --all.")
    if collapse_all and not yes:
        raise click.UsageError("--all changes many buckets: pass --yes to confirm.")

    async def _run() -> None:
        repo = await _connect(name, region, endpoint_url, namespace)
        try:
            if collapse_all:
                targets = [
                    (found_entity, found_resource)
                    for found_entity, found_resource, _count in (
                        await repo.list_over_sharded_buckets(threshold)
                    )
                ]
                if not targets:
                    click.echo(f"No bucket stores more than {threshold} shards")
                    return
            else:
                assert entity_id is not None and resource is not None
                targets = [(entity_id, resource)]
                if not yes:
                    click.confirm(
                        f"Collapse '{entity_id}' on '{resource}' to one shard? "
                        "A quota starts a fresh period.",
                        abort=True,
                    )
            failures = 0
            for target_entity, target_resource in targets:
                try:
                    result = await repo.collapse_shards(target_entity, target_resource)
                except Exception as e:
                    failures += 1
                    click.echo(
                        f"Error: Failed to collapse '{target_entity}' on '{target_resource}': {e}",
                        err=True,
                    )
                    continue
                if result.from_count <= 1 and not result.drained and not result.remaining:
                    click.echo(
                        f"Nothing to collapse: '{target_entity}' on '{target_resource}' "
                        "is one shard or has no bucket"
                    )
                    continue
                if result.from_count <= 1:
                    verb = "Resumed" if result.remaining else "Finished"
                    line = (
                        f"{verb} an earlier collapse of '{target_entity}' on "
                        f"'{target_resource}' ({result.drained} leftover shards deleted)"
                    )
                else:
                    line = (
                        f"Collapsed '{target_entity}' on '{target_resource}' "
                        f"({result.from_count} -> 1 shards; {result.drained} deleted)"
                    )
                if result.remaining:
                    failures += 1
                    line += f"; {result.remaining} left, run the command again"
                click.echo(line)
            if failures:
                sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_run())


@entity.command(
    "list",
    epilog="""\b
Examples:
    \b
    # List entities with custom limits for gpt-4
    zae-limiter entity list --with-custom-limits gpt-4
    \b
    # List with a maximum of 10 results
    zae-limiter entity list --with-custom-limits claude-3 --limit 10
""",
)
@click.option(
    "--with-custom-limits",
    "resource",
    required=True,
    help="List entities with custom limits for this resource",
)
@click.option(
    "--limit",
    type=int,
    default=None,
    help="Maximum number of entities to return",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_list(
    resource: str,
    limit: int | None,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """List entities with custom limit configurations.

    Uses GSI3 sparse index for efficient queries.

    \f

    **Examples:**
        ```bash
        # List entities with custom limits for gpt-4
        zae-limiter entity list --with-custom-limits gpt-4

        # List with a maximum of 10 results
        zae-limiter entity list --with-custom-limits claude-3 --limit 10
        ```
    """
    from .exceptions import ValidationError

    async def _list() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            cursor: str | None = None
            total_count = 0
            while True:
                entities, cursor = await repo.list_entities_with_custom_limits(
                    resource=resource, limit=limit, cursor=cursor
                )
                for entity_id in entities:
                    click.echo(entity_id)
                    total_count += 1

                if cursor is None:
                    break

            if total_count == 0:
                click.echo(f"No entities with custom limits for resource '{resource}'")
        except ValidationError as e:
            click.echo(f"Error: {e.reason}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to list entities: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_list())


@entity.command(
    "list-resources",
    epilog="""\b
Examples:
    \b
    # List resources with entity-level custom limits
    zae-limiter entity list-resources
    \b
    # List for a specific stack
    zae-limiter entity list-resources --name prod-limiter
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier used as the CloudFormation stack name.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@namespace_option
def entity_list_resources(
    name: str,
    region: str | None,
    endpoint_url: str | None,
    namespace: str,
) -> None:
    """List resources with entity-level custom limit configurations.

    Shows which resources have at least one entity with custom limits.
    Uses the entity config resources registry for fast O(1) lookup.

    \f

    **Examples:**
        ```bash
        zae-limiter entity list-resources
        zae-limiter entity list-resources --name prod
        ```

    **Sample Output:**
        ```
        Resources with entity-level custom limits:
          gpt-4
          claude-3
        ```
    """

    async def _list() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace)
        try:
            resources = await repo.list_resources_with_entity_configs()
            if not resources:
                click.echo("No resources with entity-level custom limits")
                return

            click.echo("Resources with entity-level custom limits:")
            for res in resources:
                click.echo(f"  {res}")
        except Exception as e:
            click.echo(f"Error: Failed to list resources: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_list())


# ---------------------------------------------------------------------------
# Namespace registry commands (#369)
# ---------------------------------------------------------------------------


@cli.group()
def namespace() -> None:
    """Namespace management commands.

    Manage multi-tenant namespaces for isolated rate limiting.
    Each namespace has its own entities, buckets, and configurations.
    """
    pass


@namespace.command(
    "register",
    epilog="""\b
Examples:
    \b
    # Register a single namespace
    zae-limiter namespace register tenant-alpha --name my-app
    \b
    # Bulk-register multiple namespaces
    zae-limiter namespace register tenant-alpha tenant-beta --name my-app
""",
)
@click.argument("namespaces", nargs=-1, required=True)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
def namespace_register(
    namespaces: tuple[str, ...],
    name: str,
    region: str | None,
    endpoint_url: str | None,
) -> None:
    """Register one or more namespaces.

    NAMESPACES are the namespace names to register (e.g., 'tenant-alpha').
    Multiple names can be provided for bulk registration.

    \f

    **Examples:**
        ```bash
        zae-limiter namespace register tenant-alpha --name my-app
        zae-limiter namespace register tenant-alpha tenant-beta --name my-app
        ```
    """

    async def _register() -> None:
        from .exceptions import NamespaceStateError, ValidationError

        repo = await _connect(name, region, endpoint_url)
        try:
            if len(namespaces) == 1:
                ns_id = await repo.register_namespace(namespaces[0])
                click.echo(f"Registered namespace '{namespaces[0]}': {ns_id}")
            else:
                result = await repo.register_namespaces(list(namespaces))
                click.echo(f"Registered {len(result)} namespace(s):")
                for ns_name, ns_id in result.items():
                    click.echo(f"  {ns_name}: {ns_id}")
        except (ValidationError, NamespaceStateError) as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to register namespace(s): {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_register())


@namespace.command(
    "list",
    epilog="""\b
Examples:
    \b
    zae-limiter namespace list --name my-app
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
def namespace_list(
    name: str,
    region: str | None,
    endpoint_url: str | None,
) -> None:
    """List all active namespaces with IDs.

    \f

    **Examples:**
        ```bash
        zae-limiter namespace list --name my-app
        ```
    """

    async def _list() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace=None)
        try:
            namespaces = await repo.list_namespaces()
            if not namespaces:
                click.echo("No namespaces registered.")
                return

            from .visualization import TableRenderer

            headers = ["Name", "Namespace ID", "Created At"]
            rows = [[ns["name"], ns["namespace_id"], ns["created_at"]] for ns in namespaces]
            renderer = TableRenderer()
            click.echo(renderer.render(headers, rows))
            click.echo(f"\nTotal: {len(namespaces)} namespace(s)")
        except Exception as e:
            click.echo(f"Error: Failed to list namespaces: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_list())


@namespace.command(
    "show",
    epilog="""\b
Examples:
    \b
    zae-limiter namespace show tenant-alpha --name my-app
""",
)
@click.argument("namespace_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
def namespace_show(
    namespace_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
) -> None:
    """Show details for a specific namespace.

    NAMESPACE_NAME is the namespace to look up (e.g., 'tenant-alpha').

    \f

    **Examples:**
        ```bash
        zae-limiter namespace show tenant-alpha --name my-app
        ```
    """

    async def _show() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace=None)
        try:
            ns = await repo.get_namespace(namespace_name)
            if not ns:
                click.echo(
                    f"Error: Namespace '{namespace_name}' not found. Register it with "
                    f"'zae-limiter namespace register {namespace_name}'.",
                    err=True,
                )
                sys.exit(1)

            click.echo(f"Namespace:    {ns['name']}")
            click.echo(f"Namespace ID: {ns['namespace_id']}")
            click.echo(f"Status:       {ns['status']}")
            click.echo(f"Created At:   {ns['created_at']}")
        except SystemExit:
            raise
        except Exception as e:
            click.echo(f"Error: Failed to show namespace: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_show())


@namespace.command(
    "delete",
    epilog="""\b
Examples:
    \b
    zae-limiter namespace delete tenant-alpha --name my-app --yes
""",
)
@click.argument("namespace_name")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompt",
)
def namespace_delete(
    namespace_name: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    yes: bool,
) -> None:
    """Soft-delete a namespace (recoverable).

    NAMESPACE_NAME is the namespace to delete (e.g., 'tenant-alpha').
    Data items are NOT deleted — they remain orphaned and can be recovered.

    \f

    **Examples:**
        ```bash
        zae-limiter namespace delete tenant-alpha --name my-app --yes
        ```
    """
    if not yes:
        click.confirm(
            f"Delete namespace '{namespace_name}'? Data will be orphaned but recoverable.",
            abort=True,
        )

    async def _delete() -> None:
        from .exceptions import ValidationError

        repo = await _connect(name, region, endpoint_url)
        try:
            await repo.delete_namespace(namespace_name)
            click.echo(f"Namespace '{namespace_name}' deleted (data orphaned, recoverable).")
        except ValidationError as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to delete namespace: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_delete())


@namespace.command(
    "recover",
    epilog="""\b
Examples:
    \b
    zae-limiter namespace recover aB3x_9Qw --name my-app
""",
)
@click.argument("namespace_id")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
def namespace_recover(
    namespace_id: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
) -> None:
    """Recover a deleted namespace by its ID.

    NAMESPACE_ID is the opaque namespace ID (e.g., 'aB3x_9Qw').
    Use 'namespace orphans' to find deleted namespace IDs.

    \f

    **Examples:**
        ```bash
        zae-limiter namespace recover aB3x_9Qw --name my-app
        ```
    """
    from .exceptions import EntityNotFoundError, NamespaceStateError, ValidationError

    async def _recover() -> None:
        repo = await _connect(name, region, endpoint_url)
        try:
            ns_name = await repo.recover_namespace(namespace_id)
            click.echo(f"Recovered namespace '{ns_name}' (ID: {namespace_id}).")
        except EntityNotFoundError:
            click.echo(f"Error: Namespace ID '{namespace_id}' not found.", err=True)
            sys.exit(1)
        except (ValidationError, NamespaceStateError) as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to recover namespace: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_recover())


@namespace.command(
    "orphans",
    epilog="""\b
Examples:
    \b
    zae-limiter namespace orphans --name my-app
""",
)
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
def namespace_orphans(
    name: str,
    region: str | None,
    endpoint_url: str | None,
) -> None:
    """List deleted namespaces with orphaned data.

    \f

    **Examples:**
        ```bash
        zae-limiter namespace orphans --name my-app
        ```
    """

    async def _orphans() -> None:
        repo = await _connect_read_only(name, region, endpoint_url, namespace=None)
        try:
            orphans = await repo.list_orphan_namespaces()
            if not orphans:
                click.echo("No orphaned namespaces.")
                return

            from .visualization import TableRenderer

            headers = ["Namespace ID", "Name", "Deleted At"]
            rows = [[o["namespace_id"], o["namespace"], o["deleted_at"]] for o in orphans]
            renderer = TableRenderer()
            click.echo(renderer.render(headers, rows))
            click.echo(f"\nTotal: {len(orphans)} orphaned namespace(s)")
        except Exception as e:
            click.echo(f"Error: Failed to list orphaned namespaces: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_orphans())


@namespace.command(
    "purge",
    epilog="""\b
Examples:
    \b
    zae-limiter namespace purge aB3x_9Qw --name my-app --yes
""",
)
@click.argument("namespace_id")
@click.option(
    "--name",
    "-n",
    default=DEFAULT_STACK_NAME,
    show_default=True,
    help="Stack identifier.",
)
@click.option(
    "--region",
    help="AWS region (default: use boto3 defaults)",
)
@click.option(
    "--endpoint-url",
    help="AWS endpoint URL (e.g., http://localhost:4566 for LocalStack)",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    help="Skip confirmation prompt",
)
def namespace_purge(
    namespace_id: str,
    name: str,
    region: str | None,
    endpoint_url: str | None,
    yes: bool,
) -> None:
    """Permanently delete all data for a namespace (IRREVERSIBLE).

    NAMESPACE_ID is the opaque namespace ID (e.g., 'aB3x_9Qw').
    Use 'namespace orphans' to find deleted namespace IDs.

    \f

    **Examples:**
        ```bash
        zae-limiter namespace purge aB3x_9Qw --name my-app --yes
        ```

    !!! warning "Data Loss"
        Purging permanently deletes all entities, buckets, configs,
        and audit logs in the namespace. This cannot be undone.
    """
    if not yes:
        click.confirm(
            f"PERMANENTLY delete ALL data for namespace ID '{namespace_id}'? "
            f"This cannot be undone.",
            abort=True,
        )

    async def _purge() -> None:
        from .exceptions import NamespaceStateError

        repo = await _connect(name, region, endpoint_url)
        try:
            await repo.purge_namespace(namespace_id)
            click.echo(f"Purged namespace '{namespace_id}'. All data permanently deleted.")
        except NamespaceStateError as e:
            click.echo(f"Error: {e}", err=True)
            sys.exit(1)
        except Exception as e:
            click.echo(f"Error: Failed to purge namespace: {e}", err=True)
            sys.exit(1)
        finally:
            await repo.close()

    asyncio.run(_purge())


# ---------------------------------------------------------------------------
# Local development commands
# ---------------------------------------------------------------------------

cli.add_command(limits)
cli.add_command(local)
cli.add_command(loadtest)


if __name__ == "__main__":
    cli()
