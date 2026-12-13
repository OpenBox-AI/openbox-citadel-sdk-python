"""Core refusals and fail-opens, end to end: middleware -> real client -> scripted Core.

A refusal (HTTP 401/402/403, or `refusal: true`) always blocks, whatever
`on_api_error` and `fail_hard_on_auth_error` say. A fail-open lets the action run
but is never silent: it logs at ERROR and reaches the host's `on_verdict` hook.
Bodies follow Core's refusal contract.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from openbox_citadel.client import GovernanceClient
from openbox_citadel.config import GovernanceConfig, HITLConfig
from openbox_citadel.middleware import (
    OpenBoxCitadelMiddleware,
    OpenBoxCitadelMiddlewareOptions,
)
from openbox_citadel.verdict import GovernanceRefusedError
from tests.conftest import Ctx, Decl
from tests.doubles import Denied

CORE = "http://localhost:8086"
UPGRADE = "https://platform.openbox.ai/billing"

QUOTA = {
    "code": 402,
    "message": "evaluation limit reached (1000/1000 this month). Visit Billing to activate your plan.",
    "refusal": True,
    "refusal_reason": "EVALUATION_CAP_REACHED",
    "error": "quota_exceeded",
    "current": 1000,
    "limit": 1000,
    "upgrade_url": UPGRADE,
}
AUTH = {
    "code": 401,
    "message": "invalid token or agent identity",
    "refusal": True,
    "refusal_reason": "AUTH_REJECTED",
}
LICENSE = {
    "code": 402,
    "message": "Your self-hosted license is not currently valid.",
    "refusal": True,
    "refusal_reason": "LICENSE_INVALID",
    "error": "license_invalid",
}
# A 5xx carrying the flag is still a refusal: the flag wins over the status class.
FLAGGED_503 = {"code": 503, "message": "refused upstream", "refusal": True,
               "refusal_reason": "AUTH_REJECTED"}


class Core:
    """Answers evaluate and approval from a script; records every request."""

    def __init__(self, evaluate: Any, approval: Any = None) -> None:
        self.evaluate = evaluate
        self.approval = approval
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.approval if request.url.path.endswith("/approval") else self.evaluate
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body)

    def count(self, suffix: str) -> int:
        return sum(r.url.path.endswith(suffix) for r in self.requests)


def _middleware(
    core: Core,
    *,
    on_api_error: str = "fail_open",
    fail_hard_on_auth_error: bool = True,
    on_verdict: Any = None,
) -> OpenBoxCitadelMiddleware:
    mw = OpenBoxCitadelMiddleware(
        OpenBoxCitadelMiddlewareOptions(
            api_url=CORE,
            api_key="obx_test_key",
            on_api_error=on_api_error,
            deny_exc=Denied,
            on_verdict=on_verdict,
            config=GovernanceConfig(
                on_api_error=on_api_error,
                fail_hard_on_auth_error=fail_hard_on_auth_error,
                hitl=HITLConfig(poll_interval_ms=1),
            ),
            instrument_http=False,
        )
    )
    mw._client = GovernanceClient(  # type: ignore[assignment]
        api_url=CORE,
        api_key="obx_test_key",
        on_api_error=on_api_error,
        transport=httpx.MockTransport(core),
    )
    return mw


class Tool:
    def __init__(self) -> None:
        self.runs = 0

    async def __call__(self, args: Any, ctx: Any) -> str:
        self.runs += 1
        return "done"


# ── refusals ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (401, AUTH, "AUTH_REJECTED"),
        (402, QUOTA, "EVALUATION_CAP_REACHED"),
        (402, LICENSE, "LICENSE_INVALID"),
        (403, {"code": 403, "message": "forbidden"}, None),
        (503, FLAGGED_503, "AUTH_REJECTED"),
    ],
)
async def test_refusal_blocks_even_with_fail_hard_off_and_fail_open(
    status: int, body: dict, reason: str | None
) -> None:
    core = Core((status, body))
    with pytest.warns(DeprecationWarning, match="fail_hard_on_auth_error"):
        mw = _middleware(core, on_api_error="fail_open", fail_hard_on_auth_error=False)
    tool = Tool()

    with pytest.raises(Denied) as info:
        await mw.govern(Decl("Apollo"), tool)({}, Ctx())

    assert tool.runs == 0
    assert core.count("/governance/evaluate") == 1  # never retried
    refused = info.value.__cause__
    assert isinstance(refused, GovernanceRefusedError)
    assert refused.status_code == status
    assert refused.refusal_reason == reason
    # The host's own exception carries Core's message and the reason code.
    assert body["message"] in str(info.value)
    if reason:
        assert reason in str(info.value)


async def test_quota_refusal_carries_the_upgrade_url() -> None:
    mw = _middleware(Core((402, QUOTA)))
    with pytest.raises(Denied) as info:
        await mw.govern(Decl("Apollo"), Tool())({}, Ctx())
    assert info.value.__cause__.upgrade_url == UPGRADE
    assert UPGRADE in str(info.value)


async def test_refusal_blocks_under_fail_closed_too() -> None:
    mw = _middleware(Core((402, QUOTA)), on_api_error="fail_closed")
    tool = Tool()
    with pytest.raises(Denied):
        await mw.govern(Decl("Apollo"), tool)({}, Ctx())
    assert tool.runs == 0


async def test_refused_approval_poll_blocks_instead_of_waiting() -> None:
    """A refused poll must not read as "still pending" until the window expires."""
    core = Core(
        evaluate=(200, {"verdict": "require_approval", "approval_id": "ap-1", "reason": "r"}),
        approval=(402, QUOTA),
    )
    mw = _middleware(core)
    tool = Tool()
    with pytest.raises(Denied) as info:
        await mw.govern(Decl("Apollo"), tool)({}, Ctx())
    assert tool.runs == 0
    assert core.count("/governance/approval") == 1
    assert "EVALUATION_CAP_REACHED" in str(info.value)


def test_hook_level_refusal_keeps_its_fields_through_a_transport_wrapper() -> None:
    """A refusal on a span is raised by the base runtime inside the tool's own
    HTTP call, and the HTTP client wraps it. It must still come out as this
    SDK's refusal, with the reason code, so `_denial` hands it to `deny_exc`."""
    import json

    from openbox_core.errors import classify_refusal

    from openbox_citadel.verdict import unwrap_governance_error

    wrapped = RuntimeError("Connection error.")
    wrapped.__cause__ = classify_refusal(402, json.dumps(QUOTA))
    found = unwrap_governance_error(wrapped)
    assert isinstance(found, GovernanceRefusedError)
    assert found.refusal_reason == "EVALUATION_CAP_REACHED"
    assert found.upgrade_url == UPGRADE


