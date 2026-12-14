# ADR 0002 — Company workflow ownership vs runtime execution

**Status:** Accepted (maintainer disposition recorded in #57, 2026-12-15)
**Date:** 2026-12-15
**Contract baseline:** `ai-company-os.core@0.1.0-rc1`
**Related:** ADR 0001 (local validation stack), `docs/implementation/m4.4-vertical-slice.md` §6 (logical ports), #54 (FLOW-01/02 completion), #50 (review recovery)

## Context

This repository is a local, deterministic workflow/operation fixture
and contract-validation stack. It is **not** an agent runtime: there is
no model execution, no run/checkpoint engine, and no lease-fenced
worker loop. Two sibling portfolio repositories explore adjacent
concepts — `agent-shared-workspace` (session-bound task ownership,
lease fencing, idempotency, handoff, governed knowledge, review) and
`agent-state-contract` (state semantics). Similar names do not imply
interchangeability: "task ownership" in a session-scoped workspace and
"accountability" for a delegated company task are different concepts
with different lifecycles, writers and failure modes. Before any
run/checkpoint infrastructure is added here, ownership of each state
class must be unambiguous, with exactly one authoritative writer.

## Ownership / semantic matrix

| State class | Authoritative writer | Lifecycle & key invariants | This repo today |
|---|---|---|---|
| Organization (company, position, appointment) | Company OS (trusted host provisioning only) | Position tree is acyclic (INV-003); at most one active appointment per position/company seat; ended appointments can never act again | Implemented (`store.py` bootstrap + triggers) |
| Accountability (who answers for a task) | Company OS (`Delegation` acceptance; future `TransferAccountability`, #54 M1) | Bound to an *appointment*, survives individual runs; transfers are explicit new commands, never lease expiry | Implemented (`tasks.accountable_appointment_id`) |
| Execution lease (who may run now) | **Future runtime component — not this repo** | Short-lived, fencing-token guarded; expiry ⇒ another holder may run; holder is a runtime session, not an organizational role | **Not implemented — intentionally out of scope here** |
| Task revision (optimistic concurrency) | Company OS | Monotonic `revision` per task; every transition requires `expected_revision` and rowcount==1 (OCC) | Implemented |
| Run / checkpoint (AgentRun progress) | **Future runtime component — not this repo** | Append-only run records against a task revision; checkpoints are resumable state owned by the runner | **Not implemented — intentionally out of scope here** |
| Review (context + decision) | Company OS | Recipient snapshotted at submission (INV-012); reviewer ≠ author agent; recovery via `cancel_review` for ended appointments (#50) | Implemented |
| Evidence (references + digests) | Company OS (ledger of references, never verification) | Immutable rows; content addressed by SHA-256; an accepted report does **not** verify its claims (FIX-09) | Implemented (references only) |
| Knowledge / memory | Company OS (future, #54 M6 `PromoteMemory`) | Promotion is a governed command separate from acceptance (INV-014/015/020) | Not implemented; tracked in #54 milestones |
| Operation outcomes (external attempts) | Company OS ledger; provider evidence is input, never authority | Two-phase commit-then-dispatch; unknown ⇒ human reconcile/decide; no blind redispatch (FIX-10) | Implemented |

The load-bearing rule: **organizational accountability is not a
runtime lease.** Accountability answers "who is answerable for this
task being done correctly"; a lease answers "which running session may
touch it right now". Conflating them either makes accountability
expire with a heartbeat or makes a lease confer organizational
authority — both are unsafe.

## Options considered

### A. Standalone (this repo remains the only authority it has today)

Company OS owns organization, accountability, task revision, review,
evidence references and operation outcomes. A future runtime, if
built, lives elsewhere and consumes Company OS through its ports
(`StateStore`, `CommandHandler`, `Authorizer`, `RuntimeAdapter` per
M4.4 §6) as an *adapter client*, never as a second writer.

- Contract compatibility: highest — no new coupling; canonical
  contract unchanged.
- Trust boundary: narrowest — runtime credentials/sessions never
  reach policy or ledger state.
- Failure semantics: runtime crash ⇒ lease expires, task revision and
  accountability unchanged; resume is a new run against the same
  revision.
- Cost: none now; integration deferred until a runtime exists.

### B. Adapter-based consumption of shared-workspace concepts

Adopt session/lease/handoff semantics from `agent-shared-workspace`
inside this repo (shared tables or a synced copy).

- Contract compatibility: poor — session-scoped ownership would
  duplicate `tasks`/`delegations` with a second lifecycle and writer.
- Trust boundary: wider — workspace session tokens would sit next to
  policy/approval state.
- Failure semantics: two authorities for the same task invite split
  brain (lease holder ≠ accountable, both believing they own state).
- Cost: high coupling for concepts this fixture does not run.

### C. Merge/co-locate repositories or a shared database

Rejected outright: violates the one-writer rule, couples release
trains, and contradicts the portfolio's separate-repository structure.

## Decision

**Option A — keep separate.** This repository remains standalone and
authoritative for the state classes marked "Company OS" above.
Execution leases and run/checkpoint state belong to a future runtime
component (in whichever repo that is built) and may only interact
with Company OS through the M4.4 logical ports, as a client. No
dependency on `agent-shared-workspace` or `agent-state-contract` is
introduced, presumed, or required.

Revisit trigger: a concrete runtime implementation exists with a
demonstrated need to consume these ports. Until then, adding
lease/run tables here would be speculative duplication.

## Written interface (future runtime port sketch, non-normative)

```python
class ExecutionLeasePort(Protocol):  # future runtime component, not Company OS
    def acquire(self, task_id: str, fencing_token: str) -> Lease: ...
    def heartbeat(self, lease: Lease) -> Lease: ...
    def release(self, lease: Lease) -> None: ...
# Company OS invariants preserved across the boundary:
# - lease expiry NEVER transfers tasks.accountable_appointment_id
# - a run submits reports only via CommandGateway commands carrying a
#   valid appointment + expected_revision (OCC rechecked at the boundary)
# - review recipients remain the INV-012 snapshot, not the lease holder
```

## Synthetic handoff/restart scenario (written, per #57)

1. CTO holds appointment for `CTO-TASK` (accountable) and a runtime
   session holds the execution lease, fencing token `f7`.
2. The session crashes mid-run. Lease expires; token `f7` is fenced
   off. Task revision, accountability and any submitted report are
   untouched (Company OS state).
3. A replacement session acquires the lease with token `f8` and
   resumes from the last checkpoint **it** owns. It submits its
   report through the gateway; the reviewer is still the snapshot
   recipient from submission time (CEO), regardless of which session
   produced the work.
4. If the CTO's appointment ends mid-flight (FLOW-03), accountability
   changes only via the future `TransferAccountability` command
   (#54 M1) — never via lease expiry — while an already-open review
   can be released by an active successor in the same position
   (`cancel_review`, #50).

No code fixture is added for this scenario: the ONLY genuine shared
invariant is "accountability ≠ lease", which the matrix and interface
above pin normatively; FLOW-01/02 completion itself is tracked in
#54/#50 and already implemented there.

## Non-goals

No repository merges, no shared DB/microservices, no duplicated task
engines, no MCP/agent runners, no paid model calls, no canonical
contract changes.

## Acceptance gate for any future runtime integration

Implemented port contract + contract tests proving: expired lease ⇒
zero Company OS state change; stale fencing token ⇒ command rejected;
accountable appointment unchanged by lease events; reports still
require gateway authorization with current appointment and revision.
