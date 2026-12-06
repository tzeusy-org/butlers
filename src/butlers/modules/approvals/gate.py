"""Approval gate — MCP tool dispatch interception for approval-gated tools.

Wraps gated tools at MCP registration time so that:
1. When a gated tool is called, the call is serialized into a PendingAction.
2. Target contact resolution: extract channel identifier from tool_args and
   resolve via ``resolve_contact_by_channel()``.  Any owner-looking channel
   result is corroborated by the ambiguity-safe owner-only definer before the
   action is auto-approved with no standing rule required.
   Owner self-notification is low-risk, so every channel may use any active,
   uniquely verified owner association (bu-nd5me).
3. For targets without an owner bypass, standing approval rules are checked. A
   match permits immediate execution.
4. If no rule matches, or the target is unresolvable, the PendingAction is
   persisted with status='pending' and a structured ``pending_approval``
   response is returned to CC.

The wrapping happens at the FastMCP level: tools remain completely unaware
of the approval layer. The original tool function is preserved so it can
be invoked directly after post-approval (by task clc.7).
"""

from __future__ import annotations

import hmac
import inspect
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from fastmcp.exceptions import ToolError

import butlers.core.approvals_hooks as approval_hooks
from butlers.config import ApprovalConfig, ApprovalRiskTier
from butlers.core.capability_json import arguments_digest
from butlers.core.goal_lineage import VerifiedLineage, approving_lineage
from butlers.identity import (
    ResolvedContact,
    resolve_channel_contact_with_owner_corroboration,
)
from butlers.modules.approvals.entity_merge_review import is_entity_merge_tool
from butlers.modules.approvals.events import ApprovalEventType, record_approval_event
from butlers.modules.approvals.executor import execute_approved_action
from butlers.modules.approvals.models import ActionStatus
from butlers.modules.approvals.notifications import ApprovalPushRuntime
from butlers.modules.approvals.park import park_pending_action
from butlers.modules.approvals.rules import (
    claim_rule_use_sql,
    constraint_pins_value,
    match_rules_from_list,
    parse_constraints,
)
from butlers.modules.base import ToolMeta

if TYPE_CHECKING:
    from butlers.modules.approvals.decision_memory import DecisionMemoryWriter
    from butlers.modules.approvals.preparation import CanonicalApprovalPreparer

logger = logging.getLogger(__name__)

_MISSING = object()


def _pop_dossier_value(tool_args: dict[str, Any], private_name: str, public_name: str) -> Any:
    """Remove a dossier argument, accepting either private or public spelling.

    ``_why`` et al. are the advertised gate metadata fields.  The public aliases
    preserve the pre-RFC 0021 gate contract for direct in-process callers.
    Both are always removed before target resolution or tool execution.
    """
    private_value = tool_args.pop(private_name, _MISSING)
    public_value = tool_args.pop(public_name, _MISSING)
    if private_value is _MISSING and public_value is _MISSING:
        return None
    return private_value if private_value is not _MISSING else public_value


def _unexpected_tool_argument_error(
    tool_name: str,
    original_fn: Any,
    tool_args: dict[str, Any],
) -> dict[str, Any] | None:
    """Reject arguments outside the wrapped tool's declared callable contract.

    The approval wrapper accepts ``**kwargs`` so MCP clients can supply gate-only
    dossier metadata. Once those fields are removed, validate the remaining
    names before contact resolution, persistence, or execution. Without this
    boundary, an extra argument reaches the original strict handler and becomes
    an internal ``TypeError`` rather than a repairable tool-input error.
    """
    try:
        parameters = inspect.signature(original_fn).parameters
    except (TypeError, ValueError):
        return None

    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return None

    allowed_fields = sorted(
        name
        for name, parameter in parameters.items()
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    )
    unexpected_fields = sorted(set(tool_args) - set(allowed_fields))
    if not unexpected_fields:
        return None

    field = unexpected_fields[0]
    return {
        "status": "error",
        "error": {
            "code": "unexpected_tool_argument",
            "field": field,
            "message": (
                f"{tool_name} does not accept argument {field!r}; "
                "remove it and retry with the advertised tool fields."
            ),
            "retryable": True,
            "allowed_fields": allowed_fields,
            "unexpected_fields": unexpected_fields,
        },
        "retryable": True,
    }


def _add_dossier_metadata_to_tool_schema(tool_obj: Any) -> None:
    """Expose gate metadata to MCP clients without coupling individual tools to it."""
    parameters = getattr(tool_obj, "parameters", None)
    if not isinstance(parameters, dict):
        return

    updated_parameters = dict(parameters)
    properties = dict(updated_parameters.get("properties", {}))
    properties.update(
        {
            "_why": {
                "type": "string",
                "description": (
                    "Required rationale for approval-gated actions without an owner bypass."
                ),
            },
            "_blast_radius": {
                "type": "string",
                "enum": list(approval_hooks.BLAST_RADIUS_VALUES),
                "description": "Optional scope affected if this action executes.",
            },
            "_reversibility": {
                "type": "string",
                "enum": list(approval_hooks.REVERSIBILITY_VALUES),
                "description": "Optional reversibility classification for this action.",
            },
            "_evidence": {
                "type": "array",
                "description": "Optional typed references supporting the requested action.",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "ref", "note"],
                    "properties": {
                        "type": {"type": "string", "enum": list(approval_hooks.EVIDENCE_TYPES)},
                        "ref": {"type": "string"},
                        "note": {"type": "string"},
                    },
                },
            },
        }
    )
    updated_parameters["properties"] = properties
    tool_obj.parameters = updated_parameters


