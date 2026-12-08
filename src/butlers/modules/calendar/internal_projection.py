"""Calendar internal projection implementation."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import uuid
import weakref
from datetime import UTC, datetime, timedelta
from typing import Any

from butlers.fleet_events import publish_fleet_event

from . import mirror_drift, owner_edit
from .constants import (
    BUTLER_GENERATED_PRIVATE_KEY,
    BUTLER_NAME_PRIVATE_KEY,
    DEFAULT_SCHEDULED_TASK_DURATION_MINUTES,
    NATIVE_REMINDER_PROVIDER_EVENT_ID_KEY,
    RECURRENCE_PROJECTION_WINDOW_DAYS,
    SOURCE_KIND_INTERNAL_REMINDERS,
    SOURCE_KIND_INTERNAL_SCHEDULER,
    SYNC_CURSOR_PROJECTION,
    logger,
)
from .errors import CalendarRequestError
from .google_mapping import _normalize_optional_text
from .models import (
    CalendarEventCreate,
    CalendarEventUpdate,
    EventStatus,
    EventVisibility,
    _normalize_recurrence_rule,
)
from .time_helpers import _cron_next_occurrence, _cron_occurrences_in_window

#: Where a native reminder's last landed push is remembered (``calendar_events.metadata``).
_REMINDER_FINGERPRINT_KEY = "mirror_fingerprint"
_REMINDER_VIEW_KEY = "mirror_view"
_MIRROR_BACKOFF_BASE_S = 60
_MIRROR_BACKOFF_CAP_S = 3600
_MIRROR_PARK_AFTER_ATTEMPTS = 8


def _mirror_fingerprint(*parts: Any) -> str:
    """A stable digest of what a mirrored task sends, so an unchanged task sends nothing."""
    return hashlib.sha256(
        json.dumps([str(part) for part in parts], ensure_ascii=True).encode("utf-8")
    ).hexdigest()


#: When each task's provider copy was last read back, per module instance (``mirror_drift``).
_MIRROR_CHECKED_AT: weakref.WeakKeyDictionary[Any, dict[Any, datetime]] = (
    weakref.WeakKeyDictionary()
)


class InternalProjectionMixin:
    """Existing Calendar internal projection behavior on the owning module instance."""

    @staticmethod
    async def _mirror_done(
        pool: Any, task_id: Any, provider_event_id: str, fingerprint: str
    ) -> bool:
        """Record a pushed mirror. Returns ``False`` when the task row is gone."""
        status = await pool.execute(
            "UPDATE scheduled_tasks SET calendar_event_id = $2, "
            "mirror_state = CASE WHEN delete_requested_at IS NULL THEN 'mirrored' "
            "ELSE mirror_state END, "
            "mirror_error = NULL, mirror_attempts = 0, mirror_attempted_at = now(), "
            "mirror_fingerprint = $3 WHERE id = $1",
            task_id,
            provider_event_id,
            fingerprint,
        )
        return not str(status).endswith(" 0")

    @staticmethod
    def _mirror_provider_id(task_id: Any) -> str:
        """The provider event id a task's mirror always uses (hex is valid base32hex).

        Deriving it from the task makes a create idempotent: a retry after a crash, or a second
        process, gets a 409 from the provider and adopts the event instead of duplicating it.
        """
        return uuid.UUID(str(task_id)).hex

    @staticmethod
    def _mirror_backoff_wait(attempts: int) -> timedelta:
        """Wait before the next try after ``attempts`` failures: base doubling, capped."""
        exponent = min(max(attempts - 1, 0), 16)
        return timedelta(seconds=min(_MIRROR_BACKOFF_CAP_S, _MIRROR_BACKOFF_BASE_S * 2**exponent))

    @classmethod
    def _mirror_attempt_allowed(
        cls, record: dict[str, Any], now: datetime, fingerprint: str | None = None
    ) -> bool:
        """Whether a failed or retiring row may be tried again yet (backoff and parking).

        A parked row (a failed push that used up its attempts) is tried again only when what
        would be sent differs from what kept failing: ``fingerprint`` against the one recorded
        with the failure. Dispatch bumps ``updated_at`` on every run, so that is no edit signal.
        """
        state = record.get("mirror_state")
        attempts = int(record.get("mirror_attempts") or 0)
        attempted_at = record.get("mirror_attempted_at")
        if state not in ("failed", "retiring") or attempts <= 0 or attempted_at is None:
            return True
        if (
            state == "failed"
            and attempts >= _MIRROR_PARK_AFTER_ATTEMPTS
            and fingerprint is not None
            and fingerprint == record.get("mirror_attempt_fingerprint")
        ):
            # Parked: it stays counted as failed until what is sent changes. Only a push passes
            # a fingerprint; a delete (disabled or retiring row) is never parked.
            return False
        return now >= attempted_at + cls._mirror_backoff_wait(attempts)

    @staticmethod
    async def _mirror_failed(
        pool: Any,
        task_id: Any,
        state: str,
        exc: BaseException,
        *,
        previous: dict[str, Any] | None = None,
        fingerprint: str | None = None,
    ) -> None:
        """Record a failed mirror push so health shows it and a later pass retries it.

        The WARNING is logged on the transition into a failure state; repeats of the same failure
        are logged at DEBUG so a long outage does not flood the log.
        """
        attempts = int((previous or {}).get("mirror_attempts") or 0) + 1
        transition = (previous or {}).get("mirror_state") != state
        log = logger.warning if transition else logger.debug
        log(
            "Calendar mirror %s for scheduled task %s failed (attempt %d): %s",
            state,
            task_id,
            attempts,
            exc,
        )
        if state == "failed" and attempts == _MIRROR_PARK_AFTER_ATTEMPTS:
            logger.warning(
                "Calendar mirror for scheduled task %s parked after %d attempts; "
                "it is retried when the task changes",
                task_id,
                attempts,
            )
        detail = f"{type(exc).__name__}: {exc}"[:300]
        try:
            await pool.execute(
                "UPDATE scheduled_tasks SET mirror_state = $2, mirror_error = $3, "
                "mirror_attempts = mirror_attempts + 1, mirror_attempted_at = now(), "
                "mirror_attempt_fingerprint = COALESCE($4, mirror_attempt_fingerprint) "
                "WHERE id = $1",
                task_id,
                state,
                detail,
                fingerprint,
            )
        except Exception:
            logger.warning("Could not record mirror failure for task %s", task_id, exc_info=True)

    def _mirror_push_lock(self) -> asyncio.Lock:
        """One lock per module instance: overlapping passes would race the same creates."""
        lock = getattr(self, "_mirror_push_lock_instance", None)
        if lock is None:
            lock = asyncio.Lock()
            self._mirror_push_lock_instance = lock
        return lock

    async def _push_internal_events_to_provider(self) -> None:
        """Push butler-generated events (scheduled tasks, reminders) to the Butlers Google Calendar.

        Creates new Google Calendar events for internal source items that don't
        yet have a ``calendar_event_id``, and updates existing ones if the title
        or time has changed. Cancelled/disabled items are deleted from Google.
        """
        async with self._mirror_push_lock():
            await self._push_internal_events_unlocked()

    async def _mirror_scheduled_tasks(
        self, provider: Any, pool: Any, cal_id: str
    ) -> tuple[int, int, int]:
        """Mirror scheduled tasks to the provider. Returns ``(pushed, updated, deleted)``."""
        pushed = updated = deleted = 0
        now = datetime.now(UTC)
        if not await self._table_exists("scheduled_tasks"):
            return pushed, updated, deleted

        # Job tasks are internal automation (e.g. eligibility_sweep) and shouldn't appear on the
        # user's Google Calendar. Clean up any that were previously pushed.
        stale_job_rows = await pool.fetch(
            """
            SELECT id, calendar_event_id
            FROM scheduled_tasks
            WHERE dispatch_mode = 'job' AND calendar_event_id IS NOT NULL
            """
        )
        for stale in stale_job_rows:
            try:
                await provider.delete_event(
                    calendar_id=cal_id, event_id=str(stale["calendar_event_id"])
                )
            except Exception as exc:
                logger.warning(
                    "Failed to delete stale Google event for job task %s: %s "
                    "(will retry next sync)",
                    stale["id"],
                    exc,
                )
                continue
            await pool.execute(
                "UPDATE scheduled_tasks SET calendar_event_id = NULL WHERE id = $1",
                stale["id"],
            )
            deleted += 1

        rows = await pool.fetch(
            """
            SELECT id, name, cron, timezone, start_at, end_at, until_at,
                   display_title, description, location,
                   calendar_event_id, enabled, updated_at,
                   mirror_state, mirror_fingerprint, mirror_attempts, mirror_attempted_at,
                   mirror_attempt_fingerprint, delete_requested_at
            FROM scheduled_tasks
            WHERE dispatch_mode != 'job'
            """
        )
        for row in rows:
            try:
                outcome = await self._mirror_one_task(provider, pool, cal_id, dict(row), now)
            except Exception:
                # One row must never stop the others; its state stays as it was and the next pass
                # tries it again.
                logger.warning("Calendar mirror pass failed for task %s", row["id"], exc_info=True)
                continue
            if outcome == "pushed":
                pushed += 1
            elif outcome == "updated":
                updated += 1
            elif outcome == "deleted":
                deleted += 1
        # Receipts of reverts the broker has not taken yet (a broker outage loses nothing).
        await mirror_drift.announce_pending(pool, self._mirror_origin_butler())
        return pushed, updated, deleted

    @staticmethod
    async def _store_reminder_fingerprint(
        pool: Any, reminder_id: Any, fingerprint: str, view: str
    ) -> None:
        """Record what the last landed push of a reminder sent (best effort: a miss re-sends)."""
        with contextlib.suppress(Exception):
            await pool.execute(
                "UPDATE calendar_events SET metadata = jsonb_set(jsonb_set(metadata, "
                "ARRAY[$1]::text[], to_jsonb($2::text), true), ARRAY[$3]::text[], "
                "to_jsonb($4::text), true) WHERE id = $5",
                _REMINDER_FINGERPRINT_KEY,
                fingerprint,
                _REMINDER_VIEW_KEY,
                view,
                reminder_id,
            )

    def _mirror_origin_butler(self) -> str:
        resolver = getattr(self, "_resolve_effective_butler_name", None)
        return str(resolver()) if callable(resolver) else "general"

    async def _mirror_drift_found(
        self,
        provider: Any,
        pool: Any,
        cal_id: str,
        *,
        subject_id: Any,
        kind: str,
        provider_event_id: str,
        title: str,
        occ_start: datetime,
        occ_end: datetime,
        now: datetime,
        stored_view: str | None = None,
        before_push: bool = False,
        adopter: Any = None,
    ) -> dict[str, Any] | None:
        """The divergence of a provider copy that was edited on Google, else ``None``.

        A divergence writes one pending receipt (settled and announced only once the push that
        restores the state succeeds). Reads at most once per ``CHECK_INTERVAL`` per subject,
        skips occurrences long past, and an unreadable copy is never a divergence. Never raises.

        ``before_push`` is the read-before-write of a push that is due because Butlers' own terms
        changed: it ignores the throttle (the push would otherwise clobber or un-delete an owner
        edit unseen) and compares the copy with the view the last push sent (``stored_view``).
        """
        if occ_end < now - mirror_drift.PAST_GRACE:
            return None
        checked = _MIRROR_CHECKED_AT.setdefault(self, {})
        last = checked.get(subject_id)
        if not before_push and last is not None and now - last < mirror_drift.CHECK_INTERVAL:
            return None
        checked[subject_id] = now
        try:
            known, remote = await mirror_drift.read_remote(provider, cal_id, provider_event_id)
            if not known:
                return None
            if before_push:
                divergence = mirror_drift.find_edit(remote, stored_view=stored_view)
            else:
                divergence = mirror_drift.find_divergence(
                    remote, title=title, start=occ_start, end=occ_end
                )
            if divergence is None:
                return None
            if adopter is not None and await adopter(divergence):
                return {**divergence, "adopted": True}
            await mirror_drift.write_receipt(
                pool,
                subject_id=subject_id,
                kind=kind,
                title=title,
                start=occ_start,
                end=occ_end,
                divergence=divergence,
            )
        except Exception:
            logger.warning(
                "Calendar mirror drift check failed for %s %s", kind, subject_id, exc_info=True
            )
            return None
        return divergence

    async def _adopt_reminder_edit_for(
        self,
        provider: Any,
        pool: Any,
        cal_id: str,
        reminder_id: Any,
        record: dict[str, Any],
        starts_at: datetime,
        ends_at: datetime,
        now: datetime,
        divergence: dict[str, Any],
    ) -> bool:
        return await self._adopt_reminder_edit(
            provider,
            pool,
            cal_id,
            reminder_id=reminder_id,
            record=record,
            starts_at=starts_at,
            ends_at=ends_at,
            divergence=divergence,
            now=now,
        )

    async def _adopt_reminder_edit(
        self,
        provider: Any,
        pool: Any,
        cal_id: str,
        *,
        reminder_id: Any,
        record: dict[str, Any],
        starts_at: datetime,
        ends_at: datetime,
        divergence: dict[str, Any],
        now: datetime,
    ) -> bool:
        """Follow the owner's own move or delete of a one-off reminder, when they may be believed.

        True when the edit was adopted (or its adoption is mid-way and retried next pass), so the
        caller must neither revert it nor push over it. False sends it down the revert path.
        """
        if not owner_edit.adoptable(divergence, recurrence_rule=record.get("recurrence_rule")):
            return False
        verdict = await owner_edit.sole_writer_of(pool, provider, cal_id, now)
        if not verdict.sole_writer:
            return False
        if not await pool.fetchval("SELECT to_regclass('pending_actions') IS NOT NULL"):
            return False  # no approvals queue to hold the undo card: revert instead
        title = str(record.get("title") or "Reminder")
        deleted = "deleted" in divergence["reasons"]
        pre_state = {
            "title": title,
            "start": mirror_drift.iso_seconds(starts_at),
            "end": mirror_drift.iso_seconds(ends_at),
            "status": str(record.get("status") or "confirmed"),
        }
        seen = divergence.get("seen") or {}
        post_state = (
            {**pre_state, "status": "cancelled"}
            if deleted
            else {**pre_state, "start": seen["start"], "end": seen["end"]}
        )
        payload = owner_edit.adoption_payload(
            subject_id=reminder_id,
            title=title,
            pre_state=pre_state,
            post_state=post_state,
            divergence=divergence,
            acl_hash=verdict.snapshot_hash,
        )
        try:
            receipt = await owner_edit.write_adoption_receipt(
                pool, subject_id=reminder_id, revision=divergence["revision"], payload=payload
            )
            if receipt is None:  # a pass that stopped half-way: finish it
                receipt = await owner_edit.pending_receipt(
                    pool, reminder_id, divergence["revision"]
                )
            if receipt is None:
                return False
            # Provided by the reminders mixin of the same module instance.
            update_reminder = getattr(self, "_update_native_reminder_event", None)
            if update_reminder is None:
                raise RuntimeError("native reminder updates are unavailable")

            async def _commit_with_row(conn: Any) -> None:
                # In the row's own transaction, so a crash leaves either all of it or none.
                if deleted:
                    # The provider copy is already gone: forget its id so nothing deletes it again.
                    await conn.execute(
                        "UPDATE calendar_events SET metadata = metadata - $1, updated_at = now() "
                        "WHERE id = $2",
                        NATIVE_REMINDER_PROVIDER_EVENT_ID_KEY,
                        reminder_id,
                    )
                else:
                    # What Google shows is now what the row says: the next due push compares
                    # against this, not against the view from before the owner's move.
                    # The stored fingerprint described the terms before the owner's move; dropping
                    # it makes the next pass a due push, read first against the view below.
                    await conn.execute(
                        "UPDATE calendar_events SET metadata = jsonb_set(metadata - $4::text, "
                        "ARRAY[$1]::text[], to_jsonb($2::text), true) WHERE id = $3",
                        _REMINDER_VIEW_KEY,
                        mirror_drift.view_snapshot(
                            str(seen.get("title") or title),
                            datetime.fromisoformat(seen["start"]),
                            datetime.fromisoformat(seen["end"]),
                        ),
                        reminder_id,
                        _REMINDER_FINGERPRINT_KEY,
                    )
                await owner_edit.mark_applied(conn, receipt)
                await owner_edit.park_undo_card(
                    conn, butler_name=self._mirror_origin_butler(), receipt_id=receipt
                )

            await update_reminder(
                reminder_id=reminder_id,
                title=None,
                body=None,
                start_at=None if deleted else datetime.fromisoformat(seen["start"]),
                end_at=None if deleted else datetime.fromisoformat(seen["end"]),
                timezone=None,
                until_at=None,
                recurrence_rule=None,
                enabled=False if deleted else None,
                in_transaction=_commit_with_row,
            )
        except Exception:
            # Neither revert nor push over an edit the owner may have made; retry next pass.
            logger.warning("Owner edit of reminder %s not adopted yet", reminder_id, exc_info=True)
            return True
        await mirror_drift.attempt(pool, receipt, payload, 0, self._mirror_origin_butler(), now)
        return True

    async def _settle_mirror_reverts(self, pool: Any, subject_id: Any, now: datetime) -> None:
        """After a push succeeded: its pending receipts are applied and announced. Never raises."""
        try:
            rows = await mirror_drift.settle(pool, subject_id)
        except Exception:
            logger.warning("Calendar mirror revert receipts not settled", exc_info=True)
            return
        for row in rows:
            payload = row["action_payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            await mirror_drift.attempt(
                pool, row["id"], payload, 0, self._mirror_origin_butler(), now
            )

    async def _delete_mirror_copy(self, provider: Any, cal_id: str, event_id: str) -> None:
        """Delete a provider copy; a copy that is already gone (404 or 410) counts as deleted."""
        try:
            await provider.delete_event(calendar_id=cal_id, event_id=event_id)
        except CalendarRequestError as exc:
            if exc.status_code not in (404, 410):
                raise

    async def _mirror_one_task(
        self, provider: Any, pool: Any, cal_id: str, record: dict[str, Any], now: datetime
    ) -> str | None:
        """Bring one task's provider copy in line. Returns what was done, if anything."""
        task_id = record["id"]
        enabled = record.get("enabled", True)
        google_event_id = record.get("calendar_event_id")

        if record.get("delete_requested_at") is not None:
            # The owner deleted the task; the row is kept only to find the provider copy. The id
            # may be unrecorded when a create was cut short, so fall back to the derived one.
            if google_event_id is None and record.get("mirror_attempted_at") is None:
                await pool.execute("DELETE FROM scheduled_tasks WHERE id = $1", task_id)
                return "deleted"
            if not self._mirror_attempt_allowed(record, now):
                return None
            target = str(google_event_id or self._mirror_provider_id(task_id))
            try:
                await self._delete_mirror_copy(provider, cal_id, target)
            except Exception as exc:
                await self._mirror_failed(pool, task_id, "retiring", exc, previous=record)
                return None
            await pool.execute(
                "DELETE FROM scheduled_tasks WHERE id = $1 AND delete_requested_at IS NOT NULL",
                task_id,
            )
            return "deleted"

        if not enabled and google_event_id:
            # The provider copy must be gone before the link is dropped: a delete that failed
            # keeps the id and the row says so, and a later pass retries it.
            if not self._mirror_attempt_allowed(record, now):
                return None
            try:
                await self._delete_mirror_copy(provider, cal_id, str(google_event_id))
            except Exception as exc:
                await self._mirror_failed(pool, task_id, "retiring", exc, previous=record)
                return None
            await pool.execute(
                "UPDATE scheduled_tasks SET calendar_event_id = NULL, "
                "mirror_state = 'pending', mirror_error = NULL, mirror_attempts = 0, "
                "mirror_fingerprint = NULL WHERE id = $1",
                task_id,
            )
            return "deleted"
        if not enabled:
            return None

        title = str(record.get("display_title") or record.get("name") or "Scheduled task")
        timezone = str(record.get("timezone") or "UTC")
        cron_expr = record.get("cron")
        task_description = _normalize_optional_text(record.get("description"))
        task_location = _normalize_optional_text(record.get("location"))
        # Prefer the author-supplied description; fall back to a cron note
        # so recurring tasks still show their schedule on Google.
        event_description = task_description or (f"Cron: {cron_expr}" if cron_expr else None)
        start_at = self._coerce_datetime(record.get("start_at"))
        end_at = self._coerce_datetime(record.get("end_at"))
        if cron_expr and start_at is None:
            occ_start = _cron_next_occurrence(str(cron_expr), now=now)
            occ_end = occ_start + timedelta(minutes=DEFAULT_SCHEDULED_TASK_DURATION_MINUTES)
        elif start_at is not None:
            occ_start = start_at
            occ_end = end_at or (
                start_at + timedelta(minutes=DEFAULT_SCHEDULED_TASK_DURATION_MINUTES)
            )
        else:
            return None

        fingerprint = _mirror_fingerprint(
            title, occ_start, occ_end, timezone, event_description, task_location
        )
        # What the owner edited, without the derived next occurrence: a cron task's occurrence
        # moves every run, which must not unpark a push that keeps failing.
        attempt_fingerprint = _mirror_fingerprint(
            title, cron_expr, start_at, end_at, timezone, task_description, task_location
        )
        # The stored value is the terms digest and, after a colon, the digest of what the owner
        # sees of the event (title, start, end) as the last landed push sent it.
        stored_fingerprint, _, stored_view = str(record.get("mirror_fingerprint") or "").partition(
            ":"
        )
        view = mirror_drift.view_snapshot(title, occ_start, occ_end)
        linked = google_event_id is not None and record.get("mirror_state") in (
            "mirrored",
            "failed",
        )
        revert: dict[str, Any] | None = None
        if linked and stored_fingerprint == fingerprint:
            # Our terms are unchanged since the last push that landed, so a mirrored row would
            # send nothing. An edit made on Google is still noticed here, receipted and put back
            # by falling through to the push. A row whose last push failed is read back too: a
            # transient failure must not switch the owner's edits to silent overwrites.
            revert = await self._mirror_drift_found(
                provider,
                pool,
                cal_id,
                subject_id=task_id,
                kind="task",
                provider_event_id=str(google_event_id),
                title=title,
                occ_start=occ_start,
                occ_end=occ_end,
                now=now,
                # A retry of a failed push sends unread unless read first, whatever the throttle.
                # Terms are unchanged, so the copy should show them: with no readable view of the
                # last push (a bare old fingerprint), compare with the current terms.
                stored_view=stored_view if mirror_drift.readable_view(stored_view) else view,
                before_push=record.get("mirror_state") == "failed",
            )
            if revert is None and record.get("mirror_state") == "mirrored":
                return None
        if not self._mirror_attempt_allowed(record, now, attempt_fingerprint):
            return None
        if linked and stored_fingerprint != fingerprint:
            # A push is due because Butlers' own terms changed: read the copy first, whatever the
            # throttle says, so the push cannot clobber or un-delete an owner edit unseen.
            revert = await self._mirror_drift_found(
                provider,
                pool,
                cal_id,
                subject_id=task_id,
                kind="task",
                provider_event_id=str(google_event_id),
                title=title,
                occ_start=occ_start,
                occ_end=occ_end,
                now=now,
                stored_view=stored_view or None,
                before_push=True,
            )

        patch = CalendarEventUpdate(
            title=title,
            start_at=occ_start,
            end_at=occ_end,
            timezone=timezone,
            description=event_description,
            location=task_location,
            # A mirrored task always wants its event to exist. An event the owner deleted on
            # Google keeps its id as a cancelled tombstone: only an explicit status brings it
            # back (a create under that id is a 409), including one deleted during a backoff.
            status=EventStatus.confirmed,
        )
        outcome = "updated"
        if google_event_id is not None:
            try:
                await provider.update_event(
                    calendar_id=cal_id, event_id=str(google_event_id), patch=patch
                )
            except CalendarRequestError as exc:
                if exc.status_code not in (404, 410):
                    await self._mirror_failed(
                        pool,
                        task_id,
                        "failed",
                        exc,
                        previous=record,
                        fingerprint=attempt_fingerprint,
                    )
                    return None
                google_event_id = None  # the provider copy is gone: create it again
            except Exception as exc:
                await self._mirror_failed(
                    pool, task_id, "failed", exc, previous=record, fingerprint=attempt_fingerprint
                )
                return None

        if google_event_id is None:
            derived = self._mirror_provider_id(task_id)
            # Stamp the attempt before the create: a crash between create and record leaves a
            # provider event this row must still be able to find (and a delete must retire).
            await pool.execute(
                "UPDATE scheduled_tasks SET mirror_attempted_at = now() WHERE id = $1", task_id
            )
            try:
                event = await provider.create_event(
                    calendar_id=cal_id,
                    payload=CalendarEventCreate(
                        event_id=derived,
                        title=title,
                        start_at=occ_start,
                        end_at=occ_end,
                        timezone=timezone,
                        description=event_description,
                        location=task_location,
                        private_metadata={
                            "butler_generated": "true",
                            "butler_name": self._butler_name,
                            "task_id": str(task_id),
                        },
                    ),
                )
                google_event_id = event.event_id
                outcome = "pushed"
            except CalendarRequestError as exc:
                if exc.status_code != 409:
                    await self._mirror_failed(
                        pool,
                        task_id,
                        "failed",
                        exc,
                        previous=record,
                        fingerprint=attempt_fingerprint,
                    )
                    return None
                # The event already exists (an earlier create whose record was lost, or another
                # process): adopt it and bring it up to date.
                try:
                    await provider.update_event(calendar_id=cal_id, event_id=derived, patch=patch)
                except Exception as update_exc:
                    await pool.execute(
                        "UPDATE scheduled_tasks SET calendar_event_id = $2 WHERE id = $1",
                        task_id,
                        derived,
                    )
                    await self._mirror_failed(
                        pool,
                        task_id,
                        "failed",
                        update_exc,
                        previous=record,
                        fingerprint=attempt_fingerprint,
                    )
                    return None
                google_event_id = derived
                outcome = "updated"
            except Exception as exc:
                await self._mirror_failed(
                    pool, task_id, "failed", exc, previous=record, fingerprint=attempt_fingerprint
                )
                return None

        if not await self._mirror_done(
            pool, task_id, str(google_event_id), f"{fingerprint}:{view}"
        ):
            # The owner deleted the task while this pass was running: the event just written has
            # no row to find it, so remove it now.
            with contextlib.suppress(Exception):
                await self._delete_mirror_copy(provider, cal_id, str(google_event_id))
            return None
        await self._settle_mirror_reverts(pool, task_id, now)
        return outcome

    async def _push_internal_events_unlocked(self) -> None:
        provider = self._provider
        if provider is None or self._resolved_calendar_id is None:
            return
        pool = getattr(self._db, "pool", None) if self._db is not None else None
        if pool is None:
            return

        cal_id = self._resolved_calendar_id
        pushed, updated, deleted = await self._mirror_scheduled_tasks(provider, pool, cal_id)

        # --- Push calendar-native reminders ---
        # The local calendar_events row is authoritative.  Its provider event id
        # lives in metadata so repeated refreshes update one durable mirror.
        if await self._table_exists("calendar_events"):
            rows = await pool.fetch(
                """
                SELECT e.id, e.title, e.description, e.body, e.location,
                       e.timezone, e.starts_at, e.ends_at, e.recurrence_rule,
                       e.status, e.metadata
                FROM calendar_events e
                JOIN calendar_sources s ON s.id = e.source_id
                WHERE s.source_kind = $1
                  AND e.source_butler = $2
                """,
                SOURCE_KIND_INTERNAL_REMINDERS,
                self._resolve_effective_butler_name(),
            )
            for row in rows:
                record = dict(row)
                reminder_id = record["id"]
                metadata = self._normalize_json_object(record.get("metadata"))
                provider_event_id = metadata.get(NATIVE_REMINDER_PROVIDER_EVENT_ID_KEY)
                title = str(record.get("title") or "Reminder")
                timezone = str(record.get("timezone") or "UTC")
                starts_at = self._coerce_datetime(record.get("starts_at"))
                ends_at = self._coerce_datetime(record.get("ends_at"))
                description = _normalize_optional_text(record.get("description"))
                body = _normalize_optional_text(record.get("body"))
                location = _normalize_optional_text(record.get("location"))
                recurrence_rule = _normalize_recurrence_rule(record.get("recurrence_rule"))
                is_active = record.get("status") != "cancelled"

                if starts_at is None or ends_at is None:
                    continue

                if not is_active and provider_event_id:
                    try:
                        await provider.delete_event(
                            calendar_id=cal_id,
                            event_id=str(provider_event_id),
                        )
                    except CalendarRequestError as exc:
                        if exc.status_code != 404:
                            logger.warning(
                                "Failed to delete provider event for native reminder %s: %s "
                                "(will retry next sync)",
                                reminder_id,
                                exc,
                            )
                            continue
                    except Exception as exc:
                        logger.warning(
                            "Failed to delete provider event for native reminder %s: %s "
                            "(will retry next sync)",
                            reminder_id,
                            exc,
                        )
                        continue
                    await pool.execute(
                        """
                        UPDATE calendar_events
                        SET metadata = metadata - $1, updated_at = now()
                        WHERE id = $2
                        """,
                        NATIVE_REMINDER_PROVIDER_EVENT_ID_KEY,
                        reminder_id,
                    )
                    deleted += 1
                    continue
                if not is_active:
                    continue

                create_payload = CalendarEventCreate(
                    title=title,
                    start_at=starts_at,
                    end_at=ends_at,
                    timezone=timezone,
                    description=description,
                    body=body,
                    location=location,
                    recurrence_rule=recurrence_rule,
                    private_metadata={
                        BUTLER_GENERATED_PRIVATE_KEY: "true",
                        BUTLER_NAME_PRIVATE_KEY: self._resolve_effective_butler_name(),
                        "reminder_id": str(reminder_id),
                    },
                )
                if provider_event_id is None:
                    try:
                        event = await provider.create_event(
                            calendar_id=cal_id,
                            payload=create_payload,
                        )
                        await pool.execute(
                            """
                            UPDATE calendar_events
                            SET metadata = jsonb_set(
                                    metadata,
                                    ARRAY[$1]::text[],
                                    to_jsonb($2::text),
                                    true
                                ),
                                updated_at = now()
                            WHERE id = $3
                            """,
                            NATIVE_REMINDER_PROVIDER_EVENT_ID_KEY,
                            event.event_id,
                            reminder_id,
                        )
                        pushed += 1
                        await self._store_reminder_fingerprint(
                            pool,
                            reminder_id,
                            _mirror_fingerprint(
                                title,
                                starts_at,
                                ends_at,
                                timezone,
                                description,
                                body,
                                location,
                                recurrence_rule,
                            ),
                            mirror_drift.view_snapshot(title, starts_at, ends_at),
                        )
                    except Exception as exc:
                        logger.warning(
                            "Failed to push native reminder %s to provider calendar: %s",
                            reminder_id,
                            exc,
                        )
                    continue

                # What this row sends. While it is unchanged since the last push that landed, the
                # provider copy is only read back (at most once per interval): sending it again
                # every pass would overwrite an owner's edit on Google before any read saw it.
                fingerprint = _mirror_fingerprint(
                    title,
                    starts_at,
                    ends_at,
                    timezone,
                    description,
                    body,
                    location,
                    recurrence_rule,
                )
                pass_now = datetime.now(UTC)
                view = mirror_drift.view_snapshot(title, starts_at, ends_at)
                # A push is due when the reminder's own terms changed (or nothing is stored): read
                # the copy first, whatever the throttle says, so the push cannot clobber or
                # un-delete an owner edit unseen.
                push_due = metadata.get(_REMINDER_FINGERPRINT_KEY) != fingerprint
                revert = await self._mirror_drift_found(
                    provider,
                    pool,
                    cal_id,
                    subject_id=reminder_id,
                    kind="reminder",
                    provider_event_id=str(provider_event_id),
                    title=title,
                    occ_start=starts_at,
                    occ_end=ends_at,
                    now=pass_now,
                    stored_view=metadata.get(_REMINDER_VIEW_KEY) if push_due else None,
                    before_push=push_due,
                    adopter=functools.partial(
                        self._adopt_reminder_edit_for,
                        provider,
                        pool,
                        cal_id,
                        reminder_id,
                        record,
                        starts_at,
                        ends_at,
                        pass_now,
                    ),
                )
                if revert is not None and revert.get("adopted"):
                    continue  # the owner's edit stands: nothing is pushed over it
                if revert is None and not push_due:
                    continue  # the provider copy already matches; nothing to send
                try:
                    await provider.update_event(
                        calendar_id=cal_id,
                        event_id=str(provider_event_id),
                        patch=CalendarEventUpdate(
                            title=title,
                            start_at=starts_at,
                            end_at=ends_at,
                            timezone=timezone,
                            description=description,
                            body=body,
                            location=location,
                            recurrence_rule=recurrence_rule,
                            private_metadata=create_payload.private_metadata,
                            # A mirrored reminder always wants its event to exist (a deleted
                            # event keeps its id as a cancelled tombstone).
                            status=EventStatus.confirmed,
                        ),
                    )
                    updated += 1
                    await self._store_reminder_fingerprint(pool, reminder_id, fingerprint, view)
                    await self._settle_mirror_reverts(pool, reminder_id, pass_now)
                except CalendarRequestError as exc:
                    if exc.status_code != 404:
                        logger.warning(
                            "Failed to update provider event for native reminder %s: %s",
                            reminder_id,
                            exc,
                        )
                        continue
                    try:
                        event = await provider.create_event(
                            calendar_id=cal_id,
                            payload=create_payload,
                        )
                        await pool.execute(
                            """
                            UPDATE calendar_events
                            SET metadata = jsonb_set(
                                    metadata,
                                    ARRAY[$1]::text[],
                                    to_jsonb($2::text),
                                    true
                                ),
                                updated_at = now()
                            WHERE id = $3
                            """,
                            NATIVE_REMINDER_PROVIDER_EVENT_ID_KEY,
                            event.event_id,
                            reminder_id,
                        )
                        pushed += 1
                        await self._store_reminder_fingerprint(pool, reminder_id, fingerprint, view)
                        await self._settle_mirror_reverts(pool, reminder_id, pass_now)
                    except Exception as create_exc:
                        logger.warning(
                            "Failed to recreate missing provider event for native reminder %s: %s",
                            reminder_id,
                            create_exc,
                        )
                except Exception as exc:
                    logger.warning(
                        "Failed to update provider event for native reminder %s: %s",
                        reminder_id,
                        exc,
                    )

        if pushed or updated or deleted:
            logger.info(
                "Push to Google Calendar complete (butler=%s, created=%d, updated=%d, deleted=%d)",
                self._butler_name,
                pushed,
                updated,
                deleted,
            )

        # --- Orphan sweep ---
        # Clean up butler-generated events on Google that no longer have a
        # matching local record (e.g. job-task events whose calendar_event_id
        # was cleared before the Google delete succeeded).
        try:
            known_event_ids: set[str] = set()
            if await self._table_exists("scheduled_tasks"):
                task_rows = await pool.fetch(
                    "SELECT calendar_event_id FROM scheduled_tasks "
                    "WHERE calendar_event_id IS NOT NULL"
                )
                known_event_ids.update(str(r["calendar_event_id"]) for r in task_rows)
            if await self._table_exists("calendar_events"):
                reminder_rows = await pool.fetch(
                    """
                    SELECT e.metadata->>$1 AS provider_event_id
                    FROM calendar_events e
                    JOIN calendar_sources s ON s.id = e.source_id
                    WHERE s.source_kind = $2
                      AND e.source_butler = $3
                      AND e.metadata ? $1
                    """,
                    NATIVE_REMINDER_PROVIDER_EVENT_ID_KEY,
                    SOURCE_KIND_INTERNAL_REMINDERS,
                    self._resolve_effective_butler_name(),
                )
                known_event_ids.update(
                    str(row["provider_event_id"])
                    for row in reminder_rows
                    if row["provider_event_id"] is not None
                )
            # Include events created via calendar_create_event (workspace
            # mutations).  These are tracked in the action log, not in
            # scheduled_tasks/reminders.
            if await self._table_exists("calendar_action_log"):
                action_rows = await pool.fetch(
                    "SELECT origin_ref FROM calendar_action_log "
                    "WHERE action_type IN ('workspace_user_create', 'workspace_user_update') "
                    "  AND action_status = 'applied' "
                    "  AND origin_ref IS NOT NULL"
                )
                known_event_ids.update(str(r["origin_ref"]) for r in action_rows)

            google_events = await provider.list_events(
                calendar_id=cal_id,
                start_at=datetime.now(UTC) - timedelta(days=90),
                end_at=datetime.now(UTC) + timedelta(days=365),
                limit=250,
            )
            orphan_count = 0
            for ev in google_events:
                if not ev.butler_generated:
                    continue
                if ev.event_id in known_event_ids:
                    continue
                # Butler-generated event with no local record — orphan
                try:
                    await provider.delete_event(calendar_id=cal_id, event_id=ev.event_id)
                    orphan_count += 1
                except Exception as exc:
                    logger.warning(
                        "Failed to delete orphaned Google event %s: %s",
                        ev.event_id,
                        exc,
                    )
            if orphan_count:
                logger.info(
                    "Orphan sweep: deleted %d stale butler-generated events from Google",
                    orphan_count,
                )
        except Exception as exc:
            logger.debug("Orphan sweep skipped: %s", exc)

    async def _scheduler_projection_fingerprint(
        self,
        *,
        source_id: uuid.UUID,
    ) -> tuple[str, ...] | None:
        """Return a stable signature of the scheduler's user-visible projection.

        Scheduler sweeps intentionally update cursors and timestamps even when
        their visible event/instance rows are unchanged.  Those bookkeeping
        writes must not manufacture a calendar freshness event, so materiality
        compares only the fields the workspace can render.
        """
        pool = getattr(self._db, "pool", None) if self._db is not None else None
        if pool is None:
            return None

        try:
            rows = await pool.fetch(
                """
                SELECT
                    e.origin_ref,
                    e.title,
                    e.description,
                    e.body,
                    e.location,
                    e.timezone AS event_timezone,
                    e.starts_at AS event_starts_at,
                    e.ends_at AS event_ends_at,
                    e.all_day,
                    e.status AS event_status,
                    e.visibility,
                    e.recurrence_rule,
                    e.metadata AS event_metadata,
                    e.source_butler,
                    e.source_session_id,
                    i.origin_instance_ref,
                    i.timezone AS instance_timezone,
                    i.starts_at AS instance_starts_at,
                    i.ends_at AS instance_ends_at,
                    i.status AS instance_status,
                    i.is_exception,
                    i.metadata AS instance_metadata
                FROM calendar_events AS e
                LEFT JOIN calendar_event_instances AS i ON i.event_id = e.id
                WHERE e.source_id = $1
                ORDER BY e.origin_ref, i.origin_instance_ref NULLS FIRST
                """,
                source_id,
            )
        except Exception as exc:
            # Publishing without a materiality check would turn a transient
            # read failure into a false freshness signal.  Keep the durable
            # projection sweep running, but conservatively suppress its event.
            logger.debug("Failed to fingerprint scheduler projection: %s", exc, exc_info=True)
            return None

        return tuple(
            json.dumps(
                self._jsonify_for_storage(dict(row)),
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            for row in rows
        )

    async def _project_scheduler_source(self) -> bool:
        """Project scheduled tasks and report whether the workspace changed."""
        if not await self._projection_tables_available():
            return False
        if not await self._table_exists("scheduled_tasks"):
            return False
        pool = getattr(self._db, "pool", None) if self._db is not None else None
        if pool is None:
            return False

        source_id = await self._ensure_calendar_source(
            source_key=f"internal_scheduler:{self._butler_name}",
            source_kind=SOURCE_KIND_INTERNAL_SCHEDULER,
            lane="butler",
            provider="internal",
            butler_name=self._butler_name,
            display_name=f"{self._butler_name} schedules",
            writable=True,
            metadata={"projection": "scheduler"},
        )
        if source_id is None:
            return False

        before_projection = await self._scheduler_projection_fingerprint(source_id=source_id)

        rows = await pool.fetch(
            """
            SELECT id, name, cron, dispatch_mode, prompt, job_name, job_args,
                   timezone, start_at, end_at, until_at, display_title,
                   description, location,
                   calendar_event_id, enabled, updated_at
            FROM scheduled_tasks
            WHERE dispatch_mode != 'job' AND delete_requested_at IS NULL
            """
        )

        seen_origin_refs: list[str] = []
        now = datetime.now(UTC)
        window_end = now + timedelta(days=RECURRENCE_PROJECTION_WINDOW_DAYS)
        for row in rows:
            record = dict(row)
            start_at = self._coerce_datetime(record.get("start_at"))
            end_at = self._coerce_datetime(record.get("end_at"))
            cron_expr = record.get("cron")

            # Rows without a cron expression and no explicit start_at cannot
            # produce occurrences — skip them.
            if start_at is None and not cron_expr:
                continue

            origin_ref = str(record["id"])
            seen_origin_refs.append(origin_ref)
            timezone = str(record.get("timezone") or "UTC")
            title = str(record.get("display_title") or record.get("name") or "Scheduled task")
            status = (
                EventStatus.confirmed.value
                if record.get("enabled", True)
                else EventStatus.cancelled.value
            )
            updated_at = self._coerce_datetime(record.get("updated_at"))
            metadata = {
                "source_type": SOURCE_KIND_INTERNAL_SCHEDULER,
                "name": record.get("name"),
                "cron": cron_expr,
                "dispatch_mode": record.get("dispatch_mode"),
                "prompt": record.get("prompt"),
                "job_name": record.get("job_name"),
                "job_args": self._normalize_json_object(record.get("job_args")),
                "until_at": record.get("until_at"),
                "calendar_event_id": record.get("calendar_event_id"),
            }

            if cron_expr and start_at is None:
                # Recurring cron-driven task: expand into all occurrences within
                # the rolling window.
                occurrences = _cron_occurrences_in_window(
                    str(cron_expr),
                    window_start=now,
                    window_end=window_end,
                )
                if not occurrences:
                    # Cron fires outside the window (e.g. very sparse schedule);
                    # fall back to next single occurrence to keep the event visible.
                    occ_start = _cron_next_occurrence(str(cron_expr), now=now)
                    occ_end = occ_start + timedelta(minutes=DEFAULT_SCHEDULED_TASK_DURATION_MINUTES)
                    occurrences = [(occ_start, occ_end)]
                # The canonical event represents the series; starts_at = first occurrence.
                event_start_at, event_end_at = occurrences[0]
            else:
                # Task with explicit start_at (one-time or fixed occurrence) or no cron.
                if start_at is None:
                    # Should not reach here due to earlier guard, but be defensive.
                    continue
                if end_at is None:
                    end_at = start_at + timedelta(minutes=DEFAULT_SCHEDULED_TASK_DURATION_MINUTES)
                event_start_at, event_end_at = start_at, end_at
                occurrences = [(start_at, end_at)]

            event_id = await self._upsert_projection_event(
                source_id=source_id,
                origin_ref=origin_ref,
                title=title,
                description=_normalize_optional_text(record.get("description")),
                location=_normalize_optional_text(record.get("location")),
                timezone=timezone,
                starts_at=event_start_at,
                ends_at=event_end_at,
                all_day=False,
                status=status,
                visibility=EventVisibility.default.value,
                recurrence_rule=str(cron_expr) if cron_expr else None,
                etag=None,
                origin_updated_at=updated_at,
                metadata=metadata,
                source_butler=self._butler_name,
            )

            # Prune stale instances outside the new window before re-projecting.
            await self._prune_recurring_instances_outside_window(
                event_id=event_id,
                window_start=now,
                window_end=window_end,
            )

            for occ_start, occ_end in occurrences:
                await self._upsert_projection_instance(
                    event_id=event_id,
                    source_id=source_id,
                    origin_instance_ref=f"{origin_ref}:{occ_start.isoformat()}",
                    timezone=timezone,
                    starts_at=occ_start,
                    ends_at=occ_end,
                    status=status,
                    is_exception=False,
                    origin_updated_at=updated_at,
                    metadata={"source_type": SOURCE_KIND_INTERNAL_SCHEDULER},
                )

        await self._mark_projection_source_stale_events_cancelled(
            source_id=source_id,
            seen_origin_refs=seen_origin_refs,
        )
        await self._upsert_projection_cursor(
            source_id=source_id,
            cursor_name=SYNC_CURSOR_PROJECTION,
            sync_token=None,
            checkpoint={
                "projected_rows": len(seen_origin_refs),
                "source": SOURCE_KIND_INTERNAL_SCHEDULER,
            },
            full_sync_required=False,
            last_synced_at=now,
            last_success_at=now,
            last_error_at=None,
            last_error=None,
        )
        after_projection = await self._scheduler_projection_fingerprint(source_id=source_id)
        return (
            before_projection is not None
            and after_projection is not None
            and before_projection != after_projection
        )

    async def _publish_calendar_fleet_event(
        self,
        *,
        kind: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Best-effort freshness signal after a durable calendar projection."""
        pool = getattr(self._db, "pool", None) if self._db is not None else None
        if pool is None:
            return
        await publish_fleet_event(pool, "calendar", {"kind": kind, **(data or {})})

    async def _project_native_reminder_instances(self) -> None:
        """Extend recurring native reminders through the rolling projection window."""
        if not await self._projection_tables_available():
            return
        pool = getattr(self._db, "pool", None) if self._db is not None else None
        if pool is None:
            return

        rows = await pool.fetch(
            """
            SELECT e.id, e.source_id, e.recurrence_rule, e.starts_at, e.ends_at, e.timezone
            FROM calendar_events e
            JOIN calendar_sources s ON s.id = e.source_id
            WHERE s.source_kind = $1
              AND e.source_butler = $2
              AND e.status = 'confirmed'
              AND e.recurrence_rule IS NOT NULL
            """,
            SOURCE_KIND_INTERNAL_REMINDERS,
            self._resolve_effective_butler_name(),
        )
        window_start = datetime.now(UTC)
        window_end = window_start + timedelta(days=RECURRENCE_PROJECTION_WINDOW_DAYS)
        for row in rows:
            await self._prune_recurring_instances_outside_window(
                event_id=row["id"],
                window_start=window_start,
                window_end=window_end,
                retain_overdue_unnotified=True,
            )
            await self._materialize_native_reminder_instances(
                row["id"],
                row["source_id"],
                recurrence_rule=row["recurrence_rule"],
                starts_at=row["starts_at"],
                ends_at=row["ends_at"],
                timezone=row["timezone"],
                window_start=window_start,
            )

    async def _project_internal_sources(self, *, emit_event: bool = True) -> bool:
        """Refresh scheduled-task projections and recurring native reminder instances."""
        try:
            material_projection = await self._project_scheduler_source()
            await self._project_native_reminder_instances()
        except Exception as exc:
            logger.error("Internal calendar projection refresh failed: %s", exc, exc_info=True)
            return False
        else:
            if material_projection and emit_event:
                await self._publish_calendar_fleet_event(kind="internal_projection")
            return bool(material_projection)
