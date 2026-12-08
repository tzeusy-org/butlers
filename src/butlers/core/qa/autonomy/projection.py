"""Idempotent track-record projection, deployment recovery linkage, and suggestion minting.

Recomputes all counts and the canonical SHA-256 ``evidence_digest`` deterministically from
immutable rows in ``public.qa_autonomy_events``.  Historical ``legacy_unverified`` rows are
surfaced as context only and never credited toward promotion thresholds.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from butlers.core.qa.autonomy.models import AutonomyRung
from butlers.core.qa.autonomy.store import (
    AutonomyClassRecord,
    AutonomyEventRecord,
    AutonomySuggestionRecord,
    acquire_tx,
    append_autonomy_event,
    get_autonomy_class,
    list_autonomy_events,
)

#: Promotion thresholds (owner release bu-l34qcx 2026-11-22; RFC 0040).
L2_TO_L3_ADOPTED_MIN: Final[int] = 5
L2_TO_L3_RECENT_WINDOW: Final[int] = 10
L3_TO_L4_VERIFIED_MIN: Final[int] = 10
POST_MERGE_WATCH_DAYS: Final[int] = 7

_RECENT_OUTCOME_TYPES: Final[frozenset[str]] = frozenset(
    {"proposal_adopted", "pr_merged", "owner_rejected", "rollback_recommended"}
)
_RECENT_BAD_OUTCOME_TYPES: Final[frozenset[str]] = frozenset(
    {"owner_rejected", "rollback_recommended"}
)
_EPOCH_RESET_EVENT_TYPES: Final[frozenset[str]] = frozenset({"demoted", "restore_reset"})
_EVENT_TIE_ORDER: Final[dict[str, int]] = {
    "demoted": 90,
    "restore_reset": 90,
}


@dataclass(frozen=True, slots=True)
class ClassTrackRecord:
    """Deterministic track-record projection for one failure class."""

    class_key: str
    adopted: int
    merged: int
    red_green: int
    unproven_fix: int
    verified_recovery: int
    merged_not_deployed: int
    regressed: int
    reverted: int
    rejected: int
    legacy_unverified: int
    qualifying_l4_units: int
    recent_rejections_last_10: int
    evidence_digest: str


def _canonical_event_digest(class_key: str, events: Sequence[AutonomyEventRecord]) -> str:
    """Hash immutable evidence events canonically so recomputation is bit-identical."""
    canonical_rows = sorted(
        (
            ev.event_type,
            ev.idempotency_key,
            ev.occurred_at.astimezone(UTC).isoformat(),
            ev.squash_sha or "",
            ev.revert_sha or "",
            ev.blast_radius or "",
            ev.pr_number if ev.pr_number is not None else -1,
            str(ev.deployment_id) if ev.deployment_id is not None else "",
        )
        for ev in events
        if ev.event_type != "legacy_unverified"
    )
    payload = json.dumps(
        {"class_key": class_key, "events": canonical_rows},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _unit_key(ev: AutonomyEventRecord) -> str:
    if ev.squash_sha:
        return f"sha:{ev.squash_sha}"
    if ev.pr_number is not None:
        return f"pr:{ev.pr_number}"
    if ev.attempt_id is not None:
        return f"attempt:{ev.attempt_id}"
    return f"idem:{ev.idempotency_key}"


def compute_track_record(
    class_key: str,
    events: Sequence[AutonomyEventRecord],
    *,
    watch_window_days: int = POST_MERGE_WATCH_DAYS,
) -> ClassTrackRecord:
    """Pure idempotent projection from immutable *events* (excludes ``legacy_unverified``).

    Promotion-eligibility counters reset at each ``demoted`` or ``restore_reset`` boundary
    so a demoted class cannot immediately re-suggest promotion from stale pre-demotion
    credits and can re-earn L4 after a clean post-demotion streak.
    """
    ordered = sorted(
        events,
        key=lambda e: (
            e.occurred_at,
            _EVENT_TIE_ORDER.get(e.event_type, 50),
            e.event_type,
            e.idempotency_key,
        ),
    )

    adopted = 0
    merged = 0
    red_green = 0
    unproven_fix = 0
    regressed = 0
    reverted = 0
    rejected = 0
    legacy_unverified = 0

    # Per-merge unit tracking keyed by squash_sha / pr_number / attempt_id.
    merged_units: dict[str, AutonomyEventRecord] = {}
    red_green_units: set[str] = set()
    low_radius_units: set[str] = set()
    recovered_units: set[str] = set()
    bad_units: set[str] = set()
    recent_epoch_outcomes: list[AutonomyEventRecord] = []

    for ev in ordered:
        et = ev.event_type
        if et == "legacy_unverified":
            legacy_unverified += 1
            continue
        if et in _EPOCH_RESET_EVENT_TYPES:
            adopted = 0
            merged = 0
            red_green = 0
            unproven_fix = 0
            regressed = 0
            reverted = 0
            rejected = 0
            merged_units.clear()
            red_green_units.clear()
            low_radius_units.clear()
            recovered_units.clear()
            bad_units.clear()
            recent_epoch_outcomes.clear()
            continue
        if et in _RECENT_OUTCOME_TYPES:
            recent_epoch_outcomes.append(ev)
        if et == "proposal_adopted":
            adopted += 1
        elif et == "pr_merged":
            merged += 1
            ukey = _unit_key(ev)
            merged_units[ukey] = ev
            if ev.blast_radius == "low":
                low_radius_units.add(ukey)
        elif et == "red_green_passed":
            red_green += 1
            ukey = _unit_key(ev)
            red_green_units.add(ukey)
            if ev.blast_radius == "low":
                low_radius_units.add(ukey)
        elif et == "red_green_failed":
            unproven_fix += 1
            bad_units.add(_unit_key(ev))
        elif et == "recovery_verified":
            ukey = _unit_key(ev)
            recovered_units.add(ukey)
            if ev.blast_radius == "low":
                low_radius_units.add(ukey)
        elif et == "regression_detected":
            regressed += 1
            ukey = _unit_key(ev)
            merge_ev = merged_units.get(ukey)
            if merge_ev is None or (
                ev.occurred_at - merge_ev.occurred_at <= timedelta(days=watch_window_days)
            ):
                bad_units.add(ukey)
        elif et == "rollback_recommended":
            regressed += 1
            bad_units.add(_unit_key(ev))
        elif et == "commit_reverted":
            reverted += 1
            bad_units.add(_unit_key(ev))
        elif et == "owner_rejected":
            rejected += 1
            bad_units.add(_unit_key(ev))

    verified_recovery = len(recovered_units - bad_units)
    merged_not_deployed = sum(
        1 for ukey in merged_units if ukey not in recovered_units and ukey not in bad_units
    )
    qualifying_l4_units = sum(
        1
        for ukey in merged_units
        if ukey in recovered_units
        and ukey in red_green_units
        and ukey in low_radius_units
        and ukey not in bad_units
    )

    recent_outcomes = recent_epoch_outcomes[-L2_TO_L3_RECENT_WINDOW:]
    recent_rejections = sum(
        1 for ev in recent_outcomes if ev.event_type in _RECENT_BAD_OUTCOME_TYPES
    )

    return ClassTrackRecord(
        class_key=class_key,
        adopted=adopted,
        merged=merged,
        red_green=red_green,
        unproven_fix=unproven_fix,
        verified_recovery=verified_recovery,
        merged_not_deployed=merged_not_deployed,
        regressed=regressed,
        reverted=reverted,
        rejected=rejected,
        legacy_unverified=legacy_unverified,
        qualifying_l4_units=qualifying_l4_units,
        recent_rejections_last_10=recent_rejections,
        evidence_digest=_canonical_event_digest(class_key, ordered),
    )


async def recompute_class_projection(
    conn_or_pool: Any,
    class_key: str,
    *,
    persist_digest: bool = True,
) -> ClassTrackRecord:
    """Load immutable events for *class_key* and recompute its track-record projection."""
    events = await list_autonomy_events(conn_or_pool, class_key)
    track = compute_track_record(class_key, events)
    if persist_digest:
        await conn_or_pool.execute(
            """
            UPDATE public.qa_autonomy_classes
            SET evidence_digest = $2,
                updated_at = now()
            WHERE class_key = $1
              AND evidence_digest IS DISTINCT FROM $2
            """,
            class_key,
            track.evidence_digest,
        )
    return track


def _receipt_confirms_recovery(receipt: Mapping[str, Any] | None) -> bool:
    if not receipt:
        return False
    if receipt.get("recovered") is True or receipt.get("verified") is True:
        return True
    status = str(receipt.get("status", "")).strip().lower()
    return status in {"recovered", "verified"}


async def record_deployed_recovery(
    conn_or_pool: Any,
    *,
    class_key: str,
    squash_sha: str,
    recovery_receipt: Mapping[str, Any],
    pr_number: int | None = None,
    attempt_id: uuid.UUID | None = None,
    blast_radius: str | None = None,
    occurred_at: datetime | None = None,
) -> tuple[bool, ClassTrackRecord]:
    """Credit one verified recovery unit iff a successful deployment row carries *squash_sha*.

    Elapsed time never substitutes for deployment evidence: if no successful deployment
    row matches *squash_sha* (or *recovery_receipt* does not confirm recovery), nothing is
    credited and the merge remains ``merged_not_deployed``.
    """
    if not _receipt_confirms_recovery(recovery_receipt):
        return False, await recompute_class_projection(conn_or_pool, class_key)

    deploy_row = await conn_or_pool.fetchrow(
        """
        SELECT id, git_sha, result
        FROM public.deployments
        WHERE result = 'success'
          AND git_sha = $1
        ORDER BY started_at DESC
        LIMIT 1
        """,
        squash_sha,
    )
    if deploy_row is None:
        return False, await recompute_class_projection(conn_or_pool, class_key)

    await append_autonomy_event(
        conn_or_pool,
        class_key=class_key,
        event_type="recovery_verified",
        idempotency_key=f"recovery:{squash_sha}:{deploy_row['id']}",
        attempt_id=attempt_id,
        pr_number=pr_number,
        squash_sha=squash_sha,
        deployment_id=deploy_row["id"],
        blast_radius=blast_radius,
        metadata={"recovery_receipt": dict(recovery_receipt), "git_sha": deploy_row["git_sha"]},
        occurred_at=occurred_at,
    )
    track = await recompute_class_projection(conn_or_pool, class_key)
    return True, track


def evaluate_promotion_eligibility(
    record: AutonomyClassRecord,
    track: ClassTrackRecord,
) -> AutonomyRung | None:
    """Return the next eligible promotion rung for *record*, or ``None`` if ineligible.

    An ``unknown`` exception class is permanently capped at ``L2`` and can never be
    suggested above ``L2``.
    """
    if record.exception_type == "unknown" or record.max_rung <= AutonomyRung.L2:
        return None
    if record.breaker_open:
        return None
    if (
        record.current_rung <= AutonomyRung.L2
        and record.max_rung >= AutonomyRung.L3
        and track.adopted >= L2_TO_L3_ADOPTED_MIN
        and track.recent_rejections_last_10 == 0
    ):
        return AutonomyRung.L3
    if (
        record.current_rung == AutonomyRung.L3
        and record.max_rung >= AutonomyRung.L4
        and track.qualifying_l4_units >= L3_TO_L4_VERIFIED_MIN
        and track.regressed == 0
        and track.reverted == 0
    ):
        return AutonomyRung.L4
    return None


async def mint_promotion_suggestion(
    conn_or_pool: Any,
    class_key: str,
) -> AutonomySuggestionRecord | None:
    """Deterministically mint a pending promotion suggestion when thresholds are met.

    Never auto-promotes: the owner must confirm via D13 step-up promotion.
    """
    async with acquire_tx(conn_or_pool) as conn:
        record = await get_autonomy_class(conn, class_key)
        if record is None:
            return None
        track = await recompute_class_projection(conn, class_key, persist_digest=True)
        target_rung = evaluate_promotion_eligibility(record, track)
        if target_rung is None or target_rung <= record.current_rung:
            return None

        row = await conn.fetchrow(
            """
            INSERT INTO public.qa_autonomy_suggestions (
                class_key, from_rung, to_rung, status, target_version, evidence_digest
            )
            VALUES ($1, $2, $3, 'pending', $4, $5)
            ON CONFLICT (class_key, to_rung) WHERE status = 'pending'
            DO UPDATE SET
                target_version = EXCLUDED.target_version,
                evidence_digest = EXCLUDED.evidence_digest
            RETURNING id, class_key, from_rung, to_rung, status, target_version,
                      evidence_digest, step_up_nonce_hash, decision_outcome,
                      created_at, resolved_at
            """,
            record.class_key,
            int(record.current_rung),
            int(target_rung),
            record.version,
            track.evidence_digest,
        )
        return AutonomySuggestionRecord.from_row(row) if row is not None else None
