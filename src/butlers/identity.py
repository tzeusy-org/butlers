"""Shared identity resolution utilities.

Provides ``resolve_contact_by_channel`` — the canonical reverse-lookup that
maps a channel identifier (type + value) to a known entity and their
associated roles and entity_id.

Migration bead 7 (bu-akads): reads from ``relationship.entity_facts`` triples
(predicate ``has-handle``, ``has-email``, ``has-phone``) joined to
``public.entities`` as the primary resolution path.

Used by:
- Switchboard ingestion path (before routing) to inject sender identity preambles.
- notify() to resolve outbound recipients from entity_id.
- Approval gate to replace name-heuristic with role-based target resolution.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Any
from uuid import UUID, uuid4

import asyncpg

# Outbound owner authorization accepts only transport-shaped identifiers. An
# active fact with malformed content is not sufficient evidence that delivery
# can reach an owner-controlled endpoint.
_EMAIL_IDENTIFIER_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[\w]+", re.ASCII)
_TELEGRAM_CHAT_ID_RE = re.compile(r"-?\d+")
_TELEGRAM_USERNAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}")
_WHATSAPP_INDIVIDUAL_IDENTIFIER_RE = re.compile(r"(\d+)(?::\d+)?@(s\.whatsapp\.net|lid)")

# WhatsApp individual-chat JID suffix for s.whatsapp.net domain.
_WHATSAPP_INDIVIDUAL_JID_SUFFIX = "@s.whatsapp.net"
# Regex to extract the E.164-prefix phone number from a WhatsApp individual JID.
# Matches numeric prefixes like "1234567890" from "1234567890@s.whatsapp.net".
# WhatsApp appends a device ordinal for non-primary devices
# ("6591153887:33@s.whatsapp.net"); it identifies a handset, not a person, so it
# is matched and discarded.  Without this the owner's own multi-device messages
# resolve to nobody and every batch they appear in loses owner-direction
# detection (observed on live data: 16% of sender entries).
_WHATSAPP_JID_PHONE_RE = re.compile(r"^(\d+)(?::\d+)?@s\.whatsapp\.net$")

# Synthetic predicate marking a digits-normalised phone candidate.  It is not a
# real ``entity_facts`` predicate — the resolver translates it into a
# digits-only comparison against every ``has-phone`` triple, because stored
# numbers are wildly inconsistent ("+65 9815 0802", "+6598150802", "91153887")
# while a WhatsApp JID always yields bare digits ("6598150802").  Exact equality
# therefore misses nearly every contact.
_PHONE_DIGITS_PREDICATE = "phone_digits"

# Bounds on the suffix comparison between a JID phone and a stored has-phone.
# Local numbers are stored without a country code ("91153887" for
# "6591153887"), so the match is suffix-based — but an unbounded suffix lets
# "60391153887" (Malaysia) match "91153887" (Singapore), and pure digits cannot
# tell a country code from a longer national number.
#
# The delta cap resolves that ambiguity in favour of *not* matching: this path
# mints permanent interaction facts, so a false negative (a contact simply not
# credited) is recoverable, while a false positive attributes someone's
# messages to the wrong person and silently skews their Dunbar tier.
#
# A cap of 2 admits every 1- and 2-digit country code (+1, +44, +65 — which
# covers the owner's own locale) and rejects the 3-digit collision above.  The
# known cost is a contact stored as a bare local number under a 3-digit code
# (e.g. +852) not bridging; storing their number in full E.164 fixes it, and
# an exactly-stored number never reaches this comparison at all.
_PHONE_SUFFIX_MIN_DIGITS = 8
_PHONE_SUFFIX_MAX_DELTA = 2

# Telegram channel types whose values may be usernames (with or without @-prefix).
# These also get the case-insensitive username-variant normalization below.
_TELEGRAM_USERNAME_CHANNEL_TYPES: frozenset[str] = frozenset({"telegram", "telegram_username"})

# All Telegram channel types.  Telegram ``has-handle`` triples are stored
# canonically with a ``telegram:`` prefix (migration rel_019), but callers pass
# the bare value — a numeric chat id ("206570151"), an @username, or an already
# prefixed value.  Every telegram channel therefore gets the ``telegram:``-prefix
# resolution fallback (not just ``telegram_user_client``), so a numeric chat id
# from ``telegram_send_message`` or an inbound ``telegram_bot`` sender resolves to
# its prefixed triple.
_TELEGRAM_PREFIX_CHANNEL_TYPES: frozenset[str] = frozenset(
    {
        "telegram",
        "telegram_user_id",
        "telegram_user_client",
        "telegram_username",
        "telegram_bot",
        "telegram_chat_id",
    }
)


def _telegram_prefixed_value(channel_value: str) -> str:
    """Return the canonical ``telegram:<bare>`` form for a Telegram channel value."""
    bare = channel_value
    if bare.startswith("telegram:"):
        bare = bare[len("telegram:") :]
    bare = bare.lstrip("@")
    return f"telegram:{bare}"


def normalize_email_sender(raw: str) -> str:
    """Reduce a raw email ``From:`` header (or bare address) to a lowercased address.

    Ingestion connectors and identity/backfill code paths need ONE canonical
    form for an email sender identity so that grouping, deduplication, and
    ``has-email`` fact matching all agree.  A raw RFC-5322 header looks like
    ``"John Doe <john@example.com>"``; ``has-email`` facts (and
    ``entity_facts``-driven matching generally) store bare, lowercased
    addresses.  This is the single shared normalizer for that reduction —
    used at ingest (``connectors/gmail.py``), by the chronicler comms
    projection adapter, and by the email identity enrichment/backfill jobs
    (bu-qeaou).

    Falls back to the stripped/lowercased raw value when no ``<...>``-
    delimited address is present — :func:`email.utils.parseaddr` already
    handles the bare-address case by returning it verbatim in the second
    tuple slot, so calling this on an already-normalized address is a no-op.
    """
    _, address = parseaddr(raw or "")
    return (address or raw or "").strip().lower()


def parse_email_sender(raw: str) -> tuple[str | None, str]:
    """Split a raw email ``From:`` header into ``(display_name, address)``.

    Companion to :func:`normalize_email_sender`. Both delegate to
    :func:`email.utils.parseaddr`, which returns ``(display_name, address)`` for
    a header like ``"John Doe <john@example.com>"`` — but ``normalize_email_sender``
    deliberately discards slot 0. This helper preserves it so the ingest write
    path can persist the real display name alongside the normalized address
    (bu-vs9cr), instead of downstream code guessing a name from the address
    local-part.

    The returned ``address`` is byte-for-byte identical to what
    ``normalize_email_sender`` would return for the same input (bare, stripped,
    lowercased) so the two never disagree on the canonical address form. The
    returned ``display_name`` is stripped; empty / whitespace-only display names
    collapse to ``None``. No further junk filtering (name == address,
    all-punctuation) happens here — that is a consumer concern (see
    ``email_identity_matching.clean_stored_display_name``) so this helper stays a
    faithful parse of the header.
    """
    display_name, address = parseaddr(raw or "")
    normalized_address = (address or raw or "").strip().lower()
    display_name = (display_name or "").strip()
    return (display_name or None, normalized_address)


def channel_value_for_storage(channel_type: str, channel_value: str) -> str:
    """Return the canonical ``relationship.entity_facts`` storage form for a value.

    Telegram channel handles are normalised to the ``telegram:<bare>`` form (any
    pre-existing ``telegram:`` prefix is stripped and a leading ``@`` removed,
    then the prefix is re-applied) so that storage, resolution
    (``resolve_contact_by_channel``), and delivery
    (``daemon._resolve_entity_channel_identifier``: ``LIKE 'telegram:%'``) all
    agree on ONE format.  This is the write-side counterpart of the read-side
    telegram-prefix fallback and mirrors the Phase 2 backfill (rel_028) and
    ingress writer (:func:`assert_sender_channel_fact`).

    Non-telegram channel values are returned unchanged.

    Parameters
    ----------
    channel_type:
        Source channel type (e.g. ``"telegram"``, ``"telegram_chat_id"``,
        ``"email"``).
    channel_value:
        The raw identifier as entered/observed.
    """
    channel_type = canonical_identity_channel_type(channel_type)
    if channel_type in _TELEGRAM_PREFIX_CHANNEL_TYPES:
        return _telegram_prefixed_value(channel_value)
    return channel_value


logger = logging.getLogger(__name__)


class IdentityResolutionQueryError(RuntimeError):
    """Content-blind strict failure for identity database queries."""

    def __init__(self, failure_class: str) -> None:
        super().__init__("Identity resolution query failed")
        self.failure_class = failure_class


async def _identity_fetchrow(executor: Any, query: str, *args: Any) -> Any:
    """Run an identity query without retaining provider exception details."""
    failure: IdentityResolutionQueryError | None = None
    try:
        return await executor.fetchrow(query, *args)
    except Exception as exc:  # noqa: BLE001
        failure = IdentityResolutionQueryError(type(exc).__name__)
    if failure is not None:
        raise failure
    raise AssertionError("unreachable")


async def _identity_fetch(executor: Any, query: str, *args: Any) -> list[Any]:
    """Run a multi-row identity query without retaining provider exception details."""
    failure: IdentityResolutionQueryError | None = None
    try:
        return await executor.fetch(query, *args)
    except Exception as exc:  # noqa: BLE001
        failure = IdentityResolutionQueryError(type(exc).__name__)
    if failure is not None:
        raise failure
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# Channel-type → relationship.entity_facts predicate mapping (bead 7 cut-over)
# Must stay in sync with
# relationship_assert_fact._CI_TYPE_TO_PREDICATE
# relationship_jobs._CI_TYPE_TO_PREDICATE (and its SQL CASE expression)
#
# Seam law (RFC 0004 Amendment 3, bu-oluyt.1): relationship.entity_facts is
# the single source of truth for ALL non-secret facts / identifiers /
# relationships.  public.entity_info holds ONLY secured=True credentials.
# telegram_chat_id is a non-secret routing handle — its canonical home is a
# has-handle triple (prefixed 'telegram:<id>') in entity_facts, NOT entity_info.
# ---------------------------------------------------------------------------
_CHANNEL_TYPE_TO_PREDICATE: dict[str, str] = {
    "email": "has-email",
    "phone": "has-phone",
    "telegram": "has-handle",
    "telegram_user_id": "has-handle",
    "telegram_user_client": "has-handle",
    "telegram_username": "has-handle",
    "telegram_chat_id": "has-handle",  # non-secret routing handle → entity_facts
    "telegram_bot": "has-handle",
    "linkedin": "has-handle",
    "twitter": "has-handle",
    "website": "has-website",
    "other": "has-handle",
    "whatsapp_jid": "has-handle",
}

_IDENTITY_CHANNEL_ALIASES: dict[str, str] = {
    "whatsapp": "whatsapp_jid",
    "whatsapp_user_client": "whatsapp_jid",
}


# Notify's delivery channel -> the identity channel its recipient names. The
# core-notify owner rule and the capability broker's recipient check share it.
ROUTED_COMMUNICATION_CHANNEL_IDENTITY_TYPES: dict[str, str] = {
    "email": "email",
    "telegram": "telegram",
    "whatsapp": "whatsapp_jid",
}


def canonical_identity_channel_type(channel_type: str) -> str:
    """Return the shared identity channel type for a transport channel."""
    return _IDENTITY_CHANNEL_ALIASES.get(channel_type, channel_type)


OWNER_AUTHORIZED_IDENTITY_CHANNELS: frozenset[str] = frozenset(
    {"email", "whatsapp_jid", *_TELEGRAM_PREFIX_CHANNEL_TYPES}
)


def is_well_formed_owner_channel_identifier(channel_type: str, channel_value: str) -> bool:
    """Return whether a channel value is eligible for owner authorization.

    Unknown channel types fail closed. A future communication integration must
    add its canonical identity mapping and shape validation before an owner fact
    can bypass approval.
    """
    if not isinstance(channel_value, str):
        return False
    value = channel_value.strip()
    if not value:
        return False

    canonical_channel = canonical_identity_channel_type(channel_type)
    if canonical_channel not in OWNER_AUTHORIZED_IDENTITY_CHANNELS:
        return False
    if canonical_channel == "email":
        return _EMAIL_IDENTIFIER_RE.fullmatch(value) is not None
    if canonical_channel in _TELEGRAM_PREFIX_CHANNEL_TYPES:
        bare = value.removeprefix("telegram:").removeprefix("@")
        return bool(_TELEGRAM_CHAT_ID_RE.fullmatch(bare) or _TELEGRAM_USERNAME_RE.fullmatch(bare))
    if canonical_channel == "whatsapp_jid":
        return _WHATSAPP_INDIVIDUAL_IDENTIFIER_RE.fullmatch(value) is not None
    return False


def _owner_channel_authorization_candidates(
    channel_type: str,
    channel_value: str,
) -> tuple[str, ...]:
    """Build typed canonical facts for one ambiguity-safe owner decision."""
    if not is_well_formed_owner_channel_identifier(channel_type, channel_value):
        return ()

    canonical_channel = canonical_identity_channel_type(channel_type)
    if canonical_channel == "email":
        return (f"has-email:{normalize_email_sender(channel_value)}",)

    if canonical_channel in _TELEGRAM_PREFIX_CHANNEL_TYPES:
        values = _telegram_username_candidates(channel_value)
        for variant in list(values):
            prefixed = _telegram_prefixed_value(variant)
            if prefixed not in values:
                values.append(prefixed)
        return tuple(dict.fromkeys(f"has-handle:{value.lower()}" for value in values))

    if canonical_channel == "whatsapp_jid":
        match = _WHATSAPP_INDIVIDUAL_IDENTIFIER_RE.fullmatch(channel_value.strip())
        if match is None:
            return ()
        digits, service = match.groups()
        values = [
            f"has-handle:{channel_value.strip().lower()}",
            f"has-handle:{digits}@{service}",
        ]
        if service == "s.whatsapp.net":
            values.append(f"phone-digits:{digits}")
        return tuple(dict.fromkeys(values))

    return ()


def owner_channel_authorization_candidates(
    channel_type: str,
    channel_value: str,
) -> tuple[str, ...]:
    """The typed candidates :func:`resolve_owner_channel_via_definer` sends.

    Every entry is an exact (case-normalized) fact match; a ``phone-digits:`` entry
    matches a stored phone whose digits are equal (core_393).
    """
    return _owner_channel_authorization_candidates(channel_type, channel_value)


def _extract_whatsapp_jid_phone(jid: str) -> str | None:
    """Extract E.164-prefix phone number from a WhatsApp individual JID.

    Parameters
    ----------
    jid:
        WhatsApp JID string (e.g., ``"1234567890@s.whatsapp.net"``).

    Returns
    -------
    str | None
        The bare phone digits (e.g., ``"1234567890"``), with any device ordinal
        discarded, or ``None`` if the JID is not an individual JID (e.g., group
        JIDs ending in ``@g.us``).
    """
    m = _WHATSAPP_JID_PHONE_RE.match(jid)
    return m.group(1) if m else None


def _telegram_username_candidates(value: str) -> list[str]:
    """Return the ordered list of username variants to try for a Telegram lookup.

    The canonical storage form (set by the contacts backfill) strips the leading
    ``@``.  However outbound tools (e.g. ``telegram_send_message``) accept
    ``@Username`` (the user-facing form).  Telegram usernames are also
    case-insensitive on the platform.

    This function generates the candidate set that covers all practical
    permutations so that ``resolve_contact_by_channel`` can normalise on the
    fly without requiring the caller to know the canonical storage form.

    The first entry is always the original value (exact-match wins) so that
    numeric chat IDs (``"206570151"``) succeed on the first attempt and never
    enter the username-variant loop.  Purely numeric bare values are NOT
    expanded with @-prefix variants because Telegram usernames must begin with
    a letter; only alphanumeric or @-prefixed values get the full candidate set.

    Parameters
    ----------
    value:
        The raw channel value (e.g. ``"@Tzeusy"``, ``"Tzeusy"``, ``"tzeusy"``,
        ``"206570151"``).

    Returns
    -------
    list[str]
        Ordered candidate list.  Exact match first, then @-stripped, then
        @-prefixed, then lowercase variants of each.  For numeric-only bare
        values, only the exact value is returned (no username expansion).
        Duplicates are removed while preserving order.
    """
    seen: set[str] = set()
    candidates: list[str] = []

    def _add(v: str) -> None:
        if v and v not in seen:
            seen.add(v)
            candidates.append(v)

    bare = value.lstrip("@")

    # Numeric-only values are Telegram chat IDs (not usernames).  Telegram
    # usernames must start with a letter.  Adding @-prefix variants for
    # pure-numeric values would be incorrect and would add spurious DB queries.
    # Negative IDs (supergroups) start with '-' followed by digits; handle both.
    if bare.lstrip("-").isdigit() and bare:
        _add(value)
        return candidates

    prefixed = f"@{bare}"

    _add(value)  # exact (succeeds immediately when the caller knows the form)
    _add(bare)  # without @ (canonical storage form from the backfill)
    _add(prefixed)  # with @
    _add(value.lower())
    _add(bare.lower())
    _add(prefixed.lower())

    return candidates


@dataclass(frozen=True)
class ResolvedContact:
    """Resolved contact identity from a channel reverse-lookup.

    Attributes
    ----------
    name:
        Display name of the contact (may be ``None`` if not set).
    roles:
        List of roles assigned to the linked entity (e.g., ``['owner']``).
        Sourced from ``public.entities.roles``.
    entity_id:
        UUID of the linked entity in public.entities, or ``None`` if not linked.
    is_unidentified:
        ``True`` when ``public.entities.metadata.unidentified`` explicitly marks
        this as a transitory entity awaiting disambiguation.

    ``entity_id`` is the routing key. The shape carries no contact identifier
    (relationship-facts spec).
    """

    name: str | None
    roles: list[str]
    entity_id: UUID | None
    is_unidentified: bool = False


def _row_is_unidentified(row: Any) -> bool:
    """Read the explicit transitory marker from a resolver query row."""
    try:
        return row["is_unidentified"] is True
    except (KeyError, TypeError, AttributeError):
        return False


async def _resolve_entity_by_triple(
    pool: asyncpg.Pool,
    predicate: str,
    object_value: str,
) -> asyncpg.Record | None:
    """Query ``relationship.entity_facts`` for an active triple and join entity info.

    Returns a row with ``entity_id``, ``name`` (canonical_name), ``roles``, and
    the explicit ``is_unidentified`` metadata marker only when exactly one
    distinct live entity matches. Query failures propagate to the caller so it
    can preserve the appropriate fail-open or strict behavior.
    """
    return await _identity_fetchrow(
        pool,
        """
            WITH candidates AS MATERIALIZED (
                SELECT DISTINCT ON (ef.subject)
                       ef.subject                     AS entity_id,
                       e.canonical_name               AS name,
                       COALESCE(e.roles, '{}')        AS roles,
                       COALESCE((e.metadata ->> 'unidentified') = 'true', false)
                                                        AS is_unidentified
                FROM   relationship.entity_facts ef
                JOIN   public.entities e ON e.id = ef.subject
                WHERE  ef.predicate    = $1
                  AND  ef.object       = $2
                  AND  ef.object_kind  = 'literal'
                  AND  ef.validity     = 'active'
                  AND  e.metadata ->> 'merged_into' IS NULL
                  AND  e.metadata ->> 'deleted_at' IS NULL
                ORDER BY ef.subject
            )
            SELECT ef.entity_id,
                   ef.name,
                   ef.roles,
                   ef.is_unidentified
            FROM   candidates ef
            WHERE  (SELECT count(*) FROM candidates) = 1
        """,
        predicate,
        object_value,
    )


async def _resolve_entity_by_phone_digits(
    pool: asyncpg.Pool,
    digits: str,
) -> asyncpg.Record | None:
    """Resolve an entity by comparing ``has-phone`` triples on digits alone.

    Stored numbers keep their source formatting, so the comparison strips every
    non-digit from both sides.  Local numbers omit the country code
    (``"91153887"`` for ``"6591153887"``), hence the suffix match — bounded by
    :data:`_PHONE_SUFFIX_MIN_DIGITS` so short fragments cannot alias two people.

    The fuzzy match never reaches the owner: an entity holding the ``owner`` role matches
    only on equal digits, as the owner-only definer does (core_393). A lookalike number
    (one digit prepended, or two off) therefore resolves to no owner on every ingress,
    quiet-hours and discretion path that reads this resolver, while contact matching for
    everyone else keeps the local-number tolerance.

    Returns ``None`` when not found or ambiguous. Query failures propagate to
    the caller so single and bulk resolution can apply their own error policy.
    """
    if len(digits) < _PHONE_SUFFIX_MIN_DIGITS:
        return None
    rows = await _identity_fetch(
        pool,
        """
            WITH stored AS (
                SELECT ef.subject                              AS entity_id,
                       regexp_replace(ef.object, '\\D', '', 'g') AS digits
                FROM   relationship.entity_facts ef
                WHERE  ef.predicate   = 'has-phone'
                  AND  ef.object_kind = 'literal'
                  AND  ef.validity    = 'active'
            )
            SELECT DISTINCT stored.entity_id         AS entity_id,
                   e.canonical_name                  AS name,
                   COALESCE(e.roles, '{}')           AS roles,
                   COALESCE((e.metadata ->> 'unidentified') = 'true', false)
                                                       AS is_unidentified
            FROM   stored
            JOIN   public.entities e ON e.id = stored.entity_id
            WHERE  length(stored.digits) >= $2
              AND  e.metadata ->> 'merged_into' IS NULL
              AND  e.metadata ->> 'deleted_at' IS NULL
              AND  (
                     stored.digits = $1
                  OR (
                         NOT ('owner' = ANY(COALESCE(e.roles, '{}')))
                     AND abs(length(stored.digits) - length($1)) <= $3
                     AND (
                            stored.digits LIKE '%' || $1
                         OR $1 LIKE '%' || stored.digits
                         )
                      )
                   )
            LIMIT  2
        """,
        digits,
        _PHONE_SUFFIX_MIN_DIGITS,
        _PHONE_SUFFIX_MAX_DELTA,
    )
    # An ambiguous match is worse than none: silently attributing an
    # interaction to the wrong person corrupts the Dunbar ranking.
    if len(rows) != 1:
        return None
    return rows[0]


async def resolve_contact_by_channel(
    pool: asyncpg.Pool,
    channel_type: str,
    channel_value: str,
    *,
    raise_on_error: bool = False,
) -> ResolvedContact | None:
    """Resolve an entity from a channel identifier via ``relationship.entity_facts``.

    Queries ``relationship.entity_facts`` to map a channel identifier to a known
    entity.  Roles and canonical name are read from ``public.entities``.
    Returns ``None`` when no entity is found for the given (type, value) pair.

    Migration bead 7 (bu-akads): this function now queries the triples store
    (``relationship.entity_facts``) directly, using predicates ``has-handle``,
    ``has-email``, and ``has-phone``.

    Parameters
    ----------
    pool:
        asyncpg connection pool.  The executing role must have at minimum
        ``SELECT`` on ``relationship.entity_facts`` and ``public.entities``.
    channel_type:
        The channel type (e.g., ``"telegram"``, ``"email"``).
    channel_value:
        The channel value (e.g., a Telegram chat ID string or an email address).
    raise_on_error:
        Re-raise database query failures. The default preserves the historical
        single-message fail-open behavior; strict reservation callers opt in.

    Returns
    -------
    ResolvedContact | None
        A populated ``ResolvedContact`` on success, or ``None`` if no match
        is found or the tables do not yet exist.

    Notes
    -----
    - ``entity_id`` is the authoritative key post bead 7; ``public.contacts`` is
      no longer queried.
    - This function is safe to call if the migration has not yet run —
      it returns ``None`` gracefully.
    """
    canonical_channel = canonical_identity_channel_type(channel_type)
    predicate = _CHANNEL_TYPE_TO_PREDICATE.get(canonical_channel)
    row: asyncpg.Record | None = None

    if predicate is not None:
        try:
            row = await _resolve_entity_by_triple(pool, predicate, channel_value)
        except IdentityResolutionQueryError as exc:
            logger.debug(
                "identity.contact_resolution_query_failed",
                extra={
                    "channel_type": canonical_channel,
                    "failure_class": exc.failure_class,
                },
            )
            if raise_on_error:
                raise
            return None

    if row is None and canonical_channel in _TELEGRAM_PREFIX_CHANNEL_TYPES:
        # Telegram canonical-prefix fallback: handles are stored as telegram:<bare>
        # (rel_019).  Try the prefixed form so a numeric chat id from
        # telegram_send_message or an inbound telegram_bot sender resolves to its
        # triple.  (@-username variants are handled separately below.)
        telegram_value = _telegram_prefixed_value(channel_value)
        try:
            row = await _resolve_entity_by_triple(pool, "has-handle", telegram_value)
        except IdentityResolutionQueryError as exc:
            logger.debug(
                "identity.contact_resolution_telegram_prefix_failed",
                extra={
                    "channel_type": canonical_channel,
                    "failure_class": exc.failure_class,
                },
            )
            if raise_on_error:
                raise
            return None

    if row is None and canonical_channel in _TELEGRAM_USERNAME_CHANNEL_TYPES:
        # Telegram username normalization fallback (bu-c4f7f).
        # telegram_send_message accepts @Username (user-facing form); the backfill
        # stores the bare username without @ (canonical form). Telegram usernames
        # are also case-insensitive on the platform.  Try all normalised variants
        # so that '@Tzeusy', 'Tzeusy', 'tzeusy' all resolve to the same entity.
        # The exact-match attempt above (first candidate) has already run; start
        # from the second candidate to avoid a redundant query.
        for candidate in _telegram_username_candidates(channel_value)[1:]:
            try:
                row = await _resolve_entity_by_triple(pool, "has-handle", candidate)
            except IdentityResolutionQueryError as exc:
                logger.debug(
                    "identity.contact_resolution_telegram_variant_failed",
                    extra={
                        "channel_type": canonical_channel,
                        "failure_class": exc.failure_class,
                    },
                )
                if raise_on_error:
                    raise
                return None
            if row is not None:
                logger.debug(
                    "resolve_contact_by_channel: telegram username normalised from %r to %r",
                    channel_value,
                    candidate,
                )
                break

    if row is None:
        # WhatsApp JID fallback: if no direct match, try phone-number cross-reference.
        # Extracts the E.164 phone prefix from "<number>@s.whatsapp.net" JIDs and
        # queries has-phone to link against entities from other providers
        # (e.g. Google Contacts) that share the same number.
        if canonical_channel == "whatsapp_jid":
            phone = _extract_whatsapp_jid_phone(channel_value)
            if phone is not None:
                try:
                    row = (
                        await _resolve_entity_by_phone_digits(pool, phone)
                        if len(phone) >= _PHONE_SUFFIX_MIN_DIGITS
                        else await _resolve_entity_by_triple(pool, "has-phone", phone)
                    )
                except IdentityResolutionQueryError as exc:
                    logger.debug(
                        "identity.contact_resolution_phone_fallback_failed",
                        extra={
                            "channel_type": canonical_channel,
                            "failure_class": exc.failure_class,
                        },
                    )
                    if raise_on_error:
                        raise
                    return None
                # The normalized scan includes exact stored objects and
                # formatted variants, so normal-length numbers need no
                # redundant exact round trip.
        if row is None:
            return None

    entity_id = row["entity_id"]
    if not isinstance(entity_id, UUID):
        try:
            entity_id = UUID(str(entity_id))
        except (ValueError, AttributeError):
            return None

    raw_roles = row["roles"]
    if isinstance(raw_roles, (list, tuple)):
        roles = [str(r) for r in raw_roles]
    else:
        roles = []

    return ResolvedContact(
        name=row["name"] or None,
        roles=roles,
        entity_id=entity_id,
        is_unidentified=_row_is_unidentified(row),
    )


def _channel_candidates(channel_type: str, channel_value: str) -> list[tuple[str, str]]:
    """Return the ordered ``(predicate, object)`` candidate list for one channel.

    Mirrors the fallback chain :func:`resolve_contact_by_channel` walks
    sequentially (primary predicate → telegram canonical-prefix → telegram
    username variants → whatsapp phone cross-reference), but as a flat,
    priority-ordered list so :func:`resolve_contacts_by_channel_bulk` can
    batch every candidate for a whole page into a single query.
    """
    canonical_channel = canonical_identity_channel_type(channel_type)
    candidates: list[tuple[str, str]] = []
    predicate = _CHANNEL_TYPE_TO_PREDICATE.get(canonical_channel)
    if predicate is not None:
        candidates.append((predicate, channel_value))

    if canonical_channel in _TELEGRAM_PREFIX_CHANNEL_TYPES:
        candidates.append(("has-handle", _telegram_prefixed_value(channel_value)))

    if canonical_channel in _TELEGRAM_USERNAME_CHANNEL_TYPES:
        # Skip index 0 — it's the exact value already covered by the primary
        # predicate candidate above.
        for variant in _telegram_username_candidates(channel_value)[1:]:
            candidates.append(("has-handle", variant))

    if canonical_channel == "whatsapp_jid":
        phone = _extract_whatsapp_jid_phone(channel_value)
        if phone is not None:
            # Preserve exact lookup for short values below the bounded suffix
            # threshold. Normal-length numbers use the digits candidate as the
            # single ambiguity authority across exact objects and variants.
            candidates.append(("has-phone", phone))
            candidates.append((_PHONE_DIGITS_PREDICATE, phone))

    return candidates


async def resolve_contacts_by_channel_bulk(
    pool: asyncpg.Pool,
    channels: list[tuple[str, str]],
    *,
    raise_on_error: bool = False,
) -> dict[tuple[str, str], ResolvedContact | None]:
    """Batch variant of :func:`resolve_contact_by_channel` for list views.

    Built for the ingestion timeline list endpoint (bu-4utdw.3): resolving
    every row's sender via the single-item helper would fire one query per
    row (an N+1 storm on a 50-row page). This computes the same candidate
    fallback chain per ``(channel_type, channel_value)`` pair, then issues
    **one** grouped query against ``relationship.entity_facts`` /
    ``public.entities`` for the union of all candidates across the page.

    Args:
        pool: asyncpg pool with ``SELECT`` on ``relationship.entity_facts``
            and ``public.entities`` (the same shared pool
            :func:`resolve_contact_by_channel` is called with).
        channels: List of ``(channel_type, channel_value)`` pairs to resolve.
            Duplicates are fine — the underlying query is deduplicated.
        raise_on_error: Re-raise database query failures instead of returning
            all inputs as unresolved. Batch identity reservation uses this
            strict mode so an outage cannot mint false unknown entities.

    Returns:
        A dict mapping every input pair to its ``ResolvedContact`` (or
        ``None`` when unresolved). Fail-open: on DB error, all pairs map to
        ``None`` rather than raising unless ``raise_on_error`` is true.
    """
    result: dict[tuple[str, str], ResolvedContact | None] = dict.fromkeys(channels)
    if not channels:
        return result

    candidates_by_pair: dict[tuple[str, str], list[tuple[str, str]]] = {}
    wanted_pairs: set[tuple[str, str]] = set()
    for channel_type, channel_value in channels:
        if not channel_type or not channel_value:
            continue
        pair_candidates = _channel_candidates(channel_type, channel_value)
        if not pair_candidates:
            continue
        candidates_by_pair[(channel_type, channel_value)] = pair_candidates
        wanted_pairs.update(pair_candidates)

    if not wanted_pairs:
        return result

    # The digits-normalised phone candidates cannot join on equality, so they
    # are resolved by a separate comparison below.
    exact_pairs = {p for p in wanted_pairs if p[0] != _PHONE_DIGITS_PREDICATE}
    digit_values = sorted({p[1] for p in wanted_pairs if p[0] == _PHONE_DIGITS_PREDICATE})

    rows: list[asyncpg.Record] = []
    try:
        if exact_pairs:
            predicates = [p for p, _ in exact_pairs]
            objects = [o for _, o in exact_pairs]
            rows = await _identity_fetch(
                pool,
                """
                SELECT ef.predicate            AS predicate,
                       ef.object               AS object,
                       ef.subject              AS entity_id,
                       e.canonical_name        AS name,
                       COALESCE(e.roles, '{}') AS roles,
                       COALESCE((e.metadata ->> 'unidentified') = 'true', false)
                                                AS is_unidentified
                FROM   relationship.entity_facts ef
                JOIN   public.entities e ON e.id = ef.subject
                JOIN   unnest($1::text[], $2::text[]) AS wanted(predicate, object)
                  ON   ef.predicate = wanted.predicate AND ef.object = wanted.object
                WHERE  ef.object_kind = 'literal'
                  AND  ef.validity    = 'active'
                  AND  e.metadata ->> 'merged_into' IS NULL
                  AND  e.metadata ->> 'deleted_at' IS NULL
                """,
                predicates,
                objects,
            )
    except IdentityResolutionQueryError as exc:
        logger.debug(
            "identity.contacts_bulk_resolution_query_failed",
            extra={
                "failure_class": exc.failure_class,
            },
        )
        if raise_on_error:
            raise
        return result

    rows_by_candidate: dict[tuple[str, str], dict[Any, asyncpg.Record]] = {}
    for row in rows:
        candidate = (row["predicate"], row["object"])
        rows_by_candidate.setdefault(candidate, {})[row["entity_id"]] = row
    match_by_candidate = {
        candidate: next(iter(candidate_rows.values()))
        for candidate, candidate_rows in rows_by_candidate.items()
        if len(candidate_rows) == 1
    }

    # Digits-normalised phone matches, one query per distinct number.  The
    # comparison is an unindexable regexp_replace scan, so it runs only for
    # numbers no authoritative non-phone identity candidate already covered.
    # An exact has-phone row cannot suppress this scan: a differently formatted
    # row may still make the normalized candidate set ambiguous.
    unresolved_digits = [
        digits
        for digits in digit_values
        if not any(
            candidate in match_by_candidate
            for pair_candidates in candidates_by_pair.values()
            if (_PHONE_DIGITS_PREDICATE, digits) in pair_candidates
            for candidate in pair_candidates
            if candidate[0] not in {"has-phone", _PHONE_DIGITS_PREDICATE}
        )
    ]
    for digits in unresolved_digits:
        try:
            digit_row = await _resolve_entity_by_phone_digits(pool, digits)
        except IdentityResolutionQueryError as exc:
            logger.debug(
                "identity.contacts_bulk_resolution_query_failed",
                extra={
                    "channel_type": "whatsapp_jid",
                    "failure_class": exc.failure_class,
                },
            )
            if raise_on_error:
                raise
            continue
        if digit_row is not None:
            match_by_candidate[(_PHONE_DIGITS_PREDICATE, digits)] = digit_row

    for pair, pair_candidates in candidates_by_pair.items():
        canonical_channel = canonical_identity_channel_type(pair[0])
        phone = (
            _extract_whatsapp_jid_phone(pair[1]) if canonical_channel == "whatsapp_jid" else None
        )
        resolution_candidates = pair_candidates
        if phone is not None:
            direct_candidates = [
                candidate
                for candidate in pair_candidates
                if candidate[0] not in {"has-phone", _PHONE_DIGITS_PREDICATE}
            ]
            phone_candidate = (
                (_PHONE_DIGITS_PREDICATE, phone)
                if len(phone) >= _PHONE_SUFFIX_MIN_DIGITS
                else ("has-phone", phone)
            )
            resolution_candidates = [*direct_candidates, phone_candidate]

        for candidate in resolution_candidates:
            row = match_by_candidate.get(candidate)
            if row is None:
                continue
            entity_id = row["entity_id"]
            if not isinstance(entity_id, UUID):
                try:
                    entity_id = UUID(str(entity_id))
                except (ValueError, AttributeError):
                    continue
            raw_roles = row["roles"]
            roles = [str(r) for r in raw_roles] if isinstance(raw_roles, (list, tuple)) else []
            result[pair] = ResolvedContact(
                name=row["name"] or None,
                roles=roles,
                entity_id=entity_id,
                is_unidentified=_row_is_unidentified(row),
            )
            break

    return result


async def resolve_owner_channel_via_definer(
    pool: asyncpg.Pool,
    channel_type: str,
    channel_value: str,
    *,
    raise_on_error: bool = False,
) -> tuple[ResolvedContact, bool] | None:
    """Resolve an OWNER channel through the ``public.resolve_owner_triple`` function.

    :func:`resolve_contact_by_channel` reads ``relationship.entity_facts``
    directly. A non-relationship butler runs under a schema-isolated role
    (``SET ROLE butler_<schema>_rw``) that cannot read that table, so direct
    resolution returns ``None`` even for owner-directed sends, and the approval
    gate parks the message as "unresolvable target".

    This helper instead calls the ``SECURITY DEFINER`` lookup added in migration
    ``core_145``, which runs as its owner (a role with relationship-schema read
    access) and returns only owner matches. Channel-specific validation and
    normalization live here. The function receives one typed candidate universe
    spanning every equivalent fact predicate so it can reject ambiguity in one
    decision, including WhatsApp JID/phone and case-normalized email collisions.

    Returns ``(owner_contact, is_primary)`` when the candidate values resolve
    to exactly one live entity and that entity is the owner.  Returns ``None``
    for non-owner, unknown, or cross-entity ambiguous identifiers, unknown
    channel types, and unavailable lookup infrastructure. Trusted admission callers
    set ``raise_on_error=True`` to distinguish unavailable infrastructure from a miss.
    """
    candidates = _owner_channel_authorization_candidates(channel_type, channel_value)
    if not candidates:
        return None

    try:
        row = await pool.fetchrow(
            "SELECT entity_id, is_primary FROM public.resolve_owner_triple($1, $2)",
            "owner-channel",
            list(candidates),
        )
    except Exception:  # noqa: BLE001
        if raise_on_error:
            raise
        logger.debug("identity.owner_channel_resolution_failed")
        return None

    if row is None:
        return None

    entity_id = row.get("entity_id")
    if entity_id is None:
        return None
    if not isinstance(entity_id, UUID):
        try:
            entity_id = UUID(str(entity_id))
        except (ValueError, AttributeError):
            return None

    owner_contact = ResolvedContact(
        name=None,
        roles=["owner"],
        entity_id=entity_id,
    )
    return owner_contact, bool(row["is_primary"])


async def resolve_telegram_username_contact(
    pool: asyncpg.Pool, username: str
) -> ResolvedContact | None:
    """Resolve a Telegram ``@username`` to exactly one live entity, or ``None``.

    Only ``telegram:``-prefixed handles count (``telegram:<bare>`` and
    ``telegram:@<bare>``), matched case-insensitively as one candidate set. An
    unprefixed ``has-handle`` is another platform's handle (twitter, linkedin) and
    must never name a Telegram recipient. More than one distinct live entity across
    the set is ambiguous and refuses. A role that cannot read
    ``relationship.entity_facts`` falls through to the owner-only definer, queried
    with the same prefixed candidates.
    """
    bare = username.strip().lstrip("@")
    if _TELEGRAM_USERNAME_RE.fullmatch(bare) is None:
        return None
    values = [f"telegram:{bare}".lower(), f"telegram:@{bare}".lower()]

    try:
        rows = await _identity_fetch(
            pool,
            """
            SELECT DISTINCT ef.subject AS entity_id,
                   e.canonical_name AS name,
                   COALESCE(e.roles, '{}') AS roles,
                   COALESCE((e.metadata ->> 'unidentified') = 'true', false)
                                              AS is_unidentified
            FROM   relationship.entity_facts ef
            JOIN   public.entities e ON e.id = ef.subject
            WHERE  ef.predicate   = 'has-handle'
              AND  lower(ef.object) = ANY($1::text[])
              AND  ef.object_kind = 'literal'
              AND  ef.validity    = 'active'
              AND  e.metadata ->> 'merged_into' IS NULL
              AND  e.metadata ->> 'deleted_at' IS NULL
            """,
            values,
        )
    except IdentityResolutionQueryError:
        rows = []
    if len(rows) > 1:
        return None
    if rows:
        row = rows[0]
        return ResolvedContact(
            name=row["name"] or None,
            roles=[str(r) for r in (row["roles"] or [])],
            entity_id=row["entity_id"],
            is_unidentified=_row_is_unidentified(row),
        )

    try:
        owner = await pool.fetchrow(
            "SELECT entity_id, is_primary FROM public.resolve_owner_triple($1, $2)",
            "owner-channel",
            [f"has-handle:{value}" for value in values],
        )
    except Exception:  # noqa: BLE001
        logger.debug("identity.telegram_username_owner_resolution_failed")
        return None
    if owner is None or owner.get("entity_id") is None:
        return None
    try:
        entity_id = UUID(str(owner["entity_id"]))
    except ValueError:
        return None
    return ResolvedContact(name=None, roles=["owner"], entity_id=entity_id)


async def resolve_entity_telegram_chat_id(pool: asyncpg.Pool, entity_id: UUID) -> str | None:
    """The entity's numeric Telegram chat id (primary first), ignoring username handles."""
    try:
        row = await _identity_fetchrow(
            pool,
            """
            SELECT substr(ef.object, 10) AS chat_id
            FROM   relationship.entity_facts ef
            WHERE  ef.subject = $1
              AND  ef.predicate = 'has-handle'
              AND  ef.object ~ '^telegram:[0-9]+$'
              AND  ef.object_kind = 'literal'
              AND  ef.validity = 'active'
            ORDER BY ef."primary" DESC NULLS LAST, ef.created_at ASC
            LIMIT 1
            """,
            entity_id,
        )
    except IdentityResolutionQueryError:
        return None
    return row["chat_id"] if row is not None else None


