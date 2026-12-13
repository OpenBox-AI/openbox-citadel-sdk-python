"""HTTP client for Core's governance endpoints.

Its own client rather than the base SDK's `GovernanceGate`, for one reason: the
base `ApprovalPollParams` carries only `(workflow_id, run_id, activity_id)` and
has nowhere to put the approval id Core returns on a `require_approval` verdict.
Polling without it asks Core about a key it is not tracking the approval under.

Transport and authentication are the base `EvaluationClient`'s, though. Core now
gates every runtime route on the agent's identity method, and the method picks
the route family:

    legacy_unsigned, openbox_did  ->  /api/v1   (API key, + DID signature)
    okta_ai_agent                 ->  /api/v2   (API key + RS256 assertion)
    keycloak_workload             ->  /api/v3   (API key + workload token)

A request on the wrong family is refused with `method_endpoint_mismatch`, so
hard-coding v1 here broke every agent the dashboard now creates with a workload
identity. The base client already owns that selection, the Keycloak token
exchange and its refresh; duplicating them would mean two implementations of a
security contract drifting apart.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import httpx
from openbox_core.client import EvaluationClient
from openbox_core.contracts.results import Verdict
from openbox_core.errors import GovernanceAPIError, OpenBoxNetworkError
from openbox_core.errors import GovernanceRefusedError as CoreRefusedError
from openbox_core.errors import OpenBoxAuthError as CoreAuthError
from openbox_core.identity import AgentIdentity

from openbox_citadel.config import warn_fail_hard_on_auth_error_ignored
from openbox_citadel.types import to_server_event_type
from openbox_citadel.verdict import GovernanceRefusedError, _refusal_from_core

logger = logging.getLogger("openbox_citadel.client")

SDK_ENGINE = "citadel"
SDK_LANGUAGE = "python"
SDK_VERSION = "0.2.0"


def _optional_identity(did: str | None, private_key: str | None) -> AgentIdentity | None:
    """Both or neither — one alone is a misconfiguration, not unsigned mode.

    Returning `None` when only the DID is set would silently downgrade to
    bare-Bearer at the trust boundary, which is the failure this refuses.
    """
    did = (did or "").strip() or None
    private_key = (private_key or "").strip() or None
    if did is None and private_key is None:
        return None
    if did is None or private_key is None:
        raise ValueError(
            "Both OPENBOX_AGENT_DID and OPENBOX_AGENT_PRIVATE_KEY are required "
            "when enabling OpenBox agent identity signing."
        )
    return AgentIdentity.from_private_key(did, private_key)


def _pem(value: str | None) -> str | None:
    """A PEM from an env var, with literal `\\n` restored to newlines.

    The dashboard hands the workload key out JSON-quoted on one line, and most
    secret stores keep it that way.
    """
    value = (value or "").strip().strip('"') or None
    if value is not None and "\\n" in value:
        value = value.replace("\\n", "\n").strip()
    return value


OpenBoxAuthError = GovernanceRefusedError
"""The old name for a rejected credential, kept so existing imports and
`except OpenBoxAuthError` clauses keep working. A rejected credential is now one
kind of Core refusal, and every refusal raises `GovernanceRefusedError`."""


def _citadel_timeout(seconds: float) -> httpx.Timeout:
    """Citadel's timeout SHAPE for an evaluate timeout of `seconds`.

    Read is generous because Core's own server-side timeout on session close is
    30s; a shorter one abandons the request before Core answers and loses the
    terminal event. Connect stays tight: an unreachable Core should fail fast,
    not hang. The base client gives every attempt this shape and budgets its
    outage retries on `seconds` (`timeout_seconds`), never on the read floor.
    """
    return httpx.Timeout(seconds, connect=min(seconds, 5.0), read=max(seconds, 60.0))


class _CitadelEvaluationClient(EvaluationClient):
    """The base client with Citadel's timeout shape. See `_citadel_timeout`."""

    def _async(self) -> Any:
        if self._async_client is None:
            self._async_client = httpx.AsyncClient(
                timeout=_citadel_timeout(self._timeout),
                transport=self._async_transport,
            )
        return self._async_client


