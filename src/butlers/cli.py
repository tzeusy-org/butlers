"""CLI for the Butlers framework — manage butler daemons."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from butlers.api.owner_auth.custody_cli import custody as custody_commands
from butlers.api.owner_auth.host_cli import auth as owner_auth_commands
from butlers.config import ConfigError, load_config
from butlers.db import is_db_unreachable

if TYPE_CHECKING:
    from butlers.core.deploy_readiness import ReadinessReceipt, SustainedReadinessTarget

logger = logging.getLogger(__name__)

# Default directory containing butler configurations
DEFAULT_BUTLERS_DIR = Path("roster")


def _configure_logging() -> None:
    """Configure structured logging with sensible CLI defaults."""
    from butlers.core.logging import configure_logging

    configure_logging()  # defaults: INFO, text, no file


def _parse_comma_separated(ctx, param, value):
    """Parse comma-separated butler names from --only flag."""
    if not value:
        return ()
    # Split on comma and strip whitespace
    return tuple(name.strip() for name in value.split(",") if name.strip())


def _check_port_status(port: int, timeout: float = 0.5) -> bool:
    """Check if a butler is running by attempting to connect to its port.

    Parameters
    ----------
    port:
        The port number to check.
    timeout:
        Connection timeout in seconds.

    Returns
    -------
    bool
        True if the port is open (butler is running), False otherwise.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(("localhost", port))
        return True
    except (TimeoutError, OSError):
        return False
    finally:
        sock.close()


@click.group()
@click.version_option(version="0.1.0")
def cli() -> None:
    """Butlers — AI agent framework with pluggable MCP server daemons."""
    _configure_logging()


@cli.command()
@click.option(
    "--only",
    multiple=True,
    help="Start only specific butlers (repeatable, or comma-separated)",
)
@click.option(
    "--dir",
    "butlers_dir",
    type=click.Path(exists=True, path_type=Path),
    default=DEFAULT_BUTLERS_DIR,
    help="Directory containing butler configs",
)
@click.option("--exclude", multiple=True, help="Exclude butlers (repeatable or comma-separated)")
@click.option(
    "--health-tls-dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Mounted TLS certificate and key for the Health service listener",
)
@click.option("--health-tls-bind", help="Pod IPv4 address for the Health service TLS listener")
def up(
    only: tuple[str, ...],
    butlers_dir: Path,
    exclude: tuple[str, ...],
    health_tls_dir: Path | None,
    health_tls_bind: str | None,
) -> None:
    """Start all butler daemons (or filtered by --only)."""
    # Flatten: support both --only a --only b and --only a,b
    only = tuple(name.strip() for entry in only for name in entry.split(",") if name.strip())

    configs = _discover_configs(butlers_dir)
    if not configs:
        click.echo(f"No butler configs found in {butlers_dir}/")
        sys.exit(1)

    if only:
        configs = {name: path for name, path in configs.items() if name in only}
        missing = set(only) - set(configs.keys())
        if missing:
            click.echo(f"Butler(s) not found: {', '.join(sorted(missing))}")
            sys.exit(1)

    excluded = {name.strip() for entry in exclude for name in entry.split(",") if name.strip()}
    configs = {name: path for name, path in configs.items() if name not in excluded}
    if not configs:
        raise click.ClickException("No butlers remain after exclusions")
    if (health_tls_dir is None) != (health_tls_bind is None):
        raise click.ClickException("Health service TLS requires both material and a pod IP bind")
    health_tls = None
    if health_tls_dir is not None and health_tls_bind is not None:
        from butlers.core.service_plane.switch import service_plane_auth_enabled

        if "health" not in configs:
            raise click.ClickException("Health service TLS requires starting the Health daemon")
        if not service_plane_auth_enabled():
            raise click.ClickException("Health service TLS requires BUTLERS_SERVICE_PLANE_AUTH=1")
        health_tls = (health_tls_dir, health_tls_bind)

    # Check for port conflicts before starting any butler
    conflicts = _check_port_conflicts(configs)
    if conflicts:
        click.echo("Port conflict detected:")
        for port, butler_names in sorted(conflicts.items()):
            names_str = ", ".join(sorted(butler_names))
            click.echo(f"  Port {port}: {names_str}")
        sys.exit(1)

    ordered_names = [n for n, _ in _ordered_configs(configs)]
    click.echo(f"Starting {len(configs)} butler(s): {', '.join(ordered_names)}")
    asyncio.run(_start_all(configs, health_tls=health_tls))


@cli.command()
@click.option(
    "--config",
    "config_path",
    required=True,
    type=click.Path(exists=True, path_type=Path),
    help="Path to butler config directory",
)
def run(config_path: Path) -> None:
    """Start a single butler daemon from a config directory."""
    click.echo(f"Starting butler from {config_path}")
    asyncio.run(_start_single(config_path))


@cli.command("list")
@click.option(
    "--dir",
    "butlers_dir",
    type=click.Path(exists=True, path_type=Path),
    default=DEFAULT_BUTLERS_DIR,
    help="Directory containing butler configs",
)
def list_cmd(butlers_dir: Path) -> None:
    """List all discovered butler configurations."""
    configs = _discover_configs(butlers_dir)
    if not configs:
        click.echo(f"No butler configs found in {butlers_dir}/")
        return

    # Print header
    click.echo(f"{'Name':<20} {'Port':<8} {'Status':<10} {'Modules':<30} {'Description'}")
    click.echo("-" * 90)

    for name, config_dir in sorted(configs.items()):
        try:
            config = load_config(config_dir)
            modules = ", ".join(sorted(config.modules.keys())) or "(none)"
            desc = config.description or ""

            # Check if butler is running
            status = "running" if _check_port_status(config.port) else "stopped"

            click.echo(f"{config.name:<20} {config.port:<8} {status:<10} {modules:<30} {desc}")
        except ConfigError as exc:
            click.echo(f"{name:<20} {'ERROR':<8} {'N/A':<10} {exc!s}")


@cli.command()
@click.argument("name")
@click.option(
    "--port",
    type=int,
    default=int(os.environ.get("BUTLER_MCP_PORT", "41100")),
    show_default=True,
    help="Port for the butler's MCP server",
)
@click.option(
    "--dir",
    "butlers_dir",
    type=click.Path(path_type=Path),
    default=DEFAULT_BUTLERS_DIR,
    help="Parent directory for butler configs",
)
def init(name: str, port: int, butlers_dir: Path) -> None:
    """Scaffold a new butler configuration directory."""
    butler_dir = butlers_dir / name
    if butler_dir.exists():
        click.echo(f"Directory already exists: {butler_dir}")
        sys.exit(1)

    butler_dir.mkdir(parents=True)
    (butler_dir / ".agents" / "skills").mkdir(parents=True)
    (butler_dir / ".claude").symlink_to(".agents")

    # butler.toml
    toml_content = f"""[butler]
name = "{name}"
port = {port}
description = ""

[butler.db]
name = "butlers"
schema = "{name}"
"""
    (butler_dir / "butler.toml").write_text(toml_content)

    # CLAUDE.md
    claude_md = f"# {name.title()} Butler\n\nYou are {name}, a butler AI assistant.\n"
    (butler_dir / "CLAUDE.md").write_text(claude_md)

    # AGENTS.md
    (butler_dir / "AGENTS.md").write_text("# Notes to self\n")

    click.echo(f"Created butler scaffold: {butler_dir}/")