async def resolve_channel_contact_with_owner_corroboration(
    pool: asyncpg.Pool,
    channel_type: str,
    channel_value: str,
) -> ResolvedContact | None:
    """Resolve one channel target without trusting an owner-looking direct read.

    A directly resolved non-owner is authoritative. A miss or owner-looking
    result must pass the ambiguity-safe owner-only definer, which evaluates the
    full normalized candidate set across schema isolation. This is the single
    policy seam shared by email, generic recipient, and MCP approval gates.
    """
    direct = await resolve_contact_by_channel(pool, channel_type, channel_value)
    if direct is not None and "owner" not in direct.roles:
        return direct

    try:
        owner_result = await resolve_owner_channel_via_definer(pool, channel_type, channel_value)
    except Exception:  # noqa: BLE001
        logger.debug("identity.owner_channel_corroboration_failed")
        return None
    return owner_result[0] if owner_result is not None else None


async def create_temp_contact(
    pool: asyncpg.Pool,
    channel_type: str,
    channel_value: str,
    display_name: str | None = None,
    *,
    identity_channel_type: str | None = None,
    pre_resolved_miss: bool = False,
    reservation_state_key: str | None = None,
    raise_on_error: bool = False,
    resolver: Any = None,
) -> ResolvedContact | None:
    """Create a temporary entity for an unknown sender.

    Creates a ``public.entities`` entry with ``metadata.unidentified = true``.
    Phase 7 (bu-jnaa3): it no longer writes a ``public.contacts`` row — the
    returned ``ResolvedContact`` carries ``entity_id`` as the authoritative
    identity. It does NOT write the sender's channel triple
    to ``relationship.entity_facts``.

    entity-v3 (bu-hvrt1): the channel-triple assertion — the existing-sender
    dedup key ``resolve_contact_by_channel()`` reads — was moved OUT of this
    function (and off the Switchboard ingress path) into a deterministic
    post-resolution hook in the routing pipeline:
    ``relationship.tools.relationship_assert_fact.assert_sender_channel_fact()``.
    Switchboard ingress must never write ``relationship.entity_facts``
    (switchboard-identity invariant). Existing-sender detection still queries the
    triple store via ``resolve_contact_by_channel()`` (bead-7 read cut-over).

    Parameters
    ----------
    pool:
        asyncpg connection pool.  Role must have INSERT on public.entities.
    channel_type:
        Channel type (e.g., ``"telegram"``).
    channel_value:
        Channel value (the raw sender identifier).
    display_name:
        Optional human-readable name for the contact. Defaults to the existing
        channel/value label for ordinary transports and an identifier-blind
        transport label for WhatsApp.
    reservation_state_key:
        Optional caller-owned ``state`` key used to atomically reserve the
        temporary entity for one sender.  The Switchboard passes this only for
        its unknown-sender ingress path, where concurrent first messages can
        arrive before the relationship-owned channel-fact hook has established
        its normal reverse-lookup key.  The reservation and entity insert share
        one transaction; this helper still never writes
        ``relationship.entity_facts``.
    identity_channel_type:
        Optional canonical lookup type. ``channel_type`` remains the persisted
        source transport in entity metadata.
    pre_resolved_miss:
        Skip the caller-owned pre-transaction lookup. The transactional race
        recheck remains mandatory.
    raise_on_error:
        Re-raise reservation/query failures for strict batch callers. The
        default keeps single-message ingress fail-open.

    Returns
    -------
    ResolvedContact | None
        The newly created (or pre-existing) contact, or ``None`` on error.
    """
    lookup_channel_type = identity_channel_type or canonical_identity_channel_type(channel_type)
    name = display_name or (
        f"Unknown WhatsApp sender {uuid4()}"
        if lookup_channel_type == "whatsapp_jid"
        else f"Unknown ({channel_type} {channel_value})"
    )
    strict_failure: IdentityResolutionQueryError | None = None
    lookup = resolver or resolve_contact_by_channel

    try:
        # Re-check via the triple store to avoid double-creation: if the channel
        # identifier already resolves to an entity, return that instead of
        # minting a duplicate.  This mirrors resolve_contact_by_channel().
        if not pre_resolved_miss:
            existing_resolved = await lookup(
                pool,
                lookup_channel_type,
                channel_value,
                raise_on_error=True,
            )
            if existing_resolved is not None:
                return existing_resolved

        async with pool.acquire() as conn:
            async with conn.transaction():
                raw_reserved_entity_id: Any = None
                if reservation_state_key is not None:
                    # The relationship-owned post-resolution hook establishes
                    # the normal channel-fact dedup key only after this helper
                    # returns.  Reserve this sender's entity in the
                    # Switchboard-local state table first, so concurrent first
                    # messages cannot both mint an entity during that gap.
                    #
                    # ``ON CONFLICT DO NOTHING`` waits for a concurrent winner
                    # to commit or abort.  The following row lock therefore
                    # sees either the committed winner's entity UUID or an
                    # empty reservation this transaction now owns.
                    await conn.execute(
                        """
                        INSERT INTO state (key, value, updated_at, version)
                        VALUES ($1, '{}'::jsonb, now(), 1)
                        ON CONFLICT (key) DO NOTHING
                        """,
                        reservation_state_key,
                    )
                    reservation = await conn.fetchrow(
                        "SELECT value FROM state WHERE key = $1 FOR UPDATE",
                        reservation_state_key,
                    )
                    if reservation is None:
                        raise RuntimeError(
                            "Temporary-entity reservation disappeared before it could be read"
                        )

                    reservation_value = reservation["value"]
                    raw_reserved_entity_id = (
                        reservation_value.get("entity_id")
                        if isinstance(reservation_value, dict)
                        else None
                    )

                # Re-check once after acquiring the transaction and, when
                # present, the sender reservation row lock. A fact can land
                # between the caller's miss and this lock; this strict query is
                # the only recheck with a concrete race-closing purpose.
                existing_in_txn = await lookup(
                    conn,
                    lookup_channel_type,
                    channel_value,
                    raise_on_error=True,
                )
                if existing_in_txn is not None:
                    return existing_in_txn

                # Only reuse a populated reservation after the post-lock
                # canonical lookup misses. This prevents stale transitory state
                # from winning over a confirmed fact that landed during the
                # reservation wait.
                if raw_reserved_entity_id is not None:
                    try:
                        reserved_entity_id = UUID(str(raw_reserved_entity_id))
                    except (TypeError, ValueError, AttributeError):
                        logger.warning(
                            "identity.temp_entity_reservation_invalid",
                            extra={
                                "channel_type": channel_type,
                                "failure_class": "invalid_entity_id",
                            },
                        )
                        reserved_entity_id = None

                    if reserved_entity_id is not None:
                        reserved_entity = await conn.fetchrow(
                            """
                            SELECT canonical_name,
                                   roles,
                                   COALESCE(
                                       (metadata ->> 'unidentified') = 'true',
                                       false
                                   ) AS is_unidentified
                            FROM public.entities
                            WHERE id = $1
                              AND metadata ->> 'merged_into' IS NULL
                              AND metadata ->> 'deleted_at' IS NULL
                            """,
                            reserved_entity_id,
                        )
                        if reserved_entity is not None:
                            raw_roles = reserved_entity["roles"]
                            return ResolvedContact(
                                name=reserved_entity["canonical_name"] or None,
                                roles=(
                                    [str(role) for role in raw_roles]
                                    if isinstance(raw_roles, (list, tuple))
                                    else []
                                ),
                                entity_id=reserved_entity_id,
                                is_unidentified=_row_is_unidentified(reserved_entity),
                            )

                        logger.warning(
                            "identity.temp_entity_reservation_missing_entity",
                            extra={
                                "channel_type": channel_type,
                                "failure_class": "missing_entity",
                            },
                        )

                    # A deleted, tombstoned, or corrupt reservation must not
                    # strand this sender. The row lock serializes repair before
                    # a replacement entity is minted below.
                    await conn.execute(
                        """
                        UPDATE state
                        SET value = '{}'::jsonb, updated_at = now(), version = version + 1
                        WHERE key = $1
                        """,
                        reservation_state_key,
                    )

                # Create an unidentified entity so facts can be anchored.
                entity_metadata: dict[str, Any] = {
                    "unidentified": True,
                    "source_channel": channel_type,
                    "source_value": channel_value,
                }
                entity_id: UUID = await conn.fetchval(
                    """
                    INSERT INTO public.entities
                        (canonical_name, entity_type, aliases, metadata, roles)
                    VALUES ($1, 'person', '{}', $2, '{}')
                    RETURNING id
                    """,
                    name,
                    entity_metadata,
                )

                if reservation_state_key is not None:
                    await conn.execute(
                        """
                        UPDATE state
                        SET value = jsonb_build_object('entity_id', $2::text),
                            updated_at = now(),
                            version = version + 1
                        WHERE key = $1
                        """,
                        reservation_state_key,
                        str(entity_id),
                    )

        # Phase 7 (bu-jnaa3): create_temp_contact NO LONGER writes a
        # public.contacts row — the contact object is being retired and
        # ``entity_id`` is the authoritative identity; callers key off it.
        #
        # entity-v3 (bu-hvrt1): it also does NOT write the sender's channel
        # triple to relationship.entity_facts. Switchboard ingress must not write
        # entity_facts (switchboard-identity invariant); the channel-triple
        # assertion — the existing-sender dedup key resolve_contact_by_channel()
        # reads — is asserted deterministically from the routing pipeline via
        # ``relationship.tools.relationship_assert_fact.assert_sender_channel_fact``.

        return ResolvedContact(
            name=name,
            roles=[],
            entity_id=entity_id,
            is_unidentified=True,
        )

    except Exception as exc:  # noqa: BLE001
        failure_class = (
            exc.failure_class
            if isinstance(exc, IdentityResolutionQueryError)
            else type(exc).__name__
        )
        logger.warning(
            "identity.temp_entity_creation_failed",
            extra={
                "channel_type": channel_type,
                "failure_class": failure_class,
            },
        )
        if raise_on_error:
            strict_failure = (
                exc
                if isinstance(exc, IdentityResolutionQueryError)
                else IdentityResolutionQueryError(failure_class)
            )

    if strict_failure is not None:
        raise strict_failure
    return None


