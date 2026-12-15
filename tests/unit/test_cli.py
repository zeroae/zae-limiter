"""Tests for CLI commands."""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from click.testing import CliRunner

from zae_limiter.cli import cli
from zae_limiter.exceptions import NamespaceStateError, StackOperationError, ValidationError


@pytest.fixture
def runner() -> CliRunner:
    """Create a Click CLI runner."""
    return CliRunner()


def _serve_read_only(repo_class: Mock, repo: Mock, namespace_id: str | None = "ns-id") -> None:
    """Hand ``repo`` to a read-only command through ``cli._connect_read_only`` (#648).

    Read-only commands construct ``Repository(...)`` directly instead of calling
    ``Repository.open()``, then read the version record and resolve the
    namespace without registering it. This answers both as a current,
    registered stack, so the command runs exactly as it did through ``open()``.
    """
    from zae_limiter import __version__
    from zae_limiter.version import get_schema_version

    repo_class.return_value = repo
    repo.get_version_record = AsyncMock(
        return_value={
            "schema_version": get_schema_version(),
            "lambda_version": __version__,
            "client_min_version": "0.0.0",
        }
    )
    repo._resolve_namespace = AsyncMock(return_value=namespace_id)


class TestCLI:
    """Test CLI commands."""

    def test_cli_help(self, runner: CliRunner) -> None:
        """Test CLI help message."""
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "zae-limiter infrastructure management CLI" in result.output

    def test_deploy_help(self, runner: CliRunner) -> None:
        """Test deploy command help."""
        result = runner.invoke(cli, ["deploy", "--help"])
        assert result.exit_code == 0
        assert "Deploy CloudFormation stack" in result.output
        assert "--name" in result.output
        assert "--region" in result.output
        assert "--endpoint-url" in result.output
        # New options
        assert "--lambda-timeout" in result.output
        assert "--lambda-memory" in result.output
        assert "--enable-alarms" in result.output
        assert "--no-alarms" in result.output
        assert "--alarm-sns-topic" in result.output
        assert "--lambda-duration-threshold-pct" in result.output
        # IAM options
        assert "--iam" in result.output
        assert "--no-iam" in result.output
        assert "--aggregator-role-arn" in result.output

    def test_delete_help(self, runner: CliRunner) -> None:
        """Test delete command help."""
        result = runner.invoke(cli, ["delete", "--help"])
        assert result.exit_code == 0
        assert "Delete CloudFormation stack" in result.output
        assert "--name" in result.output

    def test_status_help(self, runner: CliRunner) -> None:
        """Test status command help."""
        result = runner.invoke(cli, ["status", "--help"])
        assert result.exit_code == 0
        assert "Get comprehensive status" in result.output

    def test_cfn_template_help(self, runner: CliRunner) -> None:
        """Test cfn-template command help."""
        result = runner.invoke(cli, ["cfn-template", "--help"])
        assert result.exit_code == 0
        assert "Export CloudFormation template" in result.output

    def test_cfn_template_to_stdout(self, runner: CliRunner) -> None:
        """Test exporting template to stdout."""
        result = runner.invoke(cli, ["cfn-template"])
        assert result.exit_code == 0
        assert "AWSTemplateFormatVersion" in result.output
        assert "AWS::DynamoDB::Table" in result.output
        assert "RateLimitsTable" in result.output

    def test_cfn_template_to_file(self, runner: CliRunner, tmp_path: Path) -> None:
        """Test exporting template to file."""
        output_file = tmp_path / "template.yaml"
        result = runner.invoke(cli, ["cfn-template", "--output", str(output_file)])

        assert result.exit_code == 0
        assert "Template exported to:" in result.output
        assert output_file.exists()

        content = output_file.read_text()
        assert "AWSTemplateFormatVersion" in content
        assert "AWS::DynamoDB::Table" in content

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_default_parameters(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with default parameters."""
        # Mock stack manager
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
                "stack_name": "rate-limits",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:test",
                "code_sha256": "abc123def456",
                "size_bytes": 30000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(cli, ["deploy"])

        assert result.exit_code == 0
        assert "Deploying stack: rate-limits" in result.output
        assert "✓" in result.output
        assert "Version record initialized" in result.output

        # Verify default values for new parameters via StackOptions
        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        # Default values: lambda_timeout=60, lambda_memory=256, alarms enabled, 80% threshold
        assert stack_options.lambda_timeout == 60
        assert stack_options.lambda_memory == 256
        assert stack_options.enable_alarms is True
        assert stack_options.lambda_duration_threshold_pct == 80

        # Verify version record was created
        mock_repo_instance.set_version_record.assert_called_once()
        version_call_args = mock_repo_instance.set_version_record.call_args
        assert version_call_args[1]["schema_version"] == "0.11.0"
        # Left as stored, never reset to 0.0.0 (#638 C).
        assert "client_min_version" not in version_call_args[1]

    @staticmethod
    def _deploy_stack_manager_mock() -> Mock:
        """StackManager mock whose create/deploy steps all succeed."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
                "stack_name": "rate-limits",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:test",
                "code_sha256": "abc123def456",
                "size_bytes": 30000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_instance.apply_template = AsyncMock(
            return_value={"status": "no_changes", "changes": []}
        )
        return mock_instance

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_closes_repository(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Deploy closes the Repository it opens for steps 4-5 (issue #448).

        Leaving it open makes aiobotocore print 'Unclosed client session' and
        'Unclosed connector' to stderr on exit.
        """
        mock_stack_manager.return_value = self._deploy_stack_manager_mock()

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(cli, ["deploy"])

        assert result.exit_code == 0, result.output
        mock_repo_instance.close.assert_awaited_once()

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_closes_repository_when_version_record_fails(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """The close must survive a failure in step 4 (issue #448).

        The enclosing handler calls sys.exit(1), so a close placed after the
        step-4/5 calls rather than in a `finally` would be skipped entirely.
        """
        mock_stack_manager.return_value = self._deploy_stack_manager_mock()

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock(side_effect=RuntimeError("boom"))
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(cli, ["deploy"])

        assert result.exit_code == 1
        assert "boom" in result.output
        mock_repo_instance.close.assert_awaited_once()

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_closes_repository_when_namespace_registration_fails(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """The close must also survive a failure in step 5 (issue #448)."""
        mock_stack_manager.return_value = self._deploy_stack_manager_mock()

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(side_effect=RuntimeError("nope"))
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(cli, ["deploy"])

        assert result.exit_code == 1
        assert "nope" in result.output
        mock_repo_instance.close.assert_awaited_once()

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_provisioner_deployment_failure(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command exits non-zero when provisioner deployment fails."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
                "stack_name": "rate-limits",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:test",
                "code_sha256": "abc123def456",
                "size_bytes": 30000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            side_effect=Exception("Provisioner package build failed")
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(cli, ["deploy"])

        assert result.exit_code == 1
        assert "Provisioner deployment failed" in result.output
        assert "needs manual deployment" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_no_wait_skips_lambda_deployment(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy --no-wait skips Lambda deployment and prints a follow-up note."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_IN_PROGRESS",
                "stack_id": "test-stack-id",
                "stack_name": "rate-limits",
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        result = runner.invoke(cli, ["deploy", "--no-wait"])

        assert result.exit_code == 0
        assert "Stack creation initiated" in result.output
        assert "Lambda code will not be deployed until stack is ready" in result.output
        mock_instance.deploy_lambda_code.assert_not_called()
        mock_instance.deploy_provisioner_code.assert_not_called()

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_custom_parameters(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with custom parameters."""
        mock_instance = Mock()
        mock_instance.stack_name = "my-custom-stack"
        mock_instance.table_name = "my-custom-stack"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--name",
                "my-custom-stack",
                "--region",
                "us-west-2",
                "--snapshot-windows",
                "hourly",
                "--usage-retention-days",
                "30",
                "--no-aggregator",
            ],
        )

        assert result.exit_code == 0
        assert "my-custom-stack" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_pitr_recovery_days(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --pitr-recovery-days parameter."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--pitr-recovery-days",
                "7",
                "--no-aggregator",
            ],
        )

        assert result.exit_code == 0
        # Verify create_stack was called with pitr_recovery_days parameter
        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        assert stack_options.pitr_recovery_days == 7

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_log_retention_days(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --log-retention-days parameter."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--log-retention-days",
                "90",
                "--no-aggregator",
            ],
        )

        assert result.exit_code == 0
        # Verify create_stack was called with log_retention_days parameter
        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        assert stack_options.log_retention_days == 90

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_lambda_timeout_and_memory(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --lambda-timeout and --lambda-memory parameters."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:test",
                "code_sha256": "abc123def456",
                "size_bytes": 30000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-timeout",
                "120",
                "--lambda-memory",
                "512",
            ],
        )

        assert result.exit_code == 0
        assert "Lambda timeout: 120s" in result.output
        assert "Lambda memory: 512MB" in result.output

        # Verify create_stack was called with correct parameters
        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        assert stack_options.lambda_timeout == 120
        assert stack_options.lambda_memory == 512

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_alarms_disabled(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --no-alarms parameter."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--no-alarms",
                "--no-aggregator",
            ],
        )

        assert result.exit_code == 0
        assert "Alarms: disabled" in result.output

        # Verify create_stack was called with enable_alarms=false
        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        assert stack_options.enable_alarms is False

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_alarm_sns_topic(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --alarm-sns-topic parameter."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        sns_topic = "arn:aws:sns:us-east-1:123456789012:my-topic"
        result = runner.invoke(
            cli,
            [
                "deploy",
                "--alarm-sns-topic",
                sns_topic,
                "--no-aggregator",
            ],
        )

        assert result.exit_code == 0
        assert f"Alarm SNS topic: {sns_topic}" in result.output

        # Verify create_stack was called with alarm_sns_topic
        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        assert stack_options.alarm_sns_topic == sns_topic

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_lambda_duration_threshold_pct(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --lambda-duration-threshold-pct parameter."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        # Lambda timeout 60s with 50% threshold
        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-timeout",
                "60",
                "--lambda-duration-threshold-pct",
                "50",
                "--no-aggregator",
            ],
        )

        assert result.exit_code == 0

        # Verify create_stack was called with StackOptions having correct values
        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        assert stack_options.lambda_timeout == 60
        assert stack_options.lambda_duration_threshold_pct == 50

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_duration_threshold_calculation(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test that duration threshold is correctly calculated from timeout and percentage."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        # Lambda timeout 120s with 80% threshold
        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-timeout",
                "120",
                "--lambda-duration-threshold-pct",
                "80",
                "--no-aggregator",
            ],
        )

        assert result.exit_code == 0

        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        assert stack_options.lambda_timeout == 120
        assert stack_options.lambda_duration_threshold_pct == 80
        # Verify to_parameters computes the ms value correctly (120s * 1000 * 0.8 = 96000ms)
        params = stack_options.to_parameters()
        assert params["lambda_duration_threshold"] == "96000"

    def test_deploy_lambda_timeout_invalid_range(self, runner: CliRunner) -> None:
        """Test that --lambda-timeout rejects values outside 1-900."""
        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-timeout",
                "0",
            ],
        )
        assert result.exit_code != 0
        # Click's IntRange provides error message with the invalid value
        assert "0" in result.output or "range" in result.output.lower()

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-timeout",
                "901",
            ],
        )
        assert result.exit_code != 0

    def test_deploy_lambda_memory_invalid_range(self, runner: CliRunner) -> None:
        """Test that --lambda-memory rejects values outside 128-3008."""
        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-memory",
                "64",
            ],
        )
        assert result.exit_code != 0

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-memory",
                "3009",
            ],
        )
        assert result.exit_code != 0

    def test_deploy_duration_threshold_pct_invalid_range(self, runner: CliRunner) -> None:
        """Test that --lambda-duration-threshold-pct rejects values outside 1-100."""
        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-duration-threshold-pct",
                "0",
            ],
        )
        assert result.exit_code != 0

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--lambda-duration-threshold-pct",
                "101",
            ],
        )
        assert result.exit_code != 0

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_endpoint_url(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --endpoint-url for LocalStack."""
        mock_instance = Mock()
        mock_instance.stack_name = "test"
        mock_instance.table_name = "test"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:000000000000:function:test",
                "code_sha256": "abc123",
                "size_bytes": 40000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        # Mock repository for version record and namespace registration
        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--name",
                "test-table",
                "--endpoint-url",
                "http://localhost:4566",
                "--region",
                "us-east-1",
            ],
        )

        assert result.exit_code == 0
        # Verify StackManager was called with endpoint_url
        mock_stack_manager.assert_called_once_with(
            "test-table", "us-east-1", "http://localhost:4566"
        )

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_tags(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --tag options."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123:function:test",
                "code_sha256": "abc123",
                "size_bytes": 30000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            [
                "deploy",
                "--tag",
                "env=prod",
                "--tag",
                "team=platform",
                "--no-aggregator",
            ],
        )

        assert result.exit_code == 0
        call_args = mock_instance.create_stack.call_args
        assert call_args is not None
        stack_options = call_args[1]["stack_options"]
        assert stack_options.tags == {"env": "prod", "team": "platform"}

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_tags_displays_output(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command displays user-defined tags."""
        mock_instance = Mock()
        mock_instance.stack_name = "rate-limits"
        mock_instance.table_name = "rate-limits"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123:function:test",
                "code_sha256": "abc123",
                "size_bytes": 30000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            ["deploy", "--tag", "env=prod", "--no-aggregator"],
        )

        assert result.exit_code == 0
        assert "1 user-defined" in result.output
        assert "env=prod" in result.output

    def test_deploy_with_invalid_tag_format(self, runner: CliRunner) -> None:
        """Test deploy command rejects tags without KEY=VALUE format."""
        result = runner.invoke(cli, ["deploy", "--tag", "invalid-tag"])

        assert result.exit_code != 0

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_no_iam_flag(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --no-iam flag."""
        mock_instance = Mock()
        mock_instance.stack_name = "test-stack"
        mock_instance.table_name = "test-stack"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            ["deploy", "--name", "test-stack", "--no-iam", "--no-aggregator"],
        )

        assert result.exit_code == 0
        # Verify create_iam is False in StackOptions
        call_args = mock_instance.create_stack.call_args
        stack_options = call_args[1]["stack_options"]
        assert stack_options.create_iam is False
        # --no-iam also disables the provisioner (it needs an IAM role)
        assert stack_options.enable_provisioner is False
        mock_instance.deploy_provisioner_code.assert_not_called()

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_no_provisioner_flag(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --no-provisioner flag skips provisioner code."""
        mock_instance = Mock()
        mock_instance.stack_name = "test-stack"
        mock_instance.table_name = "test-stack"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock()
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        result = runner.invoke(
            cli,
            ["deploy", "--name", "test-stack", "--no-provisioner", "--no-aggregator"],
        )

        assert result.exit_code == 0
        stack_options = mock_instance.create_stack.call_args[1]["stack_options"]
        assert stack_options.enable_provisioner is False
        mock_instance.deploy_provisioner_code.assert_not_called()
        assert "Provisioner: disabled" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_aggregator_role_arn(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy command with --aggregator-role-arn flag."""
        mock_instance = Mock()
        mock_instance.stack_name = "test-stack"
        mock_instance.table_name = "test-stack"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:test",
                "code_sha256": "abc123def456ghi789",
                "size_bytes": 30000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        role_arn = "arn:aws:iam::123456789012:role/MyLambdaRole"
        result = runner.invoke(
            cli,
            ["deploy", "--name", "test-stack", "--aggregator-role-arn", role_arn],
        )

        assert result.exit_code == 0
        call_args = mock_instance.create_stack.call_args
        stack_options = call_args[1]["stack_options"]
        assert stack_options.aggregator_role_arn == role_arn

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_deploy_with_no_iam_and_aggregator_role_arn(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test deploy with --no-iam and --aggregator-role-arn enables aggregator."""
        mock_instance = Mock()
        mock_instance.stack_name = "test-stack"
        mock_instance.table_name = "test-stack"
        mock_instance.create_stack = AsyncMock(
            return_value={
                "status": "CREATE_COMPLETE",
                "stack_id": "test-stack-id",
            }
        )
        mock_instance.deploy_lambda_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:test",
                "code_sha256": "abc123def456ghi789",
                "size_bytes": 30000,
            }
        )
        mock_instance.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        mock_repo_instance = Mock()
        mock_repo_instance.set_version_record = AsyncMock()
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.register_namespace = AsyncMock(return_value="test-ns-id")
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance

        role_arn = "arn:aws:iam::123456789012:role/MyLambdaRole"
        result = runner.invoke(
            cli,
            [
                "deploy",
                "--name",
                "test-stack",
                "--no-iam",
                "--aggregator-role-arn",
                role_arn,
            ],
        )

        assert result.exit_code == 0
        call_args = mock_instance.create_stack.call_args
        stack_options = call_args[1]["stack_options"]
        assert stack_options.create_iam is False
        assert stack_options.aggregator_role_arn == role_arn
        # Aggregator should be enabled since external role is provided
        assert stack_options.enable_aggregator is True

    def test_deploy_no_iam_with_create_iam_roles_errors(self, runner: CliRunner) -> None:
        """Test deploy command errors with --no-iam and --create-iam-roles."""
        result = runner.invoke(
            cli,
            ["deploy", "--name", "test-stack", "--no-iam", "--create-iam-roles"],
        )

        assert result.exit_code != 0
        assert "--create-iam-roles cannot be used with --no-iam" in result.output

    def test_deploy_no_iam_disables_aggregator(self, runner: CliRunner) -> None:
        """Test --no-iam without external role shows note and disables aggregator."""
        # Run without mocking to see the early validation message
        result = runner.invoke(
            cli,
            ["deploy", "--name", "test-stack", "--no-iam"],
            catch_exceptions=False,
        )

        # Should show note about disabling aggregator
        assert "--no-iam disables aggregator" in result.output

    def test_deploy_aggregator_role_arn_invalid_format(self, runner: CliRunner) -> None:
        """Test deploy rejects invalid IAM role ARN format."""
        result = runner.invoke(
            cli,
            [
                "deploy",
                "--name",
                "test-stack",
                "--aggregator-role-arn",
                "invalid-arn",
            ],
        )

        assert result.exit_code != 0
        # Validation error raised from StackOptions model
        assert result.exception is not None
        assert "must be a valid IAM role ARN" in str(result.exception)

    @patch("zae_limiter.cli.StackManager")
    def test_delete_with_confirmation(self, mock_stack_manager: Mock, runner: CliRunner) -> None:
        """Test delete command requires confirmation."""
        mock_instance = Mock()
        mock_stack_manager.return_value = mock_instance

        # No confirmation - should abort
        result = runner.invoke(cli, ["delete", "--name", "test-stack"], input="n\n")
        assert result.exit_code == 1
        assert "Aborted" in result.output

    @patch("zae_limiter.cli.StackManager")
    def test_delete_with_yes_flag(self, mock_stack_manager: Mock, runner: CliRunner) -> None:
        """Test delete command with -y flag."""
        mock_instance = Mock()
        mock_instance.delete_stack = AsyncMock(return_value=None)
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        result = runner.invoke(cli, ["delete", "--name", "test-stack", "--yes", "--wait"])

        assert result.exit_code == 0
        assert "✓" in result.output
        assert "deleted successfully" in result.output

    @patch("zae_limiter.cli.StackManager")
    def test_delete_no_wait(self, mock_stack_manager: Mock, runner: CliRunner) -> None:
        """Test delete command without waiting."""
        mock_instance = Mock()
        mock_instance.delete_stack = AsyncMock(return_value=None)
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        result = runner.invoke(cli, ["delete", "--name", "test-stack", "--yes", "--no-wait"])

        assert result.exit_code == 0
        assert "initiated" in result.output

    @patch("zae_limiter.cli.StackManager")
    def test_delete_with_endpoint_url(self, mock_stack_manager: Mock, runner: CliRunner) -> None:
        """Test delete command with --endpoint-url for LocalStack."""
        mock_instance = Mock()
        mock_instance.delete_stack = AsyncMock(return_value=None)
        mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
        mock_instance.__aexit__ = AsyncMock(return_value=None)
        mock_instance.aggregator_exists = AsyncMock(return_value=True)
        mock_instance.provisioner_exists = AsyncMock(return_value=True)
        mock_stack_manager.return_value = mock_instance

        result = runner.invoke(
            cli,
            [
                "delete",
                "--name",
                "test-stack",
                "--endpoint-url",
                "http://localhost:4566",
                "--region",
                "us-east-1",
                "--yes",
            ],
        )

        assert result.exit_code == 0
        # Verify StackManager was called with endpoint_url
        mock_stack_manager.assert_called_once_with(
            "test-stack", "us-east-1", "http://localhost:4566"
        )

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_status_exists(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test status command for existing stack."""
        # Mock StackManager
        mock_manager_instance = Mock()
        mock_manager_instance.get_stack_status = AsyncMock(return_value="CREATE_COMPLETE")
        mock_manager_instance.__aenter__ = AsyncMock(return_value=mock_manager_instance)
        mock_manager_instance.__aexit__ = AsyncMock(return_value=None)
        mock_stack_manager.return_value = mock_manager_instance

        # Mock Repository
        mock_repo_instance = Mock()
        mock_repo_instance._get_client = AsyncMock(
            return_value=Mock(
                describe_table=AsyncMock(
                    return_value={
                        "Table": {
                            "TableStatus": "ACTIVE",
                            "ItemCount": 100,
                            "TableSizeInBytes": 1024,
                            "StreamSpecification": {"StreamEnabled": True},
                        }
                    }
                )
            )
        )
        mock_repo_instance.get_version_record = AsyncMock(
            return_value={"schema_version": "1.0.0", "lambda_version": "0.1.0"}
        )
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance
        # Read-only (#646): status builds the Repository directly, never open()
        mock_repository.open = AsyncMock(side_effect=AssertionError("status called open()"))

        result = runner.invoke(cli, ["status", "--name", "test-stack"])

        assert result.exit_code == 0
        assert "CREATE_COMPLETE" in result.output
        assert "✓ Infrastructure is ready" in result.output
        assert "Available:     ✓ Yes" in result.output

    @staticmethod
    def _status_mocks(
        mock_stack_manager: Mock, mock_repository: Mock, output_keys: list[str] | None
    ) -> None:
        """Wire up status mocks; output_keys=None makes describe_stacks fail."""
        mock_manager_instance = Mock()
        mock_manager_instance.get_stack_status = AsyncMock(return_value="CREATE_COMPLETE")
        mock_manager_instance.__aenter__ = AsyncMock(return_value=mock_manager_instance)
        mock_manager_instance.__aexit__ = AsyncMock(return_value=None)
        if output_keys is None:
            mock_manager_instance._get_client = AsyncMock(side_effect=Exception("no client"))
        else:
            mock_manager_instance._get_client = AsyncMock(
                return_value=Mock(
                    describe_stacks=AsyncMock(
                        return_value={
                            "Stacks": [
                                {
                                    "Outputs": [
                                        {"OutputKey": k, "OutputValue": k} for k in output_keys
                                    ]
                                }
                            ]
                        }
                    )
                )
            )
        mock_stack_manager.return_value = mock_manager_instance

        mock_repo_instance = Mock()
        mock_repo_instance._get_client = AsyncMock(
            return_value=Mock(
                describe_table=AsyncMock(
                    return_value={
                        "Table": {
                            "TableStatus": "ACTIVE",
                            "ItemCount": 100,
                            "TableSizeInBytes": 1024,
                            "StreamSpecification": {"StreamEnabled": True},
                        }
                    }
                )
            )
        )
        mock_repo_instance.get_version_record = AsyncMock(
            return_value={"schema_version": "1.0.0", "lambda_version": "0.1.0"}
        )
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance
        # Read-only (#646): status builds the Repository directly, never open()
        mock_repository.open = AsyncMock(side_effect=AssertionError("status called open()"))

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_status_provisioner_enabled(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """The ProvisionerFunctionName output means the function was created."""
        self._status_mocks(
            mock_stack_manager,
            mock_repository,
            ["TableName", "AggregatorFunctionName", "ProvisionerFunctionName"],
        )

        result = runner.invoke(cli, ["status", "--name", "test-stack"])

        assert result.exit_code == 0
        assert "Aggregator:    Enabled" in result.output
        assert "Provisioner:   Enabled" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_status_provisioner_disabled(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Outputs read, but no provisioner output: the function was not created."""
        self._status_mocks(
            mock_stack_manager, mock_repository, ["TableName", "AggregatorFunctionName"]
        )

        result = runner.invoke(cli, ["status", "--name", "test-stack"])

        assert result.exit_code == 0
        assert "Aggregator:    Enabled" in result.output
        assert "Provisioner:   Disabled" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_status_aggregator_disabled_despite_table_stream(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """A --no-aggregator stack reads Disabled even though the table stream is on.

        The table's StreamSpecification is unconditional in the template, so it is
        enabled whether or not the aggregator was deployed. Reading it as the
        aggregator's state reported Enabled for every stack.
        """
        self._status_mocks(mock_stack_manager, mock_repository, ["TableName"])

        result = runner.invoke(cli, ["status", "--name", "test-stack"])

        assert result.exit_code == 0
        assert "Aggregator:    Disabled" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_status_provisioner_unknown_when_outputs_unreadable(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Unreadable stack outputs report Unknown rather than claiming Disabled."""
        self._status_mocks(mock_stack_manager, mock_repository, None)

        result = runner.invoke(cli, ["status", "--name", "test-stack"])

        assert result.exit_code == 0
        assert "Aggregator:    Unknown" in result.output
        assert "Provisioner:   Unknown" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_status_not_found(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test status command for non-existent stack."""
        # Mock StackManager - stack doesn't exist
        mock_manager_instance = Mock()
        mock_manager_instance.get_stack_status = AsyncMock(return_value=None)
        mock_manager_instance.__aenter__ = AsyncMock(return_value=mock_manager_instance)
        mock_manager_instance.__aexit__ = AsyncMock(return_value=None)
        mock_stack_manager.return_value = mock_manager_instance

        # Mock Repository - table doesn't exist
        mock_repo_instance = Mock()
        mock_repo_instance._get_client = AsyncMock(
            return_value=Mock(describe_table=AsyncMock(side_effect=Exception("Table not found")))
        )
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance
        # Read-only (#646): status builds the Repository directly, never open()
        mock_repository.open = AsyncMock(side_effect=AssertionError("status called open()"))

        result = runner.invoke(cli, ["status", "--name", "nonexistent"])

        assert result.exit_code == 1
        assert "Not found" in result.output
        assert "✗ Infrastructure is not available" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_status_in_progress(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test status command for stack in progress."""
        # Mock StackManager
        mock_manager_instance = Mock()
        mock_manager_instance.get_stack_status = AsyncMock(return_value="CREATE_IN_PROGRESS")
        mock_manager_instance.__aenter__ = AsyncMock(return_value=mock_manager_instance)
        mock_manager_instance.__aexit__ = AsyncMock(return_value=None)
        mock_stack_manager.return_value = mock_manager_instance

        # Mock Repository
        mock_repo_instance = Mock()
        mock_repo_instance._get_client = AsyncMock(
            return_value=Mock(
                describe_table=AsyncMock(
                    return_value={
                        "Table": {
                            "TableStatus": "ACTIVE",
                            "ItemCount": 0,
                            "TableSizeInBytes": 0,
                            "StreamSpecification": {"StreamEnabled": True},
                        }
                    }
                )
            )
        )
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance
        # Read-only (#646): status builds the Repository directly, never open()
        mock_repository.open = AsyncMock(side_effect=AssertionError("status called open()"))

        result = runner.invoke(cli, ["status", "--name", "test-stack"])

        assert result.exit_code == 0
        assert "CREATE_IN_PROGRESS" in result.output
        assert "⏳" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.cli.StackManager")
    def test_status_failed(
        self, mock_stack_manager: Mock, mock_repository: Mock, runner: CliRunner
    ) -> None:
        """Test status command for failed stack."""
        # Mock StackManager
        mock_manager_instance = Mock()
        mock_manager_instance.get_stack_status = AsyncMock(return_value="CREATE_FAILED")
        mock_manager_instance.__aenter__ = AsyncMock(return_value=mock_manager_instance)
        mock_manager_instance.__aexit__ = AsyncMock(return_value=None)
        mock_stack_manager.return_value = mock_manager_instance

        # Mock Repository - table might not exist after failed create
        mock_repo_instance = Mock()
        mock_repo_instance._get_client = AsyncMock(
            return_value=Mock(
                describe_table=AsyncMock(
                    return_value={
                        "Table": {
                            "TableStatus": "ACTIVE",
                            "ItemCount": 0,
                            "TableSizeInBytes": 0,
                        }
                    }
                )
            )
        )
        mock_repo_instance.get_version_record = AsyncMock(return_value=None)
        mock_repo_instance.close = AsyncMock(return_value=None)
        mock_repository.return_value = mock_repo_instance
        # Read-only (#646): status builds the Repository directly, never open()
        mock_repository.open = AsyncMock(side_effect=AssertionError("status called open()"))

        result = runner.invoke(cli, ["status", "--name", "test-stack"])

        assert result.exit_code == 1
        assert "CREATE_FAILED" in result.output
        assert "✗" in result.output

    def test_version_help(self, runner: CliRunner) -> None:
        """Test version command help."""
        result = runner.invoke(cli, ["version", "--help"])
        assert result.exit_code == 0
        assert "Show infrastructure version information" in result.output
        assert "--name" in result.output

    def test_upgrade_help(self, runner: CliRunner) -> None:
        """Test upgrade command help."""
        result = runner.invoke(cli, ["upgrade", "--help"])
        assert result.exit_code == 0
        assert "Upgrade infrastructure to match client version" in result.output
        assert "--name" in result.output
        assert "--lambda-only" in result.output
        assert "--force" in result.output

    def test_check_help(self, runner: CliRunner) -> None:
        """Test check command help."""
        result = runner.invoke(cli, ["check", "--help"])
        assert result.exit_code == 0
        assert "Check infrastructure compatibility" in result.output
        assert "--name" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_version_not_initialized(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test version command when infrastructure not initialized."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["version", "--name", "test-table"])

        assert result.exit_code == 0
        assert "Not initialized" in result.output
        assert "zae-limiter deploy" in result.output

    @patch("zae_limiter.__version__", "1.0.0")
    @patch("zae_limiter.repository.Repository")
    def test_version_compatible(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test version command when versions are compatible."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(
            return_value={
                "schema_version": "1.0.0",
                "lambda_version": "1.0.0",
                "client_min_version": "0.0.0",
            }
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["version", "--name", "test-table"])

        assert result.exit_code == 0
        assert "Infrastructure Version" in result.output
        assert "Schema Version:" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_version_with_endpoint_url(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test version command with --endpoint-url for LocalStack."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            [
                "version",
                "--name",
                "test-table",
                "--endpoint-url",
                "http://localhost:4566",
                "--region",
                "us-east-1",
            ],
        )

        assert result.exit_code == 0
        # Read-only (#646): constructed directly, never through open()
        mock_repo_class.assert_called_once_with(
            "test-table", "us-east-1", "http://localhost:4566", _skip_deprecation_warning=True
        )
        mock_repo_class.open.assert_not_called()

    @patch("zae_limiter.repository.Repository")
    def test_check_not_initialized(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test check command when infrastructure not initialized."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["check", "--name", "test-table"])

        assert result.exit_code == 1
        assert "NOT INITIALIZED" in result.output

    @patch("zae_limiter.__version__", "1.0.0")
    @patch("zae_limiter.repository.Repository")
    def test_check_compatible(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test check command when compatible."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(
            return_value={
                "schema_version": "1.0.0",
                "lambda_version": "1.0.0",
                "client_min_version": "0.0.0",
            }
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["check", "--name", "test-table"])

        assert result.exit_code == 0
        assert "Compatibility Check" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_check_with_endpoint_url(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test check command with --endpoint-url for LocalStack."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            [
                "check",
                "--name",
                "test-table",
                "--endpoint-url",
                "http://localhost:4566",
                "--region",
                "us-east-1",
            ],
        )

        assert result.exit_code == 1  # Not initialized
        # Read-only (#646): constructed directly, never through open()
        mock_repo_class.assert_called_once_with(
            "test-table", "us-east-1", "http://localhost:4566", _skip_deprecation_warning=True
        )
        mock_repo_class.open.assert_not_called()

    @patch("zae_limiter.repository.Repository")
    def test_upgrade_not_initialized(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test upgrade command when infrastructure not initialized."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["upgrade", "--name", "test-table"])

        assert result.exit_code == 1
        assert "not initialized" in result.output.lower()
        assert "zae-limiter deploy" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_upgrade_with_endpoint_url(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test upgrade command with --endpoint-url for LocalStack."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            [
                "upgrade",
                "--name",
                "test-table",
                "--endpoint-url",
                "http://localhost:4566",
                "--region",
                "us-east-1",
            ],
        )

        assert result.exit_code == 1  # Not initialized
        # Connected directly, never through open() and its Lambda auto-update (#752)
        mock_repo_class.assert_called_once_with(
            "test-table", "us-east-1", "http://localhost:4566", _skip_deprecation_warning=True
        )
        mock_repo_class.open.assert_not_called()


class TestUpgradeEnsureTags:
    """Tests for ensure_tags during upgrade."""

    @patch("zae_limiter.__version__", "1.1.0")
    @patch("zae_limiter.cli.StackManager")
    @patch("zae_limiter.repository.Repository")
    def test_upgrade_calls_ensure_tags(
        self, mock_repo_class: Mock, mock_stack_manager: Mock, runner: CliRunner
    ) -> None:
        """Upgrade command calls ensure_tags on the stack."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(
            return_value={
                "schema_version": "1.0.0",
                "lambda_version": "1.0.0",
                "client_min_version": "0.0.0",
            }
        )
        mock_repo.set_version_record = AsyncMock()
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        mock_manager = Mock()
        mock_manager.apply_template = AsyncMock(
            return_value={"status": "no_changes", "changes": []}
        )
        mock_manager.deploy_lambda_code = AsyncMock(
            return_value={"status": "deployed", "size_bytes": 30000}
        )
        mock_manager.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_manager.ensure_tags = AsyncMock(return_value=True)
        mock_manager.__aenter__ = AsyncMock(return_value=mock_manager)
        mock_manager.__aexit__ = AsyncMock(return_value=None)
        mock_stack_manager.return_value = mock_manager

        result = runner.invoke(
            cli,
            ["upgrade", "--name", "test-app", "--force"],
        )

        assert result.exit_code == 0
        # Both Lambdas were pushed, so the stack may claim this version for them.
        mock_manager.ensure_tags.assert_called_once_with(
            refresh_versions=True, lambda_version="1.1.0", wait=True
        )
        assert "Stack tags updated" in result.output

    @patch("zae_limiter.__version__", "1.1.0")
    @patch("zae_limiter.cli.StackManager")
    @patch("zae_limiter.repository.Repository")
    def test_upgrade_ensure_tags_already_present(
        self, mock_repo_class: Mock, mock_stack_manager: Mock, runner: CliRunner
    ) -> None:
        """Upgrade command shows tags already present."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(
            return_value={
                "schema_version": "1.0.0",
                "lambda_version": "1.0.0",
                "client_min_version": "0.0.0",
            }
        )
        mock_repo.set_version_record = AsyncMock()
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        mock_manager = Mock()
        mock_manager.apply_template = AsyncMock(
            return_value={"status": "no_changes", "changes": []}
        )
        mock_manager.deploy_lambda_code = AsyncMock(
            return_value={"status": "deployed", "size_bytes": 30000}
        )
        mock_manager.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_manager.ensure_tags = AsyncMock(return_value=False)
        mock_manager.__aenter__ = AsyncMock(return_value=mock_manager)
        mock_manager.__aexit__ = AsyncMock(return_value=None)
        mock_stack_manager.return_value = mock_manager

        result = runner.invoke(
            cli,
            ["upgrade", "--name", "test-app", "--force"],
        )

        assert result.exit_code == 0
        assert "Tags already current" in result.output

    @patch("zae_limiter.__version__", "1.1.0")
    @patch("zae_limiter.cli.StackManager")
    @patch("zae_limiter.repository.Repository")
    def test_upgrade_ensure_tags_failure_non_fatal(
        self, mock_repo_class: Mock, mock_stack_manager: Mock, runner: CliRunner
    ) -> None:
        """Upgrade continues when ensure_tags fails."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(
            return_value={
                "schema_version": "1.0.0",
                "lambda_version": "1.0.0",
                "client_min_version": "0.0.0",
            }
        )
        mock_repo.set_version_record = AsyncMock()
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        mock_manager = Mock()
        mock_manager.apply_template = AsyncMock(
            return_value={"status": "no_changes", "changes": []}
        )
        mock_manager.deploy_lambda_code = AsyncMock(
            return_value={"status": "deployed", "size_bytes": 30000}
        )
        mock_manager.deploy_provisioner_code = AsyncMock(
            return_value={
                "status": "deployed",
                "function_arn": "arn:aws:lambda:us-east-1:123456789:function:prov-test",
                "size_bytes": 20000,
            }
        )
        mock_manager.ensure_tags = AsyncMock(side_effect=Exception("Access denied"))
        mock_manager.__aenter__ = AsyncMock(return_value=mock_manager)
        mock_manager.__aexit__ = AsyncMock(return_value=None)
        mock_stack_manager.return_value = mock_manager

        result = runner.invoke(
            cli,
            ["upgrade", "--name", "test-app", "--force"],
        )

        assert result.exit_code == 0
        assert "Tag update failed" in result.output
        assert "Upgrade complete" in result.output
        # A tag failure is cosmetic: the version record is still stamped.
        mock_repo.set_version_record.assert_awaited_once()
        assert mock_repo.set_version_record.call_args.kwargs["lambda_version"] == "1.1.0"

    @patch("zae_limiter.__version__", "1.1.0")
    @patch("zae_limiter.cli.StackManager")
    @patch("zae_limiter.repository.Repository")
    def test_upgrade_provisioner_deployment_failure(
        self, mock_repo_class: Mock, mock_stack_manager: Mock, runner: CliRunner
    ) -> None:
        """Upgrade command exits non-zero when provisioner deployment fails."""
        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(
            return_value={
                "schema_version": "1.0.0",
                "lambda_version": "1.0.0",
                "client_min_version": "0.0.0",
            }
        )
        mock_repo.set_version_record = AsyncMock()
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        mock_manager = Mock()
        mock_manager.apply_template = AsyncMock(
            return_value={"status": "no_changes", "changes": []}
        )
        mock_manager.deploy_lambda_code = AsyncMock(
            return_value={"status": "deployed", "size_bytes": 30000}
        )
        mock_manager.deploy_provisioner_code = AsyncMock(
            side_effect=Exception("Provisioner package build failed")
        )
        mock_manager.__aenter__ = AsyncMock(return_value=mock_manager)
        mock_manager.__aexit__ = AsyncMock(return_value=None)
        mock_stack_manager.return_value = mock_manager

        result = runner.invoke(
            cli,
            ["upgrade", "--name", "test-app", "--force"],
        )

        assert result.exit_code == 1
        assert "Provisioner deployment failed" in result.output


class TestUpgradeAppliesTemplate:
    """``upgrade`` applies the packaged template before any code is pushed
    (#752), and pushes nothing when the change would replace or remove a
    resource."""

    APPLIED = {
        "status": "applied",
        "changes": [
            {
                "logical_id": "AcquireOnlyPolicy",
                "resource_type": "AWS::IAM::ManagedPolicy",
                "action": "Modify",
                "replacement": "False",
            }
        ],
    }

    @staticmethod
    def _repo(lambda_version: str) -> Mock:
        repo = Mock()
        repo.get_version_record = AsyncMock(
            return_value={
                "schema_version": "1.0.0",
                "lambda_version": lambda_version,
                "client_min_version": "0.0.0",
            }
        )
        repo.set_version_record = AsyncMock()
        repo.close = AsyncMock(return_value=None)
        return repo

    @staticmethod
    def _manager(apply_template: AsyncMock) -> Mock:
        manager = Mock()
        manager.apply_template = apply_template
        manager.deploy_lambda_code = AsyncMock(
            return_value={"status": "deployed", "size_bytes": 30000}
        )
        manager.deploy_provisioner_code = AsyncMock(
            return_value={"status": "deployed", "size_bytes": 20000}
        )
        manager.ensure_tags = AsyncMock(return_value=True)
        manager.__aenter__ = AsyncMock(return_value=manager)
        manager.__aexit__ = AsyncMock(return_value=None)
        return manager

    def _upgrade(self, runner: CliRunner, repo: Mock, manager: Mock, *flags: str) -> Any:
        with (
            patch("zae_limiter.__version__", "1.1.0"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
            patch("zae_limiter.repository.Repository") as repo_class,
        ):
            repo_class.return_value = repo
            repo_class.open = AsyncMock(return_value=repo)
            result = runner.invoke(cli, ["upgrade", "--name", "test-app", *flags])
        # Never through open(), whose Lambda auto-update would push code
        # before the template (#752).
        repo_class.open.assert_not_called()
        return result

    @pytest.mark.parametrize(
        ("lambda_version", "flags"),
        [("1.0.0", ()), ("1.0.0", ("--force",)), ("1.1.0", ("--force",))],
        ids=["bump", "force", "force-current"],
    )
    def test_applies_the_template_before_the_code(
        self, runner: CliRunner, lambda_version, flags
    ) -> None:
        order: list[str] = []
        repo = self._repo(lambda_version)
        manager = self._manager(
            AsyncMock(side_effect=lambda: order.append("template") or self.APPLIED)
        )
        manager.deploy_lambda_code.side_effect = lambda **_: (
            order.append("aggregator") or {"status": "deployed", "size_bytes": 1024}
        )
        manager.deploy_provisioner_code.side_effect = lambda **_: (
            order.append("provisioner") or {"status": "deployed", "size_bytes": 1024}
        )
        repo.set_version_record.side_effect = lambda **_: order.append("record")
        manager.ensure_tags.side_effect = lambda **_: order.append("tags") or True

        result = self._upgrade(runner, repo, manager, *flags)

        assert result.exit_code == 0, result.output
        assert order == ["template", "aggregator", "provisioner", "record", "tags"]
        assert repo.set_version_record.call_args.kwargs["lambda_version"] == "1.1.0"
        assert "[1/5] Applying stack template..." in result.output
        assert "Stack template applied (1 resource(s) changed)" in result.output
        assert "Modify AcquireOnlyPolicy (AWS::IAM::ManagedPolicy)" in result.output
        assert "Upgrade complete" in result.output

    def test_a_refused_template_pushes_nothing(self, runner: CliRunner) -> None:
        repo = self._repo("1.0.0")
        manager = self._manager(
            AsyncMock(
                side_effect=StackOperationError(
                    stack_name="test-app",
                    reason="Template update refused, nothing was applied: "
                    "RateLimitsTable (AWS::DynamoDB::Table): would be replaced",
                )
            )
        )

        result = self._upgrade(runner, repo, manager, "--force")

        assert result.exit_code == 1
        assert "Stack template update failed" in result.output
        assert "RateLimitsTable" in result.output
        manager.deploy_lambda_code.assert_not_called()
        manager.deploy_provisioner_code.assert_not_called()
        manager.ensure_tags.assert_not_called()
        repo.set_version_record.assert_not_called()
        repo.close.assert_awaited()

    @pytest.mark.parametrize(
        ("status", "message"),
        [
            ("no_changes", "Stack template already current"),
            ("absent", "No CloudFormation stack named test-app, skipped"),
        ],
    )
    def test_reports_a_template_left_alone(self, runner: CliRunner, status, message) -> None:
        manager = self._manager(AsyncMock(return_value={"status": status, "changes": []}))
        result = self._upgrade(runner, self._repo("1.0.0"), manager)
        assert result.exit_code == 0, result.output
        assert message in result.output
        manager.deploy_lambda_code.assert_called_once()

    def test_lambda_only_skips_the_template(self, runner: CliRunner) -> None:
        manager = self._manager(AsyncMock(return_value=self.APPLIED))
        result = self._upgrade(runner, self._repo("1.0.0"), manager, "--lambda-only")
        assert result.exit_code == 0, result.output
        assert "Skipped (--lambda-only)" in result.output
        manager.apply_template.assert_not_called()
        manager.deploy_lambda_code.assert_called_once()

    def test_a_current_stack_still_gets_the_template(self, runner: CliRunner) -> None:
        """An application's open(auto_update=True) pushes this build's code
        without the template, so a stack can be current on Lambda and old on
        IAM. The template is applied; nothing is pushed or stamped."""
        order: list[str] = []
        repo = self._repo("1.1.0")
        manager = self._manager(
            AsyncMock(side_effect=lambda: order.append("template") or self.APPLIED)
        )
        manager.ensure_tags.side_effect = lambda **_: order.append("tags") or True

        result = self._upgrade(runner, repo, manager)

        assert result.exit_code == 0, result.output
        assert "already up to date" in result.output
        assert "Stack template applied (1 resource(s) changed)" in result.output
        assert order == ["template", "tags"]
        manager.deploy_lambda_code.assert_not_called()
        manager.deploy_provisioner_code.assert_not_called()
        repo.set_version_record.assert_not_called()

    def test_up_to_date_is_an_unchanged_template_and_current_code(self, runner: CliRunner) -> None:
        repo = self._repo("1.1.0")
        manager = self._manager(AsyncMock(return_value={"status": "no_changes", "changes": []}))
        manager.ensure_tags = AsyncMock(return_value=False)

        result = self._upgrade(runner, repo, manager)

        assert result.exit_code == 0, result.output
        assert "Stack template already current" in result.output
        assert "Lambda code is already up to date." in result.output
        manager.apply_template.assert_awaited_once()
        manager.deploy_lambda_code.assert_not_called()
        manager.deploy_provisioner_code.assert_not_called()
        repo.set_version_record.assert_not_called()

    def test_a_current_stack_refusal_exits_1(self, runner: CliRunner) -> None:
        manager = self._manager(
            AsyncMock(side_effect=StackOperationError(stack_name="test-app", reason="refused"))
        )
        result = self._upgrade(runner, self._repo("1.1.0"), manager)
        assert result.exit_code == 1
        assert "Stack template update failed" in result.output
        manager.ensure_tags.assert_not_called()

    def test_a_current_stack_with_lambda_only_skips_the_template(self, runner: CliRunner) -> None:
        manager = self._manager(AsyncMock(return_value=self.APPLIED))
        result = self._upgrade(runner, self._repo("1.1.0"), manager, "--lambda-only")
        assert result.exit_code == 0, result.output
        manager.apply_template.assert_not_called()
        manager.ensure_tags.assert_called_once()

    def test_an_older_client_never_applies_its_template(self, runner: CliRunner) -> None:
        """An older client is "up to date" against newer Lambdas; its template
        is older too, and would take actions away from the newer code."""
        manager = self._manager(AsyncMock(return_value=self.APPLIED))
        result = self._upgrade(runner, self._repo("1.2.0"), manager)
        assert result.exit_code == 0, result.output
        manager.apply_template.assert_not_called()


class TestLambdaExport:
    """Test lambda-export command."""

    def test_lambda_export_help(self, runner: CliRunner) -> None:
        """Test lambda-export command help."""
        result = runner.invoke(cli, ["lambda-export", "--help"])
        assert result.exit_code == 0
        assert "Export Lambda deployment package" in result.output
        assert "--output" in result.output
        assert "--info" in result.output
        assert "--force" in result.output

    def test_lambda_export_info(self, runner: CliRunner) -> None:
        """Test lambda-export --info flag."""
        result = runner.invoke(cli, ["lambda-export", "--info"])
        assert result.exit_code == 0
        assert "Lambda Package Information" in result.output
        assert "Package path:" in result.output
        assert "Python files:" in result.output
        assert "Handler:" in result.output
        assert "zae_limiter_aggregator.handler.handler" in result.output

    def test_lambda_export_to_file(self, runner: CliRunner, tmp_path: Path) -> None:
        """Test exporting Lambda package to file."""
        import zipfile
        from unittest.mock import patch

        def _mock_write(output_path: Path) -> int:
            """Write a minimal valid zip for testing."""
            import io

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("zae_limiter/__init__.py", "")
                zf.writestr("zae_limiter/aggregator/handler.py", "")
            data = buf.getvalue()
            Path(output_path).write_bytes(data)
            return len(data)

        output_file = tmp_path / "test-lambda.zip"
        with patch("zae_limiter.cli.write_lambda_package", side_effect=_mock_write):
            result = runner.invoke(cli, ["lambda-export", "--output", str(output_file)])

        assert result.exit_code == 0
        assert "Exported Lambda package to:" in result.output
        assert "KB" in result.output
        assert output_file.exists()

        # Verify it's a valid zip file
        with zipfile.ZipFile(output_file, "r") as zf:
            names = zf.namelist()
            assert any("zae_limiter" in name for name in names)
            assert any("handler.py" in name for name in names)

    def test_lambda_export_default_filename(self, runner: CliRunner) -> None:
        """Test lambda-export uses default filename."""
        from unittest.mock import patch

        def _mock_write(output_path: Path) -> int:
            import io
            import zipfile

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("zae_limiter/__init__.py", "")
            data = buf.getvalue()
            Path(output_path).write_bytes(data)
            return len(data)

        with runner.isolated_filesystem():
            with patch("zae_limiter.cli.write_lambda_package", side_effect=_mock_write):
                result = runner.invoke(cli, ["lambda-export"])

            assert result.exit_code == 0
            assert "lambda.zip" in result.output
            assert Path("lambda.zip").exists()

    def test_lambda_export_refuses_overwrite(self, runner: CliRunner, tmp_path: Path) -> None:
        """Test lambda-export refuses to overwrite existing file."""
        output_file = tmp_path / "existing.zip"
        output_file.write_bytes(b"existing content")

        result = runner.invoke(cli, ["lambda-export", "--output", str(output_file)])

        assert result.exit_code == 1
        assert "File already exists" in result.output
        assert "--force" in result.output
        # Original file should be unchanged
        assert output_file.read_bytes() == b"existing content"

    def test_lambda_export_force_overwrite(self, runner: CliRunner, tmp_path: Path) -> None:
        """Test lambda-export with --force overwrites existing file."""
        from unittest.mock import patch

        def _mock_write(output_path: Path) -> int:
            import io
            import zipfile

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("zae_limiter/__init__.py", "")
            data = buf.getvalue()
            Path(output_path).write_bytes(data)
            return len(data)

        output_file = tmp_path / "existing.zip"
        output_file.write_bytes(b"existing content")

        with patch("zae_limiter.cli.write_lambda_package", side_effect=_mock_write):
            result = runner.invoke(cli, ["lambda-export", "--output", str(output_file), "--force"])

        assert result.exit_code == 0
        assert "Exported Lambda package to:" in result.output
        # File should be overwritten (different content)
        assert output_file.read_bytes() != b"existing content"

    def test_lambda_export_creates_parent_directory(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """Test lambda-export creates parent directories if needed."""
        from unittest.mock import patch

        def _mock_write(output_path: Path) -> int:
            import io
            import zipfile

            Path(output_path).parent.mkdir(parents=True, exist_ok=True)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("zae_limiter/__init__.py", "")
            data = buf.getvalue()
            Path(output_path).write_bytes(data)
            return len(data)

        output_file = tmp_path / "nested" / "dirs" / "lambda.zip"
        with patch("zae_limiter.cli.write_lambda_package", side_effect=_mock_write):
            result = runner.invoke(cli, ["lambda-export", "--output", str(output_file)])

        assert result.exit_code == 0
        assert output_file.exists()

    def test_lambda_export_short_flags(self, runner: CliRunner, tmp_path: Path) -> None:
        """Test lambda-export short flags -o and -f work."""
        from unittest.mock import patch

        def _mock_write(output_path: Path) -> int:
            import io
            import zipfile

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("zae_limiter/__init__.py", "")
            data = buf.getvalue()
            Path(output_path).write_bytes(data)
            return len(data)

        output_file = tmp_path / "short-flag.zip"
        output_file.write_bytes(b"existing")

        with patch("zae_limiter.cli.write_lambda_package", side_effect=_mock_write):
            result = runner.invoke(cli, ["lambda-export", "-o", str(output_file), "-f"])

        assert result.exit_code == 0
        assert output_file.exists()


class TestCLIValidationErrors:
    """Test CLI commands reject invalid names with helpful error messages."""

    def test_deploy_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test deploy rejects names with underscores."""
        result = runner.invoke(cli, ["deploy", "--name", "rate_limits"])
        assert result.exit_code == 1
        assert "underscore" in result.output.lower()

    def test_deploy_invalid_name_starts_with_number(self, runner: CliRunner) -> None:
        """Test deploy rejects names starting with numbers."""
        result = runner.invoke(cli, ["deploy", "--name", "123app"])
        assert result.exit_code == 1
        assert "error" in result.output.lower()

    def test_delete_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test delete rejects names with underscores."""
        result = runner.invoke(cli, ["delete", "--name", "rate_limits", "--yes"])
        assert result.exit_code == 1
        assert "underscore" in result.output.lower()

    def test_status_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test status rejects names with underscores."""
        result = runner.invoke(cli, ["status", "--name", "rate_limits"])
        assert result.exit_code == 1
        assert "underscore" in result.output.lower()

    def test_version_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test version rejects names with underscores."""
        result = runner.invoke(cli, ["version", "--name", "rate_limits"])
        assert result.exit_code == 1
        assert "underscore" in result.output.lower()

    def test_check_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test check rejects names with underscores."""
        result = runner.invoke(cli, ["check", "--name", "rate_limits"])
        assert result.exit_code == 1
        assert "underscore" in result.output.lower()

    def test_upgrade_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test upgrade rejects names with underscores."""
        result = runner.invoke(cli, ["upgrade", "--name", "rate_limits"])
        assert result.exit_code == 1
        assert "underscore" in result.output.lower()

    def test_deploy_invalid_name_with_period(self, runner: CliRunner) -> None:
        """Test deploy rejects names with periods."""
        result = runner.invoke(cli, ["deploy", "--name", "my.app"])
        assert result.exit_code == 1
        assert "period" in result.output.lower()

    def test_deploy_invalid_name_with_space(self, runner: CliRunner) -> None:
        """Test deploy rejects names with spaces."""
        result = runner.invoke(cli, ["deploy", "--name", "my app"])
        assert result.exit_code == 1
        assert "space" in result.output.lower()

    def test_audit_list_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test audit list rejects names with underscores."""
        result = runner.invoke(cli, ["audit", "list", "--name", "rate_limits", "-e", "test"])
        assert result.exit_code == 1
        assert "underscore" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_namespace_not_found(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test audit list shows error when namespace is not found."""
        mock_repo = Mock()
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo, namespace_id=None)

        result = runner.invoke(
            cli,
            ["audit", "list", "--name", "my-app", "-e", "test", "-N", "missing-ns"],
        )
        assert result.exit_code == 1
        assert "Namespace 'missing-ns' not found" in result.output
        mock_repo._resolve_namespace.assert_awaited_once_with("missing-ns")
        mock_repo.get_audit_events.assert_not_called()


class TestAuditCommands:
    """Test audit CLI commands."""

    def test_audit_help(self, runner: CliRunner) -> None:
        """Test audit command group help."""
        result = runner.invoke(cli, ["audit", "--help"])
        assert result.exit_code == 0
        assert "Audit log commands" in result.output

    def test_audit_list_help(self, runner: CliRunner) -> None:
        """Test audit list command help."""
        result = runner.invoke(cli, ["audit", "list", "--help"])
        assert result.exit_code == 0
        assert "List audit events for an entity" in result.output
        assert "--entity-id" in result.output
        assert "--limit" in result.output
        assert "--start-event-id" in result.output

    def test_audit_list_requires_entity_id(self, runner: CliRunner) -> None:
        """Test audit list requires --entity-id."""
        result = runner.invoke(cli, ["audit", "list"])
        assert result.exit_code != 0
        assert "entity-id" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_no_events(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test audit list when no events are found."""
        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["audit", "list", "-e", "test-entity"])

        assert result.exit_code == 0
        assert "No audit events found for entity: test-entity" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_with_events(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test audit list displays events in table format."""
        from zae_limiter.models import AuditEvent

        mock_events = [
            AuditEvent(
                event_id="01ABCDEF",
                timestamp="2025-01-16T12:00:00Z",
                action="entity_created",
                entity_id="test-entity",
                principal="admin@example.com",
                resource=None,
            ),
            AuditEvent(
                event_id="01ABCDEG",
                timestamp="2025-01-16T12:01:00Z",
                action="limits_set",
                entity_id="test-entity",
                principal="admin@example.com",
                resource="api-calls",
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=mock_events)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["audit", "list", "-e", "test-entity"])

        assert result.exit_code == 0
        assert "Audit Events for: test-entity" in result.output
        assert "Timestamp" in result.output
        assert "Action" in result.output
        assert "Principal" in result.output
        assert "Resource" in result.output
        assert "entity_created" in result.output
        assert "limits_set" in result.output
        assert "admin@example.com" in result.output
        assert "api-calls" in result.output
        assert "Total: 2 events" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_shows_long_principal_in_full(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test audit list shows long principal in full (auto-sized columns)."""
        from zae_limiter.models import AuditEvent

        long_principal = "arn:aws:iam::123456789012:user/very-long-username-that-exceeds-limit"
        mock_events = [
            AuditEvent(
                event_id="01ABCDEF",
                timestamp="2025-01-16T12:00:00Z",
                action="entity_created",
                entity_id="test-entity",
                principal=long_principal,
                resource=None,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=mock_events)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["audit", "list", "-e", "test-entity"])

        assert result.exit_code == 0
        # Full principal shown in auto-sized table
        assert long_principal in result.output
        # Box-drawing table format
        assert "+-" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_shows_pagination_hint(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test audit list shows pagination hint when limit is reached."""
        from zae_limiter.models import AuditEvent

        # Create exactly 5 events (matches limit)
        mock_events = [
            AuditEvent(
                event_id=f"01ABCDE{i}",
                timestamp="2025-01-16T12:00:00Z",
                action="entity_created",
                entity_id="test-entity",
                principal="admin@example.com",
                resource=None,
            )
            for i in range(5)
        ]

        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=mock_events)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["audit", "list", "-e", "test-entity", "-l", "5"])

        assert result.exit_code == 0
        assert "More events may exist" in result.output
        assert "--start-event-id" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_with_custom_limit(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test audit list with custom limit."""
        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["audit", "list", "-e", "test-entity", "--limit", "50"])

        assert result.exit_code == 0
        mock_repo.get_audit_events.assert_called_once_with(
            entity_id="test-entity",
            limit=50,
            start_event_id=None,
        )

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_with_start_event_id(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test audit list with pagination via start-event-id."""
        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(
            cli, ["audit", "list", "-e", "test-entity", "--start-event-id", "01ABCDEF"]
        )

        assert result.exit_code == 0
        mock_repo.get_audit_events.assert_called_once_with(
            entity_id="test-entity",
            limit=100,
            start_event_id="01ABCDEF",
        )

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_with_endpoint_url(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test audit list with --endpoint-url for LocalStack."""
        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(
            cli,
            [
                "audit",
                "list",
                "-e",
                "test-entity",
                "--endpoint-url",
                "http://localhost:4566",
                "--region",
                "us-east-1",
            ],
        )

        assert result.exit_code == 0
        mock_repo_class.assert_called_once_with(
            "zae-limiter", "us-east-1", "http://localhost:4566", _skip_deprecation_warning=True
        )
        mock_repo._resolve_namespace.assert_awaited_once_with("default")

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_handles_exception(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test audit list handles exceptions gracefully."""
        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["audit", "list", "-e", "test-entity"])

        assert result.exit_code == 1
        assert "Error" in result.output
        assert "Failed to list audit events" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_handles_none_resource(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test audit list handles None resource field."""
        from zae_limiter.models import AuditEvent

        mock_events = [
            AuditEvent(
                event_id="01ABCDEF",
                timestamp="2025-01-16T12:00:00Z",
                action="entity_deleted",
                entity_id="test-entity",
                principal=None,
                resource=None,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=mock_events)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["audit", "list", "-e", "test-entity"])

        assert result.exit_code == 0
        # None values should display as "-"
        assert "-" in result.output
        assert "entity_deleted" in result.output


class TestUsageCommands:
    """Test usage CLI commands."""

    def test_usage_help(self, runner: CliRunner) -> None:
        """Test usage command group help."""
        result = runner.invoke(cli, ["usage", "--help"])
        assert result.exit_code == 0
        assert "Usage snapshot commands" in result.output

    def test_usage_list_help(self, runner: CliRunner) -> None:
        """Test usage list command help."""
        result = runner.invoke(cli, ["usage", "list", "--help"])
        assert result.exit_code == 0
        assert "List usage snapshots" in result.output
        assert "--entity-id" in result.output
        assert "--resource" in result.output
        assert "--window" in result.output
        assert "--start" in result.output
        assert "--end" in result.output
        assert "--limit" in result.output

    def test_usage_list_requires_entity_or_resource(self, runner: CliRunner) -> None:
        """Test usage list requires --entity-id or --resource."""
        result = runner.invoke(cli, ["usage", "list"])
        assert result.exit_code != 0
        assert "entity-id" in result.output.lower() or "resource" in result.output.lower()

    def test_usage_summary_help(self, runner: CliRunner) -> None:
        """Test usage summary command help."""
        result = runner.invoke(cli, ["usage", "summary", "--help"])
        assert result.exit_code == 0
        assert "Show aggregated usage summary" in result.output

    def test_usage_summary_requires_entity_or_resource(self, runner: CliRunner) -> None:
        """Test usage summary requires --entity-id or --resource."""
        result = runner.invoke(cli, ["usage", "summary"])
        assert result.exit_code != 0
        assert "entity-id" in result.output.lower() or "resource" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_no_snapshots(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage list when no snapshots are found."""
        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity"])

        assert result.exit_code == 0
        assert "No usage snapshots found" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_with_snapshots(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage list displays snapshots in table format."""
        from zae_limiter.models import UsageSnapshot

        mock_snapshots = [
            UsageSnapshot(
                entity_id="test-entity",
                resource="gpt-4",
                window_start="2024-01-15T10:00:00Z",
                window_end="2024-01-15T10:59:59Z",
                window_type="hourly",
                counters={"tpm": 1000, "rpm": 5},
                total_events=5,
            ),
            UsageSnapshot(
                entity_id="test-entity",
                resource="gpt-4",
                window_start="2024-01-15T11:00:00Z",
                window_end="2024-01-15T11:59:59Z",
                window_type="hourly",
                counters={"tpm": 2000, "rpm": 10},
                total_events=10,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=(mock_snapshots, None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity"])

        assert result.exit_code == 0
        assert "Usage Snapshots" in result.output
        assert "Window Start" in result.output
        assert "Resource" in result.output
        assert "gpt-4" in result.output
        assert "2024-01-15T10:00:00Z" in result.output
        assert "Total: 2 snapshots" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_by_resource(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage list by resource (GSI2 query)."""
        from zae_limiter.models import UsageSnapshot

        mock_snapshots = [
            UsageSnapshot(
                entity_id="entity-1",
                resource="gpt-4",
                window_start="2024-01-15T10:00:00Z",
                window_end="2024-01-15T10:59:59Z",
                window_type="hourly",
                counters={"tpm": 1000},
                total_events=5,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=(mock_snapshots, None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-r", "gpt-4"])

        assert result.exit_code == 0
        assert "gpt-4" in result.output
        mock_repo.get_usage_snapshots.assert_called_once()
        call_kwargs = mock_repo.get_usage_snapshots.call_args.kwargs
        assert call_kwargs["resource"] == "gpt-4"

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_with_filters(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage list with window type and time filters."""
        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(
            cli,
            [
                "usage",
                "list",
                "-e",
                "test-entity",
                "-w",
                "hourly",
                "--start",
                "2024-01-15T00:00:00Z",
                "--end",
                "2024-01-15T23:59:59Z",
            ],
        )

        assert result.exit_code == 0
        mock_repo.get_usage_snapshots.assert_called_once()
        call_kwargs = mock_repo.get_usage_snapshots.call_args.kwargs
        assert call_kwargs["window_type"] == "hourly"
        assert call_kwargs["start_time"] == "2024-01-15T00:00:00Z"
        assert call_kwargs["end_time"] == "2024-01-15T23:59:59Z"

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_shows_pagination_hint(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test usage list shows pagination hint when more results available."""
        from zae_limiter.models import UsageSnapshot

        mock_snapshots = [
            UsageSnapshot(
                entity_id="test-entity",
                resource="gpt-4",
                window_start="2024-01-15T10:00:00Z",
                window_end="2024-01-15T10:59:59Z",
                window_type="hourly",
                counters={"tpm": 1000},
                total_events=5,
            ),
        ]
        # Return a next_key to indicate more results
        next_key = {"PK": {"S": "default/ENTITY#test"}, "SK": {"S": "#USAGE#..."}}

        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=(mock_snapshots, next_key))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity", "-l", "1"])

        assert result.exit_code == 0
        assert "more snapshots exist" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_usage_summary_empty(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage summary with no data."""
        from zae_limiter.models import UsageSummary

        mock_summary = UsageSummary(
            snapshot_count=0,
            total={},
            average={},
            min_window_start=None,
            max_window_start=None,
        )

        mock_repo = Mock()
        mock_repo.get_usage_summary = AsyncMock(return_value=mock_summary)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "summary", "-e", "test-entity"])

        assert result.exit_code == 0
        assert "No usage data found" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_summary_with_data(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage summary displays aggregated data."""
        from zae_limiter.models import UsageSummary

        mock_summary = UsageSummary(
            snapshot_count=10,
            total={"tpm": 15000, "rpm": 75},
            average={"tpm": 1500.0, "rpm": 7.5},
            min_window_start="2024-01-15T10:00:00Z",
            max_window_start="2024-01-15T19:00:00Z",
        )

        mock_repo = Mock()
        mock_repo.get_usage_summary = AsyncMock(return_value=mock_summary)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "summary", "-e", "test-entity"])

        assert result.exit_code == 0
        assert "Usage Summary" in result.output
        assert "Snapshots:" in result.output
        assert "10" in result.output
        assert "Time Range:" in result.output
        assert "tpm" in result.output
        assert "rpm" in result.output
        assert "15000" in result.output or "15,000" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_summary_by_resource(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage summary by resource."""
        from zae_limiter.models import UsageSummary

        mock_summary = UsageSummary(
            snapshot_count=5,
            total={"tpm": 5000},
            average={"tpm": 1000.0},
            min_window_start="2024-01-15T10:00:00Z",
            max_window_start="2024-01-15T14:00:00Z",
        )

        mock_repo = Mock()
        mock_repo.get_usage_summary = AsyncMock(return_value=mock_summary)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "summary", "-r", "gpt-4"])

        assert result.exit_code == 0
        mock_repo.get_usage_summary.assert_called_once()
        call_kwargs = mock_repo.get_usage_summary.call_args.kwargs
        assert call_kwargs["resource"] == "gpt-4"

    def test_usage_list_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test usage list rejects names with underscores."""
        result = runner.invoke(cli, ["usage", "list", "--name", "rate_limits", "-e", "test"])
        assert result.exit_code != 0
        assert "underscore" in result.output.lower() or "hyphen" in result.output.lower()

    def test_usage_summary_invalid_name_with_underscore(self, runner: CliRunner) -> None:
        """Test usage summary rejects names with underscores."""
        result = runner.invoke(cli, ["usage", "summary", "--name", "rate_limits", "-e", "test"])
        assert result.exit_code != 0
        assert "underscore" in result.output.lower() or "hyphen" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_shows_long_entity_id_in_full(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test usage list shows long entity IDs in full (auto-sized columns)."""
        from zae_limiter.models import UsageSnapshot

        long_entity_id = "very-long-entity-identifier-that-exceeds-display-width"
        mock_snapshots = [
            UsageSnapshot(
                entity_id=long_entity_id,
                resource="gpt-4",
                window_start="2024-01-15T10:00:00Z",
                window_end="2024-01-15T10:59:59Z",
                window_type="hourly",
                counters={"tpm": 1000},
                total_events=5,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=(mock_snapshots, None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "long-entity"])

        assert result.exit_code == 0
        # Full entity shown in auto-sized table (TableRenderer)
        assert long_entity_id in result.output
        # Box-drawing table format
        assert "+-" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_shows_long_resource_name_in_full(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test usage list shows long resource names in full (auto-sized columns)."""
        from zae_limiter.models import UsageSnapshot

        long_resource = "very-long-resource-name-that-exceeds-width"
        mock_snapshots = [
            UsageSnapshot(
                entity_id="user-123",
                resource=long_resource,
                window_start="2024-01-15T10:00:00Z",
                window_end="2024-01-15T10:59:59Z",
                window_type="hourly",
                counters={"tpm": 1000},
                total_events=5,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=(mock_snapshots, None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "user-123"])

        assert result.exit_code == 0
        # Full resource shown in auto-sized table (TableRenderer)
        assert long_resource in result.output
        # Box-drawing table format
        assert "+-" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_value_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage list handles ValueError from repository."""
        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(side_effect=ValueError("Invalid input"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity"])

        assert result.exit_code != 0
        assert "Invalid input" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_generic_exception(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage list handles generic exceptions from repository."""
        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(side_effect=RuntimeError("Connection failed"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity"])

        assert result.exit_code != 0
        assert "Failed to list usage snapshots" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_summary_with_window_filter(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test usage summary displays window filter info."""
        from zae_limiter.models import UsageSummary

        mock_summary = UsageSummary(
            snapshot_count=5,
            total={"tpm": 5000},
            average={"tpm": 1000.0},
            min_window_start="2024-01-15T10:00:00Z",
            max_window_start="2024-01-15T14:00:00Z",
        )

        mock_repo = Mock()
        mock_repo.get_usage_summary = AsyncMock(return_value=mock_summary)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "summary", "-e", "test-entity", "-w", "hourly"])

        assert result.exit_code == 0
        assert "Window:" in result.output
        assert "hourly" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_summary_value_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage summary handles ValueError from repository."""
        mock_repo = Mock()
        mock_repo.get_usage_summary = AsyncMock(side_effect=ValueError("Bad date format"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "summary", "-e", "test-entity"])

        assert result.exit_code != 0
        assert "Bad date format" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_summary_generic_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test usage summary handles generic exceptions."""
        mock_repo = Mock()
        mock_repo.get_usage_summary = AsyncMock(side_effect=RuntimeError("Network timeout"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "summary", "-e", "test-entity"])

        assert result.exit_code != 0
        assert "Failed to get usage summary" in result.output

    def test_usage_list_plot_help(self, runner: CliRunner) -> None:
        """Test usage list --plot option is in help."""
        result = runner.invoke(cli, ["usage", "list", "--help"])
        assert result.exit_code == 0
        assert "--plot" in result.output
        assert "ascii charts" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_with_plot(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage list with --plot flag generates ASCII charts."""
        from zae_limiter.models import UsageSnapshot

        mock_snapshots = [
            UsageSnapshot(
                entity_id="test-entity",
                resource="gpt-4",
                window_start="2024-01-15T11:00:00Z",
                window_end="2024-01-15T11:59:59Z",
                window_type="hourly",
                counters={"tpm": 2000, "rpm": 10},
                total_events=10,
            ),
            UsageSnapshot(
                entity_id="test-entity",
                resource="gpt-4",
                window_start="2024-01-15T10:00:00Z",
                window_end="2024-01-15T10:59:59Z",
                window_type="hourly",
                counters={"tpm": 1000, "rpm": 5},
                total_events=5,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=(mock_snapshots, None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity", "--plot"])

        assert result.exit_code == 0
        # Plot output should have header with entity/resource context
        assert "Usage Plot: gpt-4 (hourly)" in result.output
        assert "Entity: test-entity" in result.output
        # Counter labels
        assert "TPM" in result.output
        assert "RPM" in result.output
        # Should have time range
        assert "Time range:" in result.output
        assert "Data points: 2" in result.output
        # Should still show total
        assert "Total: 2 snapshots" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_plot_shows_table_on_no_snapshots(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test usage list --plot with no snapshots shows empty message."""
        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity", "--plot"])

        assert result.exit_code == 0
        assert "No usage snapshots found" in result.output

    @patch("zae_limiter.repository.Repository")
    @patch("zae_limiter.visualization.factory.PlotFormatter")
    def test_usage_list_plot_falls_back_to_table(
        self, mock_plot_formatter: Mock, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test usage list --plot falls back to table if asciichartpy not installed."""
        from zae_limiter.models import UsageSnapshot

        mock_snapshots = [
            UsageSnapshot(
                entity_id="test-entity",
                resource="gpt-4",
                window_start="2024-01-15T10:00:00Z",
                window_end="2024-01-15T10:59:59Z",
                window_type="hourly",
                counters={"tpm": 1000},
                total_events=5,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=(mock_snapshots, None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        # Simulate asciichartpy not installed
        mock_plot_formatter.side_effect = ImportError(
            "asciichartpy is required for plot format. "
            "Install with: pip install 'zae-limiter[plot]'"
        )

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity", "--plot"])

        assert result.exit_code == 0
        # Should show warning and fallback message
        assert "Warning:" in result.output
        assert "Falling back to table format" in result.output
        # Should show table output
        assert "Usage Snapshots" in result.output
        assert "Window Start" in result.output


class TestListCommand:
    """Test list CLI command."""

    def test_list_help(self, runner: CliRunner) -> None:
        """Test list command help."""
        result = runner.invoke(cli, ["list", "--help"])
        assert result.exit_code == 0
        assert "List all deployed rate limiter instances" in result.output
        assert "--region" in result.output
        assert "--endpoint-url" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_empty_result(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command when no stacks exist."""
        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=[])
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "No rate limiter instances found in region" in result.output
        assert "zae-limiter deploy --name my-app" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_with_instances(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command displays instances in table format."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="my-app",
                user_name="my-app",
                region="us-east-1",
                stack_status="CREATE_COMPLETE",
                creation_time="2024-01-15T10:30:00Z",
                version="0.5.0",
                lambda_version="0.5.0",
                schema_version="1.0.0",
            ),
            LimiterInfo(
                stack_name="other-app",
                user_name="other-app",
                region="us-east-1",
                stack_status="UPDATE_COMPLETE",
                creation_time="2024-01-14T09:00:00Z",
                last_updated_time="2024-01-16T14:00:00Z",
                version="0.4.0",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "Rate Limiter Instances" in result.output
        assert "my-app" in result.output
        assert "other-app" in result.output
        # Full status shown in rich table format
        assert "CREATE_COMPLETE" in result.output
        assert "UPDATE_COMPLETE" in result.output
        assert "0.5.0" in result.output
        assert "Total: 2 instance(s)" in result.output
        # Box-drawing table borders
        assert "+-" in result.output
        assert "| Name" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_shows_healthy_status(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command shows healthy status in table."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="healthy",
                user_name="healthy",
                region="us-east-1",
                stack_status="CREATE_COMPLETE",
                creation_time="2024-01-15T10:30:00Z",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "CREATE_COMPLETE" in result.output
        # No problem summary for healthy stacks
        assert "failed" not in result.output
        assert "in progress" not in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_shows_in_progress_summary(
        self, mock_discovery_class: Mock, runner: CliRunner
    ) -> None:
        """Test list command shows in-progress summary."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="updating",
                user_name="updating",
                region="us-east-1",
                stack_status="UPDATE_IN_PROGRESS",
                creation_time="2024-01-15T10:30:00Z",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "UPDATE_IN_PROGRESS" in result.output
        assert "1 in progress" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_shows_failed_summary(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command shows failed summary."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="failed",
                user_name="failed",
                region="us-east-1",
                stack_status="CREATE_FAILED",
                creation_time="2024-01-15T10:30:00Z",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "CREATE_FAILED" in result.output
        assert "1 failed" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_shows_full_names(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command shows full names for copy/paste usability."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="very-long-name-exceeding-limit",
                user_name="very-long-name-exceeding-limit",
                region="us-east-1",
                stack_status="UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS",
                creation_time="2024-01-15T10:30:00Z",
                version="1.2.3-beta.4567890",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        # Full name shown in rich table format
        assert "very-long-name-exceeding-limit" in result.output
        # Full status shown
        assert "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_with_region(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command with --region option."""
        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=[])
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list", "--region", "eu-west-1"])

        assert result.exit_code == 0
        mock_discovery_class.assert_called_once_with(region="eu-west-1", endpoint_url=None)

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_with_endpoint_url(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command with --endpoint-url for LocalStack."""
        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=[])
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(
            cli,
            ["list", "--endpoint-url", "http://localhost:4566", "--region", "us-east-1"],
        )

        assert result.exit_code == 0
        mock_discovery_class.assert_called_once_with(
            region="us-east-1", endpoint_url="http://localhost:4566"
        )

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_handles_exception(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command handles exceptions gracefully."""
        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(side_effect=Exception("CloudFormation API error"))
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 1
        assert "Failed to list limiters" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_shows_na_for_missing_versions(
        self, mock_discovery_class: Mock, runner: CliRunner
    ) -> None:
        """Test list command shows N/A for missing version info."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="no-tags",
                user_name="no-tags",
                region="us-east-1",
                stack_status="CREATE_COMPLETE",
                creation_time="2024-01-15T10:30:00Z",
                version=None,
                lambda_version=None,
                schema_version=None,
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        # Missing versions shown as "-" for compact display
        assert "no-tags" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_formats_creation_date(
        self, mock_discovery_class: Mock, runner: CliRunner
    ) -> None:
        """Test list command formats creation date correctly."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="test",
                user_name="test",
                region="us-east-1",
                stack_status="CREATE_COMPLETE",
                creation_time="2024-01-15T10:30:00+00:00",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "2024-01-15" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_handles_invalid_creation_time(
        self, mock_discovery_class: Mock, runner: CliRunner
    ) -> None:
        """Test list command handles invalid creation time format."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="test",
                user_name="test",
                region="us-east-1",
                stack_status="CREATE_COMPLETE",
                creation_time="invalid-date-format",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "unknown" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_shows_region_in_header(
        self, mock_discovery_class: Mock, runner: CliRunner
    ) -> None:
        """Test list command shows region in header."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="test",
                user_name="test",
                region="ap-northeast-1",
                stack_status="CREATE_COMPLETE",
                creation_time="2024-01-15T10:30:00Z",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list", "--region", "ap-northeast-1"])

        assert result.exit_code == 0
        assert "ap-northeast-1" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_shows_default_region_when_not_specified(
        self, mock_discovery_class: Mock, runner: CliRunner
    ) -> None:
        """Test list command shows 'default' when region not specified."""
        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=[])
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "default" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_counts_problems(self, mock_discovery_class: Mock, runner: CliRunner) -> None:
        """Test list command counts failed and in-progress stacks."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="healthy",
                user_name="healthy",
                region="us-east-1",
                stack_status="CREATE_COMPLETE",
                creation_time="2024-01-15T10:30:00Z",
            ),
            LimiterInfo(
                stack_name="failed",
                user_name="failed",
                region="us-east-1",
                stack_status="CREATE_FAILED",
                creation_time="2024-01-15T10:30:00Z",
            ),
            LimiterInfo(
                stack_name="updating",
                user_name="updating",
                region="us-east-1",
                stack_status="UPDATE_IN_PROGRESS",
                creation_time="2024-01-15T10:30:00Z",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        assert "Total: 3 instance(s)" in result.output
        # New format shows separate counts
        assert "1 failed" in result.output
        assert "1 in progress" in result.output

    @patch("zae_limiter.infra.discovery.InfrastructureDiscovery")
    def test_list_handles_unknown_status(
        self, mock_discovery_class: Mock, runner: CliRunner
    ) -> None:
        """Test list command handles unknown status gracefully."""
        from zae_limiter.models import LimiterInfo

        mock_limiters = [
            LimiterInfo(
                stack_name="unknown",
                user_name="unknown",
                region="us-east-1",
                stack_status="IMPORT_COMPLETE",  # Not healthy, not in_progress, not failed
                creation_time="2024-01-15T10:30:00Z",
            ),
        ]

        mock_discovery = Mock()
        mock_discovery.list_limiters = AsyncMock(return_value=mock_limiters)
        mock_discovery.__aenter__ = AsyncMock(return_value=mock_discovery)
        mock_discovery.__aexit__ = AsyncMock(return_value=False)
        mock_discovery_class.return_value = mock_discovery

        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0
        # Should not show problem count for IMPORT_COMPLETE
        assert "instance(s) need attention" not in result.output


class TestResourceCommands:
    """Test resource CLI commands."""

    def test_resource_help(self, runner: CliRunner) -> None:
        """Test resource command group help."""
        result = runner.invoke(cli, ["resource", "--help"])
        assert result.exit_code == 0
        assert "Resource-level default limit configuration" in result.output

    def test_resource_set_help(self, runner: CliRunner) -> None:
        """Test resource set-defaults command help."""
        result = runner.invoke(cli, ["resource", "set-defaults", "--help"])
        assert result.exit_code == 0
        assert "Set default limits for a resource" in result.output
        assert "--limit" in result.output
        assert "RESOURCE_NAME" in result.output

    def test_resource_get_help(self, runner: CliRunner) -> None:
        """Test resource get-defaults command help."""
        result = runner.invoke(cli, ["resource", "get-defaults", "--help"])
        assert result.exit_code == 0
        assert "Get default limits for a resource" in result.output
        assert "RESOURCE_NAME" in result.output

    def test_resource_delete_help(self, runner: CliRunner) -> None:
        """Test resource delete-defaults command help."""
        result = runner.invoke(cli, ["resource", "delete-defaults", "--help"])
        assert result.exit_code == 0
        assert "Delete default limits for a resource" in result.output
        assert "--yes" in result.output

    def test_resource_list_help(self, runner: CliRunner) -> None:
        """Test resource list command help."""
        result = runner.invoke(cli, ["resource", "list", "--help"])
        assert result.exit_code == 0
        assert "List all resources with configured defaults" in result.output

    def test_resource_set_requires_resource_name(self, runner: CliRunner) -> None:
        """Test resource set-defaults requires RESOURCE_NAME argument."""
        result = runner.invoke(cli, ["resource", "set-defaults", "-l", "tpm:10000"])
        assert result.exit_code != 0
        assert "RESOURCE_NAME" in result.output

    def test_resource_set_requires_limit(self, runner: CliRunner) -> None:
        """Test resource set-defaults requires at least one --limit."""
        result = runner.invoke(cli, ["resource", "set-defaults", "gpt-4"])
        assert result.exit_code != 0
        assert "limit" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_resource_set_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource set-defaults with valid limits."""
        mock_repo = Mock()
        mock_repo.set_resource_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["resource", "set-defaults", "gpt-4", "-l", "tpm:10000", "-l", "rpm:500"]
        )

        assert result.exit_code == 0
        assert "Set 2 default(s) for resource 'gpt-4'" in result.output
        assert "tpm: 10,000/min" in result.output
        assert "rpm: 500/min" in result.output

        # Verify repository was called correctly
        mock_repo.set_resource_defaults.assert_called_once()
        call_args = mock_repo.set_resource_defaults.call_args
        assert call_args[0][0] == "gpt-4"
        limits = call_args[0][1]
        assert len(limits) == 2
        assert limits[0].name == "tpm"
        assert limits[0].capacity == 10000
        assert limits[1].name == "rpm"
        assert limits[1].capacity == 500

    def test_resource_set_invalid_limit_format(self, runner: CliRunner) -> None:
        """Test resource set-defaults with invalid limit format."""
        result = runner.invoke(cli, ["resource", "set-defaults", "gpt-4", "-l", "invalid"])

        assert result.exit_code == 1
        assert "Invalid limit format" in result.output

    def test_resource_set_invalid_limit_values(self, runner: CliRunner) -> None:
        """Test resource set-defaults with non-numeric limit values."""
        result = runner.invoke(cli, ["resource", "set-defaults", "gpt-4", "-l", "tpm:abc"])

        assert result.exit_code == 1
        assert "Invalid limit values" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_set_validation_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource set-defaults handles ValidationError."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.set_resource_defaults = AsyncMock(
            side_effect=ValidationError(
                field="resource", value="gpt-4", reason="Invalid resource name"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "set-defaults", "gpt-4", "-l", "tpm:10000"])

        assert result.exit_code == 1
        assert "Invalid resource name" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_with_limits(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource get-defaults displays limits."""
        from zae_limiter.models import Limit

        mock_limits = [
            Limit(
                name="tpm",
                capacity=10000,
                refill_amount=10000,
                refill_period_seconds=60,
            ),
            Limit(
                name="rpm",
                capacity=500,
                refill_amount=500,
                refill_period_seconds=60,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(return_value=mock_limits)
        mock_repo.get_resource_disabled = AsyncMock(return_value=None)
        mock_repo.get_resource_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

        assert result.exit_code == 0
        assert "Defaults for resource 'gpt-4'" in result.output
        assert "tpm: 10,000/min" in result.output
        assert "rpm: 500/min" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_no_limits(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource get-defaults when no limits configured.

        The disabled status is read regardless of whether limits exist (I2,
        ADR-125): disable_resource() deliberately works on a resource with no
        config item, so get-defaults must still surface that status here.
        """
        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(return_value=[])
        mock_repo.get_resource_disabled = AsyncMock(return_value=None)
        mock_repo.get_resource_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

        assert result.exit_code == 0
        assert "No defaults configured for resource 'gpt-4'" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_no_limits_shows_disabled_status(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Regression (I2): a disabled resource with no config item (the
        exact state disable_resource() produces on a resource with no prior
        defaults) must still show its Status -- the pre-fix early `return`
        on empty limits skipped the disabled read entirely, making a killed
        resource with no configured limits look unremarkable."""
        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(return_value=[])
        mock_repo.get_resource_disabled = AsyncMock(return_value=True)
        mock_repo.get_resource_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

        assert result.exit_code == 0
        assert "No defaults configured for resource 'gpt-4'" in result.output
        assert "Status: DISABLED" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_delete_with_confirmation(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test resource delete-defaults with user confirmation."""
        mock_repo = Mock()
        mock_repo.delete_resource_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "delete-defaults", "gpt-4"], input="y\n")

        assert result.exit_code == 0
        assert "Deleted defaults for resource 'gpt-4'" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_delete_cancelled(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource delete-defaults cancelled by user."""
        result = runner.invoke(cli, ["resource", "delete-defaults", "gpt-4"], input="n\n")

        assert result.exit_code == 0
        assert "Cancelled" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_delete_with_yes_flag(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource delete-defaults with --yes flag skips confirmation."""
        mock_repo = Mock()
        mock_repo.delete_resource_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "delete-defaults", "gpt-4", "--yes"])

        assert result.exit_code == 0
        assert "Deleted defaults for resource 'gpt-4'" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_list_with_resources(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource list displays resources."""
        mock_repo = Mock()
        mock_repo.list_resources_with_defaults = AsyncMock(
            return_value=["claude-3", "gpt-4", "llama-70b"]
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "list"])

        assert result.exit_code == 0
        assert "Resources with configured defaults:" in result.output
        assert "claude-3" in result.output
        assert "gpt-4" in result.output
        assert "llama-70b" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_list_no_resources(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource list when no resources configured."""
        mock_repo = Mock()
        mock_repo.list_resources_with_defaults = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "list"])

        assert result.exit_code == 0
        assert "No resources with configured defaults" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_set_handles_exception(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource set-defaults handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.set_resource_defaults = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "set-defaults", "gpt-4", "-l", "tpm:10000"])

        assert result.exit_code == 1
        assert "Failed to set resource defaults" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_handles_exception(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource get-defaults handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(side_effect=Exception("Connection failed"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

        assert result.exit_code == 1
        assert "Failed to get resource defaults" in result.output


class TestSystemCommands:
    """Test system CLI commands."""

    def test_system_help(self, runner: CliRunner) -> None:
        """Test system command group help."""
        result = runner.invoke(cli, ["system", "--help"])
        assert result.exit_code == 0
        assert "System-level default limit configuration" in result.output

    def test_system_set_defaults_help(self, runner: CliRunner) -> None:
        """Test system set-defaults command help."""
        result = runner.invoke(cli, ["system", "set-defaults", "--help"])
        assert result.exit_code == 0
        assert "Set system-wide default limits" in result.output
        assert "--limit" in result.output

    def test_system_get_defaults_help(self, runner: CliRunner) -> None:
        """Test system get-defaults command help."""
        result = runner.invoke(cli, ["system", "get-defaults", "--help"])
        assert result.exit_code == 0
        assert "Get system-wide default limits" in result.output

    def test_system_delete_defaults_help(self, runner: CliRunner) -> None:
        """Test system delete-defaults command help."""
        result = runner.invoke(cli, ["system", "delete-defaults", "--help"])
        assert result.exit_code == 0
        assert "Delete" in result.output
        assert "--yes" in result.output

    def test_system_set_defaults_requires_limit(self, runner: CliRunner) -> None:
        """Test system set-defaults requires at least one --limit."""
        result = runner.invoke(cli, ["system", "set-defaults"])
        assert result.exit_code != 0
        assert "limit" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_system_set_defaults_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test system set-defaults with valid limits."""
        mock_repo = Mock()
        mock_repo.set_system_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            ["system", "set-defaults", "-l", "tpm:10000", "-l", "rpm:500"],
        )

        assert result.exit_code == 0
        assert "Set 2 system-wide default(s)" in result.output
        assert "tpm: 10,000/min" in result.output
        assert "rpm: 500/min" in result.output

        # Verify repository was called correctly
        mock_repo.set_system_defaults.assert_called_once()
        call_args = mock_repo.set_system_defaults.call_args
        limits = call_args[0][0]  # First positional arg is limits
        assert len(limits) == 2

    @patch("zae_limiter.repository.Repository")
    def test_system_set_defaults_with_on_unavailable(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system set-defaults with --on-unavailable option."""
        mock_repo = Mock()
        mock_repo.set_system_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            ["system", "set-defaults", "-l", "tpm:10000", "--on-unavailable", "allow"],
        )

        assert result.exit_code == 0
        assert "Set 1 system-wide default(s)" in result.output
        assert "on_unavailable: allow" in result.output

        # Verify on_unavailable was passed
        mock_repo.set_system_defaults.assert_called_once()
        call_args = mock_repo.set_system_defaults.call_args
        assert call_args.kwargs.get("on_unavailable") == "allow"

    def test_system_set_defaults_invalid_limit_format(self, runner: CliRunner) -> None:
        """Test system set-defaults with invalid limit format."""
        result = runner.invoke(cli, ["system", "set-defaults", "-l", "invalid"])

        assert result.exit_code == 1
        assert "Invalid limit format" in result.output

    def test_system_set_defaults_invalid_limit_values(self, runner: CliRunner) -> None:
        """Test system set-defaults with non-numeric limit values."""
        result = runner.invoke(cli, ["system", "set-defaults", "-l", "tpm:abc"])

        assert result.exit_code == 1
        assert "Invalid limit values" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_set_defaults_validation_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system set-defaults handles ValidationError."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.set_system_defaults = AsyncMock(
            side_effect=ValidationError(field="limits", value="[]", reason="At least one limit")
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["system", "set-defaults", "-l", "tpm:10000"])

        assert result.exit_code == 1
        assert "At least one limit" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_get_defaults_with_limits(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system get-defaults displays limits."""
        from zae_limiter.models import Limit

        mock_limits = [
            Limit(
                name="tpm",
                capacity=10000,
                refill_amount=10000,
                refill_period_seconds=60,
            ),
            Limit(
                name="rpm",
                capacity=500,
                refill_amount=500,
                refill_period_seconds=60,
            ),
        ]

        mock_repo = Mock()
        # get_system_defaults returns (limits, on_unavailable)
        mock_repo.get_system_defaults = AsyncMock(return_value=(mock_limits, "allow"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["system", "get-defaults"])

        assert result.exit_code == 0
        assert "System-wide defaults" in result.output
        assert "tpm: 10,000/min" in result.output
        assert "rpm: 500/min" in result.output
        assert "on_unavailable: allow" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_get_defaults_no_limits(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test system get-defaults when no limits configured."""
        mock_repo = Mock()
        # get_system_defaults returns (limits, on_unavailable)
        mock_repo.get_system_defaults = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["system", "get-defaults"])

        assert result.exit_code == 0
        assert "No system defaults configured" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_delete_defaults_with_confirmation(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system delete-defaults with user confirmation."""
        mock_repo = Mock()
        mock_repo.delete_system_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["system", "delete-defaults"], input="y\n")

        assert result.exit_code == 0
        assert "Deleted all system-wide defaults" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_delete_defaults_cancelled(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system delete-defaults cancelled by user."""
        result = runner.invoke(cli, ["system", "delete-defaults"], input="n\n")

        assert result.exit_code == 0
        assert "Cancelled" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_delete_defaults_with_yes_flag(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system delete-defaults with --yes flag skips confirmation."""
        mock_repo = Mock()
        mock_repo.delete_system_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["system", "delete-defaults", "--yes"])

        assert result.exit_code == 0
        assert "Deleted all system-wide defaults" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_get_defaults_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system get-defaults handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.get_system_defaults = AsyncMock(side_effect=Exception("Connection failed"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["system", "get-defaults"])

        assert result.exit_code == 1
        assert "Failed to get system defaults" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_set_defaults_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system set-defaults handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.set_system_defaults = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["system", "set-defaults", "-l", "tpm:10000"])

        assert result.exit_code == 1
        assert "Failed to set system defaults" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_delete_defaults_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system delete-defaults handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.delete_system_defaults = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["system", "delete-defaults", "--yes"])

        assert result.exit_code == 1
        assert "Failed to delete system defaults" in result.output


class TestLimitParsing:
    """Test limit parsing and formatting helpers."""

    def test_parse_limit_name_and_capacity(self) -> None:
        """Test parsing limit with name:capacity format."""
        from zae_limiter.cli import _parse_limit

        limit = _parse_limit("tpm:10000")

        assert limit.name == "tpm"
        assert limit.capacity == 10000
        assert limit.refill_amount == 10000
        assert limit.refill_period_seconds == 60

    def test_parse_limit_invalid_format(self) -> None:
        """Test parsing limit with invalid format raises error."""
        import click

        from zae_limiter.cli import _parse_limit

        with pytest.raises(click.BadParameter) as exc_info:
            _parse_limit("invalid")

        assert "Invalid limit format" in str(exc_info.value)

    def test_parse_limit_invalid_capacity(self) -> None:
        """Test parsing limit with non-numeric capacity raises error."""
        import click

        from zae_limiter.cli import _parse_limit

        with pytest.raises(click.BadParameter) as exc_info:
            _parse_limit("tpm:abc")

        assert "Invalid limit values" in str(exc_info.value)

    def test_format_limit(self) -> None:
        """Test formatting a limit for display."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit(
            name="tpm",
            capacity=10000,
            refill_amount=10000,
            refill_period_seconds=60,
        )

        formatted = _format_limit(limit)

        assert formatted == "tpm: 10,000/min"

    def test_format_limit_large_numbers(self) -> None:
        """Test formatting a limit with large numbers includes commas."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit(
            name="tpm",
            capacity=1000000,
            refill_amount=1000000,
            refill_period_seconds=60,
        )

        formatted = _format_limit(limit)

        assert formatted == "tpm: 1,000,000/min"

    def test_parse_limit_with_burst(self) -> None:
        """Test parsing limit with name:rate:burst format."""
        from zae_limiter.cli import _parse_limit

        limit = _parse_limit("tpm:10000:15000")

        assert limit.name == "tpm"
        assert limit.capacity == 15000
        assert limit.refill_amount == 10000
        assert limit.refill_period_seconds == 60

    def test_format_limit_with_burst(self) -> None:
        """Test formatting a limit with burst (capacity != refill_amount)."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit(
            name="tpm",
            capacity=15000,
            refill_amount=10000,
            refill_period_seconds=60,
        )

        formatted = _format_limit(limit)

        assert formatted == "tpm: 10,000/min (burst: 15,000)"

    # --- Period parsing tests ---

    def test_parse_limit_per_second(self) -> None:
        """Test parsing limit with /sec period."""
        from zae_limiter.cli import _parse_limit

        limit = _parse_limit("rps:50/sec")

        assert limit.name == "rps"
        assert limit.capacity == 50
        assert limit.refill_amount == 50
        assert limit.refill_period_seconds == 1

    def test_parse_limit_per_hour(self) -> None:
        """Test parsing limit with /hour period."""
        from zae_limiter.cli import _parse_limit

        limit = _parse_limit("tph:100000/hour")

        assert limit.name == "tph"
        assert limit.capacity == 100000
        assert limit.refill_amount == 100000
        assert limit.refill_period_seconds == 3600

    def test_parse_limit_per_day(self) -> None:
        """Test parsing limit with /day period."""
        from zae_limiter.cli import _parse_limit

        limit = _parse_limit("rpd:1000000/day")

        assert limit.name == "rpd"
        assert limit.capacity == 1000000
        assert limit.refill_amount == 1000000
        assert limit.refill_period_seconds == 86400

    def test_parse_limit_explicit_per_minute(self) -> None:
        """Test parsing limit with explicit /min period matches default."""
        from zae_limiter.cli import _parse_limit

        limit = _parse_limit("tpm:10000/min")

        assert limit.name == "tpm"
        assert limit.capacity == 10000
        assert limit.refill_amount == 10000
        assert limit.refill_period_seconds == 60

    def test_parse_limit_per_hour_with_burst(self) -> None:
        """Test parsing limit with /hour period and burst."""
        from zae_limiter.cli import _parse_limit

        limit = _parse_limit("tph:100000/hour:150000")

        assert limit.name == "tph"
        assert limit.capacity == 150000
        assert limit.refill_amount == 100000
        assert limit.refill_period_seconds == 3600

    def test_parse_limit_multiplied_period(self) -> None:
        """Test parsing limit with multiplied period like /5min."""
        from zae_limiter.cli import _parse_limit

        limit = _parse_limit("rpm:100/5min")

        assert limit.name == "rpm"
        assert limit.capacity == 100
        assert limit.refill_amount == 100
        assert limit.refill_period_seconds == 300

    def test_parse_limit_invalid_period(self) -> None:
        """Test parsing limit with invalid period raises error."""
        import click

        from zae_limiter.cli import _parse_limit

        with pytest.raises(click.BadParameter) as exc_info:
            _parse_limit("rpm:100/week")

        assert "Invalid period" in str(exc_info.value)

    # --- Period formatting tests ---

    def test_format_limit_per_second(self) -> None:
        """Test formatting a per-second limit."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit(name="rps", capacity=50, refill_amount=50, refill_period_seconds=1)
        assert _format_limit(limit) == "rps: 50/sec"

    def test_format_limit_per_hour(self) -> None:
        """Test formatting a per-hour limit."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit(name="tph", capacity=100000, refill_amount=100000, refill_period_seconds=3600)
        assert _format_limit(limit) == "tph: 100,000/hour"

    def test_format_limit_per_day(self) -> None:
        """Test formatting a per-day limit."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit(
            name="rpd", capacity=1000000, refill_amount=1000000, refill_period_seconds=86400
        )
        assert _format_limit(limit) == "rpd: 1,000,000/day"

    def test_format_limit_multiplied_period(self) -> None:
        """Test formatting a limit with non-standard period like 5min."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit(name="rpm", capacity=100, refill_amount=100, refill_period_seconds=300)
        assert _format_limit(limit) == "rpm: 100/5min"

    # --- Quota formatting tests (issue #539) ---

    def test_format_limit_quota(self) -> None:
        """A quota names its allowance and its reset, never a rate."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit.quota("rpd", 10_000, cron="0 0 * * *", tz="America/New_York")

        assert _format_limit(limit) == 'rpd: 10,000 quota (resets "0 0 * * *" America/New_York)'

    def test_format_limit_quota_omits_rate_and_burst(self) -> None:
        """None of ADR-137's internal encoding leaks into the line."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        formatted = _format_limit(Limit.quota("rpd", 10_000, cron="0 0 * * *"))

        # `refill_amount=0` is how "does not drip" is stored, not a fact to print,
        # and `_QUOTA_REFILL_PERIOD_SECONDS = 1` is an inert placeholder.
        assert "0/sec" not in formatted
        assert "/sec" not in formatted
        assert "burst" not in formatted
        assert formatted == 'rpd: 10,000 quota (resets "0 0 * * *" UTC)'

    def test_format_limit_quotas_with_different_resets_are_distinguishable(self) -> None:
        """Two quotas of the same size must not render identically."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        daily = _format_limit(Limit.quota("rpd", 10_000, cron="0 0 * * *"))
        monthly = _format_limit(Limit.quota("rpd", 10_000, cron="0 0 1 * *"))

        assert daily == 'rpd: 10,000 quota (resets "0 0 * * *" UTC)'
        assert monthly == 'rpd: 10,000 quota (resets "0 0 1 * *" UTC)'
        assert daily != monthly

    # --- Duration-window quota formatting (ADR-139, #629) ---

    def test_format_limit_renders_a_duration_window(self) -> None:
        """Saying "after first use" stops it being read as "every 5h on the clock"."""
        from datetime import timedelta

        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit.quota("session", 10_000, reset_after=timedelta(hours=5))
        assert _format_limit(limit) == "session: 10,000 quota (resets 5h after first use)"

    def test_format_limit_still_renders_a_cron_quota(self) -> None:
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        formatted = _format_limit(Limit.quota("rpd", 10_000, cron="0 0 * * *"))
        assert "resets" in formatted
        assert "after first use" not in formatted

    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (5 * 3600, "5h"),
            (30 * 60, "30m"),
            (90, "1m30s"),
            (45, "45s"),
            (86400, "1d"),
            (5 * 3600 + 30 * 60, "5h30m"),
            (86400 + 1, "1d1s"),
            (0, "0s"),
        ],
    )
    def test_format_duration(self, seconds: int, expected: str) -> None:
        """Largest unit first, zero components omitted, never ``0s`` for non-zero."""
        from datetime import timedelta

        from zae_limiter.cli import _format_duration

        assert _format_duration(timedelta(seconds=seconds)) == expected

    def test_format_limit_quota_renders_weekday_as_names(self) -> None:
        """Canonical cron at the user-facing boundary: ``1-5`` comes back ``MON-FRI``."""
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit.quota("rpd", 500, cron="0 0 * * 1-5", tz="Europe/Berlin")

        assert _format_limit(limit) == 'rpd: 500 quota (resets "0 0 * * MON-FRI" Europe/Berlin)'

    def test_format_limit_zero_rate_without_reset_is_not_a_quota(self) -> None:
        """The branch is structural (``is_quota``), not ``refill_amount == 0``.

        A per-shard share that floors to zero also has no rate but carries no
        ``reset_schedule``, and must not be advertised as a quota.
        """
        from zae_limiter.cli import _format_limit
        from zae_limiter.models import Limit

        limit = Limit.per_minute("rpm", 1000)
        object.__setattr__(limit, "refill_amount", 0)

        assert "quota" not in _format_limit(limit)

    def test_parse_limit_zero_rate_is_a_usage_error(self) -> None:
        """ADR-137's cross-field guard stays inside Click's error boundary.

        ``-l rpd:0:10000`` is exactly what an operator reading the old
        ``rpd: 0/sec (burst: 10,000)`` would type back; it must not traceback.
        """
        import click

        from zae_limiter.cli import _parse_limit

        with pytest.raises(click.BadParameter) as exc_info:
            _parse_limit("rpd:0:10000")

        assert "rpd:0:10000" in str(exc_info.value)
        assert "Limit.quota" in str(exc_info.value)

    def test_system_set_defaults_zero_rate_exits_cleanly(self, runner: CliRunner) -> None:
        """The same input through a real command fails like any other bad ``-l``."""
        result = runner.invoke(cli, ["system", "set-defaults", "-l", "rpd:0:10000"])

        assert result.exit_code == 1
        assert "Traceback" not in result.output
        assert "Limit.quota" in result.output

    # --- CLI invocation with period ---

    @patch("zae_limiter.repository.Repository")
    def test_resource_set_with_mixed_periods(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test resource set-defaults with limits using different periods."""
        mock_repo = Mock()
        mock_repo.set_resource_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            ["resource", "set-defaults", "gpt-4", "-l", "rpm:1000/min", "-l", "tph:50000/hour"],
        )

        assert result.exit_code == 0
        assert "Set 2 default(s) for resource 'gpt-4'" in result.output
        assert "rpm: 1,000/min" in result.output
        assert "tph: 50,000/hour" in result.output
        limits = mock_repo.set_resource_defaults.call_args[0][1]
        assert limits[0].refill_period_seconds == 60
        assert limits[1].refill_period_seconds == 3600

    @patch("zae_limiter.repository.Repository")
    def test_system_set_with_per_hour_limits(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system set-defaults with per-hour limits."""
        mock_repo = Mock()
        mock_repo.set_system_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            ["system", "set-defaults", "-l", "tph:100000/hour"],
        )

        assert result.exit_code == 0
        assert "tph: 100,000/hour" in result.output
        limits = mock_repo.set_system_defaults.call_args[0][0]
        assert limits[0].refill_period_seconds == 3600

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_with_per_day_limit(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity set-limits with per-day limit."""
        mock_repo = Mock()
        mock_repo.set_limits = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            ["entity", "set-limits", "user-123", "-r", "gpt-4", "-l", "rpd:10000/day"],
        )

        assert result.exit_code == 0
        assert "rpd: 10,000/day" in result.output
        limits = mock_repo.set_limits.call_args[0][1]
        assert limits[0].refill_period_seconds == 86400


class TestResourceCommandsEdgeCases:
    """Test edge cases for resource CLI commands."""

    @patch("zae_limiter.repository.Repository")
    def test_resource_set_with_custom_name(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource set-defaults with custom --name option."""
        mock_repo = Mock()
        mock_repo.set_resource_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["resource", "set-defaults", "gpt-4", "-n", "my-limiter", "-l", "tpm:10000"]
        )

        assert result.exit_code == 0
        # Verify Repository.open was called with the custom name
        mock_repo_class.open.assert_called_once()
        call_args = mock_repo_class.open.call_args
        assert call_args[1]["stack"] == "my-limiter"

    @patch("zae_limiter.repository.Repository")
    def test_resource_set_with_region(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource set-defaults with --region option."""
        mock_repo = Mock()
        mock_repo.set_resource_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            ["resource", "set-defaults", "gpt-4", "--region", "eu-west-1", "-l", "tpm:10000"],
        )

        assert result.exit_code == 0
        mock_repo_class.open.assert_called_once()
        call_args = mock_repo_class.open.call_args
        assert call_args[1]["region"] == "eu-west-1"

    @patch("zae_limiter.repository.Repository")
    def test_resource_set_with_endpoint_url(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource set-defaults with --endpoint-url option."""
        mock_repo = Mock()
        mock_repo.set_resource_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            [
                "resource",
                "set-defaults",
                "gpt-4",
                "--endpoint-url",
                "http://localhost:4566",
                "-l",
                "tpm:10000",
            ],
        )

        assert result.exit_code == 0
        mock_repo_class.open.assert_called_once()
        call_args = mock_repo_class.open.call_args
        assert call_args[1]["endpoint_url"] == "http://localhost:4566"

    @patch("zae_limiter.repository.Repository")
    def test_resource_delete_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test resource delete-defaults handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.delete_resource_defaults = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "delete-defaults", "gpt-4", "--yes"])

        assert result.exit_code == 1
        assert "Failed to delete resource defaults" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_list_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test resource list handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.list_resources_with_defaults = AsyncMock(side_effect=Exception("Scan failed"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "list"])

        assert result.exit_code == 1
        assert "Failed to list resources" in result.output

    def test_resource_set_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test resource set-defaults handles ValidationError during Repository init."""
        from zae_limiter.exceptions import ValidationError

        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError(
                    field="name", value="invalid", reason="Invalid name format"
                )
            )

            result = runner.invoke(cli, ["resource", "set-defaults", "gpt-4", "-l", "tpm:10000"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    def test_resource_get_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test resource get-defaults handles ValidationError during Repository init."""
        from zae_limiter.exceptions import ValidationError

        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            mock_repo_class.side_effect = ValidationError(
                field="name", value="invalid", reason="Invalid name format"
            )

            result = runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    def test_resource_delete_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test resource delete-defaults handles ValidationError during Repository init."""
        from zae_limiter.exceptions import ValidationError

        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError(
                    field="name", value="invalid", reason="Invalid name format"
                )
            )

            result = runner.invoke(cli, ["resource", "delete-defaults", "gpt-4", "--yes"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    def test_resource_list_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test resource list handles ValidationError during Repository init."""
        from zae_limiter.exceptions import ValidationError

        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            mock_repo_class.side_effect = ValidationError(
                field="name", value="invalid", reason="Invalid name format"
            )

            result = runner.invoke(cli, ["resource", "list"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output


class TestSystemCommandsEdgeCases:
    """Test edge cases for system CLI commands."""

    @patch("zae_limiter.repository.Repository")
    def test_system_set_defaults_with_custom_name(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system set-defaults with custom --name option."""
        mock_repo = Mock()
        mock_repo.set_system_defaults = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            ["system", "set-defaults", "-n", "my-limiter", "-l", "tpm:10000"],
        )

        assert result.exit_code == 0
        mock_repo_class.open.assert_called_once()
        call_args = mock_repo_class.open.call_args
        assert call_args[1]["stack"] == "my-limiter"

    def test_system_set_defaults_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test system set-defaults handles ValidationError during Repository init."""
        from zae_limiter.exceptions import ValidationError

        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError(
                    field="name", value="invalid", reason="Invalid name format"
                )
            )

            result = runner.invoke(cli, ["system", "set-defaults", "-l", "tpm:10000"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    def test_system_get_defaults_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test system get-defaults handles ValidationError during Repository init."""
        from zae_limiter.exceptions import ValidationError

        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            mock_repo_class.side_effect = ValidationError(
                field="name", value="invalid", reason="Invalid name format"
            )

            result = runner.invoke(cli, ["system", "get-defaults"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    def test_system_delete_defaults_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test system delete-defaults handles ValidationError during Repository init."""
        from zae_limiter.exceptions import ValidationError

        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError(
                    field="name", value="invalid", reason="Invalid name format"
                )
            )

            result = runner.invoke(cli, ["system", "delete-defaults", "--yes"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_get_defaults_validation_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system get-defaults handles ValidationError from repository."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.get_system_defaults = AsyncMock(
            side_effect=ValidationError(field="limits", value="invalid", reason="Invalid limits")
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["system", "get-defaults"])

        assert result.exit_code == 1
        assert "Invalid limits" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_delete_defaults_validation_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system delete-defaults handles ValidationError from repository."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.delete_system_defaults = AsyncMock(
            side_effect=ValidationError(field="limits", value="invalid", reason="Invalid limits")
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["system", "delete-defaults", "--yes"])

        assert result.exit_code == 1
        assert "Invalid limits" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_validation_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource get-defaults handles ValidationError from repository."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(
            side_effect=ValidationError(
                field="resource", value="invalid", reason="Invalid resource name"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "invalid!resource"])

        assert result.exit_code == 1
        assert "Invalid resource name" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_delete_validation_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test resource delete-defaults handles ValidationError from repository."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.delete_resource_defaults = AsyncMock(
            side_effect=ValidationError(
                field="resource", value="invalid", reason="Invalid resource name"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "delete-defaults", "gpt-4", "--yes"])

        assert result.exit_code == 1
        assert "Invalid resource name" in result.output


class TestEntityCommands:
    """Test entity CLI commands."""

    def test_entity_help(self, runner: CliRunner) -> None:
        """Test entity command group help."""
        result = runner.invoke(cli, ["entity", "--help"])
        assert result.exit_code == 0
        assert "Entity-level limit configuration" in result.output

    def test_entity_set_limits_help(self, runner: CliRunner) -> None:
        """Test entity set-limits command help."""
        result = runner.invoke(cli, ["entity", "set-limits", "--help"])
        assert result.exit_code == 0
        assert "Set limits for a specific entity and resource" in result.output
        assert "--limit" in result.output
        assert "--resource" in result.output
        assert "ENTITY_ID" in result.output

    def test_entity_get_limits_help(self, runner: CliRunner) -> None:
        """Test entity get-limits command help."""
        result = runner.invoke(cli, ["entity", "get-limits", "--help"])
        assert result.exit_code == 0
        assert "Get limits for a specific entity and resource" in result.output
        assert "--resource" in result.output
        assert "ENTITY_ID" in result.output

    def test_entity_delete_limits_help(self, runner: CliRunner) -> None:
        """Test entity delete-limits command help."""
        result = runner.invoke(cli, ["entity", "delete-limits", "--help"])
        assert result.exit_code == 0
        assert "Delete limits for a specific entity and resource" in result.output
        assert "--yes" in result.output
        assert "--resource" in result.output

    def test_entity_set_limits_requires_entity_id(self, runner: CliRunner) -> None:
        """Test entity set-limits requires ENTITY_ID argument."""
        result = runner.invoke(cli, ["entity", "set-limits", "-r", "gpt-4", "-l", "tpm:10000"])
        assert result.exit_code != 0
        assert "ENTITY_ID" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_limits_defaults_resource_to_default(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity set-limits defaults --resource to _default_ (ADR-118)."""
        mock_repo = Mock()
        mock_repo.set_limits = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "set-limits", "user-123", "-l", "tpm:10000"])
        assert result.exit_code == 0
        assert "_default_" in result.output
        # Verify set_limits called with resource="_default_"
        mock_repo.set_limits.assert_called_once()
        call_args = mock_repo.set_limits.call_args
        assert call_args.kwargs.get("resource") == "_default_"

    def test_entity_set_limits_requires_limit(self, runner: CliRunner) -> None:
        """Test entity set-limits requires at least one --limit."""
        result = runner.invoke(cli, ["entity", "set-limits", "user-123", "-r", "gpt-4"])
        assert result.exit_code != 0
        assert "limit" in result.output.lower()

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_limits_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity set-limits with valid limits."""
        mock_repo = Mock()
        mock_repo.set_limits = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            [
                "entity",
                "set-limits",
                "user-123",
                "-r",
                "gpt-4",
                "-l",
                "tpm:10000",
                "-l",
                "rpm:500",
            ],
        )

        assert result.exit_code == 0
        assert "Set 2 limit(s) for entity 'user-123'" in result.output
        assert "gpt-4" in result.output
        assert "tpm: 10,000/min" in result.output
        assert "rpm: 500/min" in result.output

        # Verify repository was called correctly
        mock_repo.set_limits.assert_called_once()
        call_args = mock_repo.set_limits.call_args
        assert call_args[0][0] == "user-123"
        limits = call_args[0][1]
        assert len(limits) == 2
        assert limits[0].name == "tpm"
        assert limits[0].capacity == 10000
        assert limits[1].name == "rpm"
        assert limits[1].capacity == 500
        assert call_args[1]["resource"] == "gpt-4"

    def test_entity_set_limits_invalid_limit_format(self, runner: CliRunner) -> None:
        """Test entity set-limits with invalid limit format."""
        result = runner.invoke(
            cli, ["entity", "set-limits", "user-123", "-r", "gpt-4", "-l", "invalid"]
        )

        assert result.exit_code == 1
        assert "Invalid limit format" in result.output

    def test_entity_set_limits_invalid_limit_values(self, runner: CliRunner) -> None:
        """Test entity set-limits with non-numeric limit values."""
        result = runner.invoke(
            cli, ["entity", "set-limits", "user-123", "-r", "gpt-4", "-l", "tpm:abc"]
        )

        assert result.exit_code == 1
        assert "Invalid limit values" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_limits_validation_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity set-limits handles ValidationError."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.set_limits = AsyncMock(
            side_effect=ValidationError(
                field="entity_id", value="user-123", reason="Invalid entity ID"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["entity", "set-limits", "user-123", "-r", "gpt-4", "-l", "tpm:10000"]
        )

        assert result.exit_code == 1
        assert "Invalid entity ID" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_limits_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity set-limits handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.set_limits = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["entity", "set-limits", "user-123", "-r", "gpt-4", "-l", "tpm:10000"]
        )

        assert result.exit_code == 1
        assert "Failed to set entity limits" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_get_limits_with_limits(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity get-limits displays limits."""
        from zae_limiter.models import Limit

        mock_limits = [
            Limit(
                name="tpm",
                capacity=10000,
                refill_amount=10000,
                refill_period_seconds=60,
            ),
            Limit(
                name="rpm",
                capacity=500,
                refill_amount=500,
                refill_period_seconds=60,
            ),
        ]

        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(return_value=mock_limits)
        mock_repo.get_entity_disabled = AsyncMock(return_value=None)
        mock_repo.get_entity_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

        assert result.exit_code == 0
        assert "Limits for entity 'user-123'" in result.output
        assert "gpt-4" in result.output
        assert "tpm: 10,000/min" in result.output
        assert "rpm: 500/min" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_get_limits_no_limits(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity get-limits when no limits configured.

        The disabled status is read regardless of whether limits exist (I2,
        ADR-125): disable_entity() deliberately works on an entity with no
        config item, so get-limits must still surface that status here.
        """
        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(return_value=[])
        mock_repo.get_entity_disabled = AsyncMock(return_value=None)
        mock_repo.get_entity_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

        assert result.exit_code == 0
        assert "No limits configured for entity 'user-123'" in result.output
        assert "gpt-4" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_get_limits_no_limits_shows_disabled_status(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Regression (I2): a disabled entity with no config item (the exact
        state disable_entity() produces on an entity with no prior limits)
        must still show its Status -- the pre-fix early `return` on empty
        limits skipped the disabled read entirely, making a killed entity
        with no configured limits look unremarkable."""
        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(return_value=[])
        mock_repo.get_entity_disabled = AsyncMock(return_value=True)
        mock_repo.get_entity_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

        assert result.exit_code == 0
        assert "No limits configured for entity 'user-123'" in result.output
        assert "Status: DISABLED" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_get_limits_validation_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity get-limits handles ValidationError."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(
            side_effect=ValidationError(
                field="entity_id", value="user-123", reason="Invalid entity ID"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

        assert result.exit_code == 1
        assert "Invalid entity ID" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_get_limits_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity get-limits handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(side_effect=Exception("Connection failed"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

        assert result.exit_code == 1
        assert "Failed to get entity limits" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_delete_limits_with_confirmation(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity delete-limits with user confirmation."""
        mock_repo = Mock()
        mock_repo.delete_limits = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["entity", "delete-limits", "user-123", "-r", "gpt-4"], input="y\n"
        )

        assert result.exit_code == 0
        assert "Deleted limits for entity 'user-123'" in result.output
        assert "gpt-4" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_delete_limits_cancelled(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity delete-limits cancelled by user."""
        result = runner.invoke(
            cli, ["entity", "delete-limits", "user-123", "-r", "gpt-4"], input="n\n"
        )

        assert result.exit_code == 0
        assert "Cancelled" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_delete_limits_with_yes_flag(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity delete-limits with --yes flag skips confirmation."""
        mock_repo = Mock()
        mock_repo.delete_limits = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "delete-limits", "user-123", "-r", "gpt-4", "--yes"])

        assert result.exit_code == 0
        assert "Deleted limits for entity 'user-123'" in result.output
        assert "gpt-4" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_delete_limits_validation_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity delete-limits handles ValidationError."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.delete_limits = AsyncMock(
            side_effect=ValidationError(
                field="entity_id", value="user-123", reason="Invalid entity ID"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "delete-limits", "user-123", "-r", "gpt-4", "--yes"])

        assert result.exit_code == 1
        assert "Invalid entity ID" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_delete_limits_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity delete-limits handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.delete_limits = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "delete-limits", "user-123", "-r", "gpt-4", "--yes"])

        assert result.exit_code == 1
        assert "Failed to delete entity limits" in result.output


class TestEntityCommandsEdgeCases:
    """Test edge cases for entity CLI commands."""

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_limits_with_custom_name(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity set-limits with custom stack name."""
        mock_repo = Mock()
        mock_repo.set_limits = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            [
                "entity",
                "set-limits",
                "user-123",
                "-r",
                "gpt-4",
                "-l",
                "tpm:10000",
                "--name",
                "custom-stack",
            ],
        )

        assert result.exit_code == 0
        # Verify Repository was called with custom name
        mock_repo_class.open.assert_called_once_with(
            "default", stack="custom-stack", region=None, endpoint_url=None
        )

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_limits_with_region(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity set-limits with region."""
        mock_repo = Mock()
        mock_repo.set_limits = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            [
                "entity",
                "set-limits",
                "user-123",
                "-r",
                "gpt-4",
                "-l",
                "tpm:10000",
                "--region",
                "us-west-2",
            ],
        )

        assert result.exit_code == 0
        # Verify Repository was called with region
        mock_repo_class.open.assert_called_once_with(
            "default", stack="zae-limiter", region="us-west-2", endpoint_url=None
        )

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_limits_with_endpoint_url(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity set-limits with endpoint URL."""
        mock_repo = Mock()
        mock_repo.set_limits = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            [
                "entity",
                "set-limits",
                "user-123",
                "-r",
                "gpt-4",
                "-l",
                "tpm:10000",
                "--endpoint-url",
                "http://localhost:4566",
            ],
        )

        assert result.exit_code == 0
        # Verify Repository was called with endpoint_url
        mock_repo_class.open.assert_called_once_with(
            "default", stack="zae-limiter", region=None, endpoint_url="http://localhost:4566"
        )

    def test_entity_set_limits_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test entity set-limits handles ValidationError during Repository init."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError(
                    field="name", value="invalid_name", reason="Invalid name format"
                )
            )

            result = runner.invoke(
                cli, ["entity", "set-limits", "user-123", "-r", "gpt-4", "-l", "tpm:10000"]
            )

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    def test_entity_get_limits_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test entity get-limits handles ValidationError during Repository init."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.side_effect = ValidationError(
                field="name", value="invalid_name", reason="Invalid name format"
            )

            result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    def test_entity_delete_limits_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test entity delete-limits handles ValidationError during Repository init."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError(
                    field="name", value="invalid_name", reason="Invalid name format"
                )
            )

            result = runner.invoke(
                cli, ["entity", "delete-limits", "user-123", "-r", "gpt-4", "--yes"]
            )

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    # ---- entity create tests ----

    def test_entity_create_help(self, runner: CliRunner) -> None:
        """Test entity create command help."""
        result = runner.invoke(cli, ["entity", "create", "--help"])
        assert result.exit_code == 0
        assert "Create a new entity" in result.output
        assert "--cascade" in result.output
        assert "--parent" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_create_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity create with minimal args."""
        from zae_limiter.models import Entity

        mock_repo = Mock()
        mock_repo.create_entity = AsyncMock(
            return_value=Entity(id="user-123", name="user-123", cascade=False)
        )
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "create", "user-123"])

        assert result.exit_code == 0
        assert "Created entity 'user-123'" in result.output
        assert "Cascade: False" in result.output
        mock_repo.create_entity.assert_called_once_with(
            entity_id="user-123", name=None, parent_id=None, cascade=False
        )

    @patch("zae_limiter.repository.Repository")
    def test_entity_create_with_cascade(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity create with --cascade flag."""
        from zae_limiter.models import Entity

        mock_repo = Mock()
        mock_repo.create_entity = AsyncMock(
            return_value=Entity(id="key-1", name="key-1", parent_id="proj-1", cascade=True)
        )
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["entity", "create", "key-1", "--parent", "proj-1", "--cascade"]
        )

        assert result.exit_code == 0
        assert "Created entity 'key-1'" in result.output
        assert "Parent:  proj-1" in result.output
        assert "Cascade: True" in result.output
        mock_repo.create_entity.assert_called_once_with(
            entity_id="key-1", name=None, parent_id="proj-1", cascade=True
        )

    @patch("zae_limiter.repository.Repository")
    def test_entity_create_with_display_name(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity create with --display-name."""
        from zae_limiter.models import Entity

        mock_repo = Mock()
        mock_repo.create_entity = AsyncMock(
            return_value=Entity(id="proj-1", name="ACME Project", cascade=False)
        )
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["entity", "create", "proj-1", "--display-name", "ACME Project"]
        )

        assert result.exit_code == 0
        assert "Created entity 'proj-1'" in result.output
        assert "Name:    ACME Project" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_create_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity create handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.create_entity = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "create", "user-123"])

        assert result.exit_code == 1
        assert "DynamoDB error" in result.output

    def test_entity_create_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test entity create handles ValidationError during Repository init."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError(
                    field="name", value="invalid", reason="Invalid name format"
                )
            )

            result = runner.invoke(cli, ["entity", "create", "user-123"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    # ---- entity show tests ----

    def test_entity_show_help(self, runner: CliRunner) -> None:
        """Test entity show command help."""
        result = runner.invoke(cli, ["entity", "show", "--help"])
        assert result.exit_code == 0
        assert "Show details for an entity" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_show_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity show displays entity details."""
        from zae_limiter.models import Entity

        mock_repo = Mock()
        mock_repo.get_entity = AsyncMock(
            return_value=Entity(
                id="key-1",
                name="API Key 1",
                parent_id="proj-1",
                cascade=True,
                created_at="2026-01-25T00:00:00Z",
                metadata={"tier": "premium"},
            )
        )
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "show", "key-1"])

        assert result.exit_code == 0
        assert "Entity: key-1" in result.output
        assert "Name:       API Key 1" in result.output
        assert "Parent:     proj-1" in result.output
        assert "Cascade:    True" in result.output
        assert "Created:    2026-01-25T00:00:00Z" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_show_not_found(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity show when entity doesn't exist."""
        mock_repo = Mock()
        mock_repo.get_entity = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "show", "missing-entity"])

        assert result.exit_code == 1
        assert "Entity 'missing-entity' not found" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_show_handles_exception(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity show handles unexpected exceptions."""
        mock_repo = Mock()
        mock_repo.get_entity = AsyncMock(side_effect=Exception("Connection failed"))
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "show", "user-123"])

        assert result.exit_code == 1
        assert "Connection failed" in result.output

    def test_entity_show_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test entity show handles ValidationError during Repository init."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.side_effect = ValidationError(
                field="name", value="invalid", reason="Invalid name format"
            )

            result = runner.invoke(cli, ["entity", "show", "user-123"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output


class TestEntityListCommand:
    """Test entity list command (GSI3 sparse index queries)."""

    def test_entity_list_help(self, runner: CliRunner) -> None:
        """Test entity list command help."""
        result = runner.invoke(cli, ["entity", "list", "--help"])
        assert result.exit_code == 0
        assert "--with-custom-limits" in result.output
        assert "List entities with custom limit configurations" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_list_with_custom_limits(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity list --with-custom-limits returns entities."""
        mock_repo = Mock()
        mock_repo.list_entities_with_custom_limits = AsyncMock(
            return_value=(["entity-1", "entity-2"], None)
        )
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "list", "--with-custom-limits", "gpt-4"])

        assert result.exit_code == 0
        assert "entity-1" in result.output
        assert "entity-2" in result.output
        mock_repo.list_entities_with_custom_limits.assert_called()

    @patch("zae_limiter.repository.Repository")
    def test_entity_list_with_limit_option(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity list --with-custom-limits with --limit option."""
        mock_repo = Mock()
        mock_repo.list_entities_with_custom_limits = AsyncMock(return_value=(["entity-1"], None))
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(
            cli, ["entity", "list", "--with-custom-limits", "gpt-4", "--limit", "1"]
        )

        assert result.exit_code == 0
        assert "entity-1" in result.output
        # Verify limit parameter was passed
        call_args = mock_repo.list_entities_with_custom_limits.call_args
        assert call_args[1].get("limit") == 1 or call_args[0][1] == 1

    @patch("zae_limiter.repository.Repository")
    def test_entity_list_no_results(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity list --with-custom-limits with no results."""
        mock_repo = Mock()
        mock_repo.list_entities_with_custom_limits = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "list", "--with-custom-limits", "gpt-4"])

        assert result.exit_code == 0
        # Output should be empty or minimal

    @patch("zae_limiter.repository.Repository")
    def test_entity_list_handles_exception(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity list handles exceptions gracefully."""
        mock_repo = Mock()
        mock_repo.list_entities_with_custom_limits = AsyncMock(
            side_effect=Exception("Connection failed")
        )
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "list", "--with-custom-limits", "gpt-4"])

        assert result.exit_code == 1
        assert "Connection failed" in result.output

    def test_entity_list_requires_with_custom_limits(self, runner: CliRunner) -> None:
        """Test entity list requires --with-custom-limits option."""
        result = runner.invoke(cli, ["entity", "list"])
        assert result.exit_code != 0
        assert "with-custom-limits" in result.output.lower()

    def test_entity_list_repo_init_validation_error(self, runner: CliRunner) -> None:
        """Test entity list handles ValidationError during Repository init."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.side_effect = ValidationError(
                field="name", value="invalid", reason="Invalid name format"
            )

            result = runner.invoke(cli, ["entity", "list", "--with-custom-limits", "gpt-4"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_list_query_validation_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity list handles ValidationError during query."""
        from zae_limiter.exceptions import ValidationError

        mock_repo = Mock()
        mock_repo.list_entities_with_custom_limits = AsyncMock(
            side_effect=ValidationError(
                field="resource", value="bad#name", reason="Invalid resource name"
            )
        )
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "list", "--with-custom-limits", "bad#name"])

        assert result.exit_code == 1
        assert "Invalid resource name" in result.output


class TestEntityListResourcesCommand:
    """Test entity list-resources command."""

    def test_entity_list_resources_help(self, runner: CliRunner) -> None:
        """Test entity list-resources command help."""
        result = runner.invoke(cli, ["entity", "list-resources", "--help"])
        assert result.exit_code == 0
        assert "List resources with entity-level custom limit configurations" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_list_resources_returns_results(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity list-resources returns resource names."""
        mock_repo = Mock()
        mock_repo.list_resources_with_entity_configs = AsyncMock(return_value=["claude-3", "gpt-4"])
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "list-resources", "--name", "test-limiter"])

        assert result.exit_code == 0
        assert "gpt-4" in result.output
        assert "claude-3" in result.output
        mock_repo.list_resources_with_entity_configs.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_entity_list_resources_empty(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity list-resources with no results."""
        mock_repo = Mock()
        mock_repo.list_resources_with_entity_configs = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "list-resources", "--name", "test-limiter"])

        assert result.exit_code == 0
        assert "No resources with entity-level custom limits" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_list_resources_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity list-resources handles exceptions gracefully."""
        mock_repo = Mock()
        mock_repo.list_resources_with_entity_configs = AsyncMock(
            side_effect=Exception("Connection failed")
        )
        mock_repo.close = AsyncMock()
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "list-resources", "--name", "test-limiter"])

        assert result.exit_code == 1
        assert "Connection failed" in result.output

    def test_entity_list_resources_validation_error(self, runner: CliRunner) -> None:
        """Test entity list-resources handles ValidationError during Repository init."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.side_effect = ValidationError("name", "bad_name", "Invalid name format")

            result = runner.invoke(cli, ["entity", "list-resources", "--name", "bad_name"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output


class TestNamespaceCommands:
    """Test namespace CLI commands."""

    # -----------------------------------------------------------------------
    # Help text
    # -----------------------------------------------------------------------

    def test_namespace_group_help(self, runner: CliRunner) -> None:
        """Test namespace command group help."""
        result = runner.invoke(cli, ["namespace", "--help"])
        assert result.exit_code == 0
        assert "Namespace management commands" in result.output
        assert "register" in result.output
        assert "list" in result.output
        assert "show" in result.output
        assert "delete" in result.output
        assert "recover" in result.output
        assert "orphans" in result.output
        assert "purge" in result.output

    def test_namespace_register_help(self, runner: CliRunner) -> None:
        """Test namespace register command help."""
        result = runner.invoke(cli, ["namespace", "register", "--help"])
        assert result.exit_code == 0
        assert "Register one or more namespaces" in result.output
        assert "NAMESPACES" in result.output
        assert "--name" in result.output
        assert "--region" in result.output
        assert "--endpoint-url" in result.output

    def test_namespace_list_help(self, runner: CliRunner) -> None:
        """Test namespace list command help."""
        result = runner.invoke(cli, ["namespace", "list", "--help"])
        assert result.exit_code == 0
        assert "List all active namespaces" in result.output
        assert "--name" in result.output

    def test_namespace_show_help(self, runner: CliRunner) -> None:
        """Test namespace show command help."""
        result = runner.invoke(cli, ["namespace", "show", "--help"])
        assert result.exit_code == 0
        assert "Show details for a specific namespace" in result.output
        assert "NAMESPACE_NAME" in result.output

    def test_namespace_delete_help(self, runner: CliRunner) -> None:
        """Test namespace delete command help."""
        result = runner.invoke(cli, ["namespace", "delete", "--help"])
        assert result.exit_code == 0
        assert "Soft-delete a namespace" in result.output
        assert "--yes" in result.output

    def test_namespace_recover_help(self, runner: CliRunner) -> None:
        """Test namespace recover command help."""
        result = runner.invoke(cli, ["namespace", "recover", "--help"])
        assert result.exit_code == 0
        assert "Recover a deleted namespace" in result.output
        assert "NAMESPACE_ID" in result.output

    def test_namespace_orphans_help(self, runner: CliRunner) -> None:
        """Test namespace orphans command help."""
        result = runner.invoke(cli, ["namespace", "orphans", "--help"])
        assert result.exit_code == 0
        assert "List deleted namespaces with orphaned data" in result.output

    def test_namespace_purge_help(self, runner: CliRunner) -> None:
        """Test namespace purge command help."""
        result = runner.invoke(cli, ["namespace", "purge", "--help"])
        assert result.exit_code == 0
        assert "Permanently delete all data" in result.output
        assert "--yes" in result.output

    # -----------------------------------------------------------------------
    # namespace register
    # -----------------------------------------------------------------------

    @patch("zae_limiter.repository.Repository")
    def test_namespace_register_single(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace register with a single namespace."""
        mock_repo = Mock()
        mock_repo.register_namespace = AsyncMock(return_value="aB3x_9Qw")
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "register", "tenant-alpha", "--name", "my-app"])

        assert result.exit_code == 0
        assert "Registered namespace 'tenant-alpha': aB3x_9Qw" in result.output
        mock_repo.register_namespace.assert_called_once_with("tenant-alpha")
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_register_bulk(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace register with multiple namespaces (bulk)."""
        mock_repo = Mock()
        mock_repo.register_namespaces = AsyncMock(
            return_value={"tenant-alpha": "aB3x_9Qw", "tenant-beta": "cD5y_1Rz"}
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli,
            ["namespace", "register", "tenant-alpha", "tenant-beta", "--name", "my-app"],
        )

        assert result.exit_code == 0
        assert "Registered 2 namespace(s):" in result.output
        assert "tenant-alpha: aB3x_9Qw" in result.output
        assert "tenant-beta: cD5y_1Rz" in result.output
        mock_repo.register_namespaces.assert_called_once_with(["tenant-alpha", "tenant-beta"])
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_register_reserved_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test namespace register handles ValidationError for reserved namespace."""
        mock_repo = Mock()
        mock_repo.register_namespace = AsyncMock(
            side_effect=ValidationError("namespace", "_", "reserved for system use")
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "register", "tenant-alpha"])

        assert result.exit_code == 1
        assert "reserved for system use" in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_register_general_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test namespace register handles generic Exception."""
        mock_repo = Mock()
        mock_repo.register_namespace = AsyncMock(
            side_effect=Exception("DynamoDB connection timeout")
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "register", "tenant-alpha"])

        assert result.exit_code == 1
        assert "Failed to register namespace(s)" in result.output
        assert "DynamoDB connection timeout" in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_register_validation_error(self, runner: CliRunner) -> None:
        """Test namespace register handles ValidationError from Repository.open()."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError("name", "bad_name", "Invalid name format")
            )

            result = runner.invoke(
                cli, ["namespace", "register", "tenant-alpha", "--name", "bad_name"]
            )

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    def test_namespace_register_requires_argument(self, runner: CliRunner) -> None:
        """Test namespace register requires at least one NAMESPACES argument."""
        result = runner.invoke(cli, ["namespace", "register"])
        assert result.exit_code != 0
        assert "NAMESPACES" in result.output

    # -----------------------------------------------------------------------
    # namespace list
    # -----------------------------------------------------------------------

    @patch("zae_limiter.repository.Repository")
    def test_namespace_list_with_results(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace list displays namespaces in table format."""
        mock_repo = Mock()
        mock_repo.list_namespaces = AsyncMock(
            return_value=[
                {
                    "name": "tenant-alpha",
                    "namespace_id": "aB3x_9Qw",
                    "created_at": "2025-01-15T10:30:00Z",
                },
                {
                    "name": "tenant-beta",
                    "namespace_id": "cD5y_1Rz",
                    "created_at": "2025-01-16T12:00:00Z",
                },
            ]
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "list", "--name", "my-app"])

        assert result.exit_code == 0
        assert "tenant-alpha" in result.output
        assert "aB3x_9Qw" in result.output
        assert "tenant-beta" in result.output
        assert "cD5y_1Rz" in result.output
        assert "Total: 2 namespace(s)" in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_list_empty(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace list with no registered namespaces."""
        mock_repo = Mock()
        mock_repo.list_namespaces = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "list", "--name", "my-app"])

        assert result.exit_code == 0
        assert "No namespaces registered." in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_list_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace list handles generic Exception."""
        mock_repo = Mock()
        mock_repo.list_namespaces = AsyncMock(side_effect=Exception("Connection refused"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "list"])

        assert result.exit_code == 1
        assert "Failed to list namespaces" in result.output
        assert "Connection refused" in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_list_validation_error(self, runner: CliRunner) -> None:
        """Test namespace list handles ValidationError from Repository constructor."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.side_effect = ValidationError("name", "bad_name", "Invalid name format")

            result = runner.invoke(cli, ["namespace", "list", "--name", "bad_name"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    # -----------------------------------------------------------------------
    # namespace show
    # -----------------------------------------------------------------------

    @patch("zae_limiter.repository.Repository")
    def test_namespace_show_found(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace show displays namespace details."""
        mock_repo = Mock()
        mock_repo.get_namespace = AsyncMock(
            return_value={
                "name": "tenant-alpha",
                "namespace_id": "aB3x_9Qw",
                "status": "active",
                "created_at": "2025-01-15T10:30:00Z",
            }
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "show", "tenant-alpha", "--name", "my-app"])

        assert result.exit_code == 0
        assert "Namespace:    tenant-alpha" in result.output
        assert "Namespace ID: aB3x_9Qw" in result.output
        assert "Status:       active" in result.output
        assert "Created At:   2025-01-15T10:30:00Z" in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_show_not_found(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace show when namespace does not exist."""
        mock_repo = Mock()
        mock_repo.get_namespace = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "show", "nonexistent", "--name", "my-app"])

        assert result.exit_code == 1
        assert "Namespace 'nonexistent' not found." in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_show_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace show handles generic Exception."""
        mock_repo = Mock()
        mock_repo.get_namespace = AsyncMock(side_effect=Exception("Service unavailable"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "show", "tenant-alpha", "--name", "my-app"])

        assert result.exit_code == 1
        assert "Failed to show namespace" in result.output
        assert "Service unavailable" in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_show_validation_error(self, runner: CliRunner) -> None:
        """Test namespace show handles ValidationError from Repository constructor."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.side_effect = ValidationError("name", "bad_name", "Invalid name format")

            result = runner.invoke(cli, ["namespace", "show", "tenant-alpha", "--name", "bad_name"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    # -----------------------------------------------------------------------
    # namespace delete
    # -----------------------------------------------------------------------

    @patch("zae_limiter.repository.Repository")
    def test_namespace_delete_with_yes(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace delete with --yes flag skips confirmation."""
        mock_repo = Mock()
        mock_repo.delete_namespace = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["namespace", "delete", "tenant-alpha", "--name", "my-app", "--yes"]
        )

        assert result.exit_code == 0
        assert "Namespace 'tenant-alpha' deleted (data orphaned, recoverable)." in result.output
        mock_repo.delete_namespace.assert_called_once_with("tenant-alpha")
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_delete_with_confirmation(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test namespace delete with user confirmation prompt (y)."""
        mock_repo = Mock()
        mock_repo.delete_namespace = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["namespace", "delete", "tenant-alpha", "--name", "my-app"], input="y\n"
        )

        assert result.exit_code == 0
        assert "Namespace 'tenant-alpha' deleted (data orphaned, recoverable)." in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_delete_abort(self, runner: CliRunner) -> None:
        """Test namespace delete aborts when user declines confirmation."""
        result = runner.invoke(cli, ["namespace", "delete", "tenant-alpha"], input="n\n")

        assert result.exit_code == 1
        assert "Aborted" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_namespace_delete_reserved_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test namespace delete handles ValidationError for reserved namespace."""
        mock_repo = Mock()
        mock_repo.delete_namespace = AsyncMock(
            side_effect=ValidationError("namespace", "_", "reserved for system use")
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "delete", "tenant-alpha", "--yes"])

        assert result.exit_code == 1
        assert "reserved for system use" in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_delete_general_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace delete handles generic Exception."""
        mock_repo = Mock()
        mock_repo.delete_namespace = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "delete", "tenant-alpha", "--yes"])

        assert result.exit_code == 1
        assert "Failed to delete namespace" in result.output
        assert "DynamoDB error" in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_delete_validation_error(self, runner: CliRunner) -> None:
        """Test namespace delete handles ValidationError from Repository constructor."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError("name", "bad_name", "Invalid name format")
            )

            result = runner.invoke(
                cli,
                ["namespace", "delete", "tenant-alpha", "--name", "bad_name", "--yes"],
            )

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    # -----------------------------------------------------------------------
    # namespace recover
    # -----------------------------------------------------------------------

    @patch("zae_limiter.repository.Repository")
    def test_namespace_recover_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace recover restores a deleted namespace."""
        mock_repo = Mock()
        mock_repo.recover_namespace = AsyncMock(return_value="tenant-alpha")
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "recover", "aB3x_9Qw", "--name", "my-app"])

        assert result.exit_code == 0
        assert "Recovered namespace 'tenant-alpha' (ID: aB3x_9Qw)." in result.output
        mock_repo.recover_namespace.assert_called_once_with("aB3x_9Qw")
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_recover_not_found(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace recover handles EntityNotFoundError."""
        from zae_limiter.exceptions import EntityNotFoundError

        mock_repo = Mock()
        mock_repo.recover_namespace = AsyncMock(side_effect=EntityNotFoundError("aB3x_9Qw"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "recover", "aB3x_9Qw", "--name", "my-app"])

        assert result.exit_code == 1
        assert "Namespace ID 'aB3x_9Qw' not found." in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_recover_state_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace recover handles NamespaceStateError (e.g., already active)."""
        mock_repo = Mock()
        mock_repo.recover_namespace = AsyncMock(
            side_effect=NamespaceStateError(
                "Namespace is not deleted", namespace_name="test", state="active"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "recover", "aB3x_9Qw", "--name", "my-app"])

        assert result.exit_code == 1
        assert "Namespace is not deleted" in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_recover_general_error(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test namespace recover handles generic Exception."""
        mock_repo = Mock()
        mock_repo.recover_namespace = AsyncMock(side_effect=Exception("Service unavailable"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "recover", "aB3x_9Qw", "--name", "my-app"])

        assert result.exit_code == 1
        assert "Failed to recover namespace" in result.output
        assert "Service unavailable" in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_recover_validation_error(self, runner: CliRunner) -> None:
        """Test namespace recover handles ValidationError from Repository constructor."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError("name", "bad_name", "Invalid name format")
            )

            result = runner.invoke(cli, ["namespace", "recover", "aB3x_9Qw", "--name", "bad_name"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    # -----------------------------------------------------------------------
    # namespace orphans
    # -----------------------------------------------------------------------

    @patch("zae_limiter.repository.Repository")
    def test_namespace_orphans_with_results(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace orphans displays orphaned namespaces in table format."""
        mock_repo = Mock()
        mock_repo.list_orphan_namespaces = AsyncMock(
            return_value=[
                {
                    "namespace_id": "aB3x_9Qw",
                    "namespace": "tenant-alpha",
                    "deleted_at": "2025-02-01T08:00:00Z",
                },
                {
                    "namespace_id": "cD5y_1Rz",
                    "namespace": "tenant-beta",
                    "deleted_at": "2025-02-02T09:00:00Z",
                },
            ]
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "orphans", "--name", "my-app"])

        assert result.exit_code == 0
        assert "aB3x_9Qw" in result.output
        assert "tenant-alpha" in result.output
        assert "cD5y_1Rz" in result.output
        assert "tenant-beta" in result.output
        assert "Total: 2 orphaned namespace(s)" in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_orphans_empty(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace orphans with no orphaned namespaces."""
        mock_repo = Mock()
        mock_repo.list_orphan_namespaces = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "orphans", "--name", "my-app"])

        assert result.exit_code == 0
        assert "No orphaned namespaces." in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_orphans_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace orphans handles generic Exception."""
        mock_repo = Mock()
        mock_repo.list_orphan_namespaces = AsyncMock(side_effect=Exception("Throttled"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["namespace", "orphans"])

        assert result.exit_code == 1
        assert "Failed to list orphaned namespaces" in result.output
        assert "Throttled" in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_orphans_validation_error(self, runner: CliRunner) -> None:
        """Test namespace orphans handles ValidationError from Repository constructor."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.side_effect = ValidationError("name", "bad_name", "Invalid name format")

            result = runner.invoke(cli, ["namespace", "orphans", "--name", "bad_name"])

            assert result.exit_code == 1
            assert "Invalid name format" in result.output

    # -----------------------------------------------------------------------
    # namespace purge
    # -----------------------------------------------------------------------

    @patch("zae_limiter.repository.Repository")
    def test_namespace_purge_with_yes(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace purge with --yes flag skips confirmation."""
        mock_repo = Mock()
        mock_repo.purge_namespace = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "purge", "aB3x_9Qw", "--name", "my-app", "--yes"])

        assert result.exit_code == 0
        assert "Purged namespace 'aB3x_9Qw'. All data permanently deleted." in result.output
        mock_repo.purge_namespace.assert_called_once_with("aB3x_9Qw")
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_purge_with_confirmation(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test namespace purge with user confirmation prompt (y)."""
        mock_repo = Mock()
        mock_repo.purge_namespace = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(
            cli, ["namespace", "purge", "aB3x_9Qw", "--name", "my-app"], input="y\n"
        )

        assert result.exit_code == 0
        assert "Purged namespace 'aB3x_9Qw'. All data permanently deleted." in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_purge_abort(self, runner: CliRunner) -> None:
        """Test namespace purge aborts when user declines confirmation."""
        result = runner.invoke(cli, ["namespace", "purge", "aB3x_9Qw"], input="n\n")

        assert result.exit_code == 1
        assert "Aborted" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_namespace_purge_state_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace purge handles NamespaceStateError (e.g., namespace still active)."""
        mock_repo = Mock()
        mock_repo.purge_namespace = AsyncMock(
            side_effect=NamespaceStateError(
                "Cannot purge active namespace", namespace_name="test", state="active"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "purge", "aB3x_9Qw", "--yes"])

        assert result.exit_code == 1
        assert "Cannot purge active namespace" in result.output
        mock_repo.close.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_namespace_purge_general_error(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test namespace purge handles generic Exception."""
        mock_repo = Mock()
        mock_repo.purge_namespace = AsyncMock(side_effect=Exception("Internal server error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["namespace", "purge", "aB3x_9Qw", "--yes"])

        assert result.exit_code == 1
        assert "Failed to purge namespace" in result.output
        assert "Internal server error" in result.output
        mock_repo.close.assert_called_once()

    def test_namespace_purge_validation_error(self, runner: CliRunner) -> None:
        """Test namespace purge handles ValidationError from Repository constructor."""
        with patch("zae_limiter.repository.Repository") as mock_repo_class:
            from zae_limiter.exceptions import ValidationError

            mock_repo_class.open = AsyncMock(
                side_effect=ValidationError("name", "bad_name", "Invalid name format")
            )

            result = runner.invoke(
                cli, ["namespace", "purge", "aB3x_9Qw", "--name", "bad_name", "--yes"]
            )

            assert result.exit_code == 1
            assert "Invalid name format" in result.output


class TestNamespaceOption:
    """Test --namespace / -N option on data-access commands.

    Verifies that repo.namespace() is called for non-default namespaces
    and skipped for the default namespace, for at least one command per group.
    """

    # --- audit group ---

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_with_namespace(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test audit list passes namespace to the read-only connection."""
        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(
            cli, ["audit", "list", "-e", "test-entity", "--namespace", "tenant-alpha"]
        )

        assert result.exit_code == 0
        mock_repo_class.assert_called_once()
        assert mock_repo._resolve_namespace.call_args[0][0] == "tenant-alpha"
        mock_repo.get_audit_events.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_audit_list_default_namespace_skips_call(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test audit list passes 'default' namespace to the read-only connection."""
        mock_repo = Mock()
        mock_repo.get_audit_events = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["audit", "list", "-e", "test-entity"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "default"
        mock_repo.get_audit_events.assert_called_once()

    # --- usage group ---

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_with_namespace(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test usage list passes namespace to the read-only connection."""
        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity", "-N", "tenant-alpha"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "tenant-alpha"
        mock_repo.get_usage_snapshots.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_usage_list_default_namespace_skips_call(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test usage list passes 'default' namespace to the read-only connection."""
        mock_repo = Mock()
        mock_repo.get_usage_snapshots = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["usage", "list", "-e", "test-entity"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "default"

    # --- resource group ---

    @patch("zae_limiter.repository.Repository")
    def test_resource_list_with_namespace(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test resource list passes namespace to the read-only connection."""
        mock_repo = Mock()
        mock_repo.list_resources_with_defaults = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "list", "--namespace", "tenant-alpha"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "tenant-alpha"
        mock_repo.list_resources_with_defaults.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_resource_list_default_namespace_skips_call(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test resource list passes 'default' namespace to the read-only connection."""
        mock_repo = Mock()
        mock_repo.list_resources_with_defaults = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "list"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "default"

    # --- system group ---

    @patch("zae_limiter.repository.Repository")
    def test_system_get_defaults_with_namespace(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system get-defaults passes namespace to the read-only connection."""
        mock_repo = Mock()
        mock_repo.get_system_defaults = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["system", "get-defaults", "--namespace", "tenant-alpha"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "tenant-alpha"
        mock_repo.get_system_defaults.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_system_get_defaults_default_namespace_skips_call(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test system get-defaults passes 'default' namespace to the read-only connection."""
        mock_repo = Mock()
        mock_repo.get_system_defaults = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["system", "get-defaults"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "default"

    # --- entity group ---

    @patch("zae_limiter.repository.Repository")
    def test_entity_show_with_namespace(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test entity show passes namespace to the read-only connection."""
        from zae_limiter.models import Entity

        mock_repo = Mock()
        mock_repo.get_entity = AsyncMock(
            return_value=Entity(id="user-123", cascade=False, parent_id=None)
        )
        mock_repo.get_buckets = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "show", "user-123", "--namespace", "tenant-alpha"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "tenant-alpha"
        mock_repo.get_entity.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_entity_show_default_namespace_skips_call(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Test entity show passes 'default' namespace to the read-only connection."""
        from zae_limiter.models import Entity

        mock_repo = Mock()
        mock_repo.get_entity = AsyncMock(
            return_value=Entity(id="user-123", cascade=False, parent_id=None)
        )
        mock_repo.get_buckets = AsyncMock(return_value=[])
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "show", "user-123"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "default"

    # --- short flag -N ---

    @patch("zae_limiter.repository.Repository")
    def test_short_flag_n_works(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        """Test -N short flag works the same as --namespace."""
        mock_repo = Mock()
        mock_repo.get_system_defaults = AsyncMock(return_value=([], None))
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["system", "get-defaults", "-N", "tenant-beta"])

        assert result.exit_code == 0
        assert mock_repo._resolve_namespace.call_args[0][0] == "tenant-beta"


class TestCascadeCommands:
    """set-cascade / clear-cascade commands and the read-command line (ADR-146)."""

    @staticmethod
    def _writable(mock_repo_class: Mock, **methods: Any) -> Mock:
        mock_repo = Mock()
        for name, value in methods.items():
            setattr(mock_repo, name, AsyncMock(**value))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)
        return mock_repo

    @pytest.mark.parametrize(
        "command",
        [
            ["resource", "set-cascade"],
            ["resource", "clear-cascade"],
            ["entity", "set-cascade"],
            ["entity", "clear-cascade"],
        ],
    )
    def test_help(self, runner: CliRunner, command: list[str]) -> None:
        result = runner.invoke(cli, [*command, "--help"])
        assert result.exit_code == 0
        assert "cascade" in result.output.lower()
        assert "--namespace" in result.output

    def test_the_value_must_be_on_or_off(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["resource", "set-cascade", "llm", "maybe"])
        assert result.exit_code != 0
        assert "'on'" in result.output and "'off'" in result.output

    @pytest.mark.parametrize(("value", "expected"), [("on", True), ("off", False)])
    @patch("zae_limiter.repository.Repository")
    def test_resource_set_cascade(
        self, mock_repo_class: Mock, runner: CliRunner, value: str, expected: bool
    ) -> None:
        repo = self._writable(mock_repo_class, set_resource_cascade={"return_value": 3})

        result = runner.invoke(cli, ["resource", "set-cascade", "llm", value])

        assert result.exit_code == 0, result.output
        assert f"Set cascade {value} for resource 'llm'" in result.output
        assert "3 buckets stamped" in result.output
        repo.set_resource_cascade.assert_called_once_with("llm", expected)

    @patch("zae_limiter.repository.Repository")
    def test_resource_clear_cascade(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = self._writable(mock_repo_class, clear_resource_cascade={"return_value": 2})

        result = runner.invoke(cli, ["resource", "clear-cascade", "llm"])

        assert result.exit_code == 0, result.output
        assert "Cleared cascade policy for resource 'llm'" in result.output
        assert "2 buckets updated" in result.output
        repo.clear_resource_cascade.assert_called_once_with("llm")

    @patch("zae_limiter.repository.Repository")
    def test_entity_set_cascade(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = self._writable(mock_repo_class, set_entity_cascade={"return_value": 1})

        result = runner.invoke(
            cli, ["entity", "set-cascade", "user-123", "on", "--resource", "gpt-4"]
        )

        assert result.exit_code == 0, result.output
        assert "Set cascade on for entity 'user-123'" in result.output
        repo.set_entity_cascade.assert_called_once_with("user-123", True, resource="gpt-4")

    @patch("zae_limiter.repository.Repository")
    def test_entity_clear_cascade_entity_wide(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        repo = self._writable(mock_repo_class, clear_entity_cascade={"return_value": 4})

        result = runner.invoke(cli, ["entity", "clear-cascade", "user-123"])

        assert result.exit_code == 0, result.output
        assert "Cleared cascade policy for entity 'user-123'" in result.output
        repo.clear_entity_cascade.assert_called_once_with("user-123", resource=None)

    @pytest.mark.parametrize(
        ("command", "method", "message"),
        [
            (["resource", "set-cascade", "llm", "off"], "set_resource_cascade", "resource"),
            (["resource", "clear-cascade", "llm"], "clear_resource_cascade", "resource"),
            (["entity", "set-cascade", "u", "off"], "set_entity_cascade", "entity"),
            (["entity", "clear-cascade", "u"], "clear_entity_cascade", "entity"),
        ],
    )
    @patch("zae_limiter.repository.Repository")
    def test_a_refusal_exits_1_with_the_reason(
        self,
        mock_repo_class: Mock,
        runner: CliRunner,
        command: list[str],
        method: str,
        message: str,
    ) -> None:
        from zae_limiter.exceptions import VersionMismatchError

        refusal = VersionMismatchError(
            client_version="0.16.0",
            schema_version="1.0.0",
            lambda_version="0.15.1",
            message="Refusing to store a cascade policy: run 'zae-limiter upgrade' first",
            can_auto_update=True,
        )
        self._writable(mock_repo_class, **{method: {"side_effect": refusal}})

        result = runner.invoke(cli, command)

        assert result.exit_code == 1
        assert f"Failed to {command[1].split('-')[0]} {message} cascade" in result.output
        assert "zae-limiter upgrade" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_a_partial_fanout_tells_the_operator_to_rerun(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.exceptions import FanoutIncomplete

        self._writable(
            mock_repo_class,
            set_resource_cascade={
                "side_effect": FanoutIncomplete(7, RuntimeError("throttled"), resource="llm")
            },
        )

        result = runner.invoke(cli, ["resource", "set-cascade", "llm", "off"])

        assert result.exit_code == 1
        assert "7 bucket" in result.output
        assert "partially applied" in result.output.lower()
        assert "re-run" in result.output.lower()

    @pytest.mark.parametrize(("policy", "line"), [(True, "on"), (False, "off")])
    @patch("zae_limiter.repository.Repository")
    def test_get_defaults_shows_an_explicit_policy(
        self, mock_repo_class: Mock, runner: CliRunner, policy: bool, line: str
    ) -> None:
        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(return_value=[])
        mock_repo.get_resource_disabled = AsyncMock(return_value=None)
        mock_repo.get_resource_cascade = AsyncMock(return_value=policy)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "llm"])

        assert result.exit_code == 0, result.output
        assert f"Cascade: {line} (explicit)" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_get_limits_says_nothing_when_the_policy_is_inherited(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(return_value=[])
        mock_repo.get_entity_disabled = AsyncMock(return_value=None)
        mock_repo.get_entity_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "llm"])

        assert result.exit_code == 0, result.output
        assert "Cascade:" not in result.output

    @patch("zae_limiter.repository.Repository")
    def test_get_limits_shows_an_explicit_policy(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(return_value=[])
        mock_repo.get_entity_disabled = AsyncMock(return_value=None)
        mock_repo.get_entity_cascade = AsyncMock(return_value=True)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "llm"])

        assert result.exit_code == 0, result.output
        assert "Cascade: on (explicit)" in result.output


class TestSetParentCommand:
    """entity set-parent (ADR-150)."""

    @staticmethod
    def _writable(mock_repo_class: Mock, old_parent: str | None, **set_parent: Any) -> Mock:
        from zae_limiter.models import Entity

        mock_repo = Mock()
        mock_repo.get_entity = AsyncMock(return_value=Entity(id="u", parent_id=old_parent))
        mock_repo.set_parent = AsyncMock(**set_parent)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)
        return mock_repo

    def test_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["entity", "set-parent", "--help"])
        assert result.exit_code == 0
        assert "--parent" in result.output and "--none" in result.output
        assert "--namespace" in result.output

    @pytest.mark.parametrize("args", [[], ["--parent", "org-b", "--none"]])
    def test_exactly_one_of_parent_or_none(self, runner: CliRunner, args: list[str]) -> None:
        result = runner.invoke(cli, ["entity", "set-parent", "u", *args])
        assert result.exit_code == 2
        assert "exactly one of --parent or --none" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_moves_to_a_parent(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = self._writable(mock_repo_class, "org-a", return_value=3)

        result = runner.invoke(cli, ["entity", "set-parent", "u", "--parent", "org-b"])

        assert result.exit_code == 0, result.output
        assert "Moved entity 'u' from org-a to org-b (3 buckets stamped)" in result.output
        repo.set_parent.assert_called_once_with("u", "org-b")

    @patch("zae_limiter.repository.Repository")
    def test_the_old_parent_comes_from_a_consistent_read(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """F8 (review of Stack B): a stale replica cannot name the old parent."""
        from zae_limiter.models import Entity

        repo = self._writable(mock_repo_class, "org-a", return_value=3)

        async def replica(entity_id: str, *, consistent_read: bool = False) -> Entity:
            # An eventually consistent read still sees the parent before org-a.
            return Entity(id=entity_id, parent_id="org-a" if consistent_read else "org-z")

        repo.get_entity = AsyncMock(side_effect=replica)

        result = runner.invoke(cli, ["entity", "set-parent", "u", "--parent", "org-b"])

        assert result.exit_code == 0, result.output
        assert "from org-a to org-b" in result.output
        assert "org-z" not in result.output
        repo.get_entity.assert_awaited_once_with("u", consistent_read=True)

    @patch("zae_limiter.repository.Repository")
    def test_moves_to_no_parent(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = self._writable(mock_repo_class, "org-a", return_value=1)

        result = runner.invoke(cli, ["entity", "set-parent", "u", "--none"])

        assert result.exit_code == 0, result.output
        assert "from org-a to (none)" in result.output
        repo.set_parent.assert_called_once_with("u", None)

    @patch("zae_limiter.repository.Repository")
    def test_a_partial_fan_out_says_to_re_run(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.exceptions import FanoutIncomplete

        self._writable(
            mock_repo_class,
            None,
            side_effect=FanoutIncomplete(2, RuntimeError("throttled"), entity_id="u"),
        )

        result = runner.invoke(cli, ["entity", "set-parent", "u", "--parent", "org-b"])

        assert result.exit_code == 1
        assert "only 2 buckets were restamped (throttled)" in result.output
        assert "Re-run the same command" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_a_refusal_exits_1(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        self._writable(
            mock_repo_class,
            "org-a",
            side_effect=ValidationError("parent_id", "u", "a cycle"),
        )

        result = runner.invoke(cli, ["entity", "set-parent", "u", "--parent", "org-b"])

        assert result.exit_code == 1
        assert "Failed to set parent" in result.output


class TestDisableCommands:
    """Disable/enable commands (ADR-125)."""

    def test_resource_disable_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["resource", "disable", "--help"])
        assert result.exit_code == 0
        assert "Disable a resource" in result.output
        assert "--namespace" in result.output

    def test_resource_enable_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["resource", "enable", "--help"])
        assert result.exit_code == 0

    def test_resource_clear_disabled_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["resource", "clear-disabled", "--help"])
        assert result.exit_code == 0

    @patch("zae_limiter.repository.Repository")
    def test_resource_disable_partial_fanout_tells_operator_to_rerun(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """A half-applied disable must say so, with the count and the fix.

        The config write lands before the fan-out, so a failure midway leaves
        the resource disabled in config with only some buckets stamped — the
        rest still pass the speculative fast path. Nothing self-heals it, so
        the operator has to know it happened and that re-running reconciles
        (ADR-125).
        """
        from zae_limiter.exceptions import FanoutIncomplete

        mock_repo = Mock()
        mock_repo.disable_resource = AsyncMock(
            side_effect=FanoutIncomplete(7, RuntimeError("throttled"), resource="gpt-4")
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "disable", "gpt-4"])

        assert result.exit_code == 1
        assert "7 bucket" in result.output, "operator needs the partial count"
        assert "re-run" in result.output.lower(), "operator needs to know the remedy"
        assert "partially applied" in result.output.lower()

    def test_resource_disable_requires_resource_name(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["resource", "disable"])
        assert result.exit_code != 0
        assert "Missing argument" in result.output

    def test_entity_disable_help_has_resource_option(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["entity", "disable", "--help"])
        assert result.exit_code == 0
        assert "--resource" in result.output

    def test_entity_enable_help_describes_the_override(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["entity", "enable", "--help"])
        assert result.exit_code == 0
        assert "override" in result.output.lower()

    def test_entity_clear_disabled_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["entity", "clear-disabled", "--help"])
        assert result.exit_code == 0

    # --- resource disable/enable/clear-disabled: success paths ---

    @patch("zae_limiter.repository.Repository")
    def test_resource_disable_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        mock_repo = Mock()
        mock_repo.disable_resource = AsyncMock(return_value=3)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "disable", "gpt-4"])

        assert result.exit_code == 0
        assert "Disabled resource 'gpt-4'" in result.output
        assert "3 buckets stamped" in result.output
        mock_repo.disable_resource.assert_called_once_with("gpt-4")

    @patch("zae_limiter.repository.Repository")
    def test_resource_disable_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.disable_resource = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "disable", "gpt-4"])

        assert result.exit_code == 1
        assert "Failed to disable resource" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_enable_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        mock_repo = Mock()
        mock_repo.enable_resource = AsyncMock(return_value=2)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "enable", "gpt-4"])

        assert result.exit_code == 0
        assert "Enabled resource 'gpt-4'" in result.output
        assert "2 buckets cleared" in result.output
        mock_repo.enable_resource.assert_called_once_with("gpt-4")

    @patch("zae_limiter.repository.Repository")
    def test_resource_enable_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.enable_resource = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "enable", "gpt-4"])

        assert result.exit_code == 1
        assert "Failed to enable resource" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_clear_disabled_success(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.clear_resource_disabled = AsyncMock(return_value=5)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "clear-disabled", "gpt-4"])

        assert result.exit_code == 0
        assert "Cleared disabled flag for resource 'gpt-4'" in result.output
        assert "5 buckets updated" in result.output
        mock_repo.clear_resource_disabled.assert_called_once_with("gpt-4")

    @patch("zae_limiter.repository.Repository")
    def test_resource_clear_disabled_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.clear_resource_disabled = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["resource", "clear-disabled", "gpt-4"])

        assert result.exit_code == 1
        assert "Failed to clear resource disabled flag" in result.output

    # --- entity disable/enable/clear-disabled: success paths ---

    @patch("zae_limiter.repository.Repository")
    def test_entity_disable_success_all_resources(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.disable_entity = AsyncMock(return_value=4)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "disable", "user-123"])

        assert result.exit_code == 0
        assert "Disabled entity 'user-123'" in result.output
        assert "4 buckets stamped" in result.output
        mock_repo.disable_entity.assert_called_once_with("user-123", resource=None)

    @patch("zae_limiter.repository.Repository")
    def test_entity_disable_success_scoped_resource(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.disable_entity = AsyncMock(return_value=1)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "disable", "user-123", "--resource", "gpt-4"])

        assert result.exit_code == 0
        mock_repo.disable_entity.assert_called_once_with("user-123", resource="gpt-4")

    @patch("zae_limiter.repository.Repository")
    def test_entity_disable_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.disable_entity = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "disable", "user-123"])

        assert result.exit_code == 1
        assert "Failed to disable entity" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_enable_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        mock_repo = Mock()
        mock_repo.enable_entity = AsyncMock(return_value=1)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "enable", "user-123", "--resource", "gpt-4"])

        assert result.exit_code == 0
        assert "Enabled entity 'user-123'" in result.output
        assert "1 buckets cleared" in result.output
        mock_repo.enable_entity.assert_called_once_with("user-123", resource="gpt-4")

    @patch("zae_limiter.repository.Repository")
    def test_entity_enable_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.enable_entity = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "enable", "user-123"])

        assert result.exit_code == 1
        assert "Failed to enable entity" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_clear_disabled_success(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        mock_repo = Mock()
        mock_repo.clear_entity_disabled = AsyncMock(return_value=2)
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "clear-disabled", "user-123"])

        assert result.exit_code == 0
        assert "Cleared disabled flag for entity 'user-123'" in result.output
        assert "2 buckets updated" in result.output
        mock_repo.clear_entity_disabled.assert_called_once_with("user-123", resource=None)

    @patch("zae_limiter.repository.Repository")
    def test_entity_clear_disabled_handles_exception(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        mock_repo = Mock()
        mock_repo.clear_entity_disabled = AsyncMock(side_effect=Exception("DynamoDB error"))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)

        result = runner.invoke(cli, ["entity", "clear-disabled", "user-123"])

        assert result.exit_code == 1
        assert "Failed to clear entity disabled flag" in result.output

    # --- surfaced disabled status on read commands ---

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_defaults_shows_disabled_true(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.models import Limit

        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(
            return_value=[
                Limit(name="rpm", capacity=500, refill_amount=500, refill_period_seconds=60)
            ]
        )
        mock_repo.get_resource_disabled = AsyncMock(return_value=True)
        mock_repo.get_resource_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

        assert result.exit_code == 0
        assert "Status: DISABLED" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_defaults_shows_disabled_false_override(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.models import Limit

        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(
            return_value=[
                Limit(name="rpm", capacity=500, refill_amount=500, refill_period_seconds=60)
            ]
        )
        mock_repo.get_resource_disabled = AsyncMock(return_value=False)
        mock_repo.get_resource_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

        assert result.exit_code == 0
        assert "Status: enabled (explicit override)" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_defaults_hides_status_when_unset(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.models import Limit

        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(
            return_value=[
                Limit(name="rpm", capacity=500, refill_amount=500, refill_period_seconds=60)
            ]
        )
        mock_repo.get_resource_disabled = AsyncMock(return_value=None)
        mock_repo.get_resource_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

        assert result.exit_code == 0
        assert "Status:" not in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_get_limits_shows_disabled_true(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.models import Limit

        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(
            return_value=[
                Limit(name="rpm", capacity=500, refill_amount=500, refill_period_seconds=60)
            ]
        )
        mock_repo.get_entity_disabled = AsyncMock(return_value=True)
        mock_repo.get_entity_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

        assert result.exit_code == 0
        assert "Status: DISABLED" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_get_limits_shows_disabled_false_override(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.models import Limit

        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(
            return_value=[
                Limit(name="rpm", capacity=500, refill_amount=500, refill_period_seconds=60)
            ]
        )
        mock_repo.get_entity_disabled = AsyncMock(return_value=False)
        mock_repo.get_entity_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

        assert result.exit_code == 0
        assert "Status: enabled (explicit override)" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_entity_get_limits_hides_status_when_unset(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.models import Limit

        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(
            return_value=[
                Limit(name="rpm", capacity=500, refill_amount=500, refill_period_seconds=60)
            ]
        )
        mock_repo.get_entity_disabled = AsyncMock(return_value=None)
        mock_repo.get_entity_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)

        result = runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

        assert result.exit_code == 0
        assert "Status:" not in result.output


class TestScheduleDisplay:
    """`get-*` renders a limit's parameter schedule; it does not set one (§5.4).

    The **reset** schedule is deliberately not rendered here. It stays in the
    headline that PR #542 shipped — see `_format_limit`'s docstring for why.
    `test_a_quota_keeps_its_reset_in_the_headline` pins that decision.
    """

    @staticmethod
    def _business_hours():
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        return Limit.per_minute("rpm", 1000).with_schedule(
            (
                ScheduleEntry(cron="* 9-17 * * MON-FRI", tz="America/New_York", scale=0.5),
                ScheduleEntry(cron="* 0-6 * * *", tz="America/New_York", capacity=2000),
            )
        )

    @staticmethod
    def _entity(mock_repo_class, runner, limits):
        mock_repo = Mock()
        mock_repo.get_limits = AsyncMock(return_value=limits)
        mock_repo.get_entity_disabled = AsyncMock(return_value=None)
        mock_repo.get_entity_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)
        return runner.invoke(cli, ["entity", "get-limits", "user-123", "-r", "gpt-4"])

    @staticmethod
    def _resource(mock_repo_class, runner, limits):
        mock_repo = Mock()
        mock_repo.get_resource_defaults = AsyncMock(return_value=limits)
        mock_repo.get_resource_disabled = AsyncMock(return_value=None)
        mock_repo.get_resource_cascade = AsyncMock(return_value=None)
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)
        return runner.invoke(cli, ["resource", "get-defaults", "gpt-4"])

    @staticmethod
    def _system(mock_repo_class, runner, limits):
        mock_repo = Mock()
        mock_repo.get_system_defaults = AsyncMock(return_value=(limits, None))
        mock_repo.close = AsyncMock(return_value=None)
        _serve_read_only(mock_repo_class, mock_repo)
        return runner.invoke(cli, ["system", "get-defaults"])

    # --- the block itself ---

    @patch("zae_limiter.repository.Repository")
    def test_renders_the_whole_block_verbatim(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Pinned as an exact string: indent, cron, timezone, arrow and gloss."""
        result = self._entity(mock_repo_class, runner, [self._business_hours()])

        assert result.exit_code == 0
        assert (
            "  rpm: 1,000/min\n"
            "    Schedule:\n"
            '      "* 9-17 * * MON-FRI" America/New_York  → scale 50%\n'
            '      "* 0-6 * * *" America/New_York  → capacity 2,000\n'
        ) in result.output

    @patch("zae_limiter.repository.Repository")
    def test_numeric_weekday_renders_as_names(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """The one visible normalisation of canonical storage (§4.3).

        The entry is built with ``1-5``; the round trip through the compact
        encoding must hand back ``MON-FRI``, so echoing ``entry.cron`` fails.
        """
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        limit = Limit.per_minute("rpm", 1000).with_schedule(
            (ScheduleEntry(cron="* 9-17 * * 1-5", tz="America/New_York", scale=0.5),)
        )
        result = self._entity(mock_repo_class, runner, [limit])

        assert '"* 9-17 * * MON-FRI" America/New_York' in result.output
        assert "1-5" not in result.output

    @patch("zae_limiter.repository.Repository")
    def test_an_absolute_entry_names_every_field_it_overrides(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """An entry may set several absolutes at once; none may be dropped.

        ``__post_init__`` requires *one of* ``scale`` or the absolutes, not one
        absolute, so ``capacity`` + ``refill_amount`` + ``refill_period_seconds``
        is a legal entry and a renderer that reports only the first silently
        loses two thirds of the override.
        """
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        limit = Limit.per_minute("rpm", 1000).with_schedule(
            (
                ScheduleEntry(
                    cron="0 0 * * *",
                    capacity=2000,
                    refill_amount=500,
                    refill_period_seconds=30,
                ),
            )
        )
        result = self._entity(mock_repo_class, runner, [limit])

        assert (
            '      "0 0 * * *" UTC  → capacity 2,000, refill_amount 500, refill_period_seconds 30\n'
        ) in result.output

    @patch("zae_limiter.repository.Repository")
    def test_a_period_only_override_is_still_named(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """A lone ``refill_period_seconds`` must not degrade to a generic gloss."""
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        limit = Limit.per_minute("rpm", 1000).with_schedule(
            (ScheduleEntry(cron="0 0 * * *", refill_period_seconds=30),)
        )
        result = self._entity(mock_repo_class, runner, [limit])

        assert "→ refill_period_seconds 30\n" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_a_fractional_scale_keeps_its_precision(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Storage quantises ``scale`` to per-mille, so display must show tenths.

        ``{scale:.0%}`` would render 0.125 as ``12%`` — a different limit.
        """
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        limit = Limit.per_minute("rpm", 1000).with_schedule(
            (ScheduleEntry(cron="0 0 * * *", scale=0.125),)
        )
        result = self._entity(mock_repo_class, runner, [limit])

        assert "→ scale 12.5%\n" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_a_scale_above_one_renders_as_an_increase(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        limit = Limit.per_minute("rpm", 1000).with_schedule(
            (ScheduleEntry(cron="0 0 * * *", scale=2.5),)
        )
        result = self._entity(mock_repo_class, runner, [limit])

        assert "→ scale 250%\n" in result.output

    # --- N surfaces ---

    @patch("zae_limiter.repository.Repository")
    def test_three_windows_each_get_their_own_line(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """No truncation: `get-limits` is the command whose job is showing config."""
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        limit = Limit.per_minute("rpm", 1000).with_schedule(
            (
                ScheduleEntry(cron="* 0-7 * * *", scale=0.25),
                ScheduleEntry(cron="* 8-17 * * *", scale=1.0),
                ScheduleEntry(cron="* 18-23 * * *", scale=0.5),
            )
        )
        result = self._entity(mock_repo_class, runner, [limit])

        assert (
            "    Schedule:\n"
            '      "* 0-7 * * *" UTC  → scale 25%\n'
            '      "* 8-17 * * *" UTC  → scale 100%\n'
            '      "* 18-23 * * *" UTC  → scale 50%\n'
        ) in result.output

    @patch("zae_limiter.repository.Repository")
    def test_the_block_attaches_to_its_own_limit_among_several(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Only the scheduled limit gets a block, and it sits under that limit."""
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        scheduled = Limit.per_minute("tpm", 10_000).with_schedule(
            (ScheduleEntry(cron="* 9-17 * * *", tz="America/New_York", scale=0.5),)
        )
        result = self._entity(
            mock_repo_class,
            runner,
            [Limit.per_minute("rpm", 500), scheduled, Limit.per_hour("tph", 100)],
        )

        assert (
            "  rpm: 500/min\n"
            "  tpm: 10,000/min\n"
            "    Schedule:\n"
            '      "* 9-17 * * *" America/New_York  → scale 50%\n'
            "  tph: 100/hour\n"
        ) in result.output

    @patch("zae_limiter.repository.Repository")
    def test_a_quota_may_carry_a_parameter_schedule_too(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Both tuples on one limit: reset in the headline, schedule in the block."""
        from zae_limiter.models import Limit
        from zae_limiter.schedule import ScheduleEntry

        limit = Limit.quota("rpd", 10_000, cron="0 0 * * *", tz="America/New_York").with_schedule(
            (ScheduleEntry(cron="* * * * SAT,SUN", tz="America/New_York", scale=0.5),)
        )
        result = self._entity(mock_repo_class, runner, [limit])

        assert (
            '  rpd: 10,000 quota (resets "0 0 * * *" America/New_York)\n'
            "    Schedule:\n"
            '      "* * * * SAT,SUN" America/New_York  → scale 50%\n'
        ) in result.output

    # --- the reset stays in the headline ---

    @patch("zae_limiter.repository.Repository")
    def test_a_quota_keeps_its_reset_in_the_headline(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """The reset is constitutive of a quota, not a modifier of one.

        `_format_limit` renders what a limit allows and how it recovers — a rate
        limit's ``/min``, a quota's reset cron. So the reset is *not* pulled out
        into a second block: the cron appears exactly once, on the headline.
        """
        from zae_limiter.models import Limit

        result = self._entity(
            mock_repo_class,
            runner,
            [Limit.quota("rpd", 10_000, cron="0 0 * * *", tz="America/New_York")],
        )

        assert '  rpd: 10,000 quota (resets "0 0 * * *" America/New_York)\n' in result.output
        assert "Reset:" not in result.output
        assert "Schedule:" not in result.output
        assert result.output.count("0 0 * * *") == 1

    @patch("zae_limiter.repository.Repository")
    def test_an_unscheduled_limit_shows_no_block(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.models import Limit

        result = self._entity(mock_repo_class, runner, [Limit.per_minute("rpm", 1000)])

        assert "  rpm: 1,000/min\n" in result.output
        assert "Schedule:" not in result.output
        assert "Reset:" not in result.output

    # --- all three config levels ---

    @patch("zae_limiter.repository.Repository")
    def test_resource_get_defaults_renders_the_block(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        result = self._resource(mock_repo_class, runner, [self._business_hours()])

        assert result.exit_code == 0
        assert (
            "  rpm: 1,000/min\n"
            "    Schedule:\n"
            '      "* 9-17 * * MON-FRI" America/New_York  → scale 50%\n'
        ) in result.output

    @patch("zae_limiter.repository.Repository")
    def test_system_get_defaults_renders_the_block_at_its_own_indent(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """`system get-defaults` nests its limits under a `Limits:` header.

        Its limit lines are indented four spaces, not two, so a block with a
        hardcoded indent would sit level with the limit it belongs to instead of
        under it.
        """
        result = self._system(mock_repo_class, runner, [self._business_hours()])

        assert result.exit_code == 0
        assert (
            "  Limits:\n"
            "    rpm: 1,000/min\n"
            "      Schedule:\n"
            '        "* 9-17 * * MON-FRI" America/New_York  → scale 50%\n'
        ) in result.output


class TestUpgradeSkipsFunctionsTheStackDoesNotDeploy:
    """``zae-limiter upgrade`` on a stack without an aggregator or without a
    provisioner (#644).

    Moto-backed with a real ``StackManager`` on both the CLI's steps and the
    ``open()`` it connects through (which auto-updates first), so a push to a
    missing function meets Lambda's own ``ResourceNotFoundException``. Only
    the package builds and the ESM wait are stubbed.
    """

    STACK = "partial-cli"

    async def _seed(self, lambda_version: str) -> None:
        from zae_limiter.repository import Repository
        from zae_limiter.version import get_schema_version

        repo = Repository(self.STACK, "us-east-1", None, _skip_deprecation_warning=True)
        try:
            await repo.create_table()
            await repo._register_namespace("default")
            await repo.set_version_record(
                schema_version=get_schema_version(), lambda_version=lambda_version
            )
        finally:
            await repo.close()

    async def _stamp(self) -> str | None:
        from zae_limiter.repository import Repository

        repo = Repository(self.STACK, "us-east-1", None, _skip_deprecation_warning=True)
        try:
            record = await repo.get_version_record()
        finally:
            await repo.close()
        assert record is not None
        return record.get("lambda_version")

    def _upgrade(self, runner: CliRunner, *flags: str):
        from tests.fixtures.moto import lambda_zip

        with (
            patch("zae_limiter.__version__", "0.15.0"),
            patch(
                "zae_limiter.infra.stack_manager.build_lambda_package", return_value=lambda_zip()
            ),
            patch(
                "zae_limiter.infra.stack_manager.build_provisioner_package",
                return_value=lambda_zip(),
            ),
            patch(
                "zae_limiter.infra.stack_manager.StackManager.wait_for_esm_ready",
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            return runner.invoke(
                cli, ["upgrade", "--name", self.STACK, "--region", "us-east-1", *flags]
            )

    PRESENT = [
        pytest.param(("limits-provisioner",), id="no-aggregator"),
        pytest.param(("aggregator",), id="no-provisioner"),
        pytest.param((), id="neither"),
        pytest.param(("aggregator", "limits-provisioner"), id="both"),
    ]

    @pytest.mark.parametrize("present", PRESENT)
    def test_upgrade_after_a_version_bump(self, mock_dynamodb, runner: CliRunner, present):
        import asyncio

        from tests.fixtures.moto import create_stack_lambdas, stack_lambda_versions

        asyncio.run(self._seed("0.14.0"))
        create_stack_lambdas(self.STACK, *present)

        result = self._upgrade(runner)

        assert result.exit_code == 0, result.output
        assert asyncio.run(self._stamp()) == "0.15.0"
        assert stack_lambda_versions(self.STACK) == dict.fromkeys(present, "0.15.0")

    @pytest.mark.parametrize("flags", [(), ("--force",)], ids=["plain", "force"])
    def test_upgrade_applies_the_template_before_any_push(
        self, mock_dynamodb, runner: CliRunner, flags
    ) -> None:
        """Against a real repository: the connect never auto-updates the
        Lambdas, so the template step runs before the first push (#752)."""
        import asyncio

        from tests.fixtures.moto import create_stack_lambdas, stack_lambda_versions
        from zae_limiter.infra.stack_manager import StackManager
        from zae_limiter.repository import Repository

        asyncio.run(self._seed("0.14.0"))
        create_stack_lambdas(self.STACK, "aggregator", "limits-provisioner")

        def versions_at_apply(_self: StackManager) -> dict:
            # What the functions ran when the template was applied.
            seen.append(stack_lambda_versions(self.STACK))
            return {"status": "applied", "changes": []}

        seen: list[dict] = []
        with (
            patch.object(StackManager, "apply_template", autospec=True) as apply,
            patch.object(
                Repository, "_perform_lambda_update", new_callable=AsyncMock
            ) as auto_update,
        ):
            apply.side_effect = versions_at_apply
            result = self._upgrade(runner, *flags)

        assert result.exit_code == 0, result.output
        auto_update.assert_not_called()
        assert seen == [{"aggregator": None, "limits-provisioner": None}]
        assert stack_lambda_versions(self.STACK) == {
            "aggregator": "0.15.0",
            "limits-provisioner": "0.15.0",
        }
        assert asyncio.run(self._stamp()) == "0.15.0"

    @pytest.mark.parametrize("present", PRESENT)
    def test_forced_upgrade_reports_each_skip(self, mock_dynamodb, runner: CliRunner, present):
        """With --force the CLI's own steps run too, and say what they skipped."""
        import asyncio

        from tests.fixtures.moto import create_stack_lambdas, stack_lambda_versions

        asyncio.run(self._seed("0.15.0"))
        create_stack_lambdas(self.STACK, *present)

        result = self._upgrade(runner, "--force")

        assert result.exit_code == 0, result.output
        assert "Upgrade complete" in result.output
        assert asyncio.run(self._stamp()) == "0.15.0"
        assert stack_lambda_versions(self.STACK) == dict.fromkeys(present, "0.15.0")
        assert ("Lambda code deployed" in result.output) is ("aggregator" in present)
        assert ("No aggregator Lambda on this stack, skipped" in result.output) is (
            "aggregator" not in present
        )
        assert ("Provisioner code deployed" in result.output) is ("limits-provisioner" in present)
        assert ("No provisioner Lambda on this stack, skipped" in result.output) is (
            "limits-provisioner" not in present
        )

    def test_a_probe_that_cannot_tell_still_pushes(self, mock_dynamodb, runner: CliRunner):
        """A probe that cannot tell skips nothing: the aggregator push is
        attempted and only its ResourceNotFoundException proves absence."""
        import asyncio

        from tests.fixtures.moto import create_stack_lambdas, stack_lambda_versions

        asyncio.run(self._seed("0.15.0"))
        create_stack_lambdas(self.STACK, "limits-provisioner")

        with patch(
            "zae_limiter.infra.stack_manager.lambda_function_exists",
            new_callable=AsyncMock,
            return_value=None,
        ):
            result = self._upgrade(runner, "--force")

        assert result.exit_code == 0, result.output
        assert "No aggregator Lambda on this stack, skipped" in result.output
        assert stack_lambda_versions(self.STACK) == {"limits-provisioner": "0.15.0"}

    def test_a_failed_push_exits_1_and_stamps_nothing(self, mock_dynamodb, runner: CliRunner):
        """Any failure other than absence (here AccessDenied on the push, behind
        a probe that could not tell) is a failure: exit 1 with the reason, and
        the record keeps the version it had."""
        import asyncio

        from tests.fixtures.moto import create_stack_lambdas

        asyncio.run(self._seed("0.14.0"))
        create_stack_lambdas(self.STACK, "aggregator", "limits-provisioner")

        with (
            patch(
                "zae_limiter.infra.stack_manager.lambda_function_exists",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "zae_limiter.infra.stack_manager.StackManager.deploy_lambda_code",
                new_callable=AsyncMock,
                side_effect=StackOperationError(
                    stack_name=self.STACK,
                    reason="Lambda deployment failed (AccessDeniedException): denied",
                ),
            ),
        ):
            result = self._upgrade(runner)

        assert result.exit_code == 1
        assert "Lambda deployment failed (AccessDeniedException)" in result.output
        assert asyncio.run(self._stamp()) == "0.14.0"


class TestClientMinVersionSurvivesTheCli:
    """``deploy`` and ``upgrade`` keep a raised ``client_min_version`` (#638 C).

    Moto-backed: the record write is real, only the Lambda/CloudFormation calls
    are mocked, so these pin what lands in the table rather than a call shape.
    """

    TABLE = "rate-limits"

    @staticmethod
    def _manager() -> Mock:
        manager = TestCLI._deploy_stack_manager_mock()
        manager.ensure_tags = AsyncMock(return_value=False)
        return manager

    async def _seed(self, lambda_version: str, client_min_version: str) -> None:
        from zae_limiter.repository import Repository
        from zae_limiter.version import get_schema_version

        repo = Repository(self.TABLE, "us-east-1", None, _skip_deprecation_warning=True)
        try:
            await repo.create_table()
            await repo._register_namespace("default")
            await repo.set_version_record(
                schema_version=get_schema_version(),
                lambda_version=lambda_version,
                client_min_version=client_min_version,
            )
        finally:
            await repo.close()

    async def _record(self) -> dict:
        from zae_limiter.repository import Repository

        repo = Repository(self.TABLE, "us-east-1", None, _skip_deprecation_warning=True)
        try:
            record = await repo.get_version_record()
        finally:
            await repo.close()
        assert record is not None
        return record

    def test_deploy_keeps_a_raised_minimum(self, mock_dynamodb, runner: CliRunner) -> None:
        import asyncio

        asyncio.run(self._seed("0.15.0", "0.15.0"))
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.cli.StackManager", return_value=self._manager()),
        ):
            result = runner.invoke(cli, ["deploy", "--name", self.TABLE, "--region", "us-east-1"])
        assert result.exit_code == 0, result.output
        record = asyncio.run(self._record())
        assert record["lambda_version"] == "0.15.1"
        assert record["client_min_version"] == "0.15.0"

    def test_upgrade_keeps_a_raised_minimum(self, mock_dynamodb, runner: CliRunner) -> None:
        import asyncio

        asyncio.run(self._seed("0.15.0", "0.15.0"))
        manager = self._manager()
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
            # upgrade opens with auto_update, which updates the Lambdas too
            patch("zae_limiter.infra.stack_manager.StackManager", return_value=manager),
        ):
            result = runner.invoke(
                cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1", "--force"]
            )
        assert result.exit_code == 0, result.output
        record = asyncio.run(self._record())
        assert record["lambda_version"] == "0.15.1"
        assert record["client_min_version"] == "0.15.0"

    @pytest.mark.parametrize(
        ("created", "flags", "aggregator", "provisioner", "expected", "pushed"),
        [
            # a stack this deploy created holds only this build's Lambdas
            (True, [], True, True, "0.15.1", (1, 1)),
            # both functions' code pushed
            (False, [], True, True, "0.15.1", (1, 1)),
            # aggregator pushed, but deploy never touches a function it does
            # not push: the old provisioner is still live
            (False, ["--no-provisioner"], True, True, "0.14.0", (1, 0)),
            (
                False,
                ["--no-iam", "--aggregator-role-arn", "arn:aws:iam::123456789012:role/x"],
                True,
                True,
                "0.14.0",
                (1, 0),
            ),
            # aggregator pushed, no provisioner on the stack
            (False, ["--no-provisioner"], True, False, "0.15.1", (1, 0)),
            # aggregator pushed, the provisioner probe cannot tell
            (False, ["--no-provisioner"], True, None, "0.14.0", (1, 0)),
            # no aggregator, provisioner code pushed
            (False, ["--no-aggregator"], False, True, "0.15.1", (0, 1)),
            # an old aggregator is left alone
            (False, ["--no-aggregator"], True, True, "0.14.0", (0, 1)),
            # the aggregator probe cannot tell
            (False, ["--no-aggregator"], None, True, "0.14.0", (0, 1)),
            # neither pushed: both must be absent
            (False, ["--no-aggregator", "--no-provisioner"], False, True, "0.14.0", (0, 0)),
            (False, ["--no-aggregator", "--no-iam"], False, True, "0.14.0", (0, 0)),
            (False, ["--no-aggregator", "--no-provisioner"], False, False, "0.15.1", (0, 0)),
            (False, ["--no-aggregator", "--no-provisioner"], False, None, "0.14.0", (0, 0)),
        ],
    )
    def test_deploy_stamps_only_when_no_older_lambda_can_remain(
        self,
        mock_dynamodb,
        runner: CliRunner,
        created,
        flags,
        aggregator,
        provisioner,
        expected,
        pushed,
    ) -> None:
        """deploy on an existing stack pushes code but adds and removes no
        functions, so it may claim this build only when the stack was created
        now, or both the aggregator and the provisioner are current — pushed
        in this run, or absent (#638). The reset_after gate trusts the stamp."""
        import asyncio

        asyncio.run(self._seed("0.14.0", "0.0.0"))
        manager = self._manager()
        manager.create_stack = AsyncMock(
            return_value={"status": "CREATE_COMPLETE", **({"created": True} if created else {})}
        )
        manager.aggregator_exists = AsyncMock(return_value=aggregator)
        manager.provisioner_exists = AsyncMock(return_value=provisioner)
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(
                cli, ["deploy", "--name", self.TABLE, "--region", "us-east-1", *flags]
            )
        assert result.exit_code == 0, result.output
        assert asyncio.run(self._record())["lambda_version"] == expected
        assert (
            manager.deploy_lambda_code.await_count,
            manager.deploy_provisioner_code.await_count,
        ) == pushed

    def test_redeploying_a_no_aggregator_stack_is_the_way_out(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """The #638 fix-round-2 repro, end to end: a v0.14-stamped stack with
        no aggregator is redeployed by v0.15, then opens with auto_update and
        stores a reset_after limit — without ever pushing aggregator code, for
        there is none to push to."""
        import asyncio
        from datetime import timedelta

        from zae_limiter import Limit
        from zae_limiter.repository import Repository

        asyncio.run(self._seed("0.14.0", "0.0.0"))
        manager = self._manager()
        manager.create_stack = AsyncMock(return_value={"status": "UPDATE_COMPLETE"})
        manager.aggregator_exists = AsyncMock(return_value=False)
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(
                cli,
                ["deploy", "--name", self.TABLE, "--region", "us-east-1", "--no-aggregator"],
            )
        assert result.exit_code == 0, result.output
        assert asyncio.run(self._record())["lambda_version"] == "0.15.1"

        async def use() -> list[str]:
            repo = await Repository.open("default", stack=self.TABLE, region="us-east-1")
            try:
                session = Limit.quota("session", 5, reset_after=timedelta(hours=1))
                await repo.set_limits("u", [session], resource="r")
                return [limit.name for limit in await repo.get_limits("u", resource="r")]
            finally:
                await repo.close()

        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.infra.stack_manager.StackManager") as no_updates,
        ):
            assert asyncio.run(use()) == ["session"]
        no_updates.assert_not_called()

    def test_upgrade_leaves_a_known_current_stack_alone(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """The counterpart of the unknown case: a known, current stamp is up
        to date and nothing is pushed."""
        import asyncio

        asyncio.run(self._seed("0.15.0", "0.0.0"))
        manager = self._manager()
        with (
            patch("zae_limiter.__version__", "0.15.0"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1"])
        assert result.exit_code == 0, result.output
        assert "already up to date" in result.output
        manager.deploy_lambda_code.assert_not_called()

    def test_upgrade_refreshes_stale_tags_on_a_current_stack(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """open(auto_update=True) pushes Lambda code without touching the
        stack tags, so a current record can sit beside stale tags. upgrade
        refreshes them without pushing code, claiming the record's version."""
        import asyncio

        asyncio.run(self._seed("0.15.1", "0.0.0"))
        manager = self._manager()
        manager.ensure_tags = AsyncMock(return_value=True)
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1"])
        assert result.exit_code == 0, result.output
        assert "already up to date" in result.output
        assert "Stack tags updated" in result.output
        manager.ensure_tags.assert_called_once_with(
            refresh_versions=True, lambda_version="0.15.1", wait=True
        )
        manager.deploy_lambda_code.assert_not_called()
        manager.deploy_provisioner_code.assert_not_called()

    def test_upgrade_on_a_current_stack_survives_a_tag_failure(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """Tags are cosmetic: a failed refresh is a warning, not an error."""
        import asyncio

        asyncio.run(self._seed("0.15.1", "0.0.0"))
        manager = self._manager()
        manager.ensure_tags = AsyncMock(side_effect=Exception("Access denied"))
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1"])
        assert result.exit_code == 0, result.output
        assert "Tag update failed: Access denied" in result.output
        assert asyncio.run(self._record())["lambda_version"] == "0.15.1"

    def test_upgrade_by_an_older_client_leaves_newer_tags_alone(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """An older client is also "up to date" against newer Lambdas, and
        ensure_tags stamps the caller's own version, so refreshing here would
        rewrite zae-limiter:version downwards."""
        import asyncio

        asyncio.run(self._seed("0.16.0", "0.0.0"))
        manager = self._manager()
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1"])
        assert result.exit_code == 0, result.output
        assert "already up to date" in result.output
        manager.ensure_tags.assert_not_called()

    def test_upgrade_updates_an_unknown_lambda_version_without_force(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """Unknown is not "up to date" (#638): the record was initialized by a
        client that deployed no Lambda code."""
        import asyncio

        asyncio.run(self._seed("0.15.0", "0.0.0"))

        async def unknown() -> None:
            from zae_limiter.repository import Repository
            from zae_limiter.version import get_schema_version

            repo = Repository(self.TABLE, "us-east-1", None, _skip_deprecation_warning=True)
            try:
                await repo.set_version_record(schema_version=get_schema_version())
            finally:
                await repo.close()

        asyncio.run(unknown())
        manager = self._manager()
        with (
            patch("zae_limiter.__version__", "0.15.0"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1"])
        assert result.exit_code == 0, result.output
        manager.deploy_lambda_code.assert_called_once()
        assert asyncio.run(self._record())["lambda_version"] == "0.15.0"

    @pytest.mark.parametrize("command", ["check", "version"])
    def test_reporting_commands_report_a_client_below_the_minimum(
        self, mock_dynamodb, runner: CliRunner, command
    ) -> None:
        import asyncio

        asyncio.run(self._seed("0.16.0", "0.16.0"))
        with patch("zae_limiter.__version__", "0.15.0"):
            result = runner.invoke(cli, [command, "--name", self.TABLE, "--region", "us-east-1"])
        assert result.exit_code == 1
        assert "0.16.0" in result.output  # the report was printed
        assert "INCOMPATIBLE" in result.output
        assert "below minimum required version 0.16.0" in result.output

    def test_upgrade_by_a_client_below_the_minimum_is_refused(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """It would otherwise put older Lambdas back — the v0.14 hole, closed
        for every client from v0.15 on."""
        import asyncio

        asyncio.run(self._seed("0.16.0", "0.16.0"))
        manager = self._manager()
        with (
            patch("zae_limiter.__version__", "0.15.0"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(
                cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1", "--force"]
            )
        assert result.exit_code == 1
        assert "below minimum required version 0.16.0" in result.output
        manager.deploy_lambda_code.assert_not_called()
        assert asyncio.run(self._record())["lambda_version"] == "0.16.0"

    def test_upgrade_from_a_tagless_checkout_is_a_noop_without_force(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """A checkout with no git tags builds as ``0.1.devN+g<sha>`` (#655),
        which reads as the real version ``0.1.0-dev`` — well below the
        deployed Lambda's real tag — so ``upgrade`` sees nothing newer to
        push and reports "already up to date", exactly as
        ``test_upgrade_leaves_a_known_current_stack_alone`` does for a real
        client. This is on the default, unratcheted minimum (``0.0.0``);
        see the refusal test below for a ratcheted one."""
        import asyncio

        asyncio.run(self._seed("0.15.0", "0.0.0"))
        manager = self._manager()
        with (
            patch("zae_limiter.__version__", "0.1.dev1+ge76be3284"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1"])
        assert result.exit_code == 0, result.output
        assert "already up to date" in result.output
        manager.deploy_lambda_code.assert_not_called()
        assert asyncio.run(self._record())["lambda_version"] == "0.15.0"

    def test_upgrade_from_a_tagless_checkout_is_refused_by_a_ratcheted_minimum(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        """Option A, fail closed: unlike the no-op above, a stack whose
        minimum was raised (the ``reset_after`` ratchet, #638) refuses a
        tagless client's ``0.1.0-dev`` read exactly as it refuses a real
        old client — before ``upgrade``'s own "already up to date" check
        even runs, since ``_connect()``/``open()`` raises first."""
        import asyncio

        asyncio.run(self._seed("0.15.0", "0.15.0"))
        manager = self._manager()
        with (
            patch("zae_limiter.__version__", "0.1.dev1+ge76be3284"),
            patch("zae_limiter.cli.StackManager", return_value=manager),
        ):
            result = runner.invoke(
                cli, ["upgrade", "--name", self.TABLE, "--region", "us-east-1", "--force"]
            )
        assert result.exit_code == 1
        assert "below minimum required version 0.15.0" in result.output
        manager.deploy_lambda_code.assert_not_called()
        assert asyncio.run(self._record())["lambda_version"] == "0.15.0"


class TestReportingCommandsAreReadOnly:
    """``check`` and ``version`` report; they never write (#646).

    Both used to go through ``Repository.open()``, which pushes Lambda code
    when the deployed version is behind, deploys a missing stack and registers
    a missing namespace — all before the report is printed. Moto-backed, with
    every ``StackManager`` mocked, so a write shows up as either a call on the
    manager or a changed table.
    """

    TABLE = "rate-limits"

    async def _table(self, *, namespace: bool, record: dict[str, str] | None) -> None:
        from zae_limiter.repository import Repository

        repo = Repository(self.TABLE, "us-east-1", None, _skip_deprecation_warning=True)
        try:
            await repo.create_table()
            if namespace:
                await repo._register_namespace("default")
            if record is not None:
                await repo.set_version_record(**record)
        finally:
            await repo.close()

    async def _items(self) -> list[dict]:
        from zae_limiter.repository import Repository

        repo = Repository(self.TABLE, "us-east-1", None, _skip_deprecation_warning=True)
        try:
            client = await repo._get_client()
            return (await client.scan(TableName=self.TABLE))["Items"]
        finally:
            await repo.close()

    async def _tables(self) -> list[str]:
        from zae_limiter.repository import Repository

        repo = Repository(self.TABLE, "us-east-1", None, _skip_deprecation_warning=True)
        try:
            client = await repo._get_client()
            return (await client.list_tables())["TableNames"]
        finally:
            await repo.close()

    def _invoke(self, runner: CliRunner, command: str) -> tuple[object, Mock]:
        manager = TestCLI._deploy_stack_manager_mock()
        stack_manager = Mock(return_value=manager)
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.infra.stack_manager.StackManager", stack_manager),
            patch("zae_limiter.cli.StackManager", stack_manager),
        ):
            result = runner.invoke(cli, [command, "--name", self.TABLE, "--region", "us-east-1"])
        return result, stack_manager

    def _invoke_status(self, runner: CliRunner, cfn_status: str | None) -> tuple[object, Mock]:
        """``status`` reads the stack through ``cli.StackManager`` by design, so
        that one answers ``get_stack_status``; the provisioning path's
        ``StackManager`` (the one ``open()`` imports) must never be touched."""
        reader = TestCLI._deploy_stack_manager_mock()
        reader.get_stack_status = AsyncMock(return_value=cfn_status)
        provisioner = Mock(return_value=TestCLI._deploy_stack_manager_mock())
        with (
            patch("zae_limiter.__version__", "0.15.1"),
            patch("zae_limiter.infra.stack_manager.StackManager", provisioner),
            patch("zae_limiter.cli.StackManager", Mock(return_value=reader)),
        ):
            result = runner.invoke(cli, ["status", "--name", self.TABLE, "--region", "us-east-1"])
        provisioner.assert_not_called()
        for write in ("create_stack", "deploy_lambda_code", "deploy_provisioner_code"):
            getattr(reader, write).assert_not_called()
        return result, reader

    @pytest.mark.parametrize(
        ("command", "reported"),
        [
            ("check", "Result: COMPATIBLE (update available)"),
            ("version", "Status: COMPATIBLE (Lambda update available)"),
        ],
    )
    def test_a_lambda_behind_the_client_is_reported_not_updated(
        self, mock_dynamodb, runner: CliRunner, command: str, reported: str
    ) -> None:
        import asyncio

        from zae_limiter.version import get_schema_version

        record = {
            "schema_version": get_schema_version(),
            "lambda_version": "0.15.0",
            "client_min_version": "0.0.0",
        }
        asyncio.run(self._table(namespace=True, record=record))
        before = asyncio.run(self._items())

        result, stack_manager = self._invoke(runner, command)

        assert result.exit_code == 0, result.output
        assert reported in result.output
        assert "Lambda update available: 0.15.0 -> 0.15.1" in result.output
        assert "zae-limiter upgrade" in result.output
        stack_manager.assert_not_called()
        stack_manager.return_value.deploy_lambda_code.assert_not_called()
        assert asyncio.run(self._items()) == before

    @pytest.mark.parametrize(
        ("command", "exit_code", "reported"),
        [("check", 1, "Result: NOT INITIALIZED"), ("version", 0, "Not initialized")],
    )
    def test_a_missing_stack_is_reported_not_deployed(
        self, mock_dynamodb, runner: CliRunner, command: str, exit_code: int, reported: str
    ) -> None:
        import asyncio

        result, stack_manager = self._invoke(runner, command)

        assert result.exit_code == exit_code, result.output
        assert reported in result.output
        assert "zae-limiter deploy" in result.output
        stack_manager.assert_not_called()
        assert asyncio.run(self._tables()) == []

    @pytest.mark.parametrize("command", ["check", "version"])
    def test_a_missing_namespace_is_not_registered(
        self, mock_dynamodb, runner: CliRunner, command: str
    ) -> None:
        import asyncio

        from zae_limiter.version import get_schema_version

        record = {
            "schema_version": get_schema_version(),
            "lambda_version": "0.15.1",
            "client_min_version": "0.0.0",
        }
        asyncio.run(self._table(namespace=False, record=record))
        before = asyncio.run(self._items())

        result, stack_manager = self._invoke(runner, command)

        assert result.exit_code == 0, result.output
        assert "COMPATIBLE" in result.output
        stack_manager.assert_not_called()
        assert asyncio.run(self._items()) == before

    @patch("zae_limiter.repository.Repository")
    def test_only_a_missing_table_reads_as_not_initialized(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """Any other read failure is a failed check, never NOT INITIALIZED."""
        from botocore.exceptions import ClientError

        mock_repo = Mock()
        mock_repo.get_version_record = AsyncMock(
            side_effect=ClientError(
                {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "GetItem"
            )
        )
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.return_value = mock_repo

        result = runner.invoke(cli, ["check", "--name", self.TABLE])

        assert result.exit_code == 1
        assert "Check failed" in result.output
        assert "AccessDeniedException" in result.output
        assert "NOT INITIALIZED" not in result.output

    def test_status_reports_a_lambda_behind_the_client_without_updating_it(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        import asyncio

        from zae_limiter.version import get_schema_version

        record = {
            "schema_version": get_schema_version(),
            "lambda_version": "0.15.0",
            "client_min_version": "0.0.0",
        }
        asyncio.run(self._table(namespace=True, record=record))
        before = asyncio.run(self._items())

        result, _ = self._invoke_status(runner, "CREATE_COMPLETE")

        assert result.exit_code == 0, result.output
        assert "Lambda:        0.15.0" in result.output
        assert asyncio.run(self._items()) == before

    def test_status_reports_a_missing_stack_without_deploying_one(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        import asyncio

        result, _ = self._invoke_status(runner, None)

        assert result.exit_code == 1, result.output
        assert "Stack:         Not found" in result.output
        assert "Infrastructure is not available" in result.output
        assert asyncio.run(self._tables()) == []

    def test_status_does_not_register_a_missing_namespace(
        self, mock_dynamodb, runner: CliRunner
    ) -> None:
        import asyncio

        from zae_limiter.version import get_schema_version

        record = {
            "schema_version": get_schema_version(),
            "lambda_version": "0.15.1",
            "client_min_version": "0.0.0",
        }
        asyncio.run(self._table(namespace=False, record=record))
        before = asyncio.run(self._items())

        result, _ = self._invoke_status(runner, "CREATE_COMPLETE")

        assert result.exit_code == 0, result.output
        assert "Infrastructure is ready" in result.output
        assert asyncio.run(self._items()) == before


class TestResetAndTopUpCommands:
    """entity reset / entity top-up (ADR-149, #470)."""

    @staticmethod
    def _writable(mock_repo_class: Mock, **methods: Any) -> Mock:
        mock_repo = Mock()
        for name, value in methods.items():
            setattr(mock_repo, name, AsyncMock(**value))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)
        return mock_repo

    @staticmethod
    def _result(shards: int, amounts: dict[str, int]) -> Any:
        from zae_limiter.models import BucketOperationResult

        return BucketOperationResult("user-123", "gpt-4", shards, amounts)

    @pytest.mark.parametrize("command", [["entity", "reset"], ["entity", "top-up"]])
    def test_help(self, runner: CliRunner, command: list[str]) -> None:
        result = runner.invoke(cli, [*command, "--help"])
        assert result.exit_code == 0
        assert "--resource" in result.output and "--namespace" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_reset_every_limit(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = self._writable(
            mock_repo_class, reset_bucket={"return_value": self._result(2, {"rpm": 40})}
        )
        result = runner.invoke(cli, ["entity", "reset", "user-123", "-r", "gpt-4"])
        assert result.exit_code == 0, result.output
        assert "Reset 'user-123' on 'gpt-4' (2 shards; rpm: +40)" in result.output
        repo.reset_bucket.assert_called_once_with(
            "user-123", "gpt-4", limits=None, idempotency_key=None
        )

    @patch("zae_limiter.repository.Repository")
    def test_reset_named_limits(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = self._writable(
            mock_repo_class, reset_bucket={"return_value": self._result(1, {"session": 9})}
        )
        result = runner.invoke(
            cli,
            [
                *("entity", "reset", "user-123", "-r", "gpt-4", "-l", "session", "-l", "rpm"),
                *("--idempotency-key", "ticket-42"),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Reset 'user-123' on 'gpt-4' (1 shard; session: +9)" in result.output
        repo.reset_bucket.assert_called_once_with(
            "user-123", "gpt-4", limits=["session", "rpm"], idempotency_key="ticket-42"
        )

    @patch("zae_limiter.repository.Repository")
    def test_reset_of_a_missing_bucket(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        self._writable(mock_repo_class, reset_bucket={"return_value": self._result(0, {})})
        result = runner.invoke(cli, ["entity", "reset", "user-123", "-r", "gpt-4"])
        assert result.exit_code == 0, result.output
        assert "Nothing to reset" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_reset_failure_exits_1(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        self._writable(mock_repo_class, reset_bucket={"side_effect": RuntimeError("boom")})
        result = runner.invoke(cli, ["entity", "reset", "user-123", "-r", "gpt-4"])
        assert result.exit_code == 1
        assert "Failed to reset bucket: boom" in result.output

    def test_reset_needs_a_resource(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["entity", "reset", "user-123"])
        assert result.exit_code != 0
        assert "--resource" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_top_up(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = self._writable(
            mock_repo_class,
            top_up={"return_value": self._result(1, {"session": 5000, "rpd": 7})},
        )
        result = runner.invoke(
            cli,
            [
                *("entity", "top-up", "user-123", "-r", "gpt-4"),
                *("--add", "session:5,000", "--add", "rpd:3", "-a", "rpd:4"),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Topped up 'user-123' on 'gpt-4' (1 shard; rpd: +7, session: +5,000)" in (
            result.output
        )
        assert "less than asked" not in result.output
        repo.top_up.assert_called_once_with(
            "user-123", "gpt-4", {"session": 5000, "rpd": 7}, idempotency_key=None
        )

    @patch("zae_limiter.repository.Repository")
    def test_top_up_passes_the_idempotency_key(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        repo = self._writable(mock_repo_class, top_up={"return_value": self._result(1, {"rpd": 1})})
        result = runner.invoke(
            cli,
            [
                *("entity", "top-up", "user-123", "-r", "gpt-4", "--add", "rpd:1"),
                *("--idempotency-key", "order-9"),
            ],
        )
        assert result.exit_code == 0, result.output
        repo.top_up.assert_called_once_with(
            "user-123", "gpt-4", {"rpd": 1}, idempotency_key="order-9"
        )

    @patch("zae_limiter.repository.Repository")
    def test_top_up_granted_less_says_so(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        self._writable(mock_repo_class, top_up={"return_value": self._result(1, {"rpm": 2})})
        result = runner.invoke(
            cli, ["entity", "top-up", "user-123", "-r", "gpt-4", "--add", "rpm:10"]
        )
        assert result.exit_code == 0, result.output
        assert "rpm granted less than asked" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_top_up_that_writes_nothing_says_so(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        """A dripping-only top-up of an entity with no bucket writes nothing."""
        self._writable(mock_repo_class, top_up={"return_value": self._result(0, {"rpm": 0})})
        result = runner.invoke(
            cli, ["entity", "top-up", "user-123", "-r", "gpt-4", "--add", "rpm:10"]
        )
        assert result.exit_code == 0, result.output
        assert (
            "Nothing to top up: 'user-123' has no bucket for 'gpt-4', "
            "and a dripping limit starts full"
        ) in result.output
        assert "Topped up" not in result.output
        assert "rpm granted less than asked" in result.output

    @pytest.mark.parametrize("value", ["rpm", ":5", "rpm:five", "rpm:0", "rpm:-3"])
    def test_top_up_rejects_a_malformed_addition(self, runner: CliRunner, value: str) -> None:
        result = runner.invoke(cli, ["entity", "top-up", "user-123", "-r", "gpt-4", "--add", value])
        assert result.exit_code != 0
        assert "Invalid value" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_top_up_refused_by_the_gate_exits_1(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        from zae_limiter.exceptions import VersionMismatchError

        refusal = VersionMismatchError(
            client_version="0.17.0",
            schema_version="1.0.0",
            lambda_version="0.16.0",
            message="Refusing to top up a quota above its plan: run 'zae-limiter upgrade'",
            can_auto_update=True,
        )
        self._writable(mock_repo_class, top_up={"side_effect": refusal})
        result = runner.invoke(
            cli, ["entity", "top-up", "user-123", "-r", "gpt-4", "--add", "rpd:1"]
        )
        assert result.exit_code == 1
        assert "Failed to top up bucket" in result.output
        assert "zae-limiter upgrade" in result.output


class TestCollapseShardsCommands:
    """entity collapse-shards / entity list-over-sharded (ADR-157, #747)."""

    @staticmethod
    def _writable(mock_repo_class: Mock, **methods: Any) -> Mock:
        mock_repo = Mock()
        for name, value in methods.items():
            setattr(mock_repo, name, AsyncMock(**value))
        mock_repo.close = AsyncMock(return_value=None)
        mock_repo_class.open = AsyncMock(return_value=mock_repo)
        return mock_repo

    @staticmethod
    def _result(from_count: int, drained: int, remaining: int = 0) -> Any:
        from zae_limiter.models import ShardCollapseResult

        return ShardCollapseResult("user-123", "gpt-4", from_count, drained, remaining)

    @pytest.mark.parametrize(
        "command", [["entity", "collapse-shards"], ["entity", "list-over-sharded"]]
    )
    def test_help(self, runner: CliRunner, command: list[str]) -> None:
        result = runner.invoke(cli, [*command, "--help"])
        assert result.exit_code == 0
        assert "--threshold" in result.output and "--namespace" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_collapse_one_bucket(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = self._writable(
            mock_repo_class, collapse_shards={"return_value": self._result(64, 63)}
        )
        result = runner.invoke(
            cli, ["entity", "collapse-shards", "user-123", "-r", "gpt-4", "--yes"]
        )
        assert result.exit_code == 0, result.output
        assert "Collapsed 'user-123' on 'gpt-4' (64 -> 1 shards; 63 deleted)" in result.output
        repo.collapse_shards.assert_called_once_with("user-123", "gpt-4")

    @patch("zae_limiter.repository.Repository")
    def test_collapse_asks_first_and_can_be_declined(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        repo = self._writable(
            mock_repo_class, collapse_shards={"return_value": self._result(64, 63)}
        )
        declined = runner.invoke(
            cli, ["entity", "collapse-shards", "user-123", "-r", "gpt-4"], input="n\n"
        )
        assert declined.exit_code != 0
        repo.collapse_shards.assert_not_called()
        accepted = runner.invoke(
            cli, ["entity", "collapse-shards", "user-123", "-r", "gpt-4"], input="y\n"
        )
        assert accepted.exit_code == 0, accepted.output
        repo.collapse_shards.assert_called_once()

    @patch("zae_limiter.repository.Repository")
    def test_a_bucket_that_is_one_shard_is_left_alone(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        self._writable(mock_repo_class, collapse_shards={"return_value": self._result(1, 0)})
        result = runner.invoke(cli, ["entity", "collapse-shards", "u", "-r", "gpt-4", "-y"])
        assert result.exit_code == 0, result.output
        assert "Nothing to collapse" in result.output

    @pytest.mark.parametrize(("remaining", "code"), [(0, 0), (2, 1)])
    @patch("zae_limiter.repository.Repository")
    def test_a_rerun_reports_the_shards_it_finished(
        self, mock_repo_class: Mock, runner: CliRunner, remaining: int, code: int
    ) -> None:
        """Shard 0 already stores 1, yet the rerun drained leftovers: not "nothing"."""
        self._writable(
            mock_repo_class, collapse_shards={"return_value": self._result(1, 5, remaining)}
        )
        result = runner.invoke(cli, ["entity", "collapse-shards", "u", "-r", "gpt-4", "-y"])
        assert result.exit_code == code, result.output
        assert ("Resumed" if remaining else "Finished") in result.output
        assert "5 leftover shards deleted" in result.output
        assert "Nothing to collapse" not in result.output
        assert ("2 left, run the command again" in result.output) == bool(remaining)

    @patch("zae_limiter.repository.Repository")
    def test_an_unfinished_collapse_exits_1_and_says_to_run_again(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        self._writable(mock_repo_class, collapse_shards={"return_value": self._result(64, 60, 3)})
        result = runner.invoke(cli, ["entity", "collapse-shards", "u", "-r", "gpt-4", "-y"])
        assert result.exit_code == 1
        assert "3 left, run the command again" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_a_failure_exits_1(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        self._writable(mock_repo_class, collapse_shards={"side_effect": RuntimeError("boom")})
        result = runner.invoke(cli, ["entity", "collapse-shards", "u", "-r", "gpt-4", "-y"])
        assert result.exit_code == 1
        assert "Failed to collapse 'u' on 'gpt-4': boom" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_all_collapses_each_listed_bucket_and_keeps_going_after_a_failure(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        repo = self._writable(
            mock_repo_class,
            list_over_sharded_buckets={"return_value": [("a", "gpt-4", 2048), ("b", "gpt-4", 64)]},
            collapse_shards={"side_effect": [RuntimeError("boom"), self._result(64, 63)]},
        )
        result = runner.invoke(cli, ["entity", "collapse-shards", "--all", "--yes"])
        assert result.exit_code == 1
        assert "Failed to collapse 'a' on 'gpt-4': boom" in result.output
        assert "Collapsed 'b' on 'gpt-4' (64 -> 1 shards; 63 deleted)" in result.output
        repo.list_over_sharded_buckets.assert_called_once_with(32)
        assert repo.collapse_shards.await_count == 2

    @patch("zae_limiter.repository.Repository")
    def test_all_with_nothing_to_do(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        self._writable(mock_repo_class, list_over_sharded_buckets={"return_value": []})
        result = runner.invoke(
            cli, ["entity", "collapse-shards", "--all", "--yes", "--threshold", "8"]
        )
        assert result.exit_code == 0, result.output
        assert "No bucket stores more than 8 shards" in result.output

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            ([], "either ENTITY_ID with --resource, or --all"),
            (["u"], "--resource is required"),
            (["--all", "--yes", "u"], "either ENTITY_ID with --resource, or --all"),
            (["--all", "--yes", "-r", "gpt-4"], "--resource cannot be used with --all"),
            (["--all"], "pass --yes"),
        ],
    )
    def test_bad_usage(self, runner: CliRunner, args: list[str], message: str) -> None:
        result = runner.invoke(cli, ["entity", "collapse-shards", *args])
        assert result.exit_code == 2
        assert message in result.output

    @patch("zae_limiter.repository.Repository")
    def test_list_over_sharded(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = Mock()
        repo.list_over_sharded_buckets = AsyncMock(
            return_value=[("user-1", "gpt-4", 2048), ("user-2", "claude", 64)]
        )
        repo.close = AsyncMock()
        _serve_read_only(mock_repo_class, repo)
        result = runner.invoke(cli, ["entity", "list-over-sharded"])
        assert result.exit_code == 0, result.output
        assert "user-1\tgpt-4\t2048" in result.output
        assert "user-2\tclaude\t64" in result.output
        repo.list_over_sharded_buckets.assert_called_once_with(32)

    @patch("zae_limiter.repository.Repository")
    def test_list_over_sharded_with_none(self, mock_repo_class: Mock, runner: CliRunner) -> None:
        repo = Mock()
        repo.list_over_sharded_buckets = AsyncMock(return_value=[])
        repo.close = AsyncMock()
        _serve_read_only(mock_repo_class, repo)
        result = runner.invoke(cli, ["entity", "list-over-sharded", "--threshold", "4"])
        assert result.exit_code == 0, result.output
        assert "No bucket stores more than 4 shards" in result.output

    @patch("zae_limiter.repository.Repository")
    def test_list_over_sharded_failure_exits_1(
        self, mock_repo_class: Mock, runner: CliRunner
    ) -> None:
        repo = Mock()
        repo.list_over_sharded_buckets = AsyncMock(side_effect=RuntimeError("boom"))
        repo.close = AsyncMock()
        _serve_read_only(mock_repo_class, repo)
        result = runner.invoke(cli, ["entity", "list-over-sharded"])
        assert result.exit_code == 1
        assert "Failed to list over-sharded buckets: boom" in result.output