@cli.command()
@click.option(
    "--host",
    default="0.0.0.0",
    show_default=True,
    help="Bind address for the dashboard server",
)
@click.option(
    "--port",
    type=int,
    default=int(os.environ.get("DASHBOARD_PORT", "41200")),
    show_default=True,
    help="Port for the dashboard server",
)
def dashboard(host: str, port: int) -> None:
    """Start the Butlers dashboard web UI."""
    import uvicorn

    click.echo(f"Starting Butlers dashboard on {host}:{port}")
    uvicorn.run(
        "butlers.api.app:create_app",
        host=host,
        port=port,
        factory=True,
        proxy_headers=False,
        access_log=False,
    )


@cli.command()
@click.option(
    "--dir",
    "repo_root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=Path("."),
    show_default=True,
    help="Repo root containing docker-compose.yml and .env.prod",
)
@click.option(
    "--timeout",
    "health_timeout_s",
    type=float,
    default=180.0,
    show_default=True,
    help="Seconds to wait for /health before failing the deploy",
)
@click.option(
    "--ready-url",
    "ready_url",
    default=None,
    help="Semantic readiness URL sampled after /health (default: --health-url's host with /ready)",
)
@click.option(
    "--readiness-timeout",
    "readiness_timeout_s",
    type=float,
    default=None,
    help=(
        "Seconds to wait for sustained semantic readiness; defaults to (and may not be "
        "below) two QA patrol cadences + the longest liveness TTL + 10 minutes"
    ),
)
@click.option(
    "--project-name",
    "project_name",
    default=None,
    help=(
        "Docker Compose project name (default: butlers). Pass 'butlers-dev' "
        "to target the dev/live stack instead of the .env.prod project."
    ),
)
@click.option(
    "--env-file",
    "env_file",
    default=None,
    help="Env file for docker compose --env-file (default: .env.prod)",
)
@click.option(
    "--health-url",
    "health_url",
    default=None,
    help="Health-check URL to poll after recreate (default: http://localhost:41200/health)",
)
@click.option(
    "--profile",
    "profiles",
    multiple=True,
    help=(
        "Compose profile to activate (repeatable), e.g. --profile dev for a "
        "project whose frontend service is profile-gated. Never 'hotreload' "
        "-- DeployConfig rejects it."
    ),
)
@click.option(
    "--base-image",
    envvar="BUTLERS_BASE_IMAGE",
    default=None,
    help="Immutable runtime base as registry/repository@sha256 (or BUTLERS_BASE_IMAGE)",
)
@click.option(
    "--python-artifacts",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    envvar="BUTLERS_PYTHON_ARTIFACTS",
    default=None,
    help="Closed Python build context directory (or BUTLERS_PYTHON_ARTIFACTS)",
)
@click.option(
    "--go-artifacts",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    envvar="BUTLERS_GO_ARTIFACTS",
    default=None,
    help="Closed Go module build context directory (or BUTLERS_GO_ARTIFACTS)",
)
@click.option(
    "--allow-dirty-root",
    "allow_dirty_root",
    is_flag=True,
    default=False,
    help=(
        "Downgrade the preflight guard from a hard rejection to a loud warning, "
        "for an intentional branch deploy. Without it, deploying from a linked "
        "git worktree or a HEAD that is not an ancestor of origin/main is "
        "refused before any build/migrate step (bu-hmdqz.1 stale-code incident)."
    ),
)
def deploy(
    repo_root: Path,
    health_timeout_s: float,
    ready_url: str | None,
    readiness_timeout_s: float | None,
    project_name: str | None,
    env_file: str | None,
    health_url: str | None,
    profiles: tuple[str, ...],
    base_image: str | None,
    python_artifacts: Path | None,
    go_artifacts: Path | None,
    allow_dirty_root: bool,
) -> None:
    """Idempotent production deploy: build, migrate, recreate, verify, record.

    Replaces the artisanal deploy ceremony (build an image by hand, hope
    ``docker compose up -d`` reruns migrations, eyeball that things came back
    up) with one verb: builds the ``butlers-app`` image stamped with the
    current git SHA, force-reruns the one-shot migrations service (never
    trusts a stale exited container — see bu-zhfd0), prepares the protected
    restore-drill Compose overlay plus only explicitly-requested ``--profile``
    flags (never an ambient ``COMPOSE_PROFILES=hotreload``
    leftover from a dev shell, and never ``hotreload`` itself, which
    bind-mounts source instead of using the baked image — see bu-hmdqz.1),
    polls ``/health``, then holds completion until ``/ready`` stays true beyond
    the longest liveness TTL across two distinct observer cycles and two
    distinct qualifying QA patrols (REQ-dashboard-api-064), and records the
    outcome to ``public.deployments`` whether it succeeds or fails.

    ``--project-name``/``--env-file``/``--health-url`` default to the
    ``.env.prod`` / ``butlers`` project; pass ``--project-name butlers-dev
    --env-file .env.dev --health-url http://localhost:42200/health --profile
    dev`` to redeploy the dev/live stack instead (its ``frontend-dev`` service
    is gated behind the ``dev`` profile, so it must be requested explicitly or
    ``--remove-orphans`` would tear it down).
    """
    from butlers.core.deploy import (
        DEFAULT_ENV_FILE,
        DEFAULT_HEALTH_URL,
        DEFAULT_PROJECT_NAME,
        DeployConfig,
        DeployError,
        run_deploy,
    )

    try:
        readiness = _sustained_readiness_target(
            repo_root.resolve() / "roster",
            ready_url or (_ready_url_for(health_url) if health_url else None),
            readiness_timeout_s,
        )
    except ValueError as exc:
        click.echo(f"Invalid deploy configuration: {exc}", err=True)
        sys.exit(1)

    try:
        config = DeployConfig(
            repo_root=repo_root.resolve(),
            health_timeout_s=health_timeout_s,
            profiles=tuple(profiles),
            allow_dirty_root=allow_dirty_root,
            project_name=project_name if project_name is not None else DEFAULT_PROJECT_NAME,
            env_file=env_file if env_file is not None else DEFAULT_ENV_FILE,
            health_url=health_url if health_url is not None else DEFAULT_HEALTH_URL,
            readiness=readiness,
            base_image=base_image,
            python_artifacts=python_artifacts.absolute() if python_artifacts is not None else None,
            go_artifacts=go_artifacts.absolute() if go_artifacts is not None else None,
        )
    except ValueError as exc:
        click.echo(f"Invalid deploy configuration: {exc}", err=True)
        sys.exit(1)

    click.echo(f"Deploying {config.repo_root} (project={config.project_name})...")
    try:
        result = asyncio.run(run_deploy(config))
    except DeployError as exc:
        click.echo(f"Deploy failed at phase={exc.phase}: {exc}", err=True)
        sys.exit(1)
    for reason in result.overrides:
        click.echo(f"WARNING: preflight guard overridden (--allow-dirty-root): {reason}", err=True)
    click.echo(
        f"Deployed {result.git_sha} (migration_head={result.migration_head}, "
        f"result={result.result})"
    )
    if result.readiness_receipt is not None:
        click.echo(f"Semantic readiness receipt: {result.readiness_receipt}")