# ---------------------------------------------------------------------------
# Outbound preferred-channel resolution (entity-keyed-preferred-channel, group 2)
# ---------------------------------------------------------------------------
#
# notify() lets the caller force a delivery channel. When the caller leaves the
# channel unspecified for a contact-targeted notification, this helper picks the
# channel: it honours the contact entity's active ``prefers-channel`` fact when
# that channel is currently deliverable, otherwise it falls back to the existing
# contact-fact precedence (telegram handle → email). Reachability validation and
# the channel→has-* mapping are reused from the group-1 fact writer rather than
# duplicated here, so "prefer a channel you can't be reached on" stays
# unrepresentable in exactly one place.

#: Outbound channel precedence for the no-preference / preference-not-deliverable
#: fallback. Ordered most- to least-preferred; mirrors the historical
#: telegram-then-email default. Each entry must be a member of the deliverable
#: set passed to :func:`resolve_outbound_channel` to be selected.
_OUTBOUND_FALLBACK_PRECEDENCE: tuple[str, ...] = ("telegram", "email")


async def _active_prefers_channel(
    conn: asyncpg.Connection,
    entity_id: UUID,
    prefers_channel_predicate: str,
) -> str | None:
    """Return *entity_id*'s active ``prefers-channel`` object, or ``None``.

    ``prefers-channel`` is single-valued (group 1 supersession), so at most one
    active row exists; ``LIMIT 1`` is belt-and-suspenders.
    """
    object_value = await conn.fetchval(
        """
        SELECT object
        FROM relationship.entity_facts
        WHERE subject     = $1
          AND predicate   = $2
          AND object_kind = 'literal'
          AND validity    = 'active'
        LIMIT 1
        """,
        entity_id,
        prefers_channel_predicate,
    )
    if not object_value:
        return None
    channel = str(object_value).strip()
    return channel or None


