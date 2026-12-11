"""Single-hop direct ingress dispatcher for Super-Butler mode.

Eliminates the legacy multi-daemon Switchboard classification LLM turn +
HTTP ``route.execute`` hop: incoming messages accepted by ``ingest`` are
enriched with deterministic, zero-LLM domain plugin hints and dispatched
directly to the single Super-Butler spawner in-process.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from butlers.plugins.registry import PluginRegistry

logger = logging.getLogger(__name__)

# Built-in fallback keywords used when a plugin manifest omits explicit keywords.
_DEFAULT_DOMAIN_KEYWORDS: dict[str, tuple[str, ...]] = {
    "finance": (
        "bank",
        "bill",
        "budget",
        "charge",
        "credit",
        "debit",
        "expense",
        "invoice",
        "net worth",
        "paid",
        "payment",
        "receipt",
        "refund",
        "salary",
        "spend",
        "spending",
        "subscription",
        "tax",
        "transaction",
    ),
    "health": (
        "allergy",
        "appointment",
        "blood pressure",
        "calorie",
        "clinic",
        "doctor",
        "dose",
        "exercise",
        "gym",
        "headache",
        "heart rate",
        "meal",
        "medication",
        "medicine",
        "pill",
        "prescription",
        "sleep",
        "symptom",
        "weight",
        "workout",
    ),
    "travel": (
        "airline",
        "airport",
        "boarding",
        "booking",
        "check-in",
        "flight",
        "hotel",
        "itinerary",
        "layover",
        "luggage",
        "passport",
        "pnr",
        "trip",
        "visa",
    ),
    "relationship": (
        "anniversary",
        "birthday",
        "catch up",
        "check-in",
        "contact",
        "dinner with",
        "family",
        "friend",
        "gift",
        "loan",
        "lunch with",
        "meet",
        "owe",
        "reminder",
    ),
    "home": (
        "ac",
        "aircon",
        "alarm",
        "climate",
        "door",
        "fan",
        "home assistant",
        "lamp",
        "light",
        "lights",
        "lock",
        "sensor",
        "switch",
        "temperature",
        "thermostat",
    ),
    "education": (
        "course",
        "curriculum",
        "exam",
        "flashcard",
        "learn",
        "lesson",
        "mind map",
        "quiz",
        "study",
        "topic",
        "tutorial",
    ),
    "lifestyle": (
        "album",
        "book",
        "game",
        "movie",
        "music",
        "playlist",
        "podcast",
        "restaurant",
        "show",
        "song",
        "spotify",
        "steam",
        "watch",
    ),
    "chronicler": (
        "chronicle",
        "daily summary",
        "day close",
        "how did i spend my day",
        "timeline",
        "what did i do",
        "yesterday",
    ),
}

_WORD_SPLIT_RE = re.compile(r"\s+")


def infer_domain_hints(
    text: str,
    registry: PluginRegistry,
    *,
    source_channel: str | None = None,
    max_hints: int = 3,
) -> list[str]:
    """Deterministically infer the most relevant loaded domain plugin(s) for *text*.

    Zero LLM cost: matches multi-word and single-word keywords declared in
    ``plugin.toml`` (falling back to built-in domain keywords).
    """
    normalized = _WORD_SPLIT_RE.sub(" ", (text or "").lower()).strip()
    scores: dict[str, int] = {}

    for name in registry.plugin_names:
        entry = registry.get(name)
        if entry is None or not entry.active:
            continue
        keywords = entry.plugin.config.keywords or _DEFAULT_DOMAIN_KEYWORDS.get(name, ())
        hits = 0
        for kw in keywords:
            if " " in kw:
                if kw in normalized:
                    hits += 2
            else:
                if re.search(rf"\b{re.escape(kw)}\b", normalized):
                    hits += 1
        if hits > 0:
            scores[name] = hits

    # Channel-level hints for structured connectors.
    channel = (source_channel or "").lower()
    if channel == "spotify" and registry.get("lifestyle"):
        scores["lifestyle"] = scores.get("lifestyle", 0) + 2
    elif channel == "steam" and registry.get("lifestyle"):
        scores["lifestyle"] = scores.get("lifestyle", 0) + 2
    elif channel in {"owntracks", "activitywatch"} and registry.get("chronicler"):
        scores["chronicler"] = scores.get("chronicler", 0) + 2
    elif channel == "google_health" and registry.get("health"):
        scores["health"] = scores.get("health", 0) + 2

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return [name for name, _ in ranked[:max_hints]]


@dataclass(frozen=True)
class DirectIngressResult:
    """Result returned by :class:`DirectIngressDispatcher.dispatch`."""

    handled: bool
    hinted_plugins: tuple[str, ...]
    session_result: Any = None


class DirectIngressDispatcher:
    """Dispatches ingested messages directly into the single Super-Butler spawner."""

    def __init__(
        self,
        registry: PluginRegistry,
        trigger_fn: Callable[..., Awaitable[Any]],
    ) -> None:
        self._registry = registry
        self._trigger_fn = trigger_fn

    def build_prompt(
        self,
        message_text: str,
        *,
        source_channel: str | None = None,
        sender_identity: str | None = None,
        context_prefix: str | None = None,
    ) -> tuple[str, list[str]]:
        """Build a concise Super-Butler prompt annotated with matched domain plugins."""
        hints = infer_domain_hints(
            message_text,
            self._registry,
            source_channel=source_channel,
        )
        header_lines: list[str] = []
        if source_channel or sender_identity:
            src_parts = [p for p in (source_channel, sender_identity) if p]
            header_lines.append(f"[Source: {' / '.join(src_parts)}]")
        if hints:
            header_lines.append(
                f"[Suggested Domain Plugins: {', '.join(hints)} "
                f"— call plugin_describe(plugin) or plugin_list() for other domains]"
            )
        else:
            header_lines.append(
                "[Domain Plugins available via plugin_list() / plugin_describe(plugin)]"
            )
        if context_prefix:
            header_lines.append(context_prefix.strip())

        prompt = "\n".join(header_lines) + "\n\n" + message_text
        return prompt, hints

    async def dispatch(
        self,
        message_text: str,
        *,
        source_channel: str | None = None,
        sender_identity: str | None = None,
        context_prefix: str | None = None,
        request_id: str | None = None,
        trigger_source: str = "external",
        **trigger_kwargs: Any,
    ) -> DirectIngressResult:
        """Dispatch an incoming message directly to the Super-Butler spawner."""
        prompt, hints = self.build_prompt(
            message_text,
            source_channel=source_channel,
            sender_identity=sender_identity,
            context_prefix=context_prefix,
        )
        result = await self._trigger_fn(
            prompt=prompt,
            trigger_source=trigger_source,
            request_id=request_id,
            **trigger_kwargs,
        )
        return DirectIngressResult(
            handled=True,
            hinted_plugins=tuple(hints),
            session_result=result,
        )