async def test_before_turn_refusal_stops_the_turn() -> None:
    mw = _middleware(Core((401, AUTH)), fail_hard_on_auth_error=True)
    with pytest.raises(Denied):
        await mw.before_turn(goal="g")


# ── fail-open ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "answer",
    [
        (503, {"code": 503, "message": "upstream unavailable"}),
        (400, {"code": 400, "message": "invalid event_type"}),
        httpx.ConnectError("connection refused"),
    ],
    ids=["outage-503", "request-error-400", "network-error"],
)
async def test_fail_open_logs_error_and_reaches_on_verdict(
    answer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[tuple[str, dict]] = []
    mw = _middleware(Core(answer), on_verdict=lambda kind, response: seen.append((kind, response)))
    tool = Tool()

    with caplog.at_level(logging.WARNING, logger="openbox_citadel"):
        assert await mw.govern(Decl("Apollo"), tool)({}, Ctx()) == "done"

    assert tool.runs == 1  # fail_open: the action runs...
    # ...and the bypass is visible twice over, once per governed event.
    assert [kind for kind, _ in seen] == ["Apollo", "Apollo"]
    assert all(response["fallback_used"] is True for _, response in seen)
    errors = [
        r for r in caplog.records
        if r.name == "openbox_citadel.client" and r.levelno == logging.ERROR
    ]
    assert [r.args[0] for r in errors] == ["ActivityStarted", "ActivityCompleted"]
    assert "fail_open" in errors[0].getMessage()
    assert not [
        r for r in caplog.records
        if r.name.startswith("openbox_citadel") and r.levelno == logging.WARNING
        and "failing open" in r.getMessage()
    ]


async def test_fail_closed_outage_still_raises() -> None:
    from openbox_core.errors import GovernanceAPIError

    mw = _middleware(Core((503, {"code": 503, "message": "down"})), on_api_error="fail_closed")
    tool = Tool()
    with pytest.raises(GovernanceAPIError):
        await mw.govern(Decl("Apollo"), tool)({}, Ctx())
    assert tool.runs == 0


# ── Core's own fail-closed verdicts ─────────────────────────────────
#
# When a checker inside Core fails (policy, guardrails, behaviour), Core itself
# fails closed: it answers BLOCK, HALT or REQUIRE_APPROVAL with
# `fallback_used: true` (core governance_verdict_aggregation.go,
# policy.go policyFailClosed). That is Core's decision, not the client's
# fail-open, and it must be enforced under every on_api_error.


@pytest.mark.parametrize("on_api_error", ["fail_open", "fail_closed"])
@pytest.mark.parametrize(
    "body",
    [
        {"verdict": "block", "fallback_used": True, "reason": "policy evaluation unavailable"},
        {"verdict": "halt", "fallback_used": True, "reason": "OPA down"},
    ],
    ids=["block", "halt"],
)
async def test_core_fail_closed_verdict_with_fallback_used_denies(
    body: dict, on_api_error: str, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[tuple[str, dict]] = []
    mw = _middleware(
        Core((200, body)),
        on_api_error=on_api_error,
        on_verdict=lambda kind, response: seen.append((kind, response)),
    )
    tool = Tool()
    with caplog.at_level(logging.ERROR), pytest.raises(Denied, match=body["reason"]):
        await mw.govern(Decl("Apollo"), tool)({}, Ctx())
    assert tool.runs == 0
    assert seen and seen[0][1]["verdict"] == body["verdict"]
    assert not [r for r in caplog.records if "action allowed without policy" in r.getMessage()]


async def test_core_require_approval_with_fallback_used_waits_for_a_human() -> None:
    core = Core(
        (200, {"verdict": "require_approval", "approval_id": "ap-1", "fallback_used": True}),
        approval=(200, {"action": "block", "reason": "human said no"}),
    )
    tool = Tool()
    with pytest.raises(Denied, match="human said no"):
        await _middleware(core).govern(Decl("Apollo"), tool)({}, Ctx())
    assert tool.runs == 0
    assert core.count("/approval") == 1


# ── normal verdicts are unchanged ───────────────────────────────────


@pytest.mark.parametrize("arm", ["allow", "constrain"])
async def test_proceeding_verdicts_run_the_tool_and_report_the_raw_verdict(arm: str) -> None:
    verdict = {"verdict": arm, "reason": "policy says so", "trust_tier": 2}
    seen: list[tuple[str, dict]] = []
    mw = _middleware(Core((200, verdict)), on_verdict=lambda k, r: seen.append((k, r)))
    tool = Tool()
    assert await mw.govern(Decl("Apollo"), tool)({}, Ctx()) == "done"
    assert tool.runs == 1
    assert [response for _, response in seen] == [verdict, verdict]
    assert all("fallback_used" not in response for _, response in seen)


@pytest.mark.parametrize("arm", ["monitor", "deny", None])
async def test_a_verdict_core_never_sends_blocks(arm: Any) -> None:
    """Core's verdict is one of allow/constrain/require_approval/block/halt
    (core content/governance.go, Verdict.MarshalJSON). Anything else in a 200 —
    including `monitor` — is a contract violation the base client turns into a
    BLOCK in every mode, so this SDK's `monitor` arm is no longer reachable
    from Core."""
    mw = _middleware(Core((200, {"verdict": arm, "reason": "drift"})))
    tool = Tool()
    with pytest.raises(Denied):
        await mw.govern(Decl("Apollo"), tool)({}, Ctx())
    assert tool.runs == 0


@pytest.mark.parametrize("arm", ["block", "halt"])
async def test_stopping_verdicts_still_deny(arm: str) -> None:
    mw = _middleware(Core((200, {"verdict": arm, "reason": "over the limit"})))
    tool = Tool()
    with pytest.raises(Denied) as info:
        await mw.govern(Decl("Apollo"), tool)({}, Ctx())
    assert tool.runs == 0
    assert "over the limit" in str(info.value)
    assert not isinstance(info.value.__cause__, GovernanceRefusedError)


# ── the deprecated option, and the client's timeout shape ───────────


def test_fail_hard_off_warns_at_the_callers_line() -> None:
    with pytest.warns(DeprecationWarning) as caught:
        GovernanceConfig(fail_hard_on_auth_error=False)
    with pytest.warns(DeprecationWarning) as caught_client:
        GovernanceClient(api_url=CORE, api_key="obx_test_key", fail_hard_on_auth_error=False)
    assert caught[0].filename == __file__
    assert caught_client[0].filename == __file__


def test_fail_hard_on_does_not_warn(recwarn: pytest.WarningsRecorder) -> None:
    GovernanceConfig()
    GovernanceClient(api_url=CORE, api_key="obx_test_key")
    assert not [w for w in recwarn if issubclass(w.category, DeprecationWarning)]