async def resolve_outbound_channel(
    pool: asyncpg.Pool,
    entity_id: UUID,
    *,
    deliverable_channels: set[str],
    conn: asyncpg.Connection | None = None,
) -> str | None:
    """Pick the outbound channel for an entity-targeted notification.

    Used by :func:`notify` only when the caller did NOT force a ``channel``.

    Resolution (entity-keyed-preferred-channel, core-notify spec):

    1. Read the entity's active ``prefers-channel`` fact. When set, the channel
       is honoured ONLY when it is both in *deliverable_channels* and currently
       reachable (the entity has the matching ``has-*`` contact fact, validated
       by the group-1 ``_entity_has_reachability_fact`` helper). A preference for
       a non-deliverable channel (e.g. ``discord``) or an unreachable one is
       skipped without error.
    2. Otherwise fall back to the existing reachability precedence
       (``_OUTBOUND_FALLBACK_PRECEDENCE``: telegram handle → email), returning the
       first deliverable channel the entity is reachable on.

    Parameters
    ----------
    pool:
        asyncpg connection pool (used when *conn* is ``None``).
    entity_id:
        UUID of the target entity in ``public.entities``. Unknown / unreachable
        entity → return ``None`` (caller decides default).
    deliverable_channels:
        The set of channels delivery can currently reach (notify's supported set,
        today ``{"telegram", "email"}``). A preference outside this set is
        ignored; fallback candidates outside it are skipped.
    conn:
        Optional open connection (pass when already inside a transaction).

    Returns
    -------
    str | None
        The chosen channel name, or ``None`` when no deliverable channel could be
        resolved for the entity.
    """
    # Reuse group-1's reachability check and predicate name rather than
    # re-implementing the channel→has-* mapping (single source of truth).
    from butlers.tools.relationship.relationship_assert_fact import (
        PREFERS_CHANNEL_PREDICATE,
        _entity_has_reachability_fact,
    )

    async def _resolve(c: asyncpg.Connection) -> str | None:
        # 1. Honour an active preference when deliverable AND reachable.
        preferred = await _active_prefers_channel(c, entity_id, PREFERS_CHANNEL_PREDICATE)
        if (
            preferred is not None
            and preferred in deliverable_channels
            and await _entity_has_reachability_fact(c, entity_id, preferred)
        ):
            return preferred

        # 2. Fallback precedence: first deliverable, reachable channel.
        for candidate in _OUTBOUND_FALLBACK_PRECEDENCE:
            if candidate not in deliverable_channels:
                continue
            if await _entity_has_reachability_fact(c, entity_id, candidate):
                return candidate
        return None

    try:
        if conn is not None:
            return await _resolve(conn)
        async with pool.acquire() as acquired_conn:
            return await _resolve(acquired_conn)
    except Exception:  # noqa: BLE001
        # Schema-not-ready or transient DB error: degrade to "no resolution" so
        # notify() falls through to its caller-supplied / owner-default path
        # rather than failing the notification outright.
        logger.debug(
            "resolve_outbound_channel: resolution failed for entity_id=%s; returning None",
            entity_id,
            exc_info=True,
        )
        return None


