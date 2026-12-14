"""M5.4-D1/D2/D3: external operation attempt ledger and the scripted adapter seam.

NOT a real provider integration. The only adapter implemented is a
deterministic test fake whose outcomes come from a host-side script. Dispatch
runs inside the caller's SQLite transaction, so the attempt row, the outcome
and the audit events compose one atomic commit (INV-019). A real transport
must replace this with commit-then-dispatch plus crash recovery; from that
moment `unknown` becomes the crash-window reality that reconciliation (D-PR2)
exists for.

FIX-10 no-blind-redispatch is enforced from day one: a new attempt whose
stable guard key (company + target action + resource + target payload,
excluding the attempt id) matches an `unknown`/`reconciling`/`unresolved`
attempt is denied before authorization is re-run. D-PR3 opens exactly one
release valve: an `unresolved` attempt whose recorded human decision is
`reissue` AND already consumed by a created attempt no longer blocks.
`abandon` decisions are never consumed, so an abandoned ambiguity blocks its
guard key forever.

D-PR3 human decisions live in `operation_reconciliations` (owner decision:
dedicated table — approval payload binding does not map to "decide what an
ambiguous external effect means"). Recording a decision and executing a
reissue are separate trusted-host commands: record first, then act, both
fail closed. Reissue always creates a NEW attempt with fresh authorization;
the old attempt stays `unresolved` forever (append-only lineage).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .store import Actor, DomainError, Store, canonical, initialize_schema

if TYPE_CHECKING:
    from .transport import ExternalAdapter


OPERATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS operation_attempts (
    company_id TEXT NOT NULL REFERENCES companies(id),
    id TEXT NOT NULL,
    action TEXT NOT NULL,
    target_action TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN
      ('planned','authorized','dispatched','succeeded','failed','unknown','reconciling','unresolved')),
    attempted_by_appointment_id TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    rule_digest TEXT NOT NULL,
    consumed_approval_id TEXT,
    reserved_cost_units INTEGER NOT NULL DEFAULT 0 CHECK(reserved_cost_units >= 0),
    guard_key TEXT NOT NULL,
    transport_key TEXT,
    adapter_ref TEXT,
    evidence_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(company_id,id),
    FOREIGN KEY(company_id,attempted_by_appointment_id)
        REFERENCES appointments(company_id,id),
    -- Composition order: SQLitePolicyResolver (owner of policy_approvals)
    -- is constructed before this manager, as in every gateway fixture.
    FOREIGN KEY(company_id,consumed_approval_id)
        REFERENCES policy_approvals(company_id,id)
);
CREATE INDEX IF NOT EXISTS idx_attempts_guard_state
    ON operation_attempts(company_id,guard_key,state);
CREATE TRIGGER IF NOT EXISTS deny_attempt_delete
BEFORE DELETE ON operation_attempts
BEGIN
    SELECT RAISE(ABORT,'IMMUTABLE_ATTEMPT');
END;
-- Attempt identity/binding columns never change after insertion; only the
-- lifecycle columns (state, adapter_ref, evidence_ref, updated_at) move.
-- transport_key is recorded once at authorization (T-PR1, G-T4) and is
-- binding-immutable from then on.
CREATE TRIGGER IF NOT EXISTS immutable_attempt_binding
BEFORE UPDATE ON operation_attempts
BEGIN
    SELECT RAISE(ABORT,'IMMUTABLE_ATTEMPT_BINDING')
    WHERE NEW.action IS NOT OLD.action
       OR NEW.target_action IS NOT OLD.target_action
       OR NEW.resource_id IS NOT OLD.resource_id
       OR NEW.payload_sha256 IS NOT OLD.payload_sha256
       OR NEW.policy_version IS NOT OLD.policy_version
       OR NEW.rule_digest IS NOT OLD.rule_digest
       OR NEW.attempted_by_appointment_id IS NOT OLD.attempted_by_appointment_id
       OR NEW.consumed_approval_id IS NOT OLD.consumed_approval_id
       OR NEW.reserved_cost_units IS NOT OLD.reserved_cost_units
       OR NEW.guard_key IS NOT OLD.guard_key
       OR NEW.transport_key IS NOT OLD.transport_key;
END;
-- D-PR3: dedicated human reconciliation decisions (owner-approved design).
-- Provenance is append-only; exactly one consumption may bind a `reissue`
-- decision to the new attempt it authorizes.
CREATE TABLE IF NOT EXISTS operation_reconciliations (
    company_id TEXT NOT NULL REFERENCES companies(id),
    id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('reissue','abandon')),
    decided_by_appointment_id TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_by_attempt_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY(company_id,id),
    FOREIGN KEY(company_id,attempt_id)
        REFERENCES operation_attempts(company_id,id),
    FOREIGN KEY(company_id,decided_by_appointment_id)
        REFERENCES appointments(company_id,id)
);
CREATE INDEX IF NOT EXISTS idx_reconciliations_attempt_decision
    ON operation_reconciliations(company_id,attempt_id,decision);
CREATE TRIGGER IF NOT EXISTS immutable_reconciliation_decision
BEFORE UPDATE ON operation_reconciliations
BEGIN
    SELECT RAISE(ABORT,'IMMUTABLE_RECONCILIATION_DECISION')
    WHERE NEW.attempt_id IS NOT OLD.attempt_id
       OR NEW.decision IS NOT OLD.decision
       OR NEW.decided_by_appointment_id IS NOT OLD.decided_by_appointment_id
       OR NEW.policy_version IS NOT OLD.policy_version
       OR NEW.expires_at IS NOT OLD.expires_at
       OR NEW.created_at IS NOT OLD.created_at
       OR (OLD.consumed_by_attempt_id IS NOT NULL
           AND NEW.consumed_by_attempt_id IS NOT OLD.consumed_by_attempt_id);
END;
CREATE TRIGGER IF NOT EXISTS deny_reconciliation_decision_delete
BEFORE DELETE ON operation_reconciliations
BEGIN
    SELECT RAISE(ABORT,'IMMUTABLE_RECONCILIATION_DECISION');
END;
"""