def _unpinned_safety_critical_args(
    tool_args: dict[str, Any],
    tool_meta: ToolMeta | None,
    matching_rule: dict[str, Any],
) -> list[str]:
    """Return the safety-critical args a standing rule fails to pin.

    A module declares safety-critical arguments via ``Module.tool_metadata()``
    (``ToolMeta.arg_sensitivities``).  A standing rule may only auto-approve a
    gated tool when it *pins* every safety-critical argument present in the
    call — i.e. constrains it to an exact value or pattern rather than ``any``.

    Returns the sorted list of safety-critical argument names that are present
    in *tool_args* but left unpinned (or unconstrained) by *matching_rule*.
    An empty list means the rule pins every safety-critical argument and may
    auto-approve.  On any failure to parse the rule constraints, every present
    safety-critical argument is treated as unpinned (fail-closed).
    """
    return _unpinned_args(tool_args, _critical_args(tool_meta), matching_rule)


def _critical_args(tool_meta: ToolMeta | None) -> frozenset[str]:
    if tool_meta is None:
        return frozenset()
    return frozenset(arg for arg, sensitive in tool_meta.arg_sensitivities.items() if sensitive)


def _unpinned_args(
    tool_args: dict[str, Any], critical: frozenset[str], matching_rule: dict[str, Any]
) -> list[str]:
    if not critical:
        return []

    raw = matching_rule.get("arg_constraints", {}) if isinstance(matching_rule, dict) else {}
    try:
        constraints = parse_constraints(raw) if raw else {}
        if not isinstance(constraints, dict):
            # Valid JSON that is not an object (e.g. "[1,2]", "123", "null").
            # Refuse to auto-approve rather than crash on constraints.get(...).
            raise TypeError(f"constraints must be a dict, got {type(constraints).__name__}")
    except Exception:  # noqa: BLE001 — malformed constraints: refuse to auto-approve
        logger.warning(
            "Gate: failed to parse rule constraints for safety-critical check; "
            "treating all safety-critical args as unpinned",
            exc_info=True,
        )
        return sorted(arg for arg in critical if arg in tool_args)

    unpinned = [
        arg
        for arg in critical
        if arg in tool_args and not constraint_pins_value(constraints.get(arg))
    ]
    return sorted(unpinned)


async def _resolve_registered_tool(mcp: Any, tool_name: str) -> Any | None:
    """Resolve a registered tool by name via FastMCP public API."""
    get_tool = getattr(mcp, "get_tool", None)
    if not callable(get_tool):
        raise RuntimeError("FastMCP instance does not expose required get_tool(name) API")

    try:
        tool_obj = get_tool(tool_name)
        if inspect.isawaitable(tool_obj):
            tool_obj = await tool_obj
    except KeyError:
        return None
    return tool_obj


def match_standing_rule(
    tool_name: str,
    tool_args: dict[str, Any],
    rules: list[Any],
) -> dict[str, Any] | None:
    """Check whether any standing approval rule matches this invocation.

    Uses the shared standing-rule matcher so precedence is deterministic:
    1) higher constraint specificity
    2) bounded scope before unbounded
    3) newer rules before older
    4) lexical rule id tie-breaker

    Parameters
    ----------
    tool_name:
        The name of the tool being invoked.
    tool_args:
        The arguments passed to the tool.
    rules:
        List of rule dicts (from DB fetch), pre-filtered to active rules
        for this tool_name.

    Returns
    -------
    dict | None
        The selected matching rule dict, or None if no rule matches.
    """
    now = datetime.now(UTC)
    normalized_rules: list[dict[str, Any]] = []
    for rule in rules:
        normalized = dict(rule) if not isinstance(rule, dict) else dict(rule)
        normalized.setdefault("description", "")
        normalized.setdefault("created_from", None)
        normalized.setdefault("created_at", now)
        if "arg_constraints" not in normalized:
            normalized["arg_constraints"] = {}
        elif not isinstance(normalized["arg_constraints"], dict):
            logger.warning(
                "Skipping standing approval rule %s for tool %r: "
                "arg_constraints must be a mapping, got %s",
                normalized.get("id", "unknown"),
                tool_name,
                type(normalized["arg_constraints"]).__name__,
            )
            continue
        normalized.setdefault("active", True)
        normalized.setdefault("use_count", 0)
        normalized_rules.append(normalized)
    selected = match_rules_from_list(tool_name, tool_args, normalized_rules)
    if selected is None:
        return None

    selected_id = str(selected.id)
    for rule in normalized_rules:
        if str(rule.get("id")) == selected_id:
            return rule

    logger.warning("Standing rule selected but not found in source rows: %s", selected_id)
    return None