def build_identity_preamble(
    resolved: ResolvedContact | None,
    channel: str,
    temp_entity_id: UUID | None = None,
) -> str:
    """Build the structured identity preamble for a routed prompt.

    Migration bead 7 (bu-akads): the preamble carries no contact identifier;
    ``entity_id`` is the canonical identifier.

    Parameters
    ----------
    resolved:
        A ``ResolvedContact`` for a known sender, or ``None`` for unknown.
    channel:
        The source channel (e.g., ``"telegram"``).
    temp_entity_id:
        entity_id of the temporary contact (may be ``None``).

    Returns
    -------
    str
        A formatted preamble line, e.g.:
        - ``"[Source: Owner (entity_id: <uuid>), via telegram]"``
        - ``"[Source: Chloe (entity_id: <uuid>), via telegram]"``
        - ``"[Source: Unknown sender (entity_id: <uuid>), via telegram --
          pending disambiguation]"``
    """
    if resolved is not None:
        eid = resolved.entity_id
        if "owner" in resolved.roles:
            if eid is not None:
                return f"[Source: Owner (entity_id: {eid}), via {channel}]"
            return f"[Source: Owner, via {channel}]"
        # Known non-owner
        name = resolved.name or "Unknown Contact"
        if eid is not None:
            return f"[Source: {name} (entity_id: {eid}), via {channel}]"
        return f"[Source: {name}, via {channel}]"

    # Unknown sender
    if temp_entity_id is not None:
        return (
            f"[Source: Unknown sender (entity_id: {temp_entity_id}), "
            f"via {channel} -- pending disambiguation]"
        )
    return f"[Source: Unknown sender, via {channel} -- pending disambiguation]"


__all__ = [
    "ResolvedContact",
    "OWNER_AUTHORIZED_IDENTITY_CHANNELS",
    "build_identity_preamble",
    "canonical_identity_channel_type",
    "is_well_formed_owner_channel_identifier",
    "create_temp_contact",
    "normalize_email_sender",
    "parse_email_sender",
    "resolve_contact_by_channel",
    "resolve_channel_contact_with_owner_corroboration",
    "resolve_contacts_by_channel_bulk",
    "resolve_outbound_channel",
    # Telegram normalization helpers are exported for migration/write-side
    # normalization callers that share this canonical representation.
    "_telegram_username_candidates",
    "_TELEGRAM_USERNAME_CHANNEL_TYPES",
    "_telegram_prefixed_value",
    "channel_value_for_storage",
    "_TELEGRAM_PREFIX_CHANNEL_TYPES",
    "_CHANNEL_TYPE_TO_PREDICATE",
]
