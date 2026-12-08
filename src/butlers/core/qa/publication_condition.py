"""Standing-condition producer and readers for QA publication capability (bu-ejow5p.6).

Publisher absence is a known standing condition (``qa_publication_capability`` in
``public.infra_conditions``), never a circuit-breaker failure streak. Each complete QA patrol
reconciles this source via ``butlers.core.infra_conditions.reconcile_snapshot``:

- Publisher absent with at least one retained unpublished proposal: opens once, updates
  ``held_proposals`` in place on subsequent patrols without creating duplicate episodes, and
  ages/escalates through the ledger's ``escalation_due`` schedule.
- Publisher becomes available or held proposal count drops to zero: resolves ONLY on a complete
  patrol snapshot (``snapshot_complete=True``).
- Patrol errors or partial discovery (``snapshot_complete=False``): never resolves an active
  episode by omission.
- External notification (Telegram) fires only on episode open/reopen and ``escalation_due``
  (resolved 2026-11-22 owner decision); routine confirmations stay dashboard-only.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final

from butlers.core.healing.constants import QA_PUBLICATION_UNAVAILABLE_PREFIX
from butlers.core.infra_conditions import (
    ConditionTransition,
    Observation,
    compute_fingerprint,
    get_active_condition,
    reconcile_snapshot,
)

PUBLICATION_CAPABILITY_SOURCE: Final[str] = "qa_publication_capability"
PUBLICATION_PAUSE_BLOCKER: Final[str] = "bu-mc01y5.7"
PUBLICATION_IDENTITY_VERSION: Final[int] = 1
PUBLICATION_PAUSE_REASON: Final[str] = (
    f"Publication paused pending isolation ({PUBLICATION_PAUSE_BLOCKER})"
)
PUBLICATION_CAPABILITY_FINGERPRINT: Final[str] = compute_fingerprint(
    PUBLICATION_CAPABILITY_SOURCE,
    PUBLICATION_IDENTITY_VERSION,
    {"source": PUBLICATION_CAPABILITY_SOURCE, "condition": "publication_paused"},
)
_INITIAL_GRACE_SECONDS: Final[float] = 3600.0

#: Canonical predicate for an active held unpublished proposal in ``public.healing_attempts``
#: (aliased as ``a``). Matches bu-ejow5p.2 retention + unpruned export + no bound PR.
HELD_PROPOSAL_PREDICATE_SQL: Final[str] = f"""(
    a.pr_url IS NULL
    AND a.status = 'failed'
    AND a.error_detail LIKE '{QA_PUBLICATION_UNAVAILABLE_PREFIX}%'
    AND EXISTS (
        SELECT 1 FROM public.qa_publication_exports AS x
        WHERE x.attempt_id = a.id
          AND x.pruned_at IS NULL
    )
)"""

HELD_PROPOSALS_SQL: Final[str] = f"""
    SELECT
        COUNT(*) AS held_proposals,
        MIN(a.closed_at) AS oldest_at
    FROM public.healing_attempts AS a
    WHERE a.qa_patrol_id IS NOT NULL
      AND {HELD_PROPOSAL_PREDICATE_SQL}
"""

#: Cause codes that mean automated publication is disabled (used to distinguish a standing
#: publication gate from a genuine execution failure).
PUBLICATION_DISABLED_CAUSES: Final[frozenset[str]] = frozenset(
    {"publisher_unconfigured", "publication_disabled"}
)


def is_publication_disabled_cause(cause: str | None) -> bool:
    """Return True when *cause* indicates publication is deliberately disabled."""
    return cause in PUBLICATION_DISABLED_CAUSES


def format_publication_paused_summary(
    held_proposals: int,
    *,
    blocker: str = PUBLICATION_PAUSE_BLOCKER,
    executions_healthy: bool = True,
) -> str:
    """Format the one-line standing-condition description for paused publication."""
    tail = "executions healthy" if executions_healthy else "circuit breaker open"
    if held_proposals > 0:
        noun = "fix" if held_proposals == 1 else "fixes"
        return (
            f"QA: {held_proposals} {noun} drafted and held; "
            f"publication paused pending isolation ({blocker}); {tail}"
        )
    return f"QA: publication paused pending isolation ({blocker}); {tail}"


def should_notify_publication_transition(transition: ConditionTransition) -> bool:
    """Owner decision (2026-11-22): notify only on open/reopen and escalation_due."""
    return transition.transition in ("opened", "reopened", "escalation_due")


async def count_held_proposals(pool: Any) -> tuple[int, datetime | None]:
    """Return ``(held_proposals, oldest_closed_at)`` across all QA attempts."""
    row = await pool.fetchrow(HELD_PROPOSALS_SQL)
    if row is None:
        return 0, None
    return int(row["held_proposals"] or 0), row["oldest_at"]


async def get_active_publication_condition(pool: Any) -> dict[str, Any] | None:
    """Return the active ``qa_publication_capability`` episode, or ``None`` if absent.

    Validates the returned row's ``source`` so an unrelated mock row cannot masquerade as
    an active standing condition.
    """
    row = await get_active_condition(
        pool,
        source=PUBLICATION_CAPABILITY_SOURCE,
        fingerprint=PUBLICATION_CAPABILITY_FINGERPRINT,
    )
    if row is None or row.get("source") != PUBLICATION_CAPABILITY_SOURCE:
        return None
    return row


async def reconcile_publication_capability(
    pool: Any,
    *,
    publisher_enabled: bool,
    snapshot_complete: bool,
    blocker: str = PUBLICATION_PAUSE_BLOCKER,
    initial_grace_seconds: float = _INITIAL_GRACE_SECONDS,
) -> list[ConditionTransition]:
    """Reconcile the ``qa_publication_capability`` standing condition after a patrol.

    Opens/updates when ``publisher_enabled`` is False and at least one retained proposal is held.
    Resolves when ``publisher_enabled`` is True or held count reaches zero, ONLY when
    ``snapshot_complete`` is True.
    """
    observations: list[Observation] = []
    if not publisher_enabled:
        held_proposals, oldest_at = await count_held_proposals(pool)
        if held_proposals > 0:
            metadata: dict[str, Any] = {
                "state": "paused",
                "held_proposals": held_proposals,
                "blocker": blocker,
            }
            if oldest_at is not None:
                metadata["oldest_proposal_at"] = oldest_at.isoformat()
            summary = format_publication_paused_summary(held_proposals, blocker=blocker)[:500]
            observations.append(
                Observation(
                    fingerprint=PUBLICATION_CAPABILITY_FINGERPRINT,
                    summary=summary,
                    metadata=metadata,
                    identity_version=PUBLICATION_IDENTITY_VERSION,
                )
            )
    return await reconcile_snapshot(
        pool,
        source=PUBLICATION_CAPABILITY_SOURCE,
        observations=observations,
        snapshot_complete=snapshot_complete,
        initial_grace_seconds=initial_grace_seconds,
    )
