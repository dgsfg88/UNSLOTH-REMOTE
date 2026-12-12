# ADR-003 — Approval decision delivery, fingerprint replay and restart semantics

- Status: **Accepted** — approved by `project-orchestrator` on 2026-12-12 after
  P1-7 review and application of its conditions (B-1/B-2/H-1…H-4/M-1…M-10/L-6).
  Binding from this date; changes require a new change note and orchestrator approval.
- Deciders: `architecture-engineer` (proposal) → `security-engineer` (review) →
  `project-orchestrator` (acceptance)
- Related: `docs/INTERFACES.md` §3.6.3, §3.7.2, §3.7.3, §3.9, §3.11, §3.15;
  `docs/MCP_TOOLS.md` §5.2, §5.5, §8.4; ADR-002 §4;
  `docs/THREAT_MODEL.md` §5.0 (H-1, H-3, M-1, M-8), §6 (AR-3, AR-7), §8 (SR-18, SR-22, SR-24);
  `docs/SECURITY.md` §3.3, §5.2, §5.3, §5.7.
- Reversal cost: **medium** — it changes only our own persistence/replay policy, not the
  tool schemas; but it changes what an agent can conclude after a transport failure, so
  tests and the Telegram UI wording depend on it.
- **Diverges from** `docs/MCP_TOOLS.md` §8.4.3 (P1-3's *proposal* that a decision is consumed
  by its first delivery). Rationale and the conflict are spelled out in "Context" and the
  change record; the P1-3 document needs a cross-reference from its owner.

## Context

Unsloth Studio's MCP client has three behaviours that collide with a human approval flow,
all documented in `docs/MCP_TOOLS.md`:

1. **A tool call's success is not knowable to the server.** If a transport error occurs
   *after* dispatch, Studio evicts the session and does **not** replay (`P1-3 §5.2`). The
   model is told `Error: MCP tool '<name>' did not run: the MCP server is not reachable`
   (`P1-3 §5.3`) even when the call actually ran and the owner actually approved.
2. **A call may be cut by the caller's budget** (default 300 s, `P1-3 §5.1`) or by the user
   pressing Stop (`P1-3 §7.3`).
3. **A retry can duplicate.** After `404 "Session terminated"` Studio reconnects and replays
   the call **once** (`P1-3 §5.2`) — the same approval request may arrive twice.

So an approval record can reach a state where the owner decided, the gateway recorded it, and
the model never learned it. The naive policies both fail:

| Naive policy | Failure it causes |
| --- | --- |
| **Strict single-use**: the first delivery consumes the decision; any later `wait_for_approval` returns `unknown_or_consumed` | The owner taps Approve, the response is lost, and the grant is **gone forever**. The action the owner approved silently never happens. The agent cannot even explain why, and re-requesting re-asks the owner for something they already approved. |
| **Idempotent grant**: every retry of `request_approval`/`wait_for_approval` returns `approved` indefinitely | A looping or prompt-injected agent collects the same `approved` many times and may perform a destructive action repeatedly, or reuse one approval for a materially different action days later. This is effectively a blanket approval, which ADR-002 §4 forbids. |

There is a third constraint that limits what our side can even enforce: **the gateway never
executes the action.** Studio's agent does. "Single use" therefore cannot mean "consumed by
execution" — we cannot observe execution. It can only mean *what we are willing to assert*:
which decision the gateway is willing to **report**, and for how long.

**P1-7 correction (H-1).** The first draft bounded only the fingerprint half: a decided record
stayed *readable* through the whole 24 h retention, so `wait_for_approval` would hand back a
machine-readable `approved` hours later. That is a second, quieter form of standing authority,
and it defeats the purpose of a short window. The rule below is therefore stated once, for
every path: **one window, one meaning.**

## Decision

1. **Identity of a request is its `action_fingerprint`**
   — `sha256(canonical_json({action, summary, details, risk}))`, deliberately **excluding**
   `timeout_s`, `task_id` and session/time data. Any material change to what will be done
   produces a different fingerprint and therefore a **new Telegram card**. This is the
   anti-blanket-approval property and it is frozen.

