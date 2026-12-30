"""Configuration for one governed deployment."""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field

DEFAULT_APPROVAL_MAX_WAIT_SECONDS = 75.0


def warn_fail_hard_on_auth_error_ignored(stacklevel: int) -> None:
    warnings.warn(
        "fail_hard_on_auth_error=False no longer has any effect: a rejected "
        "credential, like any other refusal from OpenBox Core (HTTP 401/402/403), "
        "now always blocks, whatever on_api_error says. Remove the option; it "
        "will be dropped in a future release.",
        DeprecationWarning,
        stacklevel=stacklevel,
    )


@dataclass
class HITLConfig:
    enabled: bool = True
    poll_interval_ms: int = 5_000
    skip_tool_types: set[str] = field(default_factory=set)


@dataclass
class GovernanceConfig:
    """Resolved governance configuration for one deployment."""

    on_api_error: str = "fail_open"
    api_timeout: float = 30.0
    send_tool_start_event: bool = True
    send_tool_end_event: bool = True
    fail_hard_on_auth_error: bool = True
    """Deprecated, and no longer has any effect. Setting it to `False` warns.

    A rejected credential always fails the action, whatever `on_api_error` says,
    and so does every other refusal from Core: HTTP 401/402/403, or a body with
    `refusal: true` (a used-up evaluation quota, an invalid licence). The host
    receives it as `deny_exc`, carrying Core's message and `refusal_reason`.

    `fail_open` exists for the case where OpenBox is *unreachable*: a network
    blip should not take Citadel down with it. A refusal is a different fact.
    The key is revoked or the quota is spent, and it stays that way on retry.
    This option used to let a rejected credential downgrade every agent to
    ungoverned; that window is now closed. Kept only so existing configs still
    construct.
    """

    send_signal_events: bool = True
    """Whether the user's message is emitted as `SignalReceived`.

    Worth understanding before turning this off, and before leaving it on.

    A signal gives Core a stated user intent, which is what its goal-alignment
    step (`AGECheckActivity`) compares the session's activities against. That
    check needs the Guardrails service. With Guardrails unreachable it blocks for
    30s and Core's own `GovernanceEventWorkflow` hits its StartToClose timeout —
    so `WorkflowCompleted` returns 500 and is never stored, and the session shows
    as failed or in-progress with no terminal event even though the run was fine.

    With Guardrails up, leave this on: prompt-level policy and drift detection
    both depend on it. Without Guardrails, turn it off — the alternative is
    every session ending in a phantom failure.
    """

    send_llm_start_event: bool = True
    send_llm_end_event: bool = True
    skip_tool_types: set[str] = field(default_factory=set)
    hitl: HITLConfig = field(default_factory=HITLConfig)
    session_id: str | None = None
    agent_name: str | None = None
    task_queue: str = "citadel"
    tool_type_map: dict[str, str] = field(default_factory=dict)
    """Tool name -> `http` | `database` | `builtin` | `a2a`.

    Only needed for `python_function` backings. An `http`-backed Citadel tool
    already declares its own `kind`, `method` and `url`.
    """

    def __post_init__(self) -> None:
        if not self.fail_hard_on_auth_error:
            warn_fail_hard_on_auth_error_ignored(stacklevel=4)


__all__ = [
    "DEFAULT_APPROVAL_MAX_WAIT_SECONDS",
    "GovernanceConfig",
    "HITLConfig",
    "warn_fail_hard_on_auth_error_ignored",
]
