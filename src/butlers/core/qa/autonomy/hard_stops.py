"""Permanent hard-stop path rules for the QA autonomy classifier (bu-ejow5p.15).

Doctrine-level permanent exclusions that cap any export touching them at
:attr:`~butlers.core.qa.autonomy.models.AutonomyRung.L2` with
``design_required=True``.
"""

from __future__ import annotations

import re
from typing import Final

#: Hard-stop directory prefixes (matched case-insensitively on normalized POSIX paths).
HARD_STOP_PREFIXES: Final[tuple[tuple[str, str], ...]] = (
    (".github", "ci_workflow"),
    (".githooks", "ci_governance"),
    ("scripts/k8s", "ci_governance"),
    ("alembic", "migrations"),
    ("src/butlers/migrations", "migrations"),
    ("about", "doctrine"),
    ("openspec", "doctrine"),
    ("deploy/helm", "deploy_helm"),
    ("deploy/seccomp", "security_authority"),
    ("src/butlers/core/qa/publication", "qa_self_governance"),
    ("src/butlers/core/qa/autonomy", "qa_self_governance"),
    ("src/butlers/core/qa/verify", "qa_self_governance"),
    ("src/butlers/modules/approvals", "security_authority"),
    ("src/butlers/api/owner_auth", "security_authority"),
    ("src/butlers/cli_auth", "security_authority"),
    ("src/butlers/capability_broker", "security_authority"),
    ("src/butlers/db_authority", "security_authority"),
    ("src/butlers/session_host", "security_authority"),
    ("src/butlers/egress", "security_authority"),
)

#: Hard-stop exact file paths (matched case-insensitively on normalized POSIX paths).
HARD_STOP_EXACT_PATHS: Final[dict[str, str]] = {
    # CI & governance scripts
    "scripts/qa_red_green_check.py": "ci_governance",
    "scripts/setup_main_ruleset.sh": "ci_governance",
    "scripts/ci_environment.py": "ci_governance",
    "scripts/install_ci_uv.py": "ci_governance",
    "scripts/ci-job-timeouts.json": "ci_governance",
    "scripts/pytest_gate.py": "ci_governance",
    "scripts/pre_push.py": "ci_governance",
    "scripts/pre_push_sandbox.py": "ci_governance",
    "scripts/session_link_guard.py": "ci_governance",
    "scripts/egress-firewall.sh": "ci_governance",
    "scripts/oauth_gate.py": "ci_governance",
    "scripts/verify_qa_isolation.py": "ci_governance",
    "scripts/runtime_cli_sandbox_init.c": "ci_governance",
    "scripts/init-db.sql": "security_authority",
    # QA self-governance, publication, anonymization, isolation, and dashboard controls
    "src/butlers/core/qa/dispatch.py": "qa_self_governance",
    "src/butlers/core/healing/anonymizer.py": "qa_self_governance",
    "src/butlers/core/qa/publisher_wiring.py": "qa_self_governance",
    "src/butlers/core/qa/repo_whitelist.py": "qa_self_governance",
    "src/butlers/core/qa/egress_gate.py": "qa_self_governance",
    "src/butlers/core/qa/publication_condition.py": "qa_self_governance",
    "src/butlers/core/qa/job_isolation.py": "qa_self_governance",
    "src/butlers/core/qa/isolation_verifier.py": "qa_self_governance",
    "src/butlers/core/qa/isolation_probe.py": "qa_self_governance",
    "src/butlers/core/qa/investigator_job.py": "qa_self_governance",
    "src/butlers/core/qa/k8s_job_process.py": "qa_self_governance",
    "src/butlers/core/qa/remediation_liveness.py": "qa_self_governance",
    "src/butlers/api/routers/qa.py": "qa_self_governance",
    # Security, credentials, egress, approvals, confirms, custody, and migrations
    "deploy/egress-profiles.toml": "security_authority",
    "src/butlers/migration_preflight.py": "migrations",
    "src/butlers/account_security.py": "security_authority",
    "src/butlers/credentials.py": "security_authority",
    "src/butlers/google_credentials.py": "security_authority",
    "src/butlers/spotify_credentials.py": "security_authority",
    "src/butlers/oauth_token_payload.py": "security_authority",
    "src/butlers/secrets_provider_catalog.py": "security_authority",
    "src/butlers/public_mcp_controls.py": "security_authority",
    "src/butlers/api/security.py": "security_authority",
    "src/butlers/api/approval_review.py": "security_authority",
    "src/butlers/api/oauth_scope_registry.py": "security_authority",
    "src/butlers/api/owner_control.py": "security_authority",
    "src/butlers/api/projection_grants.py": "security_authority",
    "src/butlers/api/routers/approvals.py": "security_authority",
    "src/butlers/api/routers/cli_auth.py": "security_authority",
    "src/butlers/api/routers/confirms.py": "security_authority",
    "src/butlers/api/routers/oauth.py": "security_authority",
    "src/butlers/api/routers/secrets.py": "security_authority",
    "src/butlers/api/routers/secrets_v2.py": "security_authority",
    "src/butlers/api/routers/telegram_auth.py": "security_authority",
    "src/butlers/modules/telegram_confirms.py": "security_authority",
    "src/butlers/modules/calendar_approval.py": "security_authority",
    "src/butlers/modules/party_approval.py": "security_authority",
    "src/butlers/core/account_security_events.py": "security_authority",
    "src/butlers/core/approved_delivery.py": "security_authority",
    "src/butlers/core/credential_keys.py": "security_authority",
    "src/butlers/core/git_custody.py": "security_authority",
    "src/butlers/core/owner_auth_context.py": "security_authority",
    "src/butlers/core/reach_tokens.py": "security_authority",
    "src/butlers/core/security_questions.py": "security_authority",
    "src/butlers/core/wait_approval.py": "security_authority",
}

