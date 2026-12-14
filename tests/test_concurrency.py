"""Multi-connection SQLite concurrency regressions (#52).

Two independent Store connections on one file-backed (WAL) database:
BEGIN IMMEDIATE serializes writers, so a second writer blocks on
busy_timeout until the first commits, and receipt idempotency conflicts
resolve deterministically instead of corrupting state.
"""

import tempfile
import threading
import unittest
from pathlib import Path

from company_os.store import DomainError, Store


class MultiConnectionConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'concurrent.db'
        self.a = Store(self.path, fixture_bootstrap=True)
        self.a.bootstrap('C', [('P', 'core.ceo@1', None, 'AGT', 'APT')])
        self.b = Store(self.path)

    def tearDown(self):
        self.a.close()
        self.b.close()
        self.tmp.cleanup()

    def test_second_writer_blocks_until_first_commits(self):
        entered = threading.Event()
        finished = threading.Event()
        errors = []

        def writer():
            # sqlite3 connections are thread-bound: each writer thread
            # opens its own Store on the same file.
            store_b = Store(self.path)
            try:
                with store_b.tx():
                    entered.set()
                    store_b.db.execute("INSERT INTO companies(id,state) VALUES ('B-CO','active')")
                finished.set()
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)
            finally:
                store_b.close()

        with self.a.tx():
            self.a.db.execute("INSERT INTO companies(id,state) VALUES ('A-CO','active')")
            thread = threading.Thread(target=writer, daemon=True)
            thread.start()
            # B may enter its tx context object, but its BEGIN IMMEDIATE
            # must wait for A's write lock (busy_timeout), so the insert
            # cannot commit while A still holds the transaction open.
            self.assertFalse(finished.wait(timeout=0.5))
        thread.join(timeout=5)
        self.assertTrue(finished.is_set())
        self.assertEqual(errors, [])
        rows = {r[0] for r in self.a.db.execute("SELECT id FROM companies WHERE id IN ('A-CO','B-CO')")}
        self.assertEqual(rows, {'A-CO', 'B-CO'})

    def test_receipt_digest_conflict_is_deterministic(self):
        with self.a.tx():
            self.a.save_receipt('C', 'key-1', 'CreateTask', 'digest-1', {'ok': 1})
        # Same connection replay returns the committed result.
        with self.b.tx():
            self.assertEqual(self.b.receipt('C', 'key-1', 'CreateTask', 'digest-1'), {'ok': 1})
            with self.assertRaises(DomainError) as caught:
                self.b.receipt('C', 'key-1', 'CreateTask', 'digest-OTHER')
        self.assertEqual(caught.exception.code, 'IDEMPOTENCY_CONFLICT')

    def test_concurrent_audit_writes_do_not_lose_rows(self):
        errors = []

        def audit_many(tag):
            store = Store(self.path)
            try:
                for i in range(10):
                    with store.tx():
                        store.audit('C', 'probe', tag, 'probe.written', 'agent:test', {'i': i})
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)
            finally:
                store.close()

        threads = [threading.Thread(target=audit_many, args=(t,), daemon=True) for t in ('A', 'B')]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        count = self.a.db.execute("SELECT count(*) FROM audit_events WHERE event_type='probe.written'").fetchone()[0]
        self.assertEqual(count, 20)


if __name__ == '__main__':
    unittest.main()