# Tools whose standing-rule approval must also freeze (prepare) the arguments
# under the owner's admitted permission before the approved row exists.
RULE_PREPARED_TOOLS = frozenset({"relationship_assert_fact"})


@dataclass(frozen=True, slots=True)
class RuleAdmission:
    """The standing rule admitted for one call, or why none was."""

    rule: dict[str, Any] | None
    unpinned: tuple[str, ...] = ()


async def admit_standing_rule(
    db: Any,
    tool_name: str,
    tool_args: dict[str, Any],
    critical_args: frozenset[str],
    *,
    eligible: Callable[[dict[str, Any]], bool] | None = None,
) -> RuleAdmission:
    """Select the standing rule that may auto-approve this call, if any.

    The one admission path shared by the approval gate and goal parking:
    match among active rules (optionally pre-filtered by ``eligible``), require
    an admitted owner permission for a relationship fact rule, and refuse a
    rule that leaves a safety-critical argument unpinned. ``db`` is a pool or
    a connection. The caller still claims the rule's use atomically.

    An entity merge is never auto-approved, whatever rule exists: it is approved only
    after its dashboard structural review (REQ-module-approvals-008).
    """
    if is_entity_merge_tool(tool_name):
        return RuleAdmission(None)
    rows = await db.fetch(
        "SELECT * FROM approval_rules WHERE tool_name = $1 AND active = true "
        "ORDER BY created_at DESC, id ASC",
        tool_name,
    )
    if eligible is not None:
        rows = [row for row in rows if eligible(dict(row))]
    matching_rule = match_standing_rule(tool_name, tool_args, rows)
    if matching_rule is None:
        return RuleAdmission(None)
    if tool_name == "relationship_assert_fact":
        from butlers.tools.relationship.fact_authority import admitted_rule_report

        if await admitted_rule_report(db, matching_rule["id"]) is None:
            return RuleAdmission(None)
    # Safety-critical gating: a standing rule may only auto-approve when it
    # pins every safety-critical argument the owning module declared via
    # tool_metadata().  An unpinned safety-critical arg means the rule is
    # too broad to blanket-approve this call, so the call parks (fail-closed;
    # this tightens the gate and never bypasses it).
    unpinned = _unpinned_args(tool_args, critical_args, matching_rule)
    if unpinned:
        logger.info(
            "Gate: standing rule %s leaves safety-critical arg(s) %s unpinned for "
            "tool %r; parking instead of auto-approving",
            matching_rule.get("id"),
            unpinned,
            tool_name,
        )
        return RuleAdmission(None, tuple(unpinned))
    return RuleAdmission(matching_rule)


def _extract_channel_identity(
    tool_args: dict[str, Any],
) -> tuple[str, str] | None:
    """Extract (channel_type, channel_value) from tool_args for contact resolution.

    Inspects tool_args for known channel identifier patterns:

    - ``entity_id`` (UUID string): returned as-is with type ``"entity_id"`` for
      direct lookup (not a channel type, handled separately by callers).
    - ``channel`` + ``recipient``: used by the ``notify`` tool.
    - ``chat_id``: used by ``telegram_send_message`` / ``telegram_reply_to_message``.
    - ``to``: used by ``email_send_message`` / ``email_reply_to_thread``.
    - ``recipient`` (without ``channel``): used by ``whatsapp_send_message``.
    - ``chat_jid``: used by ``whatsapp_reply_to_message``.

    Returns
    -------
    tuple[str, str] | None
        ``(channel_type, channel_value)`` when a recognizable pair is found,
        ``None`` when the tool_args carry no resolvable channel identity.
    """
    # entity_id direct lookup (highest priority — explicit entity reference)
    entity_id = tool_args.get("entity_id")
    if entity_id and isinstance(entity_id, str) and entity_id.strip():
        return ("entity_id", entity_id.strip())

    # notify() tool pattern: channel + recipient
    channel = tool_args.get("channel")
    recipient = tool_args.get("recipient")
    recipient_stripped = recipient.strip() if isinstance(recipient, str) else ""
    if channel and isinstance(channel, str) and recipient_stripped:
        return (channel.lower(), recipient_stripped)

    # telegram_send_message / telegram_reply_to_message: chat_id
    chat_id = tool_args.get("chat_id")
    if chat_id and isinstance(chat_id, str) and chat_id.strip():
        return ("telegram", chat_id.strip())

    # email_send_message / email_reply_to_thread: to
    to = tool_args.get("to")
    if to and isinstance(to, str) and to.strip():
        return ("email", to.strip())

    # whatsapp_send_message: recipient (phone or JID).
    # Only matched when channel is absent to avoid colliding with notify()'s channel+recipient.
    # recipient was already read above for the notify() path; reuse it here.
    if (
        recipient
        and isinstance(recipient, str)
        and recipient.strip()
        and not tool_args.get("channel")
    ):
        return ("whatsapp_jid", recipient.strip())

    # whatsapp_reply_to_message: chat_jid (distinct from telegram's chat_id)
    chat_jid = tool_args.get("chat_jid")
    if chat_jid and isinstance(chat_jid, str) and chat_jid.strip():
        return ("whatsapp_jid", chat_jid.strip())

    return None