def _ready_url_for(health_url: str) -> str:
    """The same API's ``/ready``: a dev ``--health-url`` must not sample prod's port."""
    from urllib.parse import urlsplit

    return urlsplit(health_url)._replace(path="/ready", query="", fragment="").geturl()


def _sustained_readiness_target(
    roster_dir: Path, ready_url: str | None, timeout_s: float | None
) -> SustainedReadinessTarget:
    """Derive the deployment readiness wait from the Git roster; raise ValueError if unsound."""
    from butlers.api.deps import discover_butlers_with_diagnostics
    from butlers.core.deploy_readiness import DEFAULT_READY_URL, resolve_target

    roster, diagnostics = discover_butlers_with_diagnostics(roster_dir)
    if not diagnostics.clean:
        raise ValueError(f"roster at {roster_dir} is missing or has unparseable butlers")
    return resolve_target(roster, timeout_s=timeout_s, ready_url=ready_url or DEFAULT_READY_URL)


@cli.group()
def deployments() -> None:
    """Deployment ledger commands."""


@deployments.command("record")
@click.option(
    "--source",
    type=click.Choice(["deploy"]),
    required=True,
    help="Ledger source; only 'deploy' (a Helm release) is recorded by this verb",
)
@click.option(
    "--result",
    type=click.Choice(["success", "failed"]),
    required=True,
    help="Outcome of the release (success only after all required rollouts finished)",
)
@click.option(
    "--git-sha",
    default=None,
    help="Released git SHA; defaults to this process's GIT_SHA (the pod's image tag)",
)
def deployments_record(source: str, result: str, git_sha: str | None) -> None:
    """Append one deploy row to public.deployments.

    Run inside the dashboard-api pod (``kubectl exec``), which already holds the
    database credentials, so none leave the cluster. Exits non-zero when the row
    could not be written.
    """
    try:
        row_id = asyncio.run(_record_deploy_row(source=source, result=result, git_sha=git_sha))
    except Exception as exc:
        click.echo(f"Failed to record deployment: {type(exc).__name__}: {exc}", err=True)
        sys.exit(1)
    click.echo(f"Recorded deployment {row_id} (source={source}, result={result})")


@deployments.command("await-ready")
@click.option(
    "--ready-url",
    default=None,
    help="Semantic readiness URL (default: http://localhost:41200/ready, the in-pod API)",
)
@click.option(
    "--timeout",
    "timeout_s",
    type=float,
    default=None,
    help=(
        "Seconds to wait; defaults to (and may not be below) two QA patrol cadences "
        "+ the longest liveness TTL + 10 minutes"
    ),
)
@click.option(
    "--roster-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Git roster directory (default: the installed roster)",
)
@click.option(
    "--check-only",
    is_flag=True,
    default=False,
    help="Validate the roster-derived policy and --timeout floor, then exit without waiting",
)
def deployments_await_ready(
    ready_url: str | None, timeout_s: float | None, roster_dir: Path | None, check_only: bool
) -> None:
    """Hold until semantic readiness is sustained (REQ-dashboard-api-064).

    Run inside the dashboard-api pod after a release's rollouts finish. Prints
    one content-blind JSON receipt; exits 0 only when /ready stayed true beyond
    the longest liveness TTL across two distinct observer cycles and two
    distinct qualifying QA patrols, 1 on timeout, 2 on invalid configuration.
    ``--check-only`` validates the configuration and exits without any read.
    """
    from butlers.api.deps import _DEFAULT_ROSTER_DIR

    try:
        target = _sustained_readiness_target(
            roster_dir or _DEFAULT_ROSTER_DIR, ready_url, timeout_s
        )
    except ValueError as exc:
        click.echo(f"Invalid readiness configuration: {exc}", err=True)
        sys.exit(2)
    if check_only:
        click.echo(
            f"Readiness configuration valid (timeout_s={target.policy.effective_timeout_s:g})"
        )
        return
    try:
        receipt = asyncio.run(_await_ready(target))
    except Exception as exc:
        click.echo(f"Readiness wait failed: {type(exc).__name__}", err=True)
        sys.exit(1)
    click.echo(receipt.to_json())
    sys.exit(0 if receipt.passed else 1)


async def _await_ready(target: SustainedReadinessTarget) -> ReadinessReceipt:
    from butlers.core.deploy import _make_pool
    from butlers.core.deploy_readiness import await_sustained_readiness

    pool = await _make_pool()
    try:
        return await await_sustained_readiness(target, pool)
    finally:
        await pool.close()


async def _record_deploy_row(*, source: str, result: str, git_sha: str | None) -> str:
    """Write one image-served ``source='deploy'`` ledger row and return its id."""
    from butlers.core.deploy import _make_pool
    from butlers.core.deployments import (
        record_deployment,
        resolve_core_migration_head,
        resolve_git_sha,
    )

    pool = await _make_pool()
    try:
        return await record_deployment(
            pool,
            git_sha=git_sha or resolve_git_sha(),
            migration_head=await resolve_core_migration_head(pool),
            result=result,
            source=source,
            serving_mode="image",
            serving_worktree=None,
        )
    finally:
        await pool.close()


@cli.group()
def db() -> None:
    """Database management commands."""


@db.command("prepare-chronicler-memory")
@click.option(
    "--dir",
    "butlers_dir",
    type=click.Path(exists=True, path_type=Path),
    default=DEFAULT_BUTLERS_DIR,
    help="Directory containing butler configs",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show the private-schema migration order without executing it",
)
def prepare_chronicler_memory(butlers_dir: Path, dry_run: bool) -> None:
    """Prepare Chronicler's explicitly configured private memory schema.

    Run this before the ordinary migration command on a fresh installation.
    It applies the core and memory chains to chronicler_mem only; the normal
    core → domain → modules order remains owned by db migrate and daemon startup.
    Once chronicler_mem records memory revisions, only the memory chain runs.
    """
    try:
        asyncio.run(_prepare_chronicler_memory(butlers_dir, dry_run=dry_run))
    except click.ClickException:
        raise
    except Exception as exc:
        # Class names and the SQLSTATE only: the driver message can carry row content.
        detail = _exception_diagnostic(exc)
        logger.error("Chronicler private-memory preparation failed (%s)", detail)
        raise click.ClickException(
            f"Chronicler private-memory preparation failed ({detail})."
        ) from exc


def _exception_diagnostic(exc: BaseException) -> str:
    """Content-blind description: wrapper class, driver class and SQLSTATE if any."""
    parts = [type(exc).__name__]
    inner = getattr(exc, "orig", None) or exc.__cause__
    if inner is not None:
        parts.append(f"inner={type(inner).__name__}")
        sqlstate = getattr(inner, "pgcode", None) or getattr(inner, "sqlstate", None)
        if isinstance(sqlstate, str) and len(sqlstate) == 5:
            parts.append(f"sqlstate={sqlstate}")
    return ", ".join(parts)


