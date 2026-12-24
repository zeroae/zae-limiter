"""Build Lambda deployment packages for zae-limiter aggregator.

Uses aws-lambda-builders to install the ``[lambda]`` extra pip dependencies
(aws-lambda-powertools) for the Lambda target platform (Linux x86_64), then
copies the ``zae_limiter_aggregator`` package and a minimal ``zae_limiter``
stub (``schema.py``, ``bucket.py``, ``models.py``, ``exceptions.py``,
``schedule.py``, ``fill_instant.py``, ``fill_sync.py``, ``shard_raise.py``,
``write_errors.py``) into the artifact.  This ensures:

1. Cross-platform builds work (macOS/Windows host → Linux Lambda)
2. The deployed code matches what's installed locally (dev versions work)
3. The Lambda zip is small (~1-2 MB) — no aiobotocore, aiohttp, click, etc.
"""

import importlib.metadata
import io
import shutil
import stat
import sys
import tempfile
import zipfile
from pathlib import Path


def _get_runtime_requirements() -> list[str]:
    """Read ``[lambda]`` extra dependencies from installed zae-limiter metadata.

    Only returns the ``lambda`` extra dependencies (e.g. aws-lambda-powertools).
    Core dependencies like aiobotocore, boto3, click are *not* needed inside the
    Lambda because the aggregator only uses boto3 (provided by the runtime)
    and aws-lambda-powertools.

    Returns:
        List of PEP 508 dependency strings (e.g. ["aws-lambda-powertools>=2.0.0"])
    """
    requires = importlib.metadata.requires("zae_limiter")
    if requires is None:
        return []

    result = []
    for r in requires:
        if "extra == 'lambda'" in r:
            # Lambda extra dependency — strip the marker
            dep = r.split(";")[0].strip()
            result.append(dep)
    return result


def write_lambda_zip(zf: zipfile.ZipFile, artifacts_dir: Path) -> None:
    """Add every file under ``artifacts_dir`` to ``zf`` with Lambda-safe modes.

    ``ZipFile.write`` copies each file's on-disk mode into the archive, and
    Lambda extracts the archive as-is but runs the handler as a non-root
    user. A file stored ``0600`` — anything installed or generated under a
    restrictive umask such as ``077`` — is then unreadable at cold start:
    ``PermissionError: [Errno 13] Permission denied:
    '/var/task/zae_limiter_provisioner/__init__.py'``. Every entry is
    therefore stored world-readable: ``0755`` if the source carries any
    execute bit, ``0644`` otherwise.

    Args:
        zf: Open, writable zip archive
        artifacts_dir: Directory whose contents become the archive root
    """
    for file_path in sorted(artifacts_dir.rglob("*")):
        if not file_path.is_file():
            continue
        info = zipfile.ZipInfo.from_file(file_path, file_path.relative_to(artifacts_dir))
        mode = 0o755 if file_path.stat().st_mode & 0o111 else 0o644
        info.external_attr = (stat.S_IFREG | mode) << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        with file_path.open("rb") as src, zf.open(info, "w") as dst:
            shutil.copyfileobj(src, dst)


