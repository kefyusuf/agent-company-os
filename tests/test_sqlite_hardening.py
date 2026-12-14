"""SQLite hardening regressions for #48: WAL/versioning, indexes,
append-only triggers, DDL guards, budget encapsulation and two-phase
reconcile/recover (no adapter I/O under BEGIN IMMEDIATE)."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from company_os.operations import ExternalOperationManager, ScriptedExternalAdapter
from company_os.policy_store import SQLitePolicyResolver
from company_os.store import DomainError, Store
from company_os.workflow import Workflows


class RecordingAdapter(ScriptedExternalAdapter):
    """Scripted adapter that records whether status I/O ran inside a tx."""

    network_transport = True

    def __init__(self, store):
        super().__init__()
        self._store = store
        self.status_in_tx = []

    def status(self, adapter_ref):
        self.status_in_tx.append(self._store.db.in_transaction)
        return super().status(adapter_ref)

    def status_for_transport(self, transport_key):
        self.status_in_tx.append(self._store.db.in_transaction)
        return super().status_for_transport(transport_key)


class SqliteHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'hardening.db',
                           fixture_bootstrap=True)
        self.actor = self.store.bootstrap('C', [
            ('P-CEO', 'core.ceo@1', None, 'AGT-CEO', 'APT-CEO')])
        self.workflows = Workflows(self.store)
        # Composition order: the resolver owns policy_approvals, the FK
        # parent of operation_attempts.consumed_approval_id.
        SQLitePolicyResolver(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_file_backed_db_uses_wal_full_sync_and_user_version(self):
        db = self.store.db
        self.assertEqual(
            db.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')
        # synchronous=FULL is reported as 2.
        self.assertEqual(db.execute('PRAGMA synchronous').fetchone()[0], 2)
        self.assertGreaterEqual(
            db.execute('PRAGMA user_version').fetchone()[0], 1)

    def test_hot_path_indexes_exist(self):
        names = {r[0] for r in self.store.db.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        for expected in ('idx_tasks_parent', 'idx_audit_company_event',
                         'idx_delegations_parent_state', 'idx_reports_task'):
            self.assertIn(expected, names)
        adapter = ScriptedExternalAdapter()
        ExternalOperationManager(self.store, adapter)
        names = {r[0] for r in self.store.db.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertIn('idx_attempts_guard_state', names)
        self.assertIn('idx_reconciliations_attempt_decision', names)

    def test_audit_and_receipt_rows_are_append_only(self):
        db = self.store.db
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE audit_events SET payload='x' WHERE event_id=1")
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("DELETE FROM audit_events WHERE event_id=1")
        db.execute("INSERT INTO command_receipts VALUES "
                   "('C','k1','CreateTask','d','{}')")
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE command_receipts SET result='x' "
                       "WHERE company_id='C' AND key='k1'")
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("DELETE FROM command_receipts "
                       "WHERE company_id='C' AND key='k1'")

    def test_schema_init_inside_transaction_fails_closed(self):
        with self.store.tx():
            with self.assertRaises(DomainError) as caught:
                Workflows(self.store)
        self.assertEqual(caught.exception.code,
                         'SCHEMA_INITIALIZE_OUTSIDE_TRANSACTION')

    def _authorized_attempt(self, adapter, attempt_id='ATT-H1'):
        manager = ExternalOperationManager(self.store, adapter)
        info = {'intent': 'sha256:intent', 'policy_version': 'pol@1',
                'rule_digest': 'digest', 'approval_id': None,
                'reserved_cost_units': 0}
        payload = {'attempt_id': attempt_id,
                   'target_action': 'external.demo',
                   'target_resource': 'external:demo',
                   'target_payload': {'x': 1}}
        with self.store.tx():
            manager.authorize_dispatch(self.actor, payload, info, 'k-' + attempt_id)
        return manager, payload, info

    def test_attempt_delete_denied_and_negative_reservation_rejected(self):
        adapter = ScriptedExternalAdapter()
        _manager, _payload, _info = self._authorized_attempt(adapter)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.db.execute(
                "DELETE FROM operation_attempts WHERE company_id='C' AND id='ATT-H1'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.db.execute(
                """INSERT INTO operation_attempts
                   (company_id,id,action,target_action,resource_id,payload_sha256,
                    state,attempted_by_appointment_id,policy_version,rule_digest,
                    reserved_cost_units,guard_key,created_at,updated_at)
                   VALUES ('C','ATT-NEG','operation.dispatch','external.demo',
                    'external:demo','sha256:x','planned','APT-CEO','pol@1','d',
                    -1,'g','t','t')""")

    def test_two_phase_recover_fetches_outside_transaction(self):
        adapter = RecordingAdapter(self.store)
        adapter.script('external.demo', 'succeeded')
        manager, payload, info = self._authorized_attempt(adapter, 'ATT-H2')
        # Simulate the phase-2 effect crash window: provider accepted the
        # call (scripted history recorded via dispatch) but no settlement.
        adapter.dispatch({'action': 'external.demo', 'attempt_id': 'ATT-H2',
                          'resource_id': 'external:demo',
                          'payload_digest': 'sha256:intent',
                          'transport_key': manager.adapter.transport_key('ATT-H2')})
        with self.store.tx():
            manager.begin_recover(self.actor, payload, 'rcv-1')
        with self.assertRaises(DomainError) as caught:
            with self.store.tx():
                manager.fetch_recover_evidence(self.actor, payload)
        self.assertEqual(caught.exception.code,
                         'OPERATIONS_EFFECT_OUTSIDE_TRANSACTION')
        evidence = manager.fetch_recover_evidence(self.actor, payload)
        self.assertEqual(adapter.status_in_tx, [False])
        with self.store.tx():
            result = manager.settle_recover(
                self.actor, payload, evidence, 'rcv-1')
        self.assertEqual(result['state'], 'succeeded')

    def test_network_adapter_legacy_in_tx_reconcile_rejected(self):
        adapter = RecordingAdapter(self.store)
        adapter.script('external.demo', 'unknown')
        manager, payload, info = self._authorized_attempt(adapter, 'ATT-H3')
        # Drive the attempt to `unknown` through the two-phase settle path.
        call = manager.execute_effect(self.actor, payload, info)
        with self.store.tx():
            manager.settle_dispatch(self.actor, payload, call, 'k-att-h3')
        with self.store.tx():
            with self.assertRaises(DomainError) as caught:
                manager.reconcile(self.actor, payload, 'rec-legacy')
        self.assertEqual(caught.exception.code,
                         'OPERATIONS_RECONCILE_REQUIRES_TWO_PHASE')
        with self.store.tx():
            manager.begin_reconcile(self.actor, payload, 'rec-1')
        evidence = manager.fetch_reconcile_evidence(self.actor, payload)
        self.assertEqual(adapter.status_in_tx, [False])
        with self.store.tx():
            result = manager.settle_reconcile(
                self.actor, payload, evidence, 'rec-1')
        self.assertEqual(result['state'], 'unresolved')


if __name__ == '__main__':
    unittest.main()
