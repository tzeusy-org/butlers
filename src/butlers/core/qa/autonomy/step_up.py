"""D13 step-up nonce verification, CAS promotion, and backup-restore reset (bu-ejow5p.15).

Promotion requires a verified D13 step-up proof bound to ``(class_key, to_rung, expected_version)``
and uses compare-and-set on ``version`` so a racing demotion always wins.  Replaying a consumed
step-up proof returns the original stored outcome idempotently only after verification and
``(class_key, to_rung, expected_version)`` match.  Backup-restore reset caps every class above
``L2`` back to at most ``L2`` until owner re-confirmation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from butlers.core.dashboard_stepup import StepUpBinding, consume_stepup, dashboard_stepup_proof
from butlers.core.qa.autonomy.models import AutonomyRung
from butlers.core.qa.autonomy.store import acquire_tx, append_autonomy_event

_PROMOTION_TARGET_NS = uuid.UUID("7f3b0c4d-4f8e-4e92-9f46-21a5b9a34201")
_LIVE_STEPUP_KIND = "promotion"
_LIVE_STEPUP_NAMESPACE = "qa"
_LIVE_STEPUP_RESULT_VERSION = 1

_STEPUP_UNAVAILABLE_ERRORS = (
    asyncpg.InvalidSchemaNameError,
    asyncpg.UndefinedTableError,
    asyncpg.UndefinedFunctionError,
    asyncpg.InsufficientPrivilegeError,
)


class StepUpVerificationError(RuntimeError):
    """Raised when a promotion request fails D13 step-up, CAS, or rung bounds."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True, slots=True)
class StepUpNonceReceipt:
    """Verified D13 step-up proof metadata recorded on a promoted class."""

    nonce_hash: str
    issuer: str
    action_digest: str
    verified_at: str


#: Async callable verifying a raw step-up nonce for ``(class_key, to_rung, expected_version)``.
StepUpNonceVerifier = Callable[[str, str, AutonomyRung, int], Awaitable[StepUpNonceReceipt | None]]


@dataclass(frozen=True, slots=True)
class PromotionOutcome:
    """Result of an owner-confirmed D13 step-up promotion (or idempotent replay)."""

    class_key: str
    previous_rung: AutonomyRung
    current_rung: AutonomyRung
    version: int
    replayed: bool
    evidence_digest: str | None
    step_up_receipt: dict[str, Any] | None


def hash_step_up_nonce(nonce: str) -> str:
    return hashlib.sha256(nonce.strip().encode("utf-8")).hexdigest()


def _promotion_action_digest(class_key: str, to_rung: AutonomyRung, expected_version: int) -> str:
    payload = f"qa_autonomy_promote:{class_key}:{int(to_rung)}:{expected_version}".encode()
    return hashlib.sha256(payload).hexdigest()


def derive_promotion_target_id(
    class_key: str,
    to_rung: AutonomyRung,
    expected_version: int,
) -> uuid.UUID:
    """Derive a deterministic UUID target for ``dashboard_stepup.bindings``."""
    return uuid.uuid5(
        _PROMOTION_TARGET_NS,
        f"{class_key}:{int(to_rung)}:{expected_version}",
    )


def build_promotion_stepup_binding(
    *,
    class_key: str,
    to_rung: AutonomyRung,
    expected_version: int,
    target_id: uuid.UUID,
) -> StepUpBinding:
    """Build the ``dashboard_stepup.consume`` binding for a QA autonomy promotion."""
    action_digest = _promotion_action_digest(class_key, to_rung, expected_version)
    return StepUpBinding(
        kind=_LIVE_STEPUP_KIND,
        target=str(target_id),
        request_digest=action_digest,
        action_digest=action_digest,
        namespace=_LIVE_STEPUP_NAMESPACE,
    )


