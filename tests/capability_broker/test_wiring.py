"""The goal runtime's broker and parking share one invite key, or both fail closed."""

from __future__ import annotations

import pytest

from butlers.capability_broker.wiring import build_goal_broker
from butlers.core.invite_ref import INVITE_REF_KEY_NAME

pytestmark = pytest.mark.unit


class _Store:
    def __init__(self, value=None, *, fail=False):
        self.value, self.fail, self.asked = value, fail, []

    async def resolve(self, name, env_fallback=True):
        self.asked.append((name, env_fallback))
        if self.fail:
            raise RuntimeError("store down")
        return self.value


async def _build(store):
    return await build_goal_broker(
        object(), object(), object(), domain_pools={"calendar": object()}, credential_store=store
    )


async def test_one_resolved_key_reaches_both_the_broker_and_the_parking():
    store = _Store("synthetic-key")
    broker = await _build(store)

    assert broker.invite_key is not None
    assert broker.domains._invite_key is broker.invite_key
    assert store.asked == [(INVITE_REF_KEY_NAME, False)]


@pytest.mark.parametrize("store", [_Store(None), _Store("  "), _Store(fail=True), None])
async def test_no_key_leaves_both_without_one(store):
    broker = await _build(store)

    assert broker.invite_key is None
    assert broker.domains._invite_key is None