@db.command()
@click.option(
    "--only",
    callback=_parse_comma_separated,
    default="",
    help="Migrate only specific butlers (comma-separated)",
)
@click.option(
    "--dir",
    "butlers_dir",
    type=click.Path(exists=True, path_type=Path),
    default=DEFAULT_BUTLERS_DIR,
    help="Directory containing butler configs",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what migrations would run without executing them",
)
def migrate(only: tuple[str, ...], butlers_dir: Path, dry_run: bool) -> None:
    """Run Alembic migrations for all (or selected) butler schemas.

    Mirrors the migration sequence each butler daemon performs on startup:
    core chain → butler-specific chain → enabled module chains. Safe to run
    repeatedly — all migrations are idempotent.

    This command is the recommended way to bootstrap a fresh database before
    starting butler daemons for the first time (breaks the circular dependency
    between daemon startup and schema existence). Run the
    prepare-chronicler-memory command first when the Chronicler config is present.
    """
    configs = _discover_configs(butlers_dir)
    plugin_configs = _discover_plugin_configs(butlers_dir)
    if not configs and not plugin_configs:
        click.echo(f"No butler configs found in {butlers_dir}/")
        sys.exit(1)

    if only:
        configs = {name: path for name, path in configs.items() if name in only}
        plugin_configs = {name: path for name, path in plugin_configs.items() if name in only}
        missing = set(only) - (set(configs.keys()) | set(plugin_configs.keys()))
        if missing:
            click.echo(f"Butler(s) not found: {', '.join(sorted(missing))}")
            sys.exit(1)

    if dry_run:
        click.echo("Dry run — no migrations will be executed.")
    asyncio.run(_migrate_all(configs, dry_run=dry_run, plugin_configs=plugin_configs))


@db.command("apply-grants")
@click.option("--database", default="butlers", show_default=True, help="Database name")
@click.option(
    "--execute",
    is_flag=True,
    help="Apply the changes. Without it the command only prints what it would revoke and grant.",
)
@click.option(
    "--allow-grants",
    is_flag=True,
    help="With --execute, also run GRANT changes (widening). Refused otherwise.",
)
def apply_grants(database: str, execute: bool, allow_grants: bool) -> None:
    """Converge runtime-role privileges on public relations to the grant manifest.

    Default is a dry run: it prints one REVOKE/GRANT line per change (relation, role and
    privilege names only) and changes nothing. With ``--execute`` the changes run in one
    transaction under an advisory lock and are rolled back unless the catalog then equals
    the manifest.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.exc import SQLAlchemyError

    from butlers.db import db_params_from_env
    from butlers.db_authority.apply import (
        apply_public_grants,
        plan_public_grants,
        unmanaged_relations,
    )
    from butlers.db_authority.catalog import read_public_catalog

    engine = create_engine(_migration_db_url(db_params_from_env(), db_name=database, schema=None))
    try:
        with engine.begin() as conn:
            if execute:
                changes = apply_public_grants(conn, allow_grants=allow_grants)
            else:
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                changes = plan_public_grants(
                    read_public_catalog(conn), unmanaged=unmanaged_relations(conn)
                )
    except SQLAlchemyError:
        # Driver errors can include a URL or statement. Keep this surface closed.
        raise click.ClickException("Grant apply refused: database operation failed") from None
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from None
    finally:
        engine.dispose()
    for change in changes:
        click.echo(change.describe())
    todo = [c for c in changes if not c.skipped]
    verb = "applied" if execute else "would apply (dry run; pass --execute)"
    click.echo(f"{len(todo)} grant change(s) {verb}; {len(changes) - len(todo)} skipped")


@db.command("transfer-ownership")
@click.option("--database", default="butlers", show_default=True, help="Database name")
@click.option("--from-login", "source", required=True, help="The shared login that owns today")
@click.option("--to-login", "target", required=True, help="The migrator login that will own")
@click.option(
    "--execute",
    is_flag=True,
    help="Transfer. Without it the command only prints what it would move and copy.",
)
def transfer_ownership(database: str, source: str, target: str, execute: bool) -> None:
    """Move every object the shared login owns to the migrator login (bu-dss7he.6 S3).

    Run once, as a superuser (connection env as for every db command). Default is a dry run
    that prints object, role and membership names only. With ``--execute`` it runs
    ``REASSIGN OWNED`` and copies the shared login's role memberships to the migrator in
    one transaction, rolled back unless the shared login then owns nothing. See
    docs/data_and_storage/migrator-login.md for the whole activation sequence.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.exc import SQLAlchemyError

    from butlers.db import db_params_from_env
    from butlers.db_authority import ownership

    engine = create_engine(_migration_db_url(db_params_from_env(), db_name=database, schema=None))
    try:
        with engine.begin() as conn:
            plan = ownership.read_transfer_plan(conn, source, target)
            if execute and not plan.refusals:
                plan = ownership.transfer_ownership(conn, source, target)
    except SQLAlchemyError:
        # Driver errors can include a URL or statement. Keep this surface closed.
        raise click.ClickException(
            "Ownership transfer refused: database operation failed"
        ) from None
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from None
    finally:
        engine.dispose()
    for line in plan.refusals:
        click.echo(f"REFUSED {line}")
    for obj in plan.owned:
        click.echo(f"OWNED {obj}")
    for membership in plan.memberships:
        click.echo(f"MEMBERSHIP {membership.role} {membership.options()}")
    for obj in plan.acl_not_copied:
        click.echo(f"ACL-NOT-COPIED {obj}")
    if plan.refusals:
        raise click.ClickException(f"{len(plan.refusals)} refusal(s); nothing transferred")
    verb = "transferred" if execute else "would transfer (dry run; pass --execute)"
    click.echo(
        f"{len(plan.owned)} owned object(s) {verb}; {len(plan.memberships)} membership(s) "
        f"copied to {target}; {len(plan.acl_not_copied)} privilege grant(s) left for the "
        "init-db.sql replay"
    )


@db.command("check-grants")
@click.option("--database", default="butlers", show_default=True, help="Database name")
@click.option(
    "--after-init-db-replay",
    is_flag=True,
    help="Compare with the grants an init-db.sql replay leaves (a deployed database has been "
    "through one) instead of the freshly migrated intent.",
)
def check_grants(database: str, after_init_db_replay: bool) -> None:
    """Diff runtime-role privileges on public relations against the grant manifest.

    Read-only and content-blind: reads catalog privileges (relation and role names),
    never rows. Exits non-zero and prints one line per difference when the database
    and ``butlers.db_authority.grants`` disagree. The default compares with migration
    intent; a database that init-db.sql has since re-widened differs on the
    ``REPLAY_WIDENED`` rows unless ``--after-init-db-replay`` is given.
    """
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError

    from butlers.db import db_params_from_env
    from butlers.db_authority.catalog import (
        diff_public_catalog,
        diff_publisher_catalog,
        read_public_catalog,
    )
    from butlers.db_authority.grants import PROJECTION_PUBLISHER, WA_BRIDGE_RELATIONS

    engine = create_engine(_migration_db_url(db_params_from_env(), db_name=database, schema=None))
    try:
        with engine.connect() as conn:
            catalog = read_public_catalog(conn)
            publisher = read_public_catalog(conn, (PROJECTION_PUBLISHER,))
            published = bool(
                conn.execute(
                    text("SELECT 1 FROM pg_publication WHERE pubname='butlers_public_v1'")
                ).first()
            )
    except SQLAlchemyError:
        # Driver errors can include a URL or statement. Keep this surface closed.
        raise click.ClickException("Grant check refused: database operation failed") from None
    finally:
        engine.dispose()
    problems = diff_public_catalog(
        catalog, absent_ok=WA_BRIDGE_RELATIONS, after_init_db_replay=after_init_db_replay
    )
    problems += diff_publisher_catalog(publisher, published=published)
    for problem in problems:
        click.echo(problem)
    if problems:
        raise click.ClickException(f"{len(problems)} grant difference(s) from the manifest")
    click.echo("Public grants match the manifest")


