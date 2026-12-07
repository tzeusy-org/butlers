"""Shared signing primitive and credential names for owner callback tokens.

The ``apr1`` approval callback token (an HMAC over the action id, verb and request time) is
retired: owner delivery's single-use ``od1`` tokens are the only decision buttons a card carries
(see ``core/owner_delivery.py``). What stays here is what other signed callbacks still use: the
signing secret, which is a Tier 1 system credential named ``APPROVAL_CALLBACK_SECRET`` that
callers must resolve through ``CredentialStore.resolve()`` without environment fallback, the
connector-to-API credential, and :func:`sign_callback_payload` (confirm and reach tokens).
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Final

APPROVAL_CALLBACK_SECRET_KEY: Final = "APPROVAL_CALLBACK_SECRET"
APPROVAL_CALLBACK_CONNECTOR_TOKEN_KEY: Final = "APPROVAL_CALLBACK_CONNECTOR_TOKEN"
APPROVAL_CALLBACK_CONNECTOR_TOKEN_HEADER: Final = "X-Butlers-Approval-Callback-Token"
#: Prefix of the retired HMAC approval token. A callback still carrying it is answered as an
#: expired card and never decides anything.
RETIRED_APPROVAL_CALLBACK_PREFIX: Final = "apr1"
_SIGNATURE_HEX_LENGTH: Final = 16


class ApprovalCallbackTokenError(ValueError):
    """Raised when a callback signing secret is unusable."""


def _secret_bytes(secret: str | bytes) -> bytes:
    if isinstance(secret, bytes):
        value = secret
    elif isinstance(secret, str):
        value = secret.encode("utf-8")
    else:
        raise ApprovalCallbackTokenError("Approval callback secret must be text or bytes.")
    if not value:
        raise ApprovalCallbackTokenError("Approval callback secret must not be empty.")
    return value


def sign_callback_payload(payload: str, *, secret: str | bytes) -> str:
    """Return the 16-hex HMAC-SHA256 signature bound to the callback prefix."""
    digest = hmac.new(_secret_bytes(secret), payload.encode(), hashlib.sha256).hexdigest()
    return digest[:_SIGNATURE_HEX_LENGTH]


__all__ = [
    "APPROVAL_CALLBACK_CONNECTOR_TOKEN_HEADER",
    "APPROVAL_CALLBACK_CONNECTOR_TOKEN_KEY",
    "APPROVAL_CALLBACK_SECRET_KEY",
    "RETIRED_APPROVAL_CALLBACK_PREFIX",
    "ApprovalCallbackTokenError",
    "sign_callback_payload",
]