2. **One window, one meaning (H-1).** A record is *resolvable* — may report its outcome at
   all — only until `terminal_at + approval_replay_window_s`, where `terminal_at` is
   `decided_at` for `approved`/`denied` and `expires_at` for `expired`. After that, **every**
   path (`wait_for_approval`, a repeated `request_approval`, any id lookup) answers
   `unknown_approval`, byte-identical to an id that never existed.
   - The first completed tool call that reports a decision still sets `delivered_at` /
     `delivery_count += 1` via `UPDATE … WHERE approval_id=? AND delivered_at IS NULL`;
     `rowcount = 1` identifies the first delivery. Later reads **inside the window** return the
     same outcome with `delivery: "repeat"` and `delivered_at`.
   - **`gateway.retention_s` (24 h) is audit-only.** It exists so an incident can be
     reconstructed and support can answer "what was asked". A retained row **discloses no
     decision**; `get_status` reports pending counts only and never a decision. Retention is not
     a grant and must never be read as one.
   - `expired` is reportable inside its window because it is not a decision and authorises
     nothing; bounding it by the same window keeps the code and the tests to a single rule.

3. **`request_approval` with an existing fingerprint reuses the existing record; it never
   creates a second card for a fingerprint that is pending or inside its window.**
   - While `pending` → the call joins the existing wait (or returns `pending` immediately if
     the budget is spent), `replay: true`, same `approval_id`.
   - After a decision, **inside the same `approval_replay_window_s`** (default **300 s**,
     M-1, anchored on the decision) → returns the decided status with `replay: true` and a
     text line warning that this approval was already decided ("do not perform the action
     twice").
   - Past that window, after `expired`, or after `closed` → **a new approval and a new card are
     required**. `closed` ids answer `unknown_approval`; out-of-window decisions are never
     reused.

   The window is deliberately short and decision-anchored: it exists to survive a lost
   response, not to hand out standing authorisation for a repeated action. 900 s was rejected
   (M-1) because the lost-response case needs seconds, and 900 s triples the double-execution
   window (AR-7) for no recovery benefit.

   **Concurrent joiners are bounded (L-6).** A joiner is a concurrent blocked call reusing the
   pending fingerprint; it attaches to the *same* record (`approval_id`, one card) and
   increments `join_count`, up to `gateway.max_joiners_per_approval` (default 8, 1–32). Beyond
   the cap the call is refused with `rate_limited` — no new card, no second record, no
   queueing. Joining is a **read of one existing record**, never a new grant: it cannot create
   a fingerprint, reset `expires_at` or extend the window. The cap exists because unbounded
   fan-in would hand the same `approved` to N callers, each of which may act on it — an
   amplification of AR-7, not a new risk class.

4. **The gateway's stated guarantee is:** *no new grant without a new card, and no card for a
   different action*. Execution-once is **not** guaranteed by the gateway and must not be
   claimed; it is the agent's duty, aided by the `delivery`/`replay` flags and the explicit
   warning text. **The card says so in plain words (M-8):** every approval card carries a fixed
   scope line stating that it approves only the displayed text, that it does not bind Studio's
   own tool approvals or execution, and that this gateway performs no action itself
   (`docs/INTERFACES.md` §3.6.3, `SECURITY.md` §4.4). The wording is part of the contract, not
   a cosmetic detail: it is the only mitigation for AR-3.

5. **Restart is recoverable, not authoritative.** Pending records are reloaded; their cards
   are never re-sent; expired records are closed on load (fail closed, no resurrection).
   Recovery for an agent that lost a response is: `wait_for_approval(id)` if it saw the id,
   otherwise `request_approval` with **identical arguments** (same fingerprint → same record,
   `replay: true`, no second card) — all inside the window of decision 2.

6. **Undeliverable cards fail closed.** If the Telegram card cannot be delivered, the record
   is expired immediately with `expired_reason=undeliverable` and the call returns a
   retryable `telegram_unavailable` error — an approval that the owner never saw must never
   sit in a state that looks answerable. The two-phase send (send → capture
   `telegram_message_id` → commit) covers the opposite crash: a card that exists without a
   committed id is expired on load, and a tap on it answers **"nothing was approved"**.

7. **Emergency revocation expires decisions (H-3).** `rotation_grace_s` may be `0`. A
   revocation expires every `pending` approval and question with
   `expired_reason = token_rotated` in one transaction, before the listener accepts traffic on
   the next start, and audits `gateway.token_revoked` plus one row per expired record. A leaked
   token therefore cannot keep a decision alive, and the "planned rotation must not run while an
   approval is blocking" rule (O-3) stops being a trap: the emergency path is the answer, and it
   is a *defined* outcome rather than an orphaned call. The alternative — deleting the Studio
   MCP server row — is documented as the safest state when the leak vector is unknown.

## Consequences

**Positive**

- The dominant real-world failure (owner approved, response lost) is **recoverable without
  spamming the owner**: the retry lands on the same record and the same card.
- No blanket approval: a different action text is a different fingerprint; a closed record
  needs a new card; an out-of-window decision needs a new card.
- **One rule instead of two (H-1):** resolvability, reuse and `wait_for_approval` all read the
  same predicate, so a future refactor cannot widen one path without failing TM-79.
- Double-clicks and replayed calls are absorbed (`rowcount` guards), so the owner sees exactly
  one card per action.
- Everything is auditable: one record per action, with `delivery_count`, `delivered_at`,
  `decided_by`; retention keeps the row for reconstruction without disclosing it.

**Negative / accepted costs**

- A repeated `request_approval` after a decision can return `approved` more than once — but
  only inside a **300 s** window anchored on the decision, and only for byte-identical action
  text. We accept this because the alternative is a **lost** approval, and because the
  alternative (strict consumption) silently breaks the product's central promise ("approve
  from the phone"). Mitigations: `delivery`/`replay` flags, explicit warning text in the
  result, `delivery_count` in the audit, the short window, and the fact that each fingerprint
  is bounded to one action. This is AR-7 and it must be re-measured at Phase 7, not silently
  widened.
- An `approval_id` is meaningful for the window, not a day: a leaked id discloses a decision
  only for ≤ 300 s after it was made, and never changes anything. After the window the id is
  indistinguishable from a random string.
- Emergency revocation is deliberately destructive: it cancels real pending work. That is the
  correct trade when a token may be in someone else's hands, but it means the operator must
  choose it consciously (H-3, `SECURITY.md` §3.3).
- Tests must cover *both* interpretations (TM-32, TM-36, TM-37, TM-37A, TM-41, TM-79, TM-89)
  or a refactor will silently regress to one of the naive policies.

**Neutral**

- Nothing here depends on a Studio capability that is not already verified (no context is
  transmitted, `P1-3 §7.1`), so a future Studio version cannot invalidate it.

## Alternatives considered and rejected

| Alternative | Why rejected |
| --- | --- |
| Strict single-use consumption (P1-3 §8.4.3 as originally written) | A dropped response destroys the owner's decision. Recoverable only by re-asking, which trains the owner to distrust the card and doubles the taps. |
| No dedupe: every `request_approval` creates a new approval and card | A Studio replay (`P1-3 §5.2`) or a retrying agent produces duplicate cards; the owner cannot tell which one authorises what. |
| Idempotent grant with no window (approve once, reuse forever) | Becomes blanket approval; violates ADR-002 §4; unsafe against a looping agent. |
| Gateway executes the action itself so it can consume it | Variant of an internal agent runtime, explicitly removed (ADR-002 §6, REQUIREMENTS_REVISED). |
| Return a one-shot `grant_token` that the agent must present in a second call | Adds a tool, a schema change and a new failure mode (agent presents it, action fails, token burned) with no gain: the gateway still cannot observe execution. |
| Never expire; keep approvals resolvable until acted on | Unbounded state growth and an indefinitely valid authorisation — the opposite of "expiring, single-use" in ADR-002 §4. |
| Let 24 h retention double as the readable window (the v0.1 shape) | **Rejected by P1-7/H-1:** a machine-readable `approved` available for a day is standing authority, and the agent may come back to it after its context changed. Retention and resolvability must not share a clock. |
| Keep a 600–900 s replay window "to be safe" | **Rejected by M-1:** the failure it protects against resolves in seconds; the extra minutes only widen the double-execution window (AR-7). A lost response is recoverable in 300 s, and after that a new card is cheap and honest. |
| Revocation that leaves pending records answerable | **Rejected by H-3:** a token under suspicion must not be able to complete an approval. Expiring the records is fail-closed and auditable, and the owner sees "cancelled" rather than a decision that quietly lands. |

## Compliance checks for later phases

- TM-32 / TM-36 / TM-37 / TM-37A / TM-41 / TM-79 / TM-89 (see `docs/INTERFACES.md` §3.19) must
  exist and pass; TM-79 is a **release gate**.
- TM-93 (joiner cap, L-6): eight concurrent joiners share one `approved` and one card, the
  ninth is `rate_limited`, and `join_count` matches the number of joins in the audit.
- `gateway.approval_replay_window_s` must exist, default **300**, validation 0–3600, and must be
  anchored on `terminal_at` (`decided_at` for a decision, `expires_at` for expiry) — never on
  `created_at`, never on `gateway.retention_s`.
- **One predicate.** A single function answers "is this record resolvable?" and every path
  (`wait_for_approval`, `request_approval` reuse, any future read tool) calls it. Two
  independently-written window checks are a review blocker, because they drift.
- `get_status` and any other read surface must not expose a decision, a `decided_at` or a
  reason for a record outside its window.
- `grep` for a bare `UPDATE … SET state` on approvals must find the guarded form
  (`WHERE state='pending' AND expires_at > :now`); a read-then-write on approval state is a
  review blocker.
- Every decision row carries `decided_by`; the audit row carries it too (M-9, SR-32).
- The Telegram card text must never contain the words "approve all", "remember", or
  "always allow", and must contain the fixed scope sentence (§3.6.3, M-8).
- `delivery` and `replay` must appear in every approval/question result and in the audit row.
- No code path may transition `expired`/`closed` back to `pending`, and none may resurrect a
  record after `rotation_grace_s = 0` revocation.

## Change record

| Date | Change | By |
| --- | --- | --- |
| 2026-12-12 | Proposed under P1-8. **Diverges from** `docs/MCP_TOOLS.md` §8.4.3 ("a decision is single-use: the first delivery marks the record consumed; any later `wait_for_approval` returns `unknown_or_consumed`"). That wording is a P1-3 *proposal* handed to P1-8; this ADR replaces it with "first delivery is marked once and the decision is reportable inside a short window". `docs/INTERFACES.md` §3.7.3/§3.9/§3.15 implement the ADR, so `docs/MCP_TOOLS.md` §8.4.3 needs a one-line cross-reference from its owner (`unsloth-integration-engineer`) — requested via the orchestrator, not edited here | `architecture-engineer` |
| 2026-12-12 | **P1-7 conditions applied** (`docs/THREAT_MODEL.md` §5.0, verdict *approve with conditions*). Folded in: **H-1** one window, one meaning — `wait_for_approval` resolvability is bounded by `terminal_at + approval_replay_window_s`, retention is audit-only (decisions 2, 3; consequences; compliance); **H-3** emergency revocation with `rotation_grace_s = 0`, pending records expired with `expired_reason='token_rotated'`, `gateway.token_revoked` audit, delete-row variant (decision 7, alternatives); **M-1** window default 900 s → **300 s** (decision 3, consequences, alternatives); **M-8** the card itself states that an approval does not bind Studio's execution (decision 4, compliance). Status changed to *Proposed — P1-7 conditions applied, awaiting orchestrator acceptance*. | `architecture-engineer` |
| 2026-12-12 | **L-6 applied** (deferred Low finding): concurrent joiners of a pending approval are capped at `gateway.max_joiners_per_approval` = 8 (1–32); a joiner is a read of one record, never a new grant, and cannot reset the expiry or extend the window; `join_count` is audited; TM-93 added. Status unchanged (*awaiting orchestrator acceptance*). | `architecture-engineer` |