@db.command()
@click.option(
    "--only",
    callback=_parse_comma_separated,
    default="",
    help="Provision only specific butlers (comma-separated)",
)
@click.option(
    "--dir",
    "butlers_dir",
    type=click.Path(exists=True, path_type=Path),
    default=DEFAULT_BUTLERS_DIR,
    help="Directory containing butler configs",
)
def provision(only: tuple[str, ...], butlers_dir: Path) -> None:
    """Provision PostgreSQL databases for all (or selected) butlers."""
    configs = _discover_configs(butlers_dir)
    if not configs:
        click.echo(f"No butler configs found in {butlers_dir}/")
        sys.exit(1)

    if only:
        configs = {name: path for name, path in configs.items() if name in only}
        missing = set(only) - set(configs.keys())
        if missing:
            click.echo(f"Butler(s) not found: {', '.join(sorted(missing))}")
            sys.exit(1)

    asyncio.run(_provision_databases(configs))


def _migration_db_url(params: Mapping[str, object], *, db_name: str, schema: str | None) -> str:
    """Build the schema-scoped SQLAlchemy URL used by migration commands."""
    from urllib.parse import quote, quote_plus

    from butlers.db import schema_search_path

    user = quote(str(params["user"]), safe="")
    password = quote(str(params["password"]), safe="")
    db_name_enc = quote(db_name, safe="")
    base_url = f"postgresql://{user}:{password}@{params['host']}:{params['port']}/{db_name_enc}"
    search_path = schema_search_path(schema)
    if search_path:
        return f"{base_url}?options={quote_plus(f'-csearch_path={search_path}')}"
    return base_url


@cli.group("public-mcp")
def public_mcp() -> None:
    """Manage the public read projection's explicit primary prerequisites."""


@public_mcp.command("reconcile")
@click.option("--database", default="butlers", show_default=True, help="Primary database name")
def public_mcp_reconcile(database: str) -> None:
    """Validate the packaged manifest and converge the PRIMARY publication atomically.

    Run as the migration principal after bootstrap and all source migrations.
    This does not connect to a subscriber or perform an owner step.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from butlers.db import db_params_from_env
    from butlers.knowledge_read.manifest import ManifestError
    from butlers.migrations.public_mcp import reconcile

    try:
        changed = reconcile(_migration_db_url(db_params_from_env(), db_name=database, schema=None))
    except ManifestError as exc:
        raise click.ClickException(str(exc)) from None
    except SQLAlchemyError:
        # Driver errors can include a URL, statement or bound data. Keep this surface closed.
        raise click.ClickException("Primary reconcile refused: database operation failed") from None
    click.echo("Primary projection reconciled" if changed else "Primary projection unchanged")


def _set_public_mcp_control(domain: str, state: str, database: str) -> None:
    """Write one kill switch on the primary as the migration principal and report it."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import SQLAlchemyError

    from butlers.db import db_params_from_env
    from butlers.public_mcp_controls import (
        ACTOR_CLI,
        BREAK_GLASS_CONFIGMAP,
        BREAK_GLASS_KEY,
        READ_ONE_SQL,
        REPLICATION_WINDOW_MINUTES,
        WRITE_SQL,
        UnknownDomain,
        check_domain,
    )

    try:
        check_domain(domain)
    except UnknownDomain:
        raise click.ClickException(f"Unknown domain: {domain}") from None
    engine = create_engine(
        _migration_db_url(db_params_from_env(), db_name=database, schema=None),
        connect_args={"connect_timeout": 10},
    )
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text(WRITE_SQL.format(domain=":domain", state=":state", actor=":actor")),
                {"domain": domain, "state": state, "actor": ACTOR_CLI},
            ).first()
            changed = row is not None
            if row is None:
                row = conn.execute(
                    text(READ_ONE_SQL.format(domain=":domain")), {"domain": domain}
                ).first()
    except SQLAlchemyError:
        # Driver errors can include a URL, statement or bound data. Keep this surface closed.
        raise click.ClickException("Public MCP switch change refused: database failed") from None
    finally:
        engine.dispose()
    if changed:
        click.echo(f"{domain}: {state} (set on the primary)")
    else:
        click.echo(f"{domain}: already {state} (unchanged)")
    click.echo(
        f"The public server follows by replication within {REPLICATION_WINDOW_MINUTES} minutes "
        "and the Relationship proposal importer at its next pass. For immediate effect use the "
        f"break-glass ConfigMap {BREAK_GLASS_CONFIGMAP} (key {BREAK_GLASS_KEY}) or scale the "
        "public server to zero. Switching on here does not clear a break-glass ConfigMap entry; "
        f"remove it from {BREAK_GLASS_KEY} there too."
    )


def _public_mcp_switch_command(state: str) -> None:
    verb = "disable" if state == "disabled" else "enable"

    @public_mcp.command(verb)
    @click.argument("domain", type=click.Choice(_control_domains()))
    @click.option("--database", default="butlers", show_default=True, help="Primary database name")
    def _command(domain: str, database: str) -> None:
        _set_public_mcp_control(domain, state, database)

    _command.help = (
        f"{verb.capitalize()} one Public MCP domain, or `all`, on the primary (RFC 0039 D16).\n\n"
        "Run as the migration principal (the POSTGRES_* environment of `butlers db`, the same "
        "login as `public-mcp reconcile` and the dashboard API). One step, no unlock. The change "
        "replicates to the public server within 15 minutes."
    )


def _control_domains() -> list[str]:
    from butlers.public_mcp_controls import CONTROL_DOMAINS

    return list(CONTROL_DOMAINS)


_public_mcp_switch_command("disabled")
_public_mcp_switch_command("enabled")


@public_mcp.command("owner-sql")
def public_mcp_owner_sql() -> None:
    """Print the idempotent owner-step SQL file for the packaged manifest (RFC 0039 D3).

    Run it as the CNPG superuser through `kubectl exec ... psql -U postgres -d butlers -f -`
    (on dev, scripts/k8s/public-mcp-owner-step.sh does). It opens no connection and reads no
    environment: the same manifest always yields the same bytes.
    """
    from butlers.knowledge_read import manifest
    from butlers.migrations.public_mcp_owner import render_owner_program

    try:
        program = render_owner_program(manifest.load_manifest())
    except manifest.ManifestError as exc:
        raise click.ClickException(str(exc)) from None
    click.echo(program)


