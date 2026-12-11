"""Shared content-blind digest, refusal error, and catalog view types."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class EvidenceRefused(ValueError):
    """A fixed, content-blind refusal reason, safe to persist."""


@dataclass(frozen=True)
class Capability:
    id: str
    owner_domain: str
    effect_class: Literal["read", "record", "communicate", "transact", "actuate", "administer"]
    owner_authority: bool = False
    owner_default: bool = False
    presentable: bool = True
    resource_pair: tuple[str, str] | None = None

    def __post_init__(self):
        if (
            not self.id
            or any(c in self.id for c in "*?[]")
            or not self.owner_domain
            or self.effect_class
            not in {"read", "record", "communicate", "transact", "actuate", "administer"}
            or any(
                type(v) is not bool
                for v in (self.owner_authority, self.owner_default, self.presentable)
            )
        ):
            raise EvidenceRefused("catalog_unavailable")


@dataclass(frozen=True)
class CatalogView:
    """Pinned immutable projection of the verified fleet publication."""

    digest: str
    capabilities: tuple[Capability, ...]

    def __post_init__(self):
        if (
            not self.digest
            or type(self.capabilities) is not tuple
            or len({c.id for c in self.capabilities}) != len(self.capabilities)
        ):
            raise EvidenceRefused("catalog_unavailable")