async def _resolve_target_contact(
    pool: Any,
    tool_args: dict[str, Any],
) -> ResolvedContact | None:
    """Resolve the target contact for an outbound tool call.

    Uses :func:`_extract_channel_identity` to determine the channel type and
    value, then resolves channel targets through the shared ambiguity-safe
    owner-corroboration helper.

    For ``entity_id`` extractions (explicit entity reference), queries
    ``public.entities`` directly by UUID.

    Parameters
    ----------
    pool:
        asyncpg connection pool.
    tool_args:
        Arguments passed to the gated tool.

    Returns
    -------
    ResolvedContact | None
        Resolved contact, or ``None`` if unresolvable.
    """
    identity = _extract_channel_identity(tool_args)
    if identity is None:
        return None

    channel_type, channel_value = identity

    if channel_type == "entity_id":
        # entity_id dispatch: resolve the entity directly (the caller passes
        # public.entities.id; no public.contacts indirection).
        try:
            row = await pool.fetchrow(
                """
                SELECT e.id               AS entity_id,
                       e.canonical_name   AS name,
                       COALESCE(e.roles, '{}') AS roles
                FROM public.entities e
                WHERE e.id = $1::uuid
                  AND e.metadata ->> 'merged_into' IS NULL
                  AND e.metadata ->> 'deleted_at' IS NULL
                """,
                channel_value,
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "_resolve_target_contact: direct entity_id lookup failed; returning None",
                exc_info=True,
            )
            return None

        if row is None:
            return None

        from uuid import UUID

        raw_roles = row["roles"]
        roles = [str(r) for r in raw_roles] if isinstance(raw_roles, (list, tuple)) else []

        entity_id = row["entity_id"]
        if not isinstance(entity_id, UUID):
            try:
                entity_id = UUID(str(entity_id))
            except (ValueError, AttributeError):
                return None

        return ResolvedContact(
            name=row["name"] or None,
            roles=roles,
            entity_id=entity_id,
        )

    # Channel-based lookup shares one owner-corroboration policy with both
    # outbound recipient guards.
    return await resolve_channel_contact_with_owner_corroboration(pool, channel_type, channel_value)


async def resolve_action_target_contact(
    pool: Any,
    tool_args: dict[str, Any],
) -> ResolvedContact | None:
    """Resolve an action target using the gate's full normal/owner fallback.

    Non-relationship butlers may not read ``relationship.entity_facts`` under
    schema isolation, so owner-directed sends use the narrow SECURITY DEFINER
    fallback. Readable roles also require that lookup to corroborate an
    owner-looking channel result because it evaluates all normalized candidates
    together and rejects cross-entity ambiguity. Terminal decision-memory
    writeback reuses this helper so a previously resolved owner remains
    entity-linked in the tally fact.
    """
    return await _resolve_target_contact(pool, tool_args)


async def apply_approval_gates(
    mcp: Any,
    approval_config: ApprovalConfig | None,
    pool: Any,
    butler_name: str | None = None,
    tool_metadata: dict[str, ToolMeta] | None = None,
    decision_memory_writer: DecisionMemoryWriter | None = None,
    approval_push_runtime: ApprovalPushRuntime | None = None,
    canonical_preparers: dict[str, CanonicalApprovalPreparer] | None = None,
) -> dict[str, Any]:
    """Wrap gated tools on the FastMCP server with approval interception.

    Should be called after all module tools have been registered. Inspects
    the set of registered tools and wraps any whose name appears in the
    ``gated_tools`` config.

    Parameters
    ----------
    mcp:
        The FastMCP server instance (or ``_SpanWrappingMCP`` proxy).
    approval_config:
        The parsed approval configuration, or None if approvals are not
        configured.
    pool:
        The asyncpg connection pool for the butler's database.
    butler_name:
        The name of the butler that owns this gate (used for WS event
        attribution).  Pass ``None`` when the name is unavailable.
    tool_metadata:
        Combined ``{tool_name: ToolMeta}`` map aggregated from every active
        module's ``tool_metadata()``.  Lets the gate consult module-declared
        safety-critical arguments so a standing rule may only auto-approve when
        it pins those arguments.  Pass ``None`` to rely on heuristics alone.
    decision_memory_writer:
        Optional owning-memory writer passed to auto-approved executions after
        their terminal execution outcome has been committed.
    approval_push_runtime:
        Compatibility-only daemon input retained while producers migrate
        together. Atomic storage admission ignores it; the recovery worker owns
        approval-request delivery.

    Returns
    -------
    dict[str, Callable]
        Mapping of tool_name -> original tool handler for gated tools.
        These originals can be used for direct invocation after approval.
    """
    if approval_config is None or not approval_config.enabled:
        return {}

    gated_tools = approval_config.gated_tools
    if not gated_tools:
        return {}

    metadata = tool_metadata or {}
    originals: dict[str, Any] = {}

    for tool_name, _tool_config in gated_tools.items():
        tool_obj = await _resolve_registered_tool(mcp, tool_name)
        if tool_obj is None:
            logger.warning(
                "Gated tool %r not found in registered tools; skipping gate wrapping",
                tool_name,
            )
            continue

        original_fn = tool_obj.fn
        originals[tool_name] = original_fn

        # Compute effective expiry for this tool
        effective_expiry_hours = approval_config.get_effective_expiry(tool_name)
        effective_risk_tier = approval_config.get_effective_risk_tier(tool_name)

        # Create the wrapper
        wrapper = _make_gate_wrapper(
            tool_name=tool_name,
            original_fn=original_fn,
            pool=pool,
            expiry_hours=effective_expiry_hours,
            risk_tier=effective_risk_tier,
            rule_precedence=approval_config.rule_precedence,
            butler_name=butler_name,
            tool_meta=metadata.get(tool_name),
            decision_memory_writer=decision_memory_writer,
            approval_push_runtime=approval_push_runtime,
            canonical_preparer=(canonical_preparers or {}).get(tool_name),
        )

        # Replace the tool's handler on the MCP server
        tool_obj.fn = wrapper
        _add_dossier_metadata_to_tool_schema(tool_obj)

    return originals