def mint_hmac_step_up_nonce(
    secret: str,
    *,
    class_key: str,
    to_rung: AutonomyRung,
    expected_version: int,
    token_id: str | None = None,
    expires_at: datetime | None = None,
) -> str:
    """Mint a cryptographically bound D13 step-up nonce for testing or signed ceremonies."""
    tid = token_id or uuid.uuid4().hex
    exp = int((expires_at or (datetime.now(UTC) + timedelta(minutes=5))).timestamp())
    msg = f"{tid}.{exp}.{class_key}.{int(to_rung)}.{expected_version}"
    sig = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"d13.{tid}.{exp}.{sig}"


def make_hmac_step_up_verifier(
    secret: str,
    *,
    issuer: str = "owner_step_up",
    now_fn: Callable[[], datetime] | None = None,
) -> StepUpNonceVerifier:
    """Build a fail-closed HMAC step-up verifier bound to ``(class_key, to_rung, version)``."""

    async def _verify(
        nonce: str, class_key: str, to_rung: AutonomyRung, expected_version: int
    ) -> StepUpNonceReceipt | None:
        parts = nonce.strip().split(".")
        if len(parts) != 4 or parts[0] != "d13":
            return None
        _, tid, exp_raw, sig = parts
        if not tid or not sig:
            return None
        try:
            exp_ts = int(exp_raw)
        except ValueError:
            return None
        now = (now_fn or (lambda: datetime.now(UTC)))()
        if now.timestamp() > exp_ts:
            return None
        msg = f"{tid}.{exp_ts}.{class_key}.{int(to_rung)}.{expected_version}"
        expected_sig = hmac.new(
            secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        return StepUpNonceReceipt(
            nonce_hash=hash_step_up_nonce(nonce),
            issuer=issuer,
            action_digest=_promotion_action_digest(class_key, to_rung, expected_version),
            verified_at=now.isoformat(),
        )

    return _verify


def _outcome_from_replayed_row(
    replayed: Mapping[str, Any],
    *,
    class_key: str,
    to_rung: AutonomyRung,
    expected_version: int,
) -> PromotionOutcome:
    if (
        replayed["class_key"] != class_key
        or int(replayed["to_rung"]) != int(to_rung)
        or int(replayed["target_version"]) != expected_version
    ):
        raise StepUpVerificationError("step_up_nonce_reused")
    outcome_json = replayed["decision_outcome"]
    if isinstance(outcome_json, str):
        outcome_json = json.loads(outcome_json)
    outcome_dict = outcome_json if isinstance(outcome_json, dict) else {}
    return PromotionOutcome(
        class_key=class_key,
        previous_rung=AutonomyRung(int(outcome_dict.get("previous_rung", replayed["from_rung"]))),
        current_rung=AutonomyRung(int(outcome_dict.get("current_rung", replayed["to_rung"]))),
        version=int(outcome_dict.get("version", expected_version + 1)),
        replayed=True,
        evidence_digest=outcome_dict.get("evidence_digest") or replayed["evidence_digest"],
        step_up_receipt=outcome_dict.get("step_up_receipt"),
    )


async def _lookup_replayed_suggestion(
    conn: Any,
    nonce_hash: str,
) -> Mapping[str, Any] | None:
    return await conn.fetchrow(
        """
        SELECT class_key, from_rung, to_rung, target_version, decision_outcome, evidence_digest
        FROM public.qa_autonomy_suggestions
        WHERE step_up_nonce_hash = $1
          AND status = 'confirmed'
        """,
        nonce_hash,
    )


async def _resolve_target_uuid(
    conn: Any,
    *,
    class_key: str,
    to_rung: AutonomyRung,
    expected_version: int,
    suggestion_id: uuid.UUID | None,
) -> uuid.UUID:
    if suggestion_id is not None:
        return suggestion_id
    pending_id = await conn.fetchval(
        """
        SELECT id
        FROM public.qa_autonomy_suggestions
        WHERE class_key = $1
          AND to_rung = $2
          AND status = 'pending'
        LIMIT 1
        """,
        class_key,
        int(to_rung),
    )
    if pending_id is not None:
        return pending_id if isinstance(pending_id, uuid.UUID) else uuid.UUID(str(pending_id))
    return derive_promotion_target_id(class_key, to_rung, expected_version)


async def _verify_step_up(
    conn: Any,
    *,
    step_up_nonce: str | None,
    class_key: str,
    to_rung: AutonomyRung,
    expected_version: int,
    suggestion_id: uuid.UUID | None,
    step_up_verifier: StepUpNonceVerifier | None,
) -> tuple[StepUpNonceReceipt, StepUpBinding | None, dict[str, Any] | None]:
    """Verify D13 step-up proof BEFORE any replay lookup or mutation.

    Returns ``(receipt, live_binding_or_none, completed_result_or_none)``.
    When ``step_up_verifier is None`` (default live D13 path), the proof is read
    exclusively from ``dashboard_stepup_proof.get()`` (never ``step_up_nonce``).
    """
    if step_up_verifier is not None:
        effective = step_up_nonce.strip() if isinstance(step_up_nonce, str) else ""
        if len(effective) < 16:
            raise StepUpVerificationError("step_up_required")
        receipt = await step_up_verifier(effective, class_key, to_rung, expected_version)
        if receipt is None:
            raise StepUpVerificationError("step_up_invalid")
        return receipt, None, None

    proof = dashboard_stepup_proof.get()
    if proof is None or not isinstance(proof.nonce, str) or len(proof.nonce.strip()) < 16:
        raise StepUpVerificationError("step_up_required")

    target_uuid = await _resolve_target_uuid(
        conn,
        class_key=class_key,
        to_rung=to_rung,
        expected_version=expected_version,
        suggestion_id=suggestion_id,
    )
    binding = build_promotion_stepup_binding(
        class_key=class_key,
        to_rung=to_rung,
        expected_version=expected_version,
        target_id=target_uuid,
    )
    try:
        verdict = await consume_stepup(conn, "begin", binding)
    except _STEPUP_UNAVAILABLE_ERRORS as exc:
        raise StepUpVerificationError("step_up_unavailable") from exc

    state = verdict.get("state")
    receipt = StepUpNonceReceipt(
        nonce_hash=hash_step_up_nonce(proof.nonce),
        issuer="dashboard_stepup",
        action_digest=binding.action_digest,
        verified_at=datetime.now(UTC).isoformat(),
    )
    if state == "completed":
        raw_result = verdict.get("result")
        completed_result = raw_result if isinstance(raw_result, dict) else {}
        return receipt, binding, completed_result
    if state != "admitted":
        raise StepUpVerificationError("step_up_invalid")
    return receipt, binding, None


async def promote_class(
    conn_or_pool: Any,
    *,
    class_key: str,
    to_rung: AutonomyRung,
    expected_version: int,
    step_up_nonce: str | None = None,
    step_up_verifier: StepUpNonceVerifier | None = None,
    evidence_digest: str | None = None,
    suggestion_id: uuid.UUID | None = None,
    actor: str | None = None,
) -> PromotionOutcome:
    """Promote *class_key* to *to_rung* using D13 step-up verification and version CAS.

    Verification always precedes replay lookup.  Replaying an already-consumed step-up proof
    returns the stored outcome idempotently only when ``(class_key, to_rung, expected_version)``
    all match.  A concurrent demotion increments ``version`` under ``FOR UPDATE`` so promotion
    fails with ``version_conflict`` and the class ends demoted.
    """
    if step_up_verifier is not None:
        if not isinstance(step_up_nonce, str) or len(step_up_nonce.strip()) < 16:
            raise StepUpVerificationError("step_up_required")
    else:
        proof = dashboard_stepup_proof.get()
        if proof is None or not isinstance(proof.nonce, str) or len(proof.nonce.strip()) < 16:
            raise StepUpVerificationError("step_up_required")

    async with acquire_tx(conn_or_pool) as conn:
        receipt, live_binding, completed_result = await _verify_step_up(
            conn,
            step_up_nonce=step_up_nonce,
            class_key=class_key,
            to_rung=to_rung,
            expected_version=expected_version,
            suggestion_id=suggestion_id,
            step_up_verifier=step_up_verifier,
        )
        nonce_hash = receipt.nonce_hash

        # 1) Live dashboard_stepup replay (`begin` returned `{"state": "completed", "result": ...}`)
        if completed_result is not None:
            replayed = await _lookup_replayed_suggestion(conn, nonce_hash)
            if replayed is not None:
                return _outcome_from_replayed_row(
                    replayed,
                    class_key=class_key,
                    to_rung=to_rung,
                    expected_version=expected_version,
                )
            existing_cls = await conn.fetchrow(
                "SELECT current_rung, version, evidence_digest, step_up_receipt "
                "FROM public.qa_autonomy_classes WHERE class_key = $1",
                class_key,
            )
            prev_rung = AutonomyRung(max(0, int(to_rung) - 1))
            cur_rung = (
                AutonomyRung(int(existing_cls["current_rung"]))
                if existing_cls is not None
                else to_rung
            )
            ver = int(existing_cls["version"]) if existing_cls is not None else expected_version + 1
            ev_dig = (
                existing_cls["evidence_digest"] if existing_cls is not None else evidence_digest
            )
            stored_rcpt = (
                existing_cls["step_up_receipt"] if existing_cls is not None else completed_result
            )
            if isinstance(stored_rcpt, str):
                stored_rcpt = json.loads(stored_rcpt)
            return PromotionOutcome(
                class_key=class_key,
                previous_rung=prev_rung,
                current_rung=cur_rung,
                version=ver,
                replayed=True,
                evidence_digest=ev_dig,
                step_up_receipt=stored_rcpt if isinstance(stored_rcpt, dict) else completed_result,
            )

        # 2) Verified DI / HMAC replay check (always AFTER step_up_verifier succeeded)
        replayed = await _lookup_replayed_suggestion(conn, nonce_hash)
        if replayed is not None:
            return _outcome_from_replayed_row(
                replayed,
                class_key=class_key,
                to_rung=to_rung,
                expected_version=expected_version,
            )

        locked = await conn.fetchrow(
            """
            SELECT *
            FROM public.qa_autonomy_classes
            WHERE class_key = $1
            FOR UPDATE
            """,
            class_key,
        )
        if locked is None:
            raise StepUpVerificationError("unknown_class", f"Unknown autonomy class: {class_key}")

        current_rung = AutonomyRung(int(locked["current_rung"]))
        max_rung = AutonomyRung(int(locked["max_rung"]))
        if locked["exception_type"] == "unknown" and to_rung > AutonomyRung.L2:
            raise StepUpVerificationError("max_rung_exceeded")
        if to_rung > max_rung:
            raise StepUpVerificationError("max_rung_exceeded")
        if to_rung <= current_rung:
            raise StepUpVerificationError("not_a_promotion")
        if int(locked["version"]) != expected_version:
            raise StepUpVerificationError("version_conflict")

        rule_id = uuid.uuid4()
        receipt_dict: dict[str, Any] = {
            "nonce_hash": nonce_hash,
            "issuer": receipt.issuer,
            "action_digest": receipt.action_digest,
            "verified_at": receipt.verified_at,
        }
        if actor is not None:
            receipt_dict["actor"] = actor

        digest_value = evidence_digest or locked["evidence_digest"] or "uncomputed"
        updated = await conn.fetchrow(
            """
            UPDATE public.qa_autonomy_classes
            SET current_rung = $2,
                version = version + 1,
                minted_rule_id = $3,
                minted_rule_version = version + 1,
                step_up_receipt = $4::text::jsonb,
                evidence_digest = COALESCE($5, evidence_digest),
                updated_at = now()
            WHERE class_key = $1
              AND version = $6
            RETURNING *
            """,
            class_key,
            int(to_rung),
            rule_id,
            json.dumps(receipt_dict, sort_keys=True),
            evidence_digest,
            expected_version,
        )
        if updated is None:
            raise StepUpVerificationError("version_conflict")

        new_version = int(updated["version"])
        outcome_payload: dict[str, Any] = {
            "class_key": class_key,
            "previous_rung": int(current_rung),
            "current_rung": int(to_rung),
            "version": new_version,
            "minted_rule_id": str(rule_id),
            "evidence_digest": updated["evidence_digest"],
            "step_up_receipt": receipt_dict,
        }
        if actor is not None:
            outcome_payload["actor"] = actor

        confirmed = await conn.fetchrow(
            """
            UPDATE public.qa_autonomy_suggestions
            SET status = 'confirmed',
                target_version = $5,
                step_up_nonce_hash = $2,
                decision_outcome = $3::text::jsonb,
                resolved_at = now()
            WHERE class_key = $1
              AND to_rung = $4
              AND status = 'pending'
            RETURNING id
            """,
            class_key,
            nonce_hash,
            json.dumps(outcome_payload, sort_keys=True),
            int(to_rung),
            expected_version,
        )
        if confirmed is None:
            await conn.execute(
                """
                INSERT INTO public.qa_autonomy_suggestions (
                    class_key, from_rung, to_rung, status, target_version,
                    evidence_digest, step_up_nonce_hash, decision_outcome, resolved_at
                )
                VALUES ($1, $2, $3, 'confirmed', $4, $5, $6, $7::text::jsonb, now())
                """,
                class_key,
                int(current_rung),
                int(to_rung),
                expected_version,
                digest_value,
                nonce_hash,
                json.dumps(outcome_payload, sort_keys=True),
            )

        await append_autonomy_event(
            conn,
            class_key=class_key,
            event_type="promoted",
            idempotency_key=f"promoted:{nonce_hash}",
            metadata=outcome_payload,
        )

        if live_binding is not None:
            finish_payload = {
                "id": live_binding.target,
                "kind": _LIVE_STEPUP_KIND,
                "rule_id": str(rule_id),
                "version": _LIVE_STEPUP_RESULT_VERSION,
            }
            try:
                finish_verdict = await consume_stepup(
                    conn,
                    "finish",
                    live_binding,
                    result=finish_payload,
                )
            except _STEPUP_UNAVAILABLE_ERRORS as exc:
                raise StepUpVerificationError("step_up_unavailable") from exc
            if finish_verdict.get("state") != "completed":
                raise StepUpVerificationError(
                    "step_up_finish_refused",
                    "dashboard_stepup refused promotion receipt",
                )

        return PromotionOutcome(
            class_key=class_key,
            previous_rung=current_rung,
            current_rung=to_rung,
            version=new_version,
            replayed=False,
            evidence_digest=updated["evidence_digest"],
            step_up_receipt=receipt_dict,
        )


async def reset_classes_after_backup_restore(
    conn_or_pool: Any,
    *,
    max_rung: AutonomyRung = AutonomyRung.L2,
    restore_id: str | None = None,
) -> int:
    """Cap every class to at most ``min(L2, max_rung)`` after backup restore until re-confirmed."""
    cap = int(min(AutonomyRung.L2, max_rung))
    rid = restore_id or str(uuid.uuid4())
    async with acquire_tx(conn_or_pool) as conn:
        rows = await conn.fetch(
            """
            UPDATE public.qa_autonomy_classes
            SET current_rung = LEAST(current_rung, $1),
                version = version + 1,
                last_demotion_cause = 'backup_restore_reset',
                updated_at = now()
            WHERE current_rung > $1
            RETURNING class_key, current_rung, version
            """,
            cap,
        )
        await conn.execute(
            """
            UPDATE public.qa_autonomy_suggestions
            SET status = 'superseded',
                resolved_at = now()
            WHERE status = 'pending'
            """
        )
        for row in rows:
            await append_autonomy_event(
                conn,
                class_key=row["class_key"],
                event_type="restore_reset",
                idempotency_key=f"restore:{rid}:{row['class_key']}",
                metadata={
                    "cap_rung": cap,
                    "new_rung": int(row["current_rung"]),
                    "new_version": int(row["version"]),
                },
            )
        return len(rows)