async def _prepare_chronicler_memory(butlers_dir: Path, *, dry_run: bool) -> None:
    """Apply core and memory only in Chronicler's declared private schema."""
    configs = _discover_configs(butlers_dir)
    config_dir = configs.get("chronicler")
    if config_dir is None:
        plugin_configs = _discover_plugin_configs(butlers_dir)
        plugin_dir = plugin_configs.get("chronicler")
        if plugin_dir is None:
            raise click.ClickException(f"No Chronicler config found in {butlers_dir}/")
        from butlers.plugins.spec import load_plugin_config

        plugin_cfg = load_plugin_config(plugin_dir)
        memory_cfg = plugin_cfg.modules.get("memory") or {}
        if not memory_cfg.get("memory_schema"):
            click.echo(
                "Chronicler is configured as a domain plugin using unified memory; "
                "no private chronicler_mem preparation needed."
            )
            return
        config_name = plugin_cfg.name
        config_db_schema = plugin_cfg.schema
        config_db_name = "butlers"
        config_modules = plugin_cfg.modules
    else:
        config = load_config(config_dir)
        config_name = config.name
        config_db_schema = config.db_schema
        config_db_name = config.db_name or "butlers"
        config_modules = config.modules

    memory_config = config_modules.get("memory") or {}
    memory_schema = memory_config.get("memory_schema")
    if config_name != "chronicler" or config_db_schema != "chronicler":
        raise click.ClickException(
            "Chronicler preparation requires the Chronicler domain schema to be chronicler."
        )
    if memory_schema != "chronicler_mem":
        raise click.ClickException(
            "Chronicler memory_schema must explicitly be chronicler_mem; no fallback is supported."
        )

    from butlers.migrations import get_module_migration_chains
    from butlers.modules.registry import default_registry

    modules = default_registry().load_from_config(config_modules)
    module_chains = get_module_migration_chains(modules, config_name)
    memory_chain = module_chains.get("memory")
    if memory_chain != "memory":
        raise click.ClickException(
            "The configured Chronicler memory migration chain is unavailable."
        )

    if dry_run:
        click.echo("Dry run — no migrations will be executed.")
        click.echo("  chronicler (schema=chronicler_mem): core, memory")
        return

    from butlers.db import db_params_from_env
    from butlers.migrations import run_migrations

    db_url = _migration_db_url(
        db_params_from_env(),
        db_name=config_db_name,
        schema=memory_schema,
    )
    from butlers.migrations import chain_has_applied_revision

    # An installed private schema (its version table already records memory revisions) never
    # replays core: core migrations write public.*, which the ordinary core run owns, and the
    # memory chain needs no core table inside chronicler_mem. Decided from database state.
    chains = (memory_chain,)
    if not chain_has_applied_revision(db_url, memory_chain, memory_schema):
        chains = ("core", memory_chain)
    click.echo("Preparing Chronicler private memory schema (chronicler_mem)...")
    if len(chains) == 1:
        click.echo("  core skipped: private schema already installed")
    for chain in chains:
        click.echo(f"  {chain} (schema=chronicler_mem)...", nl=False)
        await run_migrations(db_url, chain=chain, schema=memory_schema)
        click.echo(" done")
    click.echo("Chronicler private memory schema is ready.")


async def _migrate_all(
    configs: dict[str, Path],
    *,
    dry_run: bool = False,
    plugin_configs: dict[str, Path] | None = None,
) -> None:
    """Run Alembic migrations for each butler and domain plugin config.

    Mirrors what each daemon (and its in-process domain plugins) expects:
      1. core chain (schema-scoped, once per unique (db_name, schema))
      2. butler/domain-specific chain (if it exists)
      3. enabled module chains (if they have migrations)
    """
    from butlers.db import db_params_from_env
    from butlers.migrations import (
        get_module_migration_chains,
        has_butler_chain,
        run_migrations,
    )
    from butlers.modules.registry import default_registry
    from butlers.plugins.spec import load_plugin_config

    registry = default_registry()
    params = db_params_from_env()
    failed: list[str] = []
    core_migrated_schemas: set[tuple[str, str | None]] = set()
    host_modules: set[str] = set()

    for name, config_dir in sorted(configs.items()):
        try:
            config = load_config(config_dir)
            host_modules.update(config.modules.keys())
            db_name = config.db_name or "butlers"
            schema = config.db_schema

            db_url = _migration_db_url(params, db_name=db_name, schema=schema)

            modules = registry.load_from_config(config.modules)
            module_chains = get_module_migration_chains(modules, name)

            if dry_run:
                chains = ["core"]
                if has_butler_chain(name):
                    chains.append(name)
                chains += module_chains.values()
                click.echo(f"  {name} (schema={schema}): would run chains: {', '.join(chains)}")
                core_migrated_schemas.add((db_name, schema))
                continue

            click.echo(f"  {name}: core (schema={schema})...", nl=False)
            await run_migrations(db_url, chain="core", schema=schema)
            core_migrated_schemas.add((db_name, schema))
            click.echo(" done")

            if has_butler_chain(name):
                click.echo(f"  {name}: butler chain...", nl=False)
                await run_migrations(db_url, chain=name, schema=schema)
                click.echo(" done")

            for module_name, chain in module_chains.items():
                module_cfg = config.modules.get(module_name) or {}
                module_migration_schema = module_cfg.get("memory_schema") or schema
                click.echo(f"  {name}/{chain}: module chain...", nl=False)
                await run_migrations(db_url, chain=chain, schema=module_migration_schema)
                click.echo(" done")

        except Exception as exc:
            click.echo(f"  {name}: FAILED — {exc}")
            failed.append(name)

    if plugin_configs and not host_modules:
        # When invoked with ``--only <plugin>``, still discover host Super-Butler
        # modules from sibling ``butler.toml`` manifests to satisfy cross-module
        # dependencies (e.g. ``home_assistant`` -> ``contacts``).
        sample_parent = next(iter(plugin_configs.values())).parent
        for sibling_dir in _discover_configs(sample_parent).values():
            try:
                host_modules.update(load_config(sibling_dir).modules.keys())
            except ConfigError:
                pass

    for name, plugin_dir in sorted((plugin_configs or {}).items()):
        if name in configs:
            continue
        try:
            plugin_cfg = load_plugin_config(plugin_dir)
            if not plugin_cfg.enabled:
                continue
            db_name = "butlers"
            schema = plugin_cfg.schema or name
            db_url = _migration_db_url(params, db_name=db_name, schema=schema)

            dep_satisfied = {
                **{dep: {} for dep in host_modules if dep not in plugin_cfg.modules},
                **plugin_cfg.modules,
            }
            ordered = registry.load_from_config(dep_satisfied)
            modules = [m for m in ordered if m.name in plugin_cfg.modules]
            module_chains = get_module_migration_chains(modules, name)
            needs_core = (db_name, schema) not in core_migrated_schemas

            if dry_run:
                chains = ["core"] if needs_core else []
                if has_butler_chain(name):
                    chains.append(name)
                chains += module_chains.values()
                if chains:
                    chain_list = ", ".join(chains)
                    click.echo(
                        f"  {name} [plugin] (schema={schema}): would run chains: {chain_list}"
                    )
                core_migrated_schemas.add((db_name, schema))
                continue

            if needs_core:
                click.echo(f"  {name} [plugin]: core (schema={schema})...", nl=False)
                await run_migrations(db_url, chain="core", schema=schema)
                core_migrated_schemas.add((db_name, schema))
                click.echo(" done")

            if has_butler_chain(name):
                click.echo(f"  {name} [plugin]: domain chain...", nl=False)
                await run_migrations(db_url, chain=name, schema=schema)
                click.echo(" done")

            for module_name, chain in module_chains.items():
                module_cfg = plugin_cfg.modules.get(module_name) or {}
                module_migration_schema = module_cfg.get("memory_schema") or schema
                click.echo(f"  {name}/{chain} [plugin]: module chain...", nl=False)
                await run_migrations(db_url, chain=chain, schema=module_migration_schema)
                click.echo(" done")

        except Exception as exc:
            click.echo(f"  {name} [plugin]: FAILED — {exc}")
            failed.append(name)

    if failed:
        click.echo(f"\nMigration failed for: {', '.join(failed)}", err=True)
        sys.exit(1)

    if not dry_run:
        click.echo("All migrations complete.")


