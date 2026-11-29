"""The keyed ref that names an invited attendee without storing the address (bu-5ii4gj.8.1).

A goal's calendar invite is recorded by attendee position (for labels) and this ref, never by
address, name or entity. Emails are low-entropy, so a plain hash could be reversed from a list of
known addresses (bu-szrvwu); the ref is an HMAC-SHA256 under ``INVITE_ATTENDEE_REF_KEY``, its own
key in the shared credential store, resolved ``env_fallback=False`` and failing closed: with no key
nothing is recorded, so no attendee is waitable. Rotation never rehashes stored refs; each row
carries the ``key_version`` it was written under and a row from another version reads ``unknown``.

The broker (which records) and the calendar domain (which matches projected attendees by ref,
because the provider does not keep attendee order stable) compute it the same way.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass

INVITE_REF_KEY_NAME = "INVITE_ATTENDEE_REF_KEY"
MAX_ATTENDEES = 50
_RESOURCE_SUFFIX = "@resource.calendar.google.com"


@dataclass(frozen=True, slots=True)
class InviteKey:
    """The HMAC key and its public version tag (a keyed fingerprint, not the key)."""

    key: bytes

    def __repr__(self) -> str:
        return "InviteKey(<redacted>)"

    @property
    def version(self) -> str:
        return hmac.new(self.key, b"invite_attendee:key-version", hashlib.sha256).hexdigest()[:8]

    def ref(self, email: str) -> str:
        """HMAC-SHA256 over ``invite_attendee:v1:`` + lower-cased, trimmed address."""
        text = "invite_attendee:v1:" + email.strip().lower()
        return hmac.new(self.key, text.encode(), hashlib.sha256).hexdigest()


def is_resource_address(email: str) -> bool:
    """A room or equipment calendar, never an invited person."""
    return email.strip().lower().endswith(_RESOURCE_SUFFIX)


async def resolve_invite_key(credential_store: object) -> InviteKey | None:
    """The key from the shared credential store, or ``None`` (fail closed); never raises."""
    if credential_store is None:
        return None
    try:
        value = await credential_store.resolve(  # type: ignore[attr-defined]
            INVITE_REF_KEY_NAME, env_fallback=False
        )
    except Exception:  # noqa: BLE001 - a probe failure must not block startup
        return None
    text = str(value).strip() if value is not None else ""
    return InviteKey(text.encode()) if text else None