ATTEMPT_TRANSITIONS = frozenset(
    {
        ('planned', 'authorized'),
        ('authorized', 'dispatched'),
        ('authorized', 'unknown'),  # T-PR1 recovery: no settled provider evidence
        ('dispatched', 'succeeded'),
        ('dispatched', 'failed'),
        ('dispatched', 'unknown'),
        ('unknown', 'reconciling'),
        ('reconciling', 'succeeded'),
        ('reconciling', 'failed'),
        ('reconciling', 'unresolved'),
    }
)

OUTCOMES = frozenset({'succeeded', 'failed', 'unknown'})
DECISIONS = frozenset({'reissue', 'abandon'})


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _guard_key(company: str, target_action: str, target_resource: str, target_payload: dict) -> str:
    """FIX-10 stable redispatch guard: attempt identity excluded by design."""
    return hashlib.sha256(
        canonical(
            {
                'company_id': company,
                'target_action': target_action,
                'target_resource': target_resource,
                'target_payload': target_payload,
            }
        ).encode('utf-8')
    ).hexdigest()


class ScriptedExternalAdapter:
    """Deterministic test adapter — the ONLY adapter implemented in M5.4/M5.5.

    Outcomes come from a host-side script per target action; dispatch()
    consumes the next scripted outcome. No network, no credentials, no real
    effects. status() reports recorded outcomes for future reconciliation;
    status_for_transport() is the recovery evidence source (G-T2): it looks
    attempts up by the pre-call transport identity, so a crash between the
    provider accepting a call and the ledger learning about it is resolvable.

    The scripted pseudo-outcome 'crash' models the T-PR1 crash window: the
    send is recorded in adapter history (evidence survives) and dispatch()
    then raises, aborting phase 2 deterministically.
    """

    PSEUDO_OUTCOMES = frozenset({'crash'})

    def __init__(self) -> None:
        self._script: dict[str, list[dict]] = {}
        self._status_override: dict[str, str] = {}
        self._history: list[dict] = []

    @staticmethod
    def transport_key(attempt_id: str) -> str:
        """Deterministic pre-call transport identity (G-T4).

        Derived from the attempt id and recorded on the attempt row during
        phase 1, BEFORE any external call — this is what makes a post-crash
        status query possible without knowing whether the call completed.
        """
        return 'IDEM-' + attempt_id

    def script(self, action: str, outcome: str) -> None:
        if outcome not in OUTCOMES | self.PSEUDO_OUTCOMES:
            raise ValueError('invalid scripted outcome')
        self._script.setdefault(action, []).append({'outcome': outcome})

    def script_status(self, adapter_ref: str, outcome: str) -> None:
        """Override the recorded status of one dispatched attempt.

        Models the external world changing after dispatch: a reconciliation
        query may observe a settled outcome the original dispatch could not.
        """
        if outcome not in OUTCOMES:
            raise ValueError('invalid scripted outcome')
        self._status_override[adapter_ref] = outcome

    def dispatch(self, attempt: dict) -> dict:
        queue = self._script.get(attempt['action'])
        if not queue:
            # A test-setup error, not an external outcome: propagates and
            # rolls the whole transaction back (fail closed, no trace).
            raise RuntimeError('no scripted outcome for ' + attempt['action'])
        item = queue.pop(0)
        adapter_ref = f'ADPT-{len(self._history) + 1:04d}'
        self._history.append(
            {
                'adapter_ref': adapter_ref,
                'action': attempt['action'],
                'outcome': 'unknown' if item['outcome'] == 'crash' else item['outcome'],
                'attempt_id': attempt.get('attempt_id'),
                'transport_key': attempt.get('transport_key'),
            }
        )
        if item['outcome'] == 'crash':
            raise RuntimeError('simulated crash after provider accepted ' + attempt['action'])
        return {'outcome': item['outcome'], 'adapter_ref': adapter_ref, 'evidence_ref': 'evidence:' + adapter_ref}

    def status(self, adapter_ref: str) -> dict | None:
        for item in self._history:
            if item['adapter_ref'] == adapter_ref:
                outcome = self._status_override.get(adapter_ref, item['outcome'])
                return {'outcome': outcome, 'adapter_ref': adapter_ref}
        return None

    def status_for_transport(self, transport_key: str) -> dict | None:
        """Recovery evidence source (G-T2): status by pre-call identity."""
        for item in self._history:
            if item.get('transport_key') == transport_key:
                outcome = self._status_override.get(item['adapter_ref'], item['outcome'])
                return {'outcome': outcome, 'adapter_ref': item['adapter_ref']}
        return None


