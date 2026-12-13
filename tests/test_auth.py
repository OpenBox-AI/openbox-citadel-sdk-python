"""Credential rejection. The one API failure that must not degrade to allow.

A rejected credential is one kind of Core refusal, and a refusal always blocks:
`on_api_error` does not apply and `fail_hard_on_auth_error` no longer downgrades
it. The end-to-end cases, over the real client, are in `test_refusals.py`.
"""

from __future__ import annotations

import pytest

from openbox_citadel.client import OpenBoxAuthError
from openbox_citadel.verdict import GovernanceRefusedError
from tests.conftest import Ctx, Decl
from tests.doubles import Denied, FakeClient


async def _tool(args, ctx):
    return "ok"


class AuthFailingClient(FakeClient):
    """Rejects the credential the way the real client now does on a revoked
    key: unconditionally, whatever the middleware's options say."""

    async def evaluate(self, event):
        self.events.append(event)
        raise GovernanceRefusedError(
            "OpenBox Core refused the request (HTTP 401, AUTH_REJECTED): "
            "invalid token or agent identity",
            status_code=401,
            refusal_reason="AUTH_REJECTED",
        )


async def test_auth_error_fails_hard_even_under_fail_open(mw) -> None:
    """`fail_open` covers OpenBox being *unreachable*. A 401 is a different fact:
    the key is wrong and will stay wrong, so treating it as transient silently
    downgrades every agent to ungoverned."""
    mw._client = AuthFailingClient()
    mw._config.on_api_error = "fail_open"

    with pytest.raises(Denied) as info:
        await mw.before_turn(goal="g")
    assert isinstance(info.value.__cause__, GovernanceRefusedError)


async def test_default_is_hard_fail() -> None:
    from openbox_citadel.config import GovernanceConfig

    assert GovernanceConfig().fail_hard_on_auth_error is True


async def test_refusal_reaches_the_host_as_its_deny_exc(mw) -> None:
    """A refusal is a block, so the host gets its own `ToolAccessDenied` and no
    OpenBox type enters an `engine/` signature."""
    mw._client = AuthFailingClient()
    ran = []

    async def tool(args, ctx):
        ran.append(args)
        return "ok"

    with pytest.raises(Denied) as info:
        await mw.govern(Decl("Apollo"), tool)({}, Ctx())
    assert ran == []
    assert "AUTH_REJECTED" in str(info.value)


async def test_without_deny_exc_the_refusal_is_raised_as_is(mw) -> None:
    mw._client = AuthFailingClient()
    mw._options.deny_exc = None
    with pytest.raises(GovernanceRefusedError) as info:
        await mw.govern(Decl("Apollo"), _tool)({}, Ctx())
    assert info.value.refusal_reason == "AUTH_REJECTED"


def test_old_name_still_catches_a_refusal() -> None:
    """Existing `except OpenBoxAuthError` clauses keep working."""
    assert OpenBoxAuthError is GovernanceRefusedError
