# Changelog

## Unreleased

### Security

- **Core's own fail-closed verdict now stops the action. Published 0.2.0 is
  affected: upgrade.** When a checker inside Core fails (policy, guardrails,
  behaviour rules), Core itself fails closed and answers BLOCK, HALT or
  REQUIRE_APPROVAL with `fallback_used: true`. 0.2.0 treated every
  `fallback_used` answer as the client's own fail-open: the tool ran without
  approval under `fail_open` **and** `fail_closed`, the run was logged as
  "governance unavailable … fail_open", and `on_verdict` was handed an
  `allow`. Only the client's own fail-open (no Core answer at all: an ALLOW
  with `fallback_used` and an empty body) is now a fail-open; everything else
  is Core's verdict and is enforced.

### Changed (fail-safe direction)

- A refusal (HTTP 401/402/403, or `refusal: true`) always blocks, whatever
  `on_api_error` says, and reaches the host as its `deny_exc`. A 402 used to
  fail open. `fail_hard_on_auth_error=False` is accepted but does nothing and
  warns.
- Credentials that cannot be obtained (workload bootstrap or token exchange
  unreachable) block under every `on_api_error`.
- A 200 without a valid verdict blocks. Approval polls act only on an exact
  decision; anything else keeps polling.
- Every fail-open logs at ERROR and reaches `on_verdict` with
  `fallback_used: true`.
- `before_turn` enforces the WorkflowStarted verdict: BLOCK and HALT stop the
  turn, REQUIRE_APPROVAL waits for a human, and a rejection or expiry stops
  it. Before, the verdict was discarded.
- A rejected or refused approval for a mid-call hook reaches the host as its
  `deny_exc` / `halt_exc`, not as an `openbox_citadel` error.

### Fixed

- An approval that arrives as `allow` together with `expired: true` is
  approved: the human decided before the approval expired. It used to be
  refused.

### Dependencies

- Requires `openbox-sdk-python>=1.5.0`.