class ExternalOperationManager:
    """Attempt lifecycle bookkeeping for external actions.

    The gateway re-enforces policy for `operation.dispatch` BEFORE invoking
    this manager; this class then records the attempt lifecycle (planned →
    authorized → dispatched → outcome) inside the caller's transaction.
    Budget semantics follow the owner-approved decisions: reserve at
    authorization, refund on `failed`, hold on `unknown` until reconciliation
    settles (D-PR2).
    """

    def __init__(self, store: Store, adapter: ExternalAdapter):
        if store.db.in_transaction:
            raise DomainError('OPERATIONS_INITIALIZE_OUTSIDE_TRANSACTION')
        self.store = store
        self.adapter = adapter
        initialize_schema(store.db, OPERATIONS_SCHEMA)

    def _transition(self, company: str, attempt_id: str, old: str, new: str, actor_ref: str, metadata: dict) -> None:
        row = self.store.db.execute(
            'SELECT state FROM operation_attempts WHERE company_id=? AND id=?', (company, attempt_id)
        ).fetchone()
        if row is None or row['state'] != old:
            raise DomainError('OPERATION_ATTEMPT_STALE')
        if (old, new) not in ATTEMPT_TRANSITIONS:
            raise DomainError('OPERATION_TRANSITION_INVALID')
        cursor = self.store.db.execute(
            '''UPDATE operation_attempts SET state=?, updated_at=?
               WHERE company_id=? AND id=? AND state=?''',
            (new, _now(), company, attempt_id, old),
        )
        if cursor.rowcount != 1:
            raise DomainError('OPERATION_ATTEMPT_STALE')
        self.store.audit(
            company, 'operation_attempt', attempt_id, 'operation.' + new, actor_ref, {'from': old, **metadata}
        )

    def authorize_dispatch(
        self,
        actor: Actor,
        payload: dict,
        policy_info: dict,
        receipt_key: str,
        *,
        command_action: str = 'operation.dispatch',
    ) -> str:
        """T-PR1 phase 1: authorize one attempt and commit it with the caller.

        Runs all guards (duplicate id, mid-flight, FIX-10), inserts the attempt
        as `planned`, transitions it to `authorized` and records the pre-call
        transport identity (G-T4) — all inside the caller's transaction, so the
        authorization is durable BEFORE any external call (G-T1). Budget is
        reserved here by the resolver and stays held until the attempt settles.
        """
        if not self.store.db.in_transaction:
            raise DomainError('POLICY_REQUIRES_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        intent = policy_info['intent']
        guard_key = _guard_key(company, payload['target_action'], payload['target_resource'], payload['target_payload'])
        if (
            self.store.db.execute(
                'SELECT 1 FROM operation_attempts WHERE company_id=? AND id=?', (company, attempt_id)
            ).fetchone()
            is not None
        ):
            raise DomainError('CONFLICT_ATTEMPT_EXISTS')
        # T-PR1: the two-phase shape creates mid-flight rest states; a second
        # same-key attempt must not authorize while one rests (its transport
        # key differs per attempt id, so the provider would see two effects).
        midflight = self.store.db.execute(
            '''SELECT 1 FROM operation_attempts
               WHERE company_id=? AND guard_key=? AND state IN ('authorized','dispatched')
               LIMIT 1''',
            (company, guard_key),
        ).fetchone()
        if midflight is not None:
            raise DomainError('OPERATION_MIDFLIGHT_ATTEMPT_EXISTS')
        # FIX-10: an unresolved ambiguity blocks its guard key until a recorded
        # human `reissue` decision has been consumed by creating a new attempt.
        # `abandon` is never consumable, so it blocks forever (D-PR3).
        prior = self.store.db.execute(
            '''SELECT a.id FROM operation_attempts a
               WHERE a.company_id=? AND a.guard_key=?
                 AND a.state IN ('unknown','reconciling','unresolved')
                 AND NOT EXISTS (
                     SELECT 1 FROM operation_reconciliations d
                     WHERE d.company_id=a.company_id AND d.attempt_id=a.id
                       AND d.decision='reissue'
                       AND d.consumed_by_attempt_id IS NOT NULL)
               LIMIT 1''',
            (company, guard_key),
        ).fetchone()
        if prior is not None:
            raise DomainError('OPERATION_UNRESOLVED_ATTEMPT_EXISTS')
        preflight = getattr(self.adapter, 'preflight', None)
        if callable(preflight):
            try:
                preflight(payload['target_action'])
            except ValueError as exc:
                raise DomainError(str(exc)) from exc
        transport_key = self.adapter.transport_key(attempt_id)
        now = _now()
        self.store.db.execute(
            '''INSERT INTO operation_attempts
            (company_id,id,action,target_action,resource_id,payload_sha256,state,
             attempted_by_appointment_id,policy_version,rule_digest,
             consumed_approval_id,reserved_cost_units,guard_key,transport_key,
             adapter_ref,evidence_ref,created_at,updated_at)
            VALUES (?,?,?,?,?,?,'planned',?,?,?,?,?,?,?,NULL,NULL,?,?)''',
            (
                company,
                attempt_id,
                command_action,
                payload['target_action'],
                payload['target_resource'],
                intent,
                actor.appointment_id,
                policy_info['policy_version'],
                policy_info['rule_digest'],
                policy_info.get('approval_id'),
                policy_info['reserved_cost_units'],
                guard_key,
                transport_key,
                now,
                now,
            ),
        )
        actor_ref = f'agent:{actor.agent_id}@{actor.appointment_id}'
        self._transition(
            company,
            attempt_id,
            'planned',
            'authorized',
            actor_ref,
            {
                'target_action': payload['target_action'],
                'resource_id': payload['target_resource'],
                'policy_version': policy_info['policy_version'],
                'transport_key': transport_key,
            },
        )
        return transport_key

    def execute_effect(self, actor: Actor, payload: dict, policy_info: dict) -> dict:
        """T-PR1 phase 2a: run the external effect OUTSIDE any transaction.

        The authorization commit is already durable; this call may crash,
        timeout or never return a settled outcome — every such case leaves the
        attempt resting mid-flight where `recover` resolves it from adapter
        status evidence alone. Owner decision Q2: at fixture level this runs
        synchronously right after the phase-1 commit; a real transport later
        swaps only this executor.
        """
        if self.store.db.in_transaction:
            raise DomainError('OPERATIONS_EFFECT_OUTSIDE_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        row = self.store.db.execute(
            '''SELECT target_action,resource_id,transport_key
               FROM operation_attempts WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if row is None or row['transport_key'] is None:
            raise DomainError('REFERENCE_ATTEMPT_NOT_FOUND')
        if row['target_action'] != payload['target_action'] or row['resource_id'] != payload['target_resource']:
            raise DomainError('OPERATION_ATTEMPT_STALE')
        return self.adapter.dispatch(
            {
                'action': row['target_action'],
                'attempt_id': attempt_id,
                'resource_id': row['resource_id'],
                'payload_digest': policy_info['intent'],
                'transport_key': row['transport_key'],
            }
        )

    def settle_dispatch(self, actor: Actor, payload: dict, call: dict, receipt_key: str) -> dict:
        """T-PR1 phase 2b: settle one dispatched attempt in a short transaction.

        Requires an attempt resting at `authorized`; applies the lifecycle
        transitions from the effect result and settles the budget (refund on
        `failed`, consume on `succeeded`, hold on `unknown`). The gateway
        writes the append-only receipt in this same transaction.
        """
        if not self.store.db.in_transaction:
            raise DomainError('POLICY_REQUIRES_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        row = self.store.db.execute(
            '''SELECT state,reserved_cost_units FROM operation_attempts
               WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if row is None or row['state'] != 'authorized':
            raise DomainError('OPERATION_ATTEMPT_STALE')
        cursor = self.store.db.execute(
            '''UPDATE operation_attempts SET adapter_ref=?, evidence_ref=?, updated_at=?
               WHERE company_id=? AND id=? AND state='authorized' ''',
            (call['adapter_ref'], call['evidence_ref'], _now(), company, attempt_id),
        )
        if cursor.rowcount != 1:
            raise DomainError('OPERATION_ATTEMPT_STALE')
        actor_ref = f'agent:{actor.agent_id}@{actor.appointment_id}'
        self._transition(
            company, attempt_id, 'authorized', 'dispatched', actor_ref, {'adapter_ref': call['adapter_ref']}
        )
        outcome = call['outcome']
        self._transition(company, attempt_id, 'dispatched', outcome, actor_ref, {'evidence_ref': call['evidence_ref']})
        if outcome == 'failed' and row['reserved_cost_units'] > 0:
            self.store.refund_policy_budget(company, row['reserved_cost_units'], actor_ref, attempt_id)
        # succeeded: cost consumed; unknown: held until reconciliation (D-PR2).
        return {
            'attempt_id': attempt_id,
            'state': outcome,
            'adapter_ref': call['adapter_ref'],
            'resource_id': payload['target_resource'],
        }

    def _is_network_adapter(self) -> bool:
        return bool(getattr(self.adapter, 'network_transport', False))

    def begin_reconcile(self, actor: Actor, payload: dict, receipt_key: str) -> dict:
        """Phase 1 (caller's transaction): move `unknown` -> `reconciling`.

        Resumable: an attempt already resting at `reconciling` (crash
        between phases) re-enters without a second transition. No adapter
        I/O happens here, so the BEGIN IMMEDIATE write lock is held only
        for this short bookkeeping commit.
        """
        if not self.store.db.in_transaction:
            raise DomainError('POLICY_REQUIRES_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        attempt = self.store.db.execute(
            '''SELECT state,adapter_ref FROM operation_attempts
               WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if attempt is None:
            raise DomainError('REFERENCE_ATTEMPT_NOT_FOUND')
        if attempt['state'] == 'unknown':
            actor_ref = f'agent:{actor.agent_id}@{actor.appointment_id}'
            self._transition(company, attempt_id, 'unknown', 'reconciling', actor_ref, {'receipt': receipt_key})
        elif attempt['state'] != 'reconciling':
            raise DomainError('OPERATION_RECONCILE_NOT_ALLOWED')
        return {'attempt_id': attempt_id, 'adapter_ref': attempt['adapter_ref']}

    def fetch_reconcile_evidence(self, actor: Actor, payload: dict) -> dict | None:
        """Phase 2a: adapter status lookup OUTSIDE any transaction."""
        if self.store.db.in_transaction:
            raise DomainError('OPERATIONS_EFFECT_OUTSIDE_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        row = self.store.db.execute(
            '''SELECT state,adapter_ref FROM operation_attempts
               WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if row is None or row['state'] != 'reconciling':
            raise DomainError('OPERATION_ATTEMPT_STALE')
        if row['adapter_ref'] is None:
            return None
        return self.adapter.status(row['adapter_ref'])

    def settle_reconcile(self, actor: Actor, payload: dict, evidence: dict | None, receipt_key: str) -> dict:
        """Phase 2b (caller's transaction): apply fetched evidence once."""
        if not self.store.db.in_transaction:
            raise DomainError('POLICY_REQUIRES_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        attempt = self.store.db.execute(
            '''SELECT state,reserved_cost_units FROM operation_attempts
               WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if attempt is None or attempt['state'] != 'reconciling':
            raise DomainError('OPERATION_ATTEMPT_STALE')
        actor_ref = f'agent:{actor.agent_id}@{actor.appointment_id}'
        if evidence is None or evidence['outcome'] == 'unknown':
            self._transition(
                company, attempt_id, 'reconciling', 'unresolved', actor_ref, {'reason': 'no_settled_evidence'}
            )
            return {'attempt_id': attempt_id, 'state': 'unresolved'}
        outcome = evidence['outcome']
        self._transition(
            company, attempt_id, 'reconciling', outcome, actor_ref, {'adapter_ref': evidence['adapter_ref']}
        )
        if outcome == 'failed' and attempt['reserved_cost_units'] > 0:
            self.store.refund_policy_budget(company, attempt['reserved_cost_units'], actor_ref, attempt_id)
        return {'attempt_id': attempt_id, 'state': outcome}

    def reconcile(self, actor: Actor, payload: dict, receipt_key: str) -> dict:
        """Legacy in-transaction reconcile for in-process fixture adapters.

        Network transports must use begin/fetch/settle via the gateway:
        their status call is blocking HTTP I/O and may never run while
        BEGIN IMMEDIATE is held (CWE-667/400).
        """
        if self._is_network_adapter():
            raise DomainError('OPERATIONS_RECONCILE_REQUIRES_TWO_PHASE')
        snapshot = self.begin_reconcile(actor, payload, receipt_key)
        evidence = self.adapter.status(snapshot['adapter_ref']) if snapshot['adapter_ref'] is not None else None
        return self.settle_reconcile(actor, payload, evidence, receipt_key)

    def decide(self, actor: Actor, payload: dict, policy_info: dict, receipt_key: str) -> dict:
        """Record the human reconciliation decision for one `unresolved` attempt.

        The gateway re-enforces the role-gated `operation.decide` policy before
        this runs (owner decision #2: trusted-host command, audited). This
        method only records provenance — it never dispatches or mutates the
        attempt. Decisions are one-shot provenance rows: `abandon` is final and
        keeps the FIX-10 guard blocked forever; a pending (unconsumed)
        `reissue` decision excludes further decisions until it is consumed.
        """
        if not self.store.db.in_transaction:
            raise DomainError('POLICY_REQUIRES_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        decision = payload['decision']
        if decision not in DECISIONS:
            raise DomainError('OPERATION_DECISION_INVALID')
        attempt = self.store.db.execute(
            '''SELECT state FROM operation_attempts WHERE company_id=? AND id=?''', (company, attempt_id)
        ).fetchone()
        if attempt is None:
            raise DomainError('REFERENCE_ATTEMPT_NOT_FOUND')
        if attempt['state'] != 'unresolved':
            # Decisions exist only for the terminal ambiguous state; anything
            # else already has settled evidence or is still reconciling.
            raise DomainError('OPERATION_DECIDE_NOT_ALLOWED')
        expires_at = self._expiry(payload['expires_at'])
        if expires_at <= datetime.now(UTC):
            # A decision that can never authorize a reissue is not provenance.
            raise DomainError('OPERATION_DECISION_EXPIRED')
        if (
            self.store.db.execute(
                '''SELECT 1 FROM operation_reconciliations
                   WHERE company_id=? AND attempt_id=? AND decision='abandon' ''',
                (company, attempt_id),
            ).fetchone()
            is not None
        ):
            raise DomainError('OPERATION_ATTEMPT_ABANDONED')
        pending_rows = self.store.db.execute(
            '''SELECT expires_at FROM operation_reconciliations
               WHERE company_id=? AND attempt_id=? AND decision='reissue'
                 AND consumed_by_attempt_id IS NULL''',
            (company, attempt_id),
        ).fetchall()
        now_dt = datetime.now(UTC)
        if any(self._expiry(r['expires_at']) > now_dt for r in pending_rows):
            raise DomainError('OPERATION_DECISION_ALREADY_PENDING')
        decision_id = payload['decision_id']
        if (
            self.store.db.execute(
                'SELECT 1 FROM operation_reconciliations WHERE company_id=? AND id=?', (company, decision_id)
            ).fetchone()
            is not None
        ):
            raise DomainError('CONFLICT_DECISION_EXISTS')
        self.store.db.execute(
            '''INSERT INTO operation_reconciliations
            (company_id,id,attempt_id,decision,decided_by_appointment_id,
             policy_version,expires_at,consumed_by_attempt_id,created_at)
            VALUES (?,?,?,?,?,?,?,NULL,?)''',
            (
                company,
                decision_id,
                attempt_id,
                decision,
                actor.appointment_id,
                policy_info['policy_version'],
                expires_at.isoformat(),
                _now(),
            ),
        )
        actor_ref = f'agent:{actor.agent_id}@{actor.appointment_id}'
        self.store.audit(
            company,
            'operation_attempt',
            attempt_id,
            'operation.decision_recorded',
            actor_ref,
            {
                'decision_id': decision_id,
                'decision': decision,
                'policy_version': policy_info['policy_version'],
                'receipt': receipt_key,
            },
        )
        return {'decision_id': decision_id, 'attempt_id': attempt_id, 'decision': decision}

    def reissue(self, actor: Actor, payload: dict, policy_info: dict, receipt_key: str) -> dict:
        """Consume a pending `reissue` decision and dispatch a NEW attempt.

        The gateway re-enforces the role-gated `operation.reissue` policy
        (grant scoped to the exact external resource) before this runs — that
        enforcement IS the fresh `planned → authorized` evaluation for the new
        attempt, run at reissue time inside the same transaction. The decision
        is consumed atomically with the new attempt: a downstream failure
        rolls the consumption back, leaving the decision pending (fail closed).
        The old attempt stays `unresolved` forever; the new attempt carries a
        new id and the same stable guard key by construction.
        """
        if not self.store.db.in_transaction:
            raise DomainError('POLICY_REQUIRES_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        decision_id = payload['decision_id']
        new_attempt_id = payload['new_attempt_id']
        if new_attempt_id == attempt_id:
            raise DomainError('CONFLICT_ATTEMPT_EXISTS')
        attempt = self.store.db.execute(
            '''SELECT state,guard_key FROM operation_attempts
               WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if attempt is None:
            raise DomainError('REFERENCE_ATTEMPT_NOT_FOUND')
        if attempt['state'] != 'unresolved':
            raise DomainError('OPERATION_REISSUE_NOT_ALLOWED')
        new_key = _guard_key(company, payload['target_action'], payload['target_resource'], payload['target_payload'])
        if new_key != attempt['guard_key']:
            # A reissue redoes the SAME ambiguous effect under fresh
            # authorization; a different payload is simply a new attempt, not
            # a redispatch of this one, and must not consume this decision.
            raise DomainError('OPERATION_REISSUE_GUARD_MISMATCH')
        decision = self.store.db.execute(
            '''SELECT attempt_id,decision,policy_version,expires_at,consumed_by_attempt_id
               FROM operation_reconciliations WHERE company_id=? AND id=?''',
            (company, decision_id),
        ).fetchone()
        if (
            decision is None
            or decision['attempt_id'] != attempt_id
            or decision['decision'] != 'reissue'
            or decision['consumed_by_attempt_id'] is not None
        ):
            raise DomainError('OPERATION_DECISION_NOT_PENDING')
        if decision['policy_version'] != policy_info['policy_version']:
            raise DomainError('OPERATION_DECISION_POLICY_CHANGED')
        if self._expiry(decision['expires_at']) <= datetime.now(UTC):
            raise DomainError('OPERATION_DECISION_EXPIRED')
        cursor = self.store.db.execute(
            '''UPDATE operation_reconciliations SET consumed_by_attempt_id=?
               WHERE company_id=? AND id=? AND decision='reissue'
                 AND consumed_by_attempt_id IS NULL''',
            (new_attempt_id, company, decision_id),
        )
        if cursor.rowcount != 1:
            raise DomainError('OPERATION_DECISION_NOT_PENDING')
        actor_ref = f'agent:{actor.agent_id}@{actor.appointment_id}'
        self.store.audit(
            company,
            'operation_attempt',
            attempt_id,
            'operation.reissue_decision_consumed',
            actor_ref,
            {'decision_id': decision_id, 'new_attempt_id': new_attempt_id, 'receipt': receipt_key},
        )
        # T-PR1 phase 1: the consumption and the new attempt's authorization
        # commit together; the re-dispatched effect settles post-commit via
        # execute_effect + settle_dispatch on the new attempt (owner Q2).
        new_payload = {
            'attempt_id': new_attempt_id,
            'target_action': payload['target_action'],
            'target_resource': payload['target_resource'],
            'target_payload': payload['target_payload'],
        }
        self.authorize_dispatch(actor, new_payload, policy_info, receipt_key, command_action='operation.reissue')
        return {'reissued_to': new_attempt_id, 'decision_id': decision_id}

    def begin_recover(self, actor: Actor, payload: dict, receipt_key: str) -> dict:
        """Phase 1 (caller's transaction): validate + snapshot mid-flight state.

        No transition and no adapter I/O: a crash after this commit leaves
        the attempt at `authorized`/`dispatched`, so recovery is retryable.
        """
        if not self.store.db.in_transaction:
            raise DomainError('POLICY_REQUIRES_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        row = self.store.db.execute(
            '''SELECT state,transport_key,adapter_ref,reserved_cost_units
               FROM operation_attempts WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if row is None:
            raise DomainError('REFERENCE_ATTEMPT_NOT_FOUND')
        if row['state'] not in ('authorized', 'dispatched'):
            raise DomainError('OPERATION_RECOVER_NOT_ALLOWED')
        return {
            'attempt_id': attempt_id,
            'state': row['state'],
            'transport_key': row['transport_key'],
            'adapter_ref': row['adapter_ref'],
            'reserved_cost_units': row['reserved_cost_units'],
        }

    def fetch_recover_evidence(self, actor: Actor, payload: dict) -> dict | None:
        """Phase 2a: status-by-transport-key lookup OUTSIDE any transaction."""
        if self.store.db.in_transaction:
            raise DomainError('OPERATIONS_EFFECT_OUTSIDE_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        row = self.store.db.execute(
            '''SELECT state,transport_key FROM operation_attempts
               WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if row is None or row['state'] not in ('authorized', 'dispatched'):
            raise DomainError('OPERATION_ATTEMPT_STALE')
        if row['transport_key'] is None:
            return None
        return self.adapter.status_for_transport(row['transport_key'])

    def settle_recover(self, actor: Actor, payload: dict, evidence: dict | None, receipt_key: str) -> dict:
        """Phase 2b (caller's transaction): apply recovery evidence once.

        Recovery NEVER re-dispatches (owner decision #2): settled evidence
        applies the missing lifecycle transitions and settles the budget;
        no/ambiguous evidence maps the attempt to `unknown`, entering the
        existing human-gated reconcile/decide path unchanged.
        """
        if not self.store.db.in_transaction:
            raise DomainError('POLICY_REQUIRES_TRANSACTION')
        company = actor.company_id
        attempt_id = payload['attempt_id']
        row = self.store.db.execute(
            '''SELECT state,transport_key,adapter_ref,reserved_cost_units
               FROM operation_attempts WHERE company_id=? AND id=?''',
            (company, attempt_id),
        ).fetchone()
        if row is None:
            raise DomainError('REFERENCE_ATTEMPT_NOT_FOUND')
        if row['state'] not in ('authorized', 'dispatched'):
            raise DomainError('OPERATION_RECOVER_NOT_ALLOWED')
        from_state = row['state']
        actor_ref = f'agent:{actor.agent_id}@{actor.appointment_id}'
        if evidence is not None and evidence['outcome'] in ('succeeded', 'failed'):
            outcome = evidence['outcome']
            if row['adapter_ref'] is None:
                self.store.db.execute(
                    '''UPDATE operation_attempts
                       SET adapter_ref=?, evidence_ref=?, updated_at=?
                       WHERE company_id=? AND id=?''',
                    (evidence['adapter_ref'], 'evidence:' + evidence['adapter_ref'], _now(), company, attempt_id),
                )
            if row['state'] == 'authorized':
                self._transition(
                    company,
                    attempt_id,
                    'authorized',
                    'dispatched',
                    actor_ref,
                    {'adapter_ref': evidence['adapter_ref'], 'recovered': True},
                )
            self._transition(
                company,
                attempt_id,
                'dispatched',
                outcome,
                actor_ref,
                {'evidence_ref': 'evidence:' + evidence['adapter_ref'], 'recovered': True},
            )
            if outcome == 'failed' and row['reserved_cost_units'] > 0:
                self.store.refund_policy_budget(company, row['reserved_cost_units'], actor_ref, attempt_id)
            result_state = outcome
        else:
            if evidence is not None and evidence.get('adapter_ref') is not None and row['adapter_ref'] is None:
                self.store.db.execute(
                    '''UPDATE operation_attempts
                       SET adapter_ref=?, evidence_ref=?, updated_at=?
                       WHERE company_id=? AND id=?''',
                    (evidence['adapter_ref'], 'evidence:' + evidence['adapter_ref'], _now(), company, attempt_id),
                )
            self._transition(company, attempt_id, row['state'], 'unknown', actor_ref, {'reason': 'no_settled_evidence'})
            result_state = 'unknown'
        self.store.audit(
            company,
            'operation_attempt',
            attempt_id,
            'operation.recovered',
            actor_ref,
            {'from': from_state, 'to': result_state, 'receipt': receipt_key},
        )
        return {'attempt_id': attempt_id, 'state': result_state, 'recovered': True}

    def recover(self, actor: Actor, payload: dict, receipt_key: str) -> dict:
        """Legacy in-transaction recovery for in-process fixture adapters.

        Network transports must use begin/fetch/settle via the gateway:
        their status call is blocking HTTP I/O and may never run while
        BEGIN IMMEDIATE is held (CWE-667/400).
        """
        if self._is_network_adapter():
            raise DomainError('OPERATIONS_RECOVER_REQUIRES_TWO_PHASE')
        snapshot = self.begin_recover(actor, payload, receipt_key)
        evidence = (
            self.adapter.status_for_transport(snapshot['transport_key'])
            if snapshot['transport_key'] is not None
            else None
        )
        return self.settle_recover(actor, payload, evidence, receipt_key)

    @staticmethod
    def _expiry(value: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError) as exc:
            raise DomainError('OPERATION_DECISION_INVALID_EXPIRY') from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise DomainError('OPERATION_DECISION_INVALID_EXPIRY')
        return parsed