async def _provision_databases(configs: dict[str, Path]) -> None:
    """Provision databases for the given butler configs."""
    from butlers.db import Database

    for name, config_dir in sorted(configs.items()):
        config = load_config(config_dir)
        db_name = config.db_name or "butlers"
        try:
            database = Database.from_env(db_name)
            await database.provision()
            click.echo(f"  {name}: provisioned ({db_name})")
        except Exception as exc:
            click.echo(f"  {name}: FAILED ({exc})")


def _discover_configs(butlers_dir: Path) -> dict[str, Path]:
    """Discover all butler.toml configs in a directory.

    Returns a dict mapping butler name to config directory path.
    """
    configs: dict[str, Path] = {}
    if not butlers_dir.is_dir():
        return configs

    for entry in sorted(butlers_dir.iterdir()):
        if entry.is_dir() and (entry / "butler.toml").exists():
            try:
                config = load_config(entry)
                configs[config.name] = entry
            except ConfigError:
                logger.warning("Invalid config in %s, skipping", entry)

    return configs


def _discover_plugin_configs(butlers_dir: Path) -> dict[str, Path]:
    """Discover all plugin.toml manifests in a directory.

    Returns a dict mapping plugin name to directory path.
    """
    from butlers.plugins.spec import load_plugin_config

    configs: dict[str, Path] = {}
    if not butlers_dir.is_dir():
        return configs

    for entry in sorted(butlers_dir.iterdir()):
        if entry.is_dir() and (entry / "plugin.toml").exists():
            try:
                config = load_plugin_config(entry)
                configs[config.name] = entry
            except ConfigError:
                logger.warning("Invalid plugin manifest in %s, skipping", entry)

    return configs


def _check_port_conflicts(configs: dict[str, Path]) -> dict[int, list[str]]:
    """Check for port conflicts among butler configurations.

    Parameters
    ----------
    configs:
        Mapping of butler name to config directory path.

    Returns
    -------
    dict[int, list[str]]
        Mapping of conflicting ports to lists of butler names using that port.
        Empty dict if no conflicts.
    """
    port_to_butlers: dict[int, list[str]] = defaultdict(list)

    for name, config_dir in configs.items():
        try:
            config = load_config(config_dir)
            port_to_butlers[config.port].append(config.name)
        except ConfigError:
            logger.warning("Could not load config for %s, skipping conflict check", name)

    # Return only ports with multiple butlers
    return {port: names for port, names in port_to_butlers.items() if len(names) > 1}


_PORT_RETRY_BASE_DELAY = 1.0  # seconds; doubles each attempt
_PORT_RETRY_MAX_DELAY = 300.0  # cap at 5 minutes
_PORT_RETRY_MAX_ATTEMPTS = 5  # skip butler after this many retries

_DB_RETRY_BASE_DELAY = 1.0  # seconds; doubles each attempt
_DB_RETRY_MAX_DELAY = 30.0  # cap per-attempt backoff
_DB_RETRY_MAX_ATTEMPTS = 10  # ~140s total budget — covers Tailscale/DB blips

# Butlers that must start before the alphabetical bulk.  Order matters:
# switchboard is the routing backbone — every other butler needs it for notify().
_PRIORITY_BUTLERS = ("switchboard",)


def _is_port_conflict(exc: BaseException) -> bool:
    """Return True if *exc* is an OSError caused by EADDRINUSE."""
    import errno

    return isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.EADDRINUSE


def _is_db_unreachable(exc: BaseException) -> bool:
    """Compatibility wrapper for the canonical transient DB-connect classifier."""
    return is_db_unreachable(exc)


def _ordered_configs(configs: dict[str, Path]) -> list[tuple[str, Path]]:
    """Return configs ordered by priority: _PRIORITY_BUTLERS first, then alphabetical."""
    priority = [(n, configs[n]) for n in _PRIORITY_BUTLERS if n in configs]
    rest = sorted((n, p) for n, p in configs.items() if n not in _PRIORITY_BUTLERS)
    return priority + rest


async def _record_deployment_boot(daemons: list, *, configured_count: int) -> None:
    """Record this process boot in ``public.deployments`` (best-effort).

    Called once per ``butlers up`` invocation — not once per butler daemon —
    since every butler shares one process/container here (see
    ``core_163_deployments_ledger.py``). Uses the first successfully started
    daemon's pool to write (``_PRIORITY_BUTLERS`` puts switchboard first when
    present) and to read a representative migration head. Never blocks or
    fails startup: a ledger-write failure is logged and swallowed, matching
    the ``_ensure_owner_entity`` bootstrap convention.
    """
    from butlers.core.deployments import (
        detect_boot_serving_provenance,
        read_migration_head,
        record_deployment,
        resolve_git_sha,
    )

    primary = daemons[0]
    if primary.db is None or primary.db.pool is None:
        logger.warning("deployments: no DB pool available on primary daemon; skipping record")
        return

    schema = primary.config.db_schema or primary.config.name
    try:
        migration_head = await read_migration_head(primary.db.pool, schema)
        result = "success" if len(daemons) == configured_count else "failed"
        serving = detect_boot_serving_provenance()
        await record_deployment(
            primary.db.pool,
            git_sha=resolve_git_sha(),
            migration_head=migration_head,
            result=result,
            source="boot",
            serving_mode=serving.serving_mode,
            serving_worktree=serving.serving_worktree,
        )
    except Exception:
        logger.warning("Failed to record deployment ledger row (best-effort)", exc_info=True)


_SHUTDOWN_BUDGET_ENV = "BUTLERS_SHUTDOWN_BUDGET_S"


