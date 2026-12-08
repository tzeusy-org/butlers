"""QA-to-fleet handoff loop closure from git trailers, deployments, and recovery patrols.

Implements ``bu-ejow5p.10`` Component [4]:

1. **Git trailer scan & revert detection**: scans reachable commits on the configured ref
   (default ``origin/main``) using ``butlers.core.git_env.isolated_git_env`` for
   ``QA-Handoff: <uuid>`` (and alias ``QA-Handoff-Id: <uuid>``) trailers plus ``Revert``
   commits. Matching ``offered`` handoffs advance to ``merged_seen`` with ``fix_commit_sha``;
   reverts of a recorded fix SHA return ``merged_seen``/``deployed`` handoffs to ``offered``;
   forged or unknown handoff IDs are ignored and logged.
2. **Deployment ancestry**: reads the latest successful row in ``public.deployments``. When
   ``git_sha`` is ``'unknown'``, ``merged_seen`` handoffs remain ``merged_seen`` with
   ``closure_cause='deploy_sha_unknown'``. When ``git merge-base --is-ancestor <fix> <deploy>``
   holds, ``merged_seen`` advances to ``deployed`` with ``deployment_id`` and ``deployed_at``.
3. **Recovery verdict & regression generation**: once ``deployed``, a post-deploy recurrence
   of the same ``incident_key`` atomically marks the row ``regressed`` and opens generation
   ``N + 1`` linked via ``regression_of``. A complete patrol covering all relevant source types
   with at least one qualifying observed opportunity and no recurrence advances ``deployed`` to
   ``verified`` (and promotes pending handoffs); empty idle patrols leave it unverified.
4. **Concurrency safety**: all state transitions execute under ``ADMIT_LOCK_SQL`` with
   compare-and-swap predicates on ``(id, state, generation)``, guaranteeing at most one
   transition across concurrent patrol and ``force_patrol`` runs.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from butlers.core.qa.handoff import HandoffAdmissionConfig, promote_pending_handoffs
from butlers.core.qa.handoff_git import (
    HEX40_RE,
    HEX_SHA_RE,
    TRAILER_RE,
    GitCommitRecord,
    GitHandoffEvent,
    is_commit_ancestor,
    read_git_commits,
    resolve_git_handoff_events,
)
from butlers.core.qa.handoff_packet import (
    HandoffPacketValidationError,
    compute_incident_key,
    validate_finding_structure,
)
from butlers.core.qa.handoff_store import (
    ADMIT_LOCK_SQL,
    HANDOFF_COLUMNS,
    AsyncSession,
    HandoffRow,
    clear_transient_closure_cause,
    evaluate_caps,
    fetch_existing_handoff_ids,
    fetch_open_handoffs,
    session_tx,
    set_handoff_closure_cause,
)
from butlers.core.qa.journal import record_event
from butlers.core.qa.models import QaFinding

logger = logging.getLogger(__name__)

_TRANSIENT_GIT_CAUSES: tuple[str, ...] = (
    "clone_refresh_failed",
    "repo_unavailable",
    "git_log_failed",
)
_TRANSIENT_DEPLOY_CAUSES: tuple[str, ...] = (
    "deploy_sha_unknown",
    "deploy_ancestry_unavailable",
)

__all__ = [
    "GitCommitRecord",
    "GitHandoffEvent",
    "HandoffClosureResult",
    "PatrolObservation",
    "is_commit_ancestor",
    "read_git_commits",
    "resolve_git_handoff_events",
    "run_handoff_closure",
]


@dataclass(frozen=True)
class PatrolObservation:
    """Patrol coverage and opportunity evidence used for recovery verdicts."""

    patrol_id: uuid.UUID
    patrol_started_at: datetime
    discovery_complete: bool
    sources_polled: frozenset[str]
    observed_findings: Sequence[QaFinding] = ()
    observed_opportunities_by_butler: Mapping[str, int] = field(default_factory=dict)
    observed_latest_activity_at_by_butler: Mapping[str, datetime] = field(default_factory=dict)
    patrol_window_start: datetime | None = None


@dataclass
class HandoffClosureResult:
    """Structured outcome of one handoff closure pass."""

    merged_seen: list[HandoffRow] = field(default_factory=list)
    reverted: list[HandoffRow] = field(default_factory=list)
    deployed: list[HandoffRow] = field(default_factory=list)
    verified: list[HandoffRow] = field(default_factory=list)
    regressed: list[HandoffRow] = field(default_factory=list)
    regression_handoffs: list[HandoffRow] = field(default_factory=list)
    promoted_pending: list[HandoffRow] = field(default_factory=list)
    ignored_forged_ids: list[str] = field(default_factory=list)
    skipped_reason: str | None = None

    @property
    def transition_count(self) -> int:
        return (
            len(self.merged_seen)
            + len(self.reverted)
            + len(self.deployed)
            + len(self.verified)
            + len(self.regressed)
        )


async def _record_closure_journal(
    conn: Any,
    row: HandoffRow,
    *,
    step: Literal["merged", "concluded", "escalated"],
    text: str,
    detail: str | None = None,
    data: dict[str, Any] | None = None,
) -> None:
    attempt_id = row.get("healing_attempt_id")
    if attempt_id is None:
        return
    await record_event(
        conn,
        attempt_id=attempt_id,
        step=step,
        text=text,
        detail=detail,
        data={"handoff_id": str(row["id"]), "incident_key": row["incident_key"], **(data or {})},
    )


async def _apply_git_events(
    session: AsyncSession,
    open_rows: Sequence[HandoffRow],
    events: Mapping[uuid.UUID, GitHandoffEvent],
    result: HandoffClosureResult,
) -> None:
    for row in open_rows:
        hid: uuid.UUID = row["id"]
        event = events.get(hid)
        if event is None:
            continue
        state: str = row["state"]
        gen: int = int(row["generation"])

        if event.action == "merged" and state == "offered":
            async with session_tx(session) as conn:
                await conn.execute(ADMIT_LOCK_SQL)
                updated = await conn.fetchrow(
                    f"""
                    UPDATE public.qa_handoffs
                    SET state = 'merged_seen',
                        fix_commit_sha = $3,
                        merged_seen_at = now(),
                        closure_cause = NULL,
                        updated_at = now()
                    WHERE id = $1 AND state = 'offered' AND generation = $2
                    RETURNING {HANDOFF_COLUMNS}
                    """,
                    hid,
                    gen,
                    event.commit_sha,
                )
                if updated is not None:
                    updated_dict = dict(updated)
                    result.merged_seen.append(updated_dict)
                    await _record_closure_journal(
                        conn,
                        updated_dict,
                        step="merged",
                        text=f"QA handoff fix merged · {event.commit_sha[:12]}",
                        detail=f"commit={event.commit_sha}",
                        data={"fix_commit_sha": event.commit_sha},
                    )
        elif event.action == "reverted" and state in {"merged_seen", "deployed"}:
            async with session_tx(session) as conn:
                await conn.execute(ADMIT_LOCK_SQL)
                updated = await conn.fetchrow(
                    f"""
                    UPDATE public.qa_handoffs
                    SET state = 'offered',
                        fix_commit_sha = NULL,
                        merged_seen_at = NULL,
                        deployment_id = NULL,
                        deployed_sha = NULL,
                        deployed_at = NULL,
                        closure_cause = 'reverted',
                        updated_at = now()
                    WHERE id = $1 AND state = $2 AND generation = $3
                    RETURNING {HANDOFF_COLUMNS}
                    """,
                    hid,
                    state,
                    gen,
                )
                if updated is not None:
                    updated_dict = dict(updated)
                    result.reverted.append(updated_dict)
                    await _record_closure_journal(
                        conn,
                        updated_dict,
                        step="escalated",
                        text=f"QA handoff fix reverted · {event.commit_sha[:12]}",
                        detail=f"revert_commit={event.commit_sha}",
                        data={"revert_commit_sha": event.commit_sha},
                    )


async def _advance_deployments(
    session: AsyncSession,
    repo_root: Path,
    result: HandoffClosureResult,
) -> None:
    merged_rows = [r for r in await fetch_open_handoffs(session) if r["state"] == "merged_seen"]
    if not merged_rows:
        return

    deploy_row = await session.fetchrow(
        """
        SELECT id, git_sha, started_at, finished_at
        FROM public.deployments
        WHERE result = 'success'
        ORDER BY started_at DESC, id DESC
        LIMIT 1
        """
    )
    if deploy_row is None:
        return

    deploy_sha = str(deploy_row["git_sha"] or "").strip().lower()
    if deploy_sha == "unknown" or not HEX_SHA_RE.fullmatch(deploy_sha):
        for row in merged_rows:
            await set_handoff_closure_cause(
                session, row["id"], "merged_seen", int(row["generation"]), "deploy_sha_unknown"
            )
        return

    deploy_id: uuid.UUID = deploy_row["id"]
    deploy_ts: datetime = deploy_row["finished_at"] or deploy_row["started_at"] or datetime.now(UTC)

    for row in merged_rows:
        fix_sha = row.get("fix_commit_sha")
        if not isinstance(fix_sha, str) or not HEX40_RE.fullmatch(fix_sha):
            continue
        rc = await is_commit_ancestor(repo_root, fix_sha, deploy_sha)
        if rc == 0:
            async with session_tx(session) as conn:
                await conn.execute(ADMIT_LOCK_SQL)
                updated = await conn.fetchrow(
                    f"""
                    UPDATE public.qa_handoffs
                    SET state = 'deployed',
                        deployment_id = $3,
                        deployed_sha = $4,
                        deployed_at = $5,
                        closure_cause = NULL,
                        updated_at = now()
                    WHERE id = $1
                      AND state = 'merged_seen'
                      AND generation = $2
                      AND fix_commit_sha = $6
                    RETURNING {HANDOFF_COLUMNS}
                    """,
                    row["id"],
                    int(row["generation"]),
                    deploy_id,
                    deploy_sha,
                    deploy_ts,
                    fix_sha,
                )
                if updated is not None:
                    result.deployed.append(dict(updated))
        elif rc == 1:
            await clear_transient_closure_cause(
                session,
                row["id"],
                "merged_seen",
                int(row["generation"]),
                _TRANSIENT_DEPLOY_CAUSES,
            )
        elif rc > 1:
            await set_handoff_closure_cause(
                session,
                row["id"],
                "merged_seen",
                int(row["generation"]),
                "deploy_ancestry_unavailable",
            )


def _index_observed_findings(
    findings: Sequence[QaFinding],
) -> dict[str, list[tuple[QaFinding, str, str, int]]]:
    """Map incident_key -> list of (finding, fingerprint, source_type, severity)."""
    by_key: dict[str, list[tuple[QaFinding, str, str, int]]] = {}
    for finding in findings:
        try:
            butler, exc_type, call_site, fp, src_type, sev = validate_finding_structure(finding)
        except HandoffPacketValidationError:
            continue
        key = compute_incident_key(butler, exc_type, call_site)
        by_key.setdefault(key, []).append((finding, fp, src_type, sev))
    return by_key


async def _evaluate_deployed_handoffs(
    session: AsyncSession,
    observation: PatrolObservation,
    admission_config: HandoffAdmissionConfig,
    result: HandoffClosureResult,
) -> None:
    deployed_rows = [r for r in await fetch_open_handoffs(session) if r["state"] == "deployed"]
    if not deployed_rows:
        return

    observed_by_key = _index_observed_findings(observation.observed_findings)

    for row in deployed_rows:
        hid: uuid.UUID = row["id"]
        gen: int = int(row["generation"])
        deployed_at: datetime | None = row.get("deployed_at")
        matches = [
            entry
            for entry in observed_by_key.get(row["incident_key"], ())
            if deployed_at is None or entry[0].last_seen >= deployed_at
        ]

        if matches:
            await _record_regression(session, row, matches, admission_config, result)
            continue

        required_sources = set(row.get("source_types") or ())
        coverage_complete = (
            observation.discovery_complete
            and bool(observation.sources_polled)
            and required_sources <= observation.sources_polled
        )
        if not coverage_complete:
            await set_handoff_closure_cause(session, hid, "deployed", gen, "incomplete_coverage")
            continue

        if deployed_at is not None and observation.patrol_started_at < deployed_at:
            continue

        butler = row["source_butler"]
        opportunity = int(observation.observed_opportunities_by_butler.get(butler, 0))
        latest_ts = observation.observed_latest_activity_at_by_butler.get(butler)
        post_deploy_activity = opportunity >= 1
        if post_deploy_activity and deployed_at is not None:
            if latest_ts is not None:
                post_deploy_activity = latest_ts >= deployed_at
            elif observation.patrol_window_start is not None:
                post_deploy_activity = observation.patrol_window_start >= deployed_at
        if not post_deploy_activity:
            await set_handoff_closure_cause(session, hid, "deployed", gen, "no_opportunity")
            continue

        async with session_tx(session) as conn:
            await conn.execute(ADMIT_LOCK_SQL)
            updated = await conn.fetchrow(
                f"""
                UPDATE public.qa_handoffs
                SET state = 'verified',
                    verified_at = now(),
                    closure_cause = NULL,
                    updated_at = now()
                WHERE id = $1 AND state = 'deployed' AND generation = $2
                RETURNING {HANDOFF_COLUMNS}
                """,
                hid,
                gen,
            )
            if updated is not None:
                updated_dict = dict(updated)
                result.verified.append(updated_dict)
                await _record_closure_journal(
                    conn,
                    updated_dict,
                    step="concluded",
                    text=f"QA handoff verified recovered · gen {gen}",
                    detail=f"patrol_id={observation.patrol_id}",
                    data={"patrol_id": str(observation.patrol_id), "generation": gen},
                )


async def _record_regression(
    session: AsyncSession,
    row: HandoffRow,
    matches: Sequence[tuple[QaFinding, str, str, int]],
    cfg: HandoffAdmissionConfig,
    result: HandoffClosureResult,
) -> None:
    hid: uuid.UUID = row["id"]
    gen: int = int(row["generation"])
    fingerprints = sorted({fp for _, fp, _, _ in matches})
    source_types = sorted({src for _, _, src, _ in matches})
    severity_min = min(sev for _, _, _, sev in matches)
    occurrence_total = sum(max(f.occurrence_count, 1) for f, _, _, _ in matches)
    first_seen = min(f.first_seen for f, _, _, _ in matches)
    last_seen = max(f.last_seen for f, _, _, _ in matches)

    async with session_tx(session) as conn:
        await conn.execute(ADMIT_LOCK_SQL)
        regressed = await conn.fetchrow(
            f"""
            UPDATE public.qa_handoffs
            SET state = 'regressed',
                closure_cause = 'recurred_after_deploy',
                updated_at = now()
            WHERE id = $1 AND state = 'deployed' AND generation = $2
            RETURNING {HANDOFF_COLUMNS}
            """,
            hid,
            gen,
        )
        if regressed is None:
            return
        regressed_dict = dict(regressed)
        result.regressed.append(regressed_dict)

        cap_reason = await evaluate_caps(
            conn,
            row["source_butler"],
            max_open=cfg.max_open,
            max_new_per_day=cfg.max_new_per_day,
            max_per_butler=cfg.max_per_butler,
        )
        next_state = "pending" if cap_reason is not None else "offered"
        next_gen = gen + 1
        new_row = await conn.fetchrow(
            f"""
            INSERT INTO public.qa_handoffs (
                incident_key, source_butler, exception_type, call_site,
                fingerprints, source_types, severity_min, occurrence_total,
                patrols_seen, first_seen, last_seen, state, generation,
                regression_of, dossier_case_id, healing_attempt_id, offered_at
            )
            VALUES (
                $1, $2, $3, $4,
                $5::text[], $6::text[], $7, $8,
                1, $9, $10, $11, $12,
                $13, $14, $15,
                CASE WHEN $11 = 'offered' THEN now() ELSE NULL END
            )
            ON CONFLICT (incident_key)
                WHERE state IN ('pending', 'offered', 'merged_seen', 'deployed')
            DO NOTHING
            RETURNING {HANDOFF_COLUMNS}
            """,
            row["incident_key"],
            row["source_butler"],
            row["exception_type"],
            row["call_site"],
            fingerprints,
            source_types,
            severity_min,
            occurrence_total,
            first_seen,
            last_seen,
            next_state,
            next_gen,
            hid,
            row.get("dossier_case_id"),
            row.get("healing_attempt_id"),
        )
        if new_row is not None:
            result.regression_handoffs.append(dict(new_row))
        await _record_closure_journal(
            conn,
            regressed_dict,
            step="escalated",
            text=f"QA handoff regressed after deploy · gen {next_gen}",
            detail=f"regression_of={hid}",
            data={"regression_of": str(hid), "generation": next_gen},
        )


async def run_handoff_closure(
    session: AsyncSession,
    *,
    repo_root: Path | None,
    observation: PatrolObservation | None = None,
    git_ref: str = "origin/main",
    clone_refresh_failed: bool = False,
    admission_config: HandoffAdmissionConfig | None = None,
) -> HandoffClosureResult:
    """Execute one idempotent QA handoff closure pass (git -> deploy -> recovery/regression)."""
    result = HandoffClosureResult()
    cfg = admission_config or HandoffAdmissionConfig()
    open_rows = await fetch_open_handoffs(session)
    if not open_rows:
        return result

    if clone_refresh_failed or repo_root is None or not (repo_root / ".git").exists():
        cause = "clone_refresh_failed" if clone_refresh_failed else "repo_unavailable"
        result.skipped_reason = cause
        for row in open_rows:
            if row["state"] in {"offered", "merged_seen"}:
                await set_handoff_closure_cause(
                    session, row["id"], row["state"], int(row["generation"]), cause
                )
    else:
        oldest_created = min(r["created_at"] for r in open_rows if r.get("created_at") is not None)
        commits = await read_git_commits(repo_root, git_ref=git_ref, since=oldest_created)
        if commits is None:
            result.skipped_reason = "git_log_failed"
            for row in open_rows:
                if row["state"] in {"offered", "merged_seen"}:
                    await set_handoff_closure_cause(
                        session, row["id"], row["state"], int(row["generation"]), "git_log_failed"
                    )
        else:
            candidate_uuids: set[uuid.UUID] = {r["id"] for r in open_rows}
            for commit in commits:
                for tok in TRAILER_RE.findall(commit.body):
                    try:
                        candidate_uuids.add(uuid.UUID(tok))
                    except ValueError:
                        pass
            known_ids = await fetch_existing_handoff_ids(session, candidate_uuids)
            existing_fix_shas: dict[str, set[uuid.UUID]] = {}
            for r in open_rows:
                fix_sha = r.get("fix_commit_sha")
                if isinstance(fix_sha, str) and fix_sha:
                    existing_fix_shas.setdefault(fix_sha.lower(), set()).add(r["id"])

            events, forged = resolve_git_handoff_events(
                commits, known_handoff_ids=known_ids, existing_fix_shas=existing_fix_shas
            )
            result.ignored_forged_ids.extend(forged)
            await _apply_git_events(session, open_rows, events, result)
            for row in open_rows:
                if row["state"] in {"offered", "merged_seen"} and row["id"] not in events:
                    await clear_transient_closure_cause(
                        session,
                        row["id"],
                        row["state"],
                        int(row["generation"]),
                        _TRANSIENT_GIT_CAUSES,
                    )
            await _advance_deployments(session, repo_root, result)

    if observation is not None:
        await _evaluate_deployed_handoffs(session, observation, cfg, result)

    if result.verified:
        result.promoted_pending = await promote_pending_handoffs(session, config=cfg)

    return result