def build_lambda_package() -> bytes:
    """Build Lambda deployment package with cross-platform dependencies.

    Installs ``[lambda]`` extra dependencies via aws-lambda-builders, then
    copies:
    - ``zae_limiter_aggregator/`` (all .py files)
    - ``zae_limiter/__init__.py`` (empty stub — makes it a valid package)
    - ``zae_limiter/schema.py`` (full copy; imports ``schedule`` for the
      bucket-TTL reset horizon, #532)
    - ``zae_limiter/bucket.py`` (refill math for aggregator refill)
    - ``zae_limiter/models.py`` (dataclasses used by bucket.py)
    - ``zae_limiter/exceptions.py`` (exceptions used by models.py)
    - ``zae_limiter/schedule.py`` (cron evaluation for scheduled limits, #222)
    - ``zae_limiter/fill_instant.py`` (fill-instant arithmetic, imported by
      bucket.py and processor.py, #818)
    - ``zae_limiter/fill_sync.py`` and ``zae_limiter/shard_raise.py`` (the
      dripping-bucket raise, ADR-156, #821; ``shard_raise`` imports
      ``fill_sync``)
    - ``zae_limiter/write_errors.py`` (how a failed write is classified and
      logged, shared with the client's raise, #866)

    The full ``zae_limiter`` package is *not* included (it depends on
    aiobotocore which is not needed by the aggregator).

    Returns:
        Zip file contents as bytes
    """

    from aws_lambda_builders.architecture import X86_64
    from aws_lambda_builders.builder import LambdaBuilder

    with tempfile.TemporaryDirectory() as temp_root:
        temp_path = Path(temp_root)
        source_dir = temp_path / "source"
        artifacts_dir = temp_path / "artifacts"
        scratch_dir = temp_path / "scratch"

        source_dir.mkdir()
        artifacts_dir.mkdir()
        scratch_dir.mkdir()

        # Write requirements.txt with [lambda] extra deps only
        requirements = _get_runtime_requirements()
        requirements_txt = source_dir / "requirements.txt"
        requirements_txt.write_text("\n".join(requirements) + "\n")

        # aws-lambda-builders requires a source directory; create minimal placeholder
        (source_dir / "__init__.py").touch()

        # Install dependencies for the Lambda target platform
        runtime = f"python{sys.version_info.major}.{sys.version_info.minor}"
        builder = LambdaBuilder(
            language="python",
            dependency_manager="pip",
            application_framework=None,
        )
        builder.build(
            source_dir=str(source_dir),
            artifacts_dir=str(artifacts_dir),
            scratch_dir=str(scratch_dir),
            manifest_path=str(requirements_txt),
            runtime=runtime,
            architecture=X86_64,
        )

        # Remove the placeholder __init__.py from artifacts
        placeholder = artifacts_dir / "__init__.py"
        if placeholder.exists():
            placeholder.unlink()

        # Copy the zae_limiter_aggregator package into artifacts
        import zae_limiter_aggregator

        aggregator_path = Path(zae_limiter_aggregator.__file__).parent
        dest_aggregator = artifacts_dir / "zae_limiter_aggregator"

        # Remove any pip-installed copy to use local version
        if dest_aggregator.exists():
            shutil.rmtree(dest_aggregator)

        for src_file in aggregator_path.rglob("*.py"):
            rel = src_file.relative_to(aggregator_path)
            dst = dest_aggregator / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst)

        # Copy minimal zae_limiter stub (schema.py + empty __init__.py)
        import zae_limiter

        zae_limiter_path = Path(zae_limiter.__file__).parent
        dest_zae_limiter = artifacts_dir / "zae_limiter"

        # Remove any pip-installed zae_limiter (from deps resolution)
        if dest_zae_limiter.exists():
            shutil.rmtree(dest_zae_limiter)

        dest_zae_limiter.mkdir(parents=True, exist_ok=True)

        # Empty __init__.py — avoids importing aiobotocore when resolving
        # `from zae_limiter.schema import ...`
        (dest_zae_limiter / "__init__.py").write_text("")

        # Full copy of schema.py. Its only intra-package import is
        # `schedule` (reset-schedule TTL horizons, #532), vendored below.
        schema_src = zae_limiter_path / "schema.py"
        shutil.copy2(schema_src, dest_zae_limiter / "schema.py")

        # bucket.py — refill math for aggregator-assisted refill (Issue #317)
        shutil.copy2(zae_limiter_path / "bucket.py", dest_zae_limiter / "bucket.py")

        # models.py — dataclasses used by bucket.py (pure stdlib deps)
        shutil.copy2(zae_limiter_path / "models.py", dest_zae_limiter / "models.py")

        # exceptions.py — exceptions used by models.py. Imports schedule.py for
        # a quota's `resets_at_ms` in `RateLimitExceeded.as_dict()` (#545);
        # otherwise stdlib only.
        shutil.copy2(zae_limiter_path / "exceptions.py", dest_zae_limiter / "exceptions.py")

        # schedule.py — cron evaluation for scheduled limits (#222). Needed by
        # processor.py directly, by models.py, which imports ScheduleEntry
        # from it, and by exceptions.py (#545); an unvendored copy is an
        # ImportError at cold start. Its only
        # non-stdlib dependency is cronsim, which the [lambda] extra installs.
        shutil.copy2(zae_limiter_path / "schedule.py", dest_zae_limiter / "schedule.py")

        # fill_instant.py — fill-instant arithmetic (ADR-154, #818), imported by
        # bucket.py and processor.py. Pure: its only intra-package import is
        # `schedule`, vendored above.
        shutil.copy2(zae_limiter_path / "fill_instant.py", dest_zae_limiter / "fill_instant.py")

        # shard_raise.py — the dripping-bucket raise (ADR-156, #821), shared
        # with the client so both send the same transaction; it imports
        # fill_sync.py for one limit's schedule. Pure: schema, schedule and
        # fill_instant are vendored above.
        for module in ("fill_sync.py", "shard_raise.py"):
            shutil.copy2(zae_limiter_path / module, dest_zae_limiter / module)

        # write_errors.py — what a failed write was (a lost race, a throttle,
        # something else), so the aggregator's raise reports a failure as the
        # client's does (#866). Pure: it imports only botocore, which the
        # Lambda runtime provides.
        shutil.copy2(zae_limiter_path / "write_errors.py", dest_zae_limiter / "write_errors.py")

        # Create zip from artifacts
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            write_lambda_zip(zf, artifacts_dir)

        zip_buffer.seek(0)
        return zip_buffer.getvalue()


def write_lambda_package(output_path: str | Path) -> int:
    """Build and write Lambda package to a file.

    Args:
        output_path: Path where to write the zip file

    Returns:
        Size of the written file in bytes
    """
    zip_bytes = build_lambda_package()
    output_path = Path(output_path)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(zip_bytes)

    return len(zip_bytes)


def get_package_info() -> dict[str, str | int | list[str]]:
    """Get information about the Lambda package without building it.

    Returns:
        Dict with package metadata
    """
    import zae_limiter_aggregator

    aggregator_path = Path(zae_limiter_aggregator.__file__).parent
    py_files = list(aggregator_path.rglob("*.py"))
    total_size = sum(f.stat().st_size for f in py_files)
    requirements = _get_runtime_requirements()

    return {
        "package_path": str(aggregator_path),
        "python_files": len(py_files),
        "uncompressed_size": total_size,
        "handler": "zae_limiter_aggregator.handler.handler",
        "runtime_dependencies": requirements,
    }