class _ShutdownPlan:
    """One shutdown budget for every daemon in the process, if ``BUTLERS_SHUTDOWN_BUDGET_S`` is set.

    ``butlers up`` unwinds its daemons one at a time. Each used to get its own full
    ``shutdown_timeout_s``, so one slow daemon could spend a pod's whole termination grace and
    leave the rest to be SIGKILLed with no module shutdown or pool close. With the budget set
    (the Helm chart sets it beside the pod's grace period), it counts from when shutdown begins
    and each daemon gets an equal share of what is left among the daemons still to go, capped by
    its own timeout, so time a daemon does not use passes to the next.

    With it unset (a local ``butlers up``, compose) nothing is shared and each daemon keeps its
    own full timeout, as before.
    """

    def __init__(self, daemons: list[Any], *, clock: Callable[[], float] | None = None) -> None:
        self._daemons = daemons
        self._clock = clock or asyncio.get_running_loop().time
        self._deadline: float | None = None
        self._pending: int | None = None

    def _budget_s(self) -> float | None:
        raw = os.environ.get(_SHUTDOWN_BUDGET_ENV)
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            logger.warning("Ignoring non-numeric %s=%r", _SHUTDOWN_BUDGET_ENV, raw)
            return None

    def begin(self) -> None:
        """Start the clock; later calls change nothing. A no-op without a budget."""
        budget = self._budget_s()
        if budget is not None and self._deadline is None:
            self._deadline = self._clock() + budget

    @staticmethod
    def _timeout_of(daemon: Any) -> float:
        timeout = getattr(getattr(daemon, "config", None), "shutdown_timeout_s", None)
        return float(timeout) if isinstance(timeout, int | float) else 30.0

    def next_budget(self, daemon: Any) -> float | None:
        """Seconds this daemon's shutdown may take, or ``None`` for its own full timeout."""
        self.begin()
        if self._deadline is None:
            return None
        if self._pending is None:
            self._pending = len(self._daemons)
        remaining = max(0.0, self._deadline - self._clock())
        share = remaining / max(self._pending, 1)
        self._pending -= 1
        return min(self._timeout_of(daemon), share)


async def _shutdown_in_share(daemon: Any, plan: _ShutdownPlan) -> None:
    daemon._shutdown_budget_s = plan.next_budget(daemon)
    await daemon.shutdown()


async def _start_all(
    configs: dict[str, Path], *, health_tls: tuple[Path, str] | None = None
) -> None:
    """Start all butler daemons in a single event loop."""
    from contextlib import AsyncExitStack

    from butlers.daemon import ButlerDaemon

    daemons: list[ButlerDaemon] = []
    loop = asyncio.get_event_loop()

    # Set up signal handling
    shutdown_event = asyncio.Event()
    plan = _ShutdownPlan(daemons)

    def _signal_handler() -> None:
        click.echo("\nShutting down...")
        plan.begin()  # the budget counts from the signal, not from reaching each daemon
        shutdown_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    async with AsyncExitStack() as cleanup:
        # Start daemons: priority butlers first, then alphabetical.
        # Port conflicts retry up to _PORT_RETRY_MAX_ATTEMPTS before skipping.
        # Transient DB-connect failures retry up to _DB_RETRY_MAX_ATTEMPTS — covers
        # short-lived Tailscale/DB blips during startup.
        for name, config_dir in _ordered_configs(configs):
            started = False
            port_attempt = 0
            db_attempt = 0
            while not started:
                if name == "health" and health_tls is not None:
                    daemon = ButlerDaemon(
                        config_dir, service_tls_dir=health_tls[0], service_tls_bind=health_tls[1]
                    )
                else:
                    daemon = ButlerDaemon(config_dir)
                try:
                    await daemon.start()
                    daemons.append(daemon)
                    cleanup.push_async_callback(_shutdown_in_share, daemon, plan)
                    click.echo(f"  started: {name}")
                    started = True
                except BaseException as exc:
                    # daemon.start() may have already pre-bound the MCP socket and
                    # launched the server task (lifecycle step 14) before a later
                    # step raised.  A failed start that is retried or skipped without
                    # releasing those resources leaves the port bound, so the next
                    # attempt collides with "port still in use".  Tear the failed
                    # daemon down before retrying/skipping.  shutdown() is fully
                    # guarded (every step is None-checked), so it is safe to call on
                    # a partially-started daemon; we still wrap it so a cleanup error
                    # never masks the original start failure or crashes the loop.
                    try:
                        await daemon.shutdown()
                    except Exception:
                        logger.warning(
                            "Error releasing resources for failed butler %s", name, exc_info=True
                        )
                    if not isinstance(exc, Exception):
                        raise
                    if _is_port_conflict(exc) and port_attempt < _PORT_RETRY_MAX_ATTEMPTS:
                        delay = min(
                            _PORT_RETRY_BASE_DELAY * (2**port_attempt), _PORT_RETRY_MAX_DELAY
                        )
                        port_attempt += 1
                        click.echo(
                            f"  {name}: port in use, retrying in {delay:.0f}s"
                            f" (attempt {port_attempt}/{_PORT_RETRY_MAX_ATTEMPTS})..."
                        )
                        await asyncio.sleep(delay)
                    elif _is_port_conflict(exc):
                        click.echo(
                            f"  skipped: {name}: port still in use after"
                            f" {_PORT_RETRY_MAX_ATTEMPTS} attempts"
                        )
                        break
                    elif _is_db_unreachable(exc) and db_attempt < _DB_RETRY_MAX_ATTEMPTS:
                        delay = min(_DB_RETRY_BASE_DELAY * (2**db_attempt), _DB_RETRY_MAX_DELAY)
                        db_attempt += 1
                        click.echo(
                            f"  {name}: DB unreachable ({exc}), retrying in {delay:.0f}s"
                            f" (attempt {db_attempt}/{_DB_RETRY_MAX_ATTEMPTS})..."
                        )
                        await asyncio.sleep(delay)
                    elif _is_db_unreachable(exc):
                        click.echo(
                            f"  failed: {name}: DB unreachable after"
                            f" {_DB_RETRY_MAX_ATTEMPTS} attempts: {exc}"
                        )
                        break
                    else:
                        click.echo(f"  failed: {name}: {exc}")
                        break
            if not started:
                logger.warning("Butler %s failed to start", name)

        if not daemons:
            click.echo("No butlers started successfully")
            return

        from butlers.core.approval_delivery_authority import approval_delivery_composition

        # All registered dependencies must exist before any recovery worker starts.
        # Its context exits before daemon callbacks retire their modules and pools.
        async with approval_delivery_composition(daemons):
            await _record_deployment_boot(daemons, configured_count=len(configs))
            await shutdown_event.wait()


async def _start_single(config_path: Path) -> None:
    """Start a single butler daemon."""
    from butlers.daemon import ButlerDaemon

    loop = asyncio.get_event_loop()
    shutdown_event = asyncio.Event()

    def _signal_handler() -> None:
        click.echo("\nShutting down...")
        shutdown_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    daemon = ButlerDaemon(config_path)
    await daemon.start()
    click.echo(f"Butler {daemon.config.name} running on port {daemon.config.port}")

    await shutdown_event.wait()
    await daemon.shutdown()


# Host-only commands are deliberately absent from the dashboard HTTP router.

cli.add_command(owner_auth_commands)
cli.add_command(custody_commands)