#: The marker a domain gate leaves in ``execution_result`` while it runs an approved goal effect.
#: A non-null result already keeps the action out of legacy dispatch recovery and Stop's
#: abandonment, and makes a second assertion for the same ref find nothing to claim; the
#: broker's write-back replaces it with the settled outcome (``goal_park.record_goal_outcome``).
GOAL_CLAIM_RESULT = {"status": "claimed", "source": "domain_gate"}
GOAL_CLAIM_PREDICATE = (
    "(execution_result IS NULL OR execution_result @> "
    '\'{"status": "claimed", "source": "domain_gate"}\'::jsonb)'
)

#: The ``ToolError`` text when a verified approval cannot be claimed; never says which check failed.
GOAL_APPROVAL_REFUSED = "approval_unavailable"


async def _claim_goal_approval(pool: Any, lineage: VerifiedLineage, tool_name: str) -> bool:
    """Claim the approved action named by a verified ``approval_ref``, once.

    The lineage proves the broker approved exactly the raw wire arguments of this call
    (``lineage.args_digest``). The action row proves the approval was this domain's, for
    this goal and tool, with the same arguments, and is not settled or claimed. The stored
    arguments must digest to the call's digest before anything is claimed, so a mismatch
    claims nothing; the claim itself is one conditional UPDATE, so of two
    racing assertions exactly one gets the row.
    """
    try:
        action_id = uuid.UUID(str(lineage.approval_ref))
    except ValueError:
        return False
    row = await pool.fetchrow(
        "SELECT tool_args FROM pending_actions WHERE id = $1 AND goal_id = $2 AND tool_name = $3 "
        "AND status = 'approved' AND execution_result IS NULL",
        action_id,
        lineage.goal_id,
        tool_name,
    )
    if row is None:
        return False
    stored = row["tool_args"]
    try:
        if isinstance(stored, str):
            stored = json.loads(stored)
        if not hmac.compare_digest(arguments_digest(stored), lineage.args_digest):
            return False
    except (TypeError, ValueError):
        return False
    claimed = await pool.fetchrow(
        "UPDATE pending_actions SET execution_result = $1 "
        "WHERE id = $2 AND goal_id = $3 AND tool_name = $4 "
        "AND status = 'approved' AND execution_result IS NULL RETURNING id",
        GOAL_CLAIM_RESULT,
        action_id,
        lineage.goal_id,
        tool_name,
    )
    return claimed is not None