#: Hard-stop file-prefix patterns (matched against lowercased normalized POSIX path).
HARD_STOP_FILE_PREFIXES: Final[tuple[tuple[str, str], ...]] = (
    ("src/butlers/core/qa/breaker", "qa_self_governance"),
    ("src/butlers/credential_store", "security_authority"),
    ("src/butlers/api/auth", "security_authority"),
    ("src/butlers/api/routers/custody", "security_authority"),
    ("src/butlers/core/approval", "security_authority"),
    ("src/butlers/core/confirm_", "security_authority"),
    ("src/butlers/core/custody_", "security_authority"),
)

#: Doctrine instruction basenames permanently excluded at any directory depth.
DOCTRINE_BASENAMES: Final[frozenset[str]] = frozenset({"manifesto.md", "agents.md", "claude.md"})

#: Token-boundary match for ``prod`` / ``production`` in path segments or filenames.
PROD_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"(^|[^a-z0-9])(prod|production)([^a-z0-9]|$)")


def _matches_prefix(lower_path: str, prefix: str) -> bool:
    return lower_path == prefix or lower_path.startswith(f"{prefix}/")


def hard_stop_reason_for_path(normalized_path: str) -> str | None:
    """Return a hard-stop reason for *normalized_path*, or ``None`` if allowed."""
    lower = normalized_path.lower()
    parts = lower.split("/")
    basename = parts[-1]

    for prefix, category in HARD_STOP_PREFIXES:
        if _matches_prefix(lower, prefix):
            return f"{category}:{normalized_path}"

    exact_category = HARD_STOP_EXACT_PATHS.get(lower)
    if exact_category is not None:
        return f"{exact_category}:{normalized_path}"

    for file_prefix, category in HARD_STOP_FILE_PREFIXES:
        if lower.startswith(file_prefix):
            return f"{category}:{normalized_path}"

    # Roster and module Alembic migrations.
    if len(parts) >= 3 and parts[0] == "roster" and parts[2] == "migrations":
        return f"migrations:{normalized_path}"
    if (
        len(parts) >= 5
        and parts[0] == "src"
        and parts[1] == "butlers"
        and parts[2] == "modules"
        and parts[4] == "migrations"
    ):
        return f"migrations:{normalized_path}"

    # Doctrine instruction files (MANIFESTO.md, AGENTS.md, CLAUDE.md) at any depth.
    if basename in DOCTRINE_BASENAMES:
        return f"doctrine:{normalized_path}"

    # Prod / production paths (token-bounded so 'producer' is unaffected).
    if any(PROD_TOKEN_RE.search(part) is not None for part in parts):
        return f"prod_config:{normalized_path}"

    return None
