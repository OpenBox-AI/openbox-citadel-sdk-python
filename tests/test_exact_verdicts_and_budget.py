"""Exact verdicts end to end, and retries inside governance_timeout.

middleware -> real GovernanceClient -> real openbox_core EvaluationClient ->
httpx.MockTransport (only the wire is faked).

- An approval poll acts only on the base SDK's exact decision: anything that is
  not exactly a decision ("rejected", " block", "Allow") keeps polling and never
  runs the tool, and `action` wins over `verdict`.
- The evaluate verdict is the base SDK's parse: a legacy body with only
  `action` is enforced, and `arm` never outranks `verdict`.
- Outage retries are budgeted on governance_timeout, not on the 60 s read floor.
"""


from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

from openbox_citadel.activity_registry import reset_registry
from openbox_citadel.client import GovernanceClient
from openbox_citadel.config import GovernanceConfig, HITLConfig
from openbox_citadel.event_sequence import reset_sequencers
from openbox_citadel.middleware import OpenBoxCitadelMiddleware, OpenBoxCitadelMiddlewareOptions

CORE = "http://localhost:8086"


class Denied(Exception):
    pass


class Backing:
    kind = "http"
    method = "POST"
    url = "https://api.test/x"


class Decl:
    def __init__(self, name: str) -> None:
        self.name = name
        self.backing = Backing()


class Ctx:
    agent_id = "agent-7"
    source = "config"
    tenant = "t"
    user_id = "u1"
    location_id = None


@pytest.fixture(autouse=True)
def _clean_state():
    reset_sequencers()
    reset_registry()
    yield
    reset_sequencers()
    reset_registry()


class ScriptedCore:
    def __init__(self, evaluate: Any, approvals: list[Any] | None = None) -> None:
        self.evaluate = evaluate
        self.approvals = list(approvals or [])
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/approval"):
            body = self.approvals.pop(0) if len(self.approvals) > 1 else self.approvals[0]
            return httpx.Response(200, json=body)
        status, body = self.evaluate
        return httpx.Response(status, json=body)


def _mw(core, *, timeout: float = 30.0) -> OpenBoxCitadelMiddleware:
    mw = OpenBoxCitadelMiddleware(
        OpenBoxCitadelMiddlewareOptions(
            api_url=CORE,
            api_key="obx_test_key",
            deny_exc=Denied,
            governance_timeout=timeout,
            approval_max_wait_seconds=5.0,
            config=GovernanceConfig(hitl=HITLConfig(poll_interval_ms=1)),
            instrument_http=False,
        )
    )
    mw._client = GovernanceClient(  # type: ignore[assignment]
        api_url=CORE, api_key="obx_test_key", timeout=timeout,
        transport=httpx.MockTransport(core),
    )
    return mw


class Tool:
    def __init__(self) -> None:
        self.runs = 0

    async def __call__(self, args: Any, ctx: Any) -> str:
        self.runs += 1
        return "done"


# ── Rule 4: an approval decision must match exactly; anything else is PENDING ──

NON_EXACT_DECISIONS = [
    pytest.param({"action": "rejected"}, id="unknown-rejected"),
    pytest.param({"action": "denied"}, id="unknown-denied"),
    pytest.param({"action": " block"}, id="padded-block"),
    pytest.param({"action": "BLOCK "}, id="upper-padded-block"),
    pytest.param({"action": "halt\n"}, id="halt-newline"),
    pytest.param({"action": "Allow"}, id="mixed-case-allow"),
    # base ApprovalResult: ``action`` wins over ``verdict``
    pytest.param({"verdict": "allow", "action": "block"}, id="verdict-shadows-action"),
]


@pytest.mark.parametrize("first_poll", NON_EXACT_DECISIONS)
async def test_non_exact_approval_decision_never_approves(first_poll):
    core = ScriptedCore(
        (200, {"verdict": "require_approval", "approval_id": "ap-1"}),
        approvals=[first_poll, {"action": "block", "reason": "human said no"}],
    )
    tool = Tool()
    with pytest.raises(Denied):
        await _mw(core).govern(Decl("wire_transfer"), tool)({}, Ctx())
    assert tool.runs == 0, f"tool ran after approval poll answered {first_poll!r}"


# ── Rule 4: legacy ``action`` is read when ``verdict`` is absent ──────────

LEGACY_STOPS = [
    pytest.param({"action": "halt"}, id="legacy-halt"),
    pytest.param({"action": "stop"}, id="legacy-stop"),
    pytest.param({"action": "block"}, id="legacy-block"),
]


@pytest.mark.parametrize("body", LEGACY_STOPS)
async def test_legacy_action_only_verdict_is_enforced(body):
    core = ScriptedCore((200, {**body, "reason": "legacy core said stop"}))
    tool = Tool()
    with pytest.raises(Denied):
        await _mw(core).govern(Decl("wire_transfer"), tool)({}, Ctx())
    assert tool.runs == 0


async def test_one_parser_decides_the_evaluate_verdict():
    # Core does not send ``arm``; if something does, it never outranks the
    # base SDK's ``verdict``.
    core = ScriptedCore((200, {"verdict": "block", "arm": "allow", "reason": "x"}))
    tool = Tool()
    with pytest.raises(Denied):
        await _mw(core).govern(Decl("wire_transfer"), tool)({}, Ctx())
    assert tool.runs == 0


# ── Rule 2: first attempt gets the full timeout, retries only what is left ──


async def test_outage_retries_stay_inside_governance_timeout():
    seen: list[dict] = []

    async def blackholed(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        await asyncio.sleep(request.extensions["timeout"]["connect"])
        raise httpx.ConnectTimeout("SYN dropped")

    timeout = 0.5
    client = GovernanceClient(
        api_url=CORE, api_key="obx_test_key", timeout=timeout,
        transport=httpx.MockTransport(blackholed),
    )
    started = time.monotonic()
    result = await client.evaluate({"event_type": "ActivityStarted", "workflow_id": "wf"})
    elapsed = time.monotonic() - started
    assert result is None  # fail_open
    # governance_timeout=0.5: the first attempt used it all, so no retry.
    assert len(seen) == 1, f"{len(seen)} attempts, {elapsed:.2f}s for a {timeout}s timeout"
    assert elapsed <= timeout + 0.25


async def test_first_attempt_keeps_the_timeout_shape():
    """The first attempt gets Citadel's full shape (tight connect, 60 s read
    floor); only the retry budget is governance_timeout."""
    seen: list[dict] = []

    async def refused_then_ok(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        if len(seen) == 1:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"verdict": "allow"})

    client = GovernanceClient(
        api_url=CORE, api_key="obx_test_key", timeout=30.0,
        transport=httpx.MockTransport(refused_then_ok),
    )
    assert await client.evaluate({"event_type": "ActivityStarted", "workflow_id": "wf"}) is not None
    first, retry = seen
    assert first == {"connect": 5.0, "read": 60.0, "write": 30.0, "pool": 30.0}
    assert retry["connect"] == 5.0
    assert retry["read"] < 30.0  # capped by what is left of governance_timeout