def _make_gate_wrapper(
    tool_name: str,
    original_fn: Any,
    pool: Any,
    expiry_hours: int,
    risk_tier: ApprovalRiskTier,
    rule_precedence: tuple[str, ...],
    butler_name: str | None = None,
    tool_meta: ToolMeta | None = None,
    decision_memory_writer: DecisionMemoryWriter | None = None,
    approval_push_runtime: ApprovalPushRuntime | None = None,
    canonical_preparer: CanonicalApprovalPreparer | None = None,
) -> Any:
    """Create an async wrapper function that intercepts gated tool calls.

    The wrapper implements role-based gating:

    1. Resolves the target contact from tool_args using channel identity
       extraction and ``resolve_contact_by_channel()``.
    2. An outbound owner target auto-approves for an entity-id target or any
       active, uniquely verified owner channel association. A Relationship
       fact subject never supplies this outbound bypass.
    3. If the target has no owner bypass: check standing rules; auto-approve if
       a rule matches, otherwise pend.
    4. If the target is unresolvable: require approval (conservative default).

    Safety-critical arguments declared by the owning module via
    ``tool_metadata()`` (``tool_meta``) tighten step 3: a standing rule may
    only auto-approve when it *pins* every safety-critical argument present in
    the call (exact value or pattern, not ``any``).  An otherwise-matching rule
    that leaves a safety-critical argument unpinned falls through to parking.
    This complements the existing heuristics and never bypasses the gate.
    """

    async def _emit_created(action_id: uuid.UUID, status: str) -> None:
        """Publish a 'created' approval event onto the multiplexed fleet event
        bus via Postgres LISTEN/NOTIFY (RFC 0022, bu-01r64.1); silently
        ignored if the bus is unavailable.
        """
        try:
            from butlers.fleet_events import publish_fleet_event

            await publish_fleet_event(
                pool,
                "approval",
                {
                    "kind": "created",
                    "approval_id": str(action_id),
                    "butler": butler_name,
                    "tool_name": tool_name,
                    "status": status,
                },
            )
        except Exception:  # noqa: BLE001
            logger.debug("gate: publish_fleet_event('approval') failed; ignoring", exc_info=True)

    async def gate_wrapper(**kwargs: Any) -> dict[str, Any]:
        tool_args = dict(kwargs)
        # A broker-forwarded approved effect (RFC 0038 D7): the verified
        # approval_ref covering this call is the approval, so it runs once
        # instead of parking again. The middleware matched the digest against
        # the raw wire arguments; that match is carried, not re-derived from
        # the coerced keyword arguments.
        goal_approval = approving_lineage(tool_name, tool_args)

        # Dossier metadata is always gate-only and is never forwarded to target
        # resolution, standing-rule matching, persistence as tool args, or the
        # underlying tool. Validation happens after target resolution: only a
        # target eligible for owner auto-approval is exempt from the required
        # decision dossier.
        raw_why = _pop_dossier_value(tool_args, "_why", "why")
        raw_evidence = _pop_dossier_value(tool_args, "_evidence", "evidence")
        raw_blast_radius = _pop_dossier_value(tool_args, "_blast_radius", "blast_radius")
        raw_reversibility = _pop_dossier_value(tool_args, "_reversibility", "reversibility")

        argument_error = _unexpected_tool_argument_error(tool_name, original_fn, tool_args)
        if argument_error is not None:
            return argument_error
        if goal_approval is not None:
            # Never parks again. A refusal is raised, so the broker sees an error result
            # (the effect is recorded failed, never committed) rather than a success.
            if canonical_preparer is not None:
                # The approved branch skips the module's canonical preparation, whose
                # frozen command the stored arguments are not; such a tool is never
                # run on a goal approval, only parked through the preparer.
                raise ToolError(GOAL_APPROVAL_REFUSED)
            if not await _claim_goal_approval(pool, goal_approval, tool_name):
                raise ToolError(GOAL_APPROVAL_REFUSED)
            return await original_fn(**tool_args)

        action_id = uuid.uuid4()
        now = datetime.now(UTC)
        expires_at = now + timedelta(hours=expiry_hours)

        # Module-owned command preparation is deliberately before recipient/rule
        # resolution. Self response has no outbound-owner or standing-rule bypass.
        if canonical_preparer is not None:
            unexpected = set(tool_args) - canonical_preparer.public_arguments
            if unexpected:
                return {"error": "response_public_arguments_invalid"}
            dossier = approval_hooks.validate_non_owner_dossier(
                raw_why=raw_why,
                raw_evidence=raw_evidence,
                raw_blast_radius=raw_blast_radius,
                raw_reversibility=raw_reversibility,
            )
            if isinstance(dossier, dict):
                return dossier
            result = await canonical_preparer.prepare_and_park(
                tool_args=tool_args, requested_at=now, expires_at=expires_at, dossier=dossier
            )
            if result.get("status") == "pending_approval":
                await _emit_created(uuid.UUID(result["action_id"]), ActionStatus.PENDING.value)
            return result

        # Sanitize tool_args into a fully JSON-safe dict (UUID/datetime -> str)
        # via a json.dumps/loads round-trip, mirroring audit.append()'s pattern
        # (api/routers/audit.py). Bind the resulting DICT directly at every
        # ``pending_actions`` INSERT below (no json.dumps, no ::jsonb cast):
        # every asyncpg pool in this codebase registers register_jsonb_codec()
        # (src/butlers/db.py), whose encoder expects a Python object and calls
        # json.dumps() on it itself. Passing an ALREADY-serialized JSON string
        # (the previous approach here) makes that encoder fire a SECOND time,
        # double-encoding tool_args into a jsonb-typed STRING instead of an
        # OBJECT (bu-qvnce.6, bu-cymc4; see tests/relationship/test_jsonb_codec.py).
        # Validated dossier evidence is JSON-safe and bound directly after the
        # no-owner-bypass boundary check below.
        safe_tool_args = json.loads(json.dumps(tool_args, default=str))

        # Build the display summary from the same JSON-safe representation so
        # non-native arguments cannot crash the gate before the action is stored.
        agent_summary = f"Tool '{tool_name}' called with args: {json.dumps(safe_tool_args)}"

        # --- Role-based target resolution ---
        if tool_name == "relationship_assert_fact":
            # A fact subject is the canonical entity target, not an outbound
            # recipient. Resolution permits an admitted standing rule; owner
            # subject alone must never supply the outbound owner bypass.
            resolved_contact = await resolve_action_target_contact(
                pool, {"entity_id": str(tool_args.get("subject", ""))}
            )
        else:
            resolved_contact = await resolve_action_target_contact(pool, tool_args)

        if (
            tool_name != "relationship_assert_fact"
            and resolved_contact is not None
            and "owner" in resolved_contact.roles
        ):
            # Owner-directed outbound: auto-approve without any standing rule.
            # Every channel uses the same unique active owner-association rule.
            dossier_or_error = approval_hooks.validate_owner_dossier(
                raw_why=raw_why,
                raw_evidence=raw_evidence,
                raw_blast_radius=raw_blast_radius,
                raw_reversibility=raw_reversibility,
            )
            if isinstance(dossier_or_error, dict):
                logger.info(
                    "Rejected owner call with malformed optional decision dossier "
                    "(tool=%r, action=%s, field=%s)",
                    tool_name,
                    action_id,
                    dossier_or_error["error"]["field"],
                )
                return dossier_or_error
            dossier = dossier_or_error
            await pool.execute(
                "INSERT INTO pending_actions "
                "(id, tool_name, tool_args, agent_summary, session_id, status, "
                "requested_at, expires_at, decided_by, why, evidence, blast_radius, reversibility) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)",
                action_id,
                tool_name,
                safe_tool_args,
                agent_summary,
                None,  # session_id
                ActionStatus.APPROVED.value,
                now,
                expires_at,
                "role:owner",
                dossier.why,
                dossier.evidence,
                dossier.blast_radius,
                dossier.reversibility,
            )
            await _emit_created(action_id, ActionStatus.APPROVED.value)
            await record_approval_event(
                pool,
                ApprovalEventType.ACTION_QUEUED,
                actor="system:approval_gate",
                action_id=action_id,
                reason="gated invocation intercepted",
                metadata={"tool_name": tool_name, "path": "owner_auto_approve"},
                occurred_at=now,
            )
            await record_approval_event(
                pool,
                ApprovalEventType.ACTION_AUTO_APPROVED,
                actor="role:owner",
                action_id=action_id,
                rule_id=None,
                reason="target contact has owner role",
                metadata={
                    "tool_name": tool_name,
                    "entity_id": str(resolved_contact.entity_id),
                },
                occurred_at=now,
            )

            exec_result = await execute_approved_action(
                pool=pool,
                action_id=action_id,
                tool_name=tool_name,
                tool_args=tool_args,
                tool_fn=original_fn,
                approval_rule_id=None,
                decision_memory_writer=decision_memory_writer,
            )

            logger.info(
                "Owner-targeted auto-approve: tool %r (action=%s, entity=%s, risk_tier=%s)",
                tool_name,
                action_id,
                resolved_contact.entity_id,
                risk_tier.value,
            )

            if exec_result.success:
                return exec_result.result or {}
            return {"error": exec_result.error}

        # A non-owner or unresolvable call needs an honest decision dossier
        # before rule matching or parking. Returning here is intentionally
        # before every database write, so a session can repair the request and
        # retry rather than leave an unreviewable action pending.
        dossier_or_error = approval_hooks.validate_non_owner_dossier(
            raw_why=raw_why,
            raw_evidence=raw_evidence,
            raw_blast_radius=raw_blast_radius,
            raw_reversibility=raw_reversibility,
        )
        if isinstance(dossier_or_error, dict):
            logger.info(
                "Rejected gated call without owner bypass or valid decision dossier "
                "(tool=%r, action=%s, field=%s)",
                tool_name,
                action_id,
                dossier_or_error["error"]["field"],
            )
            return dossier_or_error
        dossier = dossier_or_error

        # No owner bypass: check standing rules.
        admission = await admit_standing_rule(pool, tool_name, tool_args, _critical_args(tool_meta))
        matching_rule = admission.rule
        unpinned_critical = list(admission.unpinned)

        rule_claimed = False
        rule_exhausted = False
        if matching_rule is not None and resolved_contact is not None:
            # Target with a matching standing rule: claim one use atomically with the
            # approved-action insert, so racing calls cannot exceed max_uses.
            rule_id = matching_rule["id"]

            if tool_name in RULE_PREPARED_TOOLS:
                from butlers.tools.relationship.fact_authority import prepare_rule_assertion

                tool_args = await prepare_rule_assertion(pool, action_id, tool_args, rule_id)
                safe_tool_args = json.loads(json.dumps(tool_args, default=str))

            # One statement: the conditional use_count claim and the approved-action
            # insert commit together or not at all (no row claimed -> nothing inserted).
            claimed_row = await pool.fetchrow(
                "WITH claimed AS (" + claim_rule_use_sql(rule_param=9, now_param=7) + ") "
                "INSERT INTO pending_actions "
                "(id, tool_name, tool_args, agent_summary, session_id, status, "
                "requested_at, expires_at, approval_rule_id, decided_by, why, evidence, "
                "blast_radius, reversibility) "
                "SELECT $1::uuid, $2::text, $3::jsonb, $4::text, $5::uuid, $6::text, "
                "$7::timestamptz, $8::timestamptz, claimed.id, $10::text, $11::text, "
                "$12::jsonb, $13::text, $14::text FROM claimed RETURNING id",
                action_id,
                tool_name,
                safe_tool_args,
                agent_summary,
                None,  # session_id
                ActionStatus.APPROVED.value,
                now,
                expires_at,
                rule_id,
                f"rule:{rule_id}",
                dossier.why,
                dossier.evidence,
                dossier.blast_radius,
                dossier.reversibility,
            )
            rule_claimed = claimed_row is not None
            if not rule_claimed:
                rule_exhausted = True
                if tool_name in RULE_PREPARED_TOOLS:
                    from butlers.tools.relationship.fact_authority import release_rule_assertion

                    # Park the already-prepared args, but not the standing-rule decision.
                    await release_rule_assertion(pool, action_id)
                logger.info(
                    "Gate: standing rule %s is exhausted or expired for tool %r; parking",
                    rule_id,
                    tool_name,
                )

        if rule_claimed:
            await _emit_created(action_id, ActionStatus.APPROVED.value)
            await record_approval_event(
                pool,
                ApprovalEventType.ACTION_QUEUED,
                actor="system:approval_gate",
                action_id=action_id,
                reason="gated invocation intercepted",
                metadata={"tool_name": tool_name, "path": "auto_approve"},
                occurred_at=now,
            )
            await record_approval_event(
                pool,
                ApprovalEventType.ACTION_AUTO_APPROVED,
                actor=f"rule:{rule_id}",
                action_id=action_id,
                rule_id=rule_id,
                reason="standing rule matched",
                metadata={"tool_name": tool_name},
                occurred_at=now,
            )

            exec_result = await execute_approved_action(
                pool=pool,
                action_id=action_id,
                tool_name=tool_name,
                tool_args=tool_args,
                tool_fn=original_fn,
                approval_rule_id=rule_id,
                decision_memory_writer=decision_memory_writer,
            )

            logger.info(
                "Auto-approved gated tool %r (action=%s, rule=%s, risk_tier=%s)",
                tool_name,
                action_id,
                rule_id,
                risk_tier.value,
            )

            if exec_result.success:
                return exec_result.result or {}
            if (
                tool_name == "relationship_assert_fact"
                and (exec_result.result or {}).get("outcome") == "unknown"
            ):
                return {
                    "error": exec_result.error,
                    "action_id": str(action_id),
                    **exec_result.result,
                }
            return {"error": exec_result.error}

        # No rule matched (or unresolvable target, or a matching rule that left a
        # safety-critical arg unpinned) — park the action
        pend_reason: str
        if unpinned_critical:
            pend_reason = "safety-critical arg not pinned by standing rule: " + ", ".join(
                unpinned_critical
            )
        elif rule_exhausted:
            pend_reason = "standing rule exhausted"
        elif resolved_contact is None:
            pend_reason = "unresolvable target"
        else:
            pend_reason = "no matching standing rule"

        # park_pending_action is the single PENDING-admission transaction: the
        # action, stable intent, quiet-hours schedule, and direct/digest/
        # collapsed presentation commit together without provider delivery.
        await park_pending_action(
            pool,
            action_id=action_id,
            tool_name=tool_name,
            tool_args=safe_tool_args,
            agent_summary=agent_summary,
            requested_at=now,
            expires_at=expires_at,
            session_id=None,
            why=dossier.why,
            evidence=dossier.evidence,
            blast_radius=dossier.blast_radius,
            reversibility=dossier.reversibility,
            origin_butler=butler_name,
            approval_push_runtime=approval_push_runtime,
        )
        await _emit_created(action_id, ActionStatus.PENDING.value)
        await record_approval_event(
            pool,
            ApprovalEventType.ACTION_QUEUED,
            actor="system:approval_gate",
            action_id=action_id,
            reason="gated invocation intercepted",
            metadata={"tool_name": tool_name, "path": "pending", "reason": pend_reason},
            occurred_at=now,
        )

        logger.info(
            "Parked gated tool %r for approval (action=%s, risk_tier=%s, reason=%s)",
            tool_name,
            action_id,
            risk_tier.value,
            pend_reason,
        )

        return {
            "status": "pending_approval",
            "action_id": str(action_id),
            "message": f"Action queued for approval: {agent_summary}",
            "risk_tier": risk_tier.value,
            "rule_precedence": list(rule_precedence),
        }

    # Preserve the original function's name for introspection
    gate_wrapper.__name__ = original_fn.__name__
    gate_wrapper.__qualname__ = original_fn.__qualname__

    return gate_wrapper