class GovernanceClient:
    """Async client. One per process — it holds a pooled connection."""

    def __init__(
        self,
        *,
        api_url: str,
        api_key: str,
        timeout: float = 30.0,
        on_api_error: str = "fail_open",
        fail_hard_on_auth_error: bool = True,
        agent_did: str | None = None,
        agent_private_key: str | None = None,
        workload_private_key: str | None = None,
        okta_agent_private_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_url = api_url.rstrip("/")
        self._on_api_error = on_api_error
        if not fail_hard_on_auth_error:
            # Accepted so existing configs keep constructing, but it no longer
            # downgrades anything: a refusal always blocks.
            warn_fail_hard_on_auth_error_ignored(stacklevel=3)
        identity = _optional_identity(agent_did, agent_private_key)
        okta_key = _pem(okta_agent_private_key)
        if identity is not None and okta_key is not None:
            raise ValueError(
                "OPENBOX_AGENT_DID/OPENBOX_AGENT_PRIVATE_KEY and "
                "OPENBOX_OKTA_AGENT_PRIVATE_KEY are two different agent identities; "
                "set the one the dashboard issued for this agent."
            )
        # A workload key composes with either: while Core advertises a workload
        # authority for this agent the v3 token wins, and when it does not the
        # request stays on the route the other credentials select.
        self._base = _CitadelEvaluationClient(
            self._api_url,
            api_key,
            timeout_seconds=timeout,
            on_api_error=on_api_error,
            identity=identity,
            okta_bootstrap_private_key=okta_key,
            workload_private_key=_pem(workload_private_key),
            sdk_version=SDK_VERSION,
            sdk_engine=SDK_ENGINE,
            sdk_language=SDK_LANGUAGE,
            async_transport=transport,
        )

    async def close(self) -> None:
        await self._base.aclose()

    @staticmethod
    def _plain(payload: dict[str, Any]) -> dict[str, Any]:
        # The round-trip through `default=str` is what keeps a datetime or UUID
        # anywhere in an event from raising: core's serializer is strict, and
        # this SDK's payloads have always been built leniently.
        return json.loads(json.dumps(payload, default=str))

    def _auth_failure(self, path: str, exc: Exception) -> GovernanceRefusedError:
        return GovernanceRefusedError(f"OpenBox rejected the credential on {path}: {exc}")

    @staticmethod
    def _log_fail_open(event: dict[str, Any], reason: Any) -> None:
        """A fail-open lets the action run without a policy decision. That is
        what `fail_open` asks for, but it is never silent: ERROR here, and the
        middleware also hands it to the host's `on_verdict` hook."""
        logger.error(
            "OpenBox governance unavailable for %s — action allowed without policy "
            "evaluation (fail_open): %s",
            event.get("event_type"),
            reason,
        )

    async def evaluate(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """Send one governance event. `None` when failing open on a transport error.

        The SDK-internal event name is mapped to the canonical wire name here,
        at the last possible moment, so logs and the sequencer keep the
        descriptive form while Core gets one of the six it accepts.
        """
        payload = self._plain({**event, "event_type": to_server_event_type(event.get("event_type", ""))})
        try:
            result = await self._base.aevaluate(payload)
        except CoreRefusedError as exc:
            # HTTP 401/402/403 or `refusal: true`: Core decided not to evaluate,
            # and that stands whatever `on_api_error` says. A 401/403 keeps the
            # signing reason code (e.g. method_endpoint_mismatch) in its message.
            raise _refusal_from_core(exc) from exc
        except CoreAuthError as exc:
            # Rejected before the evaluate route was reached: the workload
            # bootstrap or the Keycloak token exchange. Same fact as a 401.
            raise self._auth_failure("governance/evaluate", exc) from exc
        except OpenBoxNetworkError:
            # The workload bootstrap or the Keycloak token exchange was
            # unreachable or timed out: no credential to evaluate with. A
            # failure to obtain credentials blocks under every policy, so it
            # raises — never "carry on ungoverned".
            logger.exception(
                "OpenBox credentials unavailable for %s — action blocked",
                event.get("event_type"),
            )
            raise
        except GovernanceAPIError:
            # Only raised under fail_closed, after the base client's retries.
            raise
        if result.fallback_used and result.verdict is Verdict.ALLOW and not result.raw:
            # The base client's own fail_open ALLOW: no Core response at all.
            # This SDK has always signalled "no verdict" as None so callers
            # cannot mistake it for a policy allow. Core also sets
            # `fallback_used` when it fails closed itself (a checker errored ->
            # BLOCK/HALT/REQUIRE_APPROVAL); that is Core's verdict and is
            # enforced below like any other.
            self._log_fail_open(event, result.reason)
            return None
        # The base client's exact parse is the one source of truth for the
        # verdict: a legacy body with only `action` ("halt", "stop") carries it
        # here, and nothing in the raw body (`arm`, a padded value) outranks it.
        return {**result.raw, "verdict": result.verdict.value}

    async def poll_approval(
        self,
        *,
        workflow_id: str,
        run_id: str,
        activity_id: str,
        approval_id: str | None = None,
    ) -> dict[str, Any] | None:
        """One HITL poll. `None` on a transport error so the caller can retry.

        When Core returned an approval id on the verdict, that id is the poll
        key — and it goes in all three fields, which is how the server
        addresses it. Only without one do we fall back to the run triple.
        """
        if approval_id:
            key = (approval_id, approval_id, approval_id)
        else:
            key = (workflow_id, run_id, activity_id)

        try:
            result = await self._base.apoll_approval(*key)
        except CoreRefusedError as exc:
            # Never "still pending": the same poll would be refused until the
            # approval window ran out.
            raise _refusal_from_core(exc) from exc
        except CoreAuthError as exc:
            raise self._auth_failure("governance/approval", exc) from exc
        except OpenBoxNetworkError:
            # No credential to ask with: still pending, never approved.
            logger.warning("approval poll could not obtain credentials", exc_info=True)
            return None
        except GovernanceAPIError:
            if self._on_api_error == "fail_closed":
                raise
            return None
        if result is None:
            return None

        # `decision` is the base client's exact parse (`action` before
        # `verdict`, exact spelling only) and the only field the poll loop acts
        # on: None means no decision yet — keep polling. The raw body is never
        # re-parsed, so "rejected", " block" or "Allow" can never approve.
        data = {
            **result.raw,
            "decision": result.verdict.value if result.verdict is not None else None,
            "expired": result.expired,
        }
        # The base client has already set `expired` from the snake_case field;
        # Core has also been seen sending the camelCase one.
        expiration = data.get("approvalExpirationTime")
        if not data["expired"] and isinstance(expiration, str) and expiration.strip():
            try:
                expires_at = datetime.fromisoformat(expiration)
            except ValueError:
                return data
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at < datetime.now(UTC):
                data["expired"] = True
        return data


__all__ = ["GovernanceClient", "GovernanceRefusedError", "OpenBoxAuthError"]
