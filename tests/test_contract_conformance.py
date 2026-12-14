"""Contract-vs-schema conformance for contracts/core-rc1.yaml (#52/#54).

Dependency-free subset parser for the `canonical_states` section (the
contract file is a reviewed YAML document, not runtime config). The test
asserts the implemented schema never invents states outside the contract
and pins the exact known drift in KNOWN_GAPS, so any change to either
side fails loudly until #54 closes the gap deliberately.
"""

import re
import tempfile
import unittest
from pathlib import Path

from company_os.operations import ExternalOperationManager, ScriptedExternalAdapter
from company_os.policy_store import SQLitePolicyResolver
from company_os.store import Store
from company_os.workflow import Workflows

CONTRACT = Path(__file__).resolve().parents[1] / 'contracts' / 'core-rc1.yaml'

# entity -> (table, column) carrying the state CHECK in SQLite.
MAPPING = {
    'task': ('tasks', 'state'),
    'delegation': ('delegations', 'state'),
    'company': ('companies', 'state'),
    'operation_attempt': ('operation_attempts', 'state'),
    'review_decision': ('reviews', 'decision'),
    'approval': ('policy_approvals', 'status'),
    # report_version has no state column in the current schema (reports are
    # immutable submitted versions); tracked in KNOWN_GAPS below.
}

# Contract states intentionally not yet reachable in the fixture schema.
# Mirrors the #54 milestone plan; update only with a #54 change.
KNOWN_GAPS = {
    'delegation': {'proposed', 'fulfilled', 'rejected', 'expired', 'terminated'},
    'company': {'provisioning', 'provisioning_failed'},
    'approval': {'draft', 'cancelled'},
    'review_decision': {'rejected'},
    'report_version': {'draft', 'submitted'},
}


def parse_canonical_states(text: str) -> dict[str, set[str]]:
    states: dict[str, set[str]] = {}
    in_section = False
    current = None
    for line in text.splitlines():
        if re.match(r'^canonical_states:\s*$', line):
            in_section = True
            continue
        if in_section:
            if line and not line.startswith((' ', '\t')):
                break
            entity = re.match(r'^  ([a-z_]+):\s*$', line)
            if entity:
                current = entity.group(1)
                states[current] = set()
                continue
            item = re.match(r'^  - (\S+)\s*$', line)
            if item and current is not None:
                states[current].add(item.group(1))
    return states


def schema_states(db, table: str, column: str) -> set[str]:
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if row is None:
        raise AssertionError(table)
    match = re.search(rf"{column}\b[^,)]*CHECK\(\s*{column} IN\s*\(([^)]*)\)\)", row[0], re.IGNORECASE | re.DOTALL)
    if match is None:
        raise AssertionError((table, column))
    return {v.strip().strip("'\"") for v in match.group(1).split(',') if v.strip()}


class ContractConformanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'contract.db', fixture_bootstrap=True)
        self.store.bootstrap('C', [('P', 'core.ceo@1', None, 'A', 'APT')])
        Workflows(self.store)
        SQLitePolicyResolver(self.store)
        ExternalOperationManager(self.store, ScriptedExternalAdapter())
        self.contract = parse_canonical_states(CONTRACT.read_text(encoding='utf-8'))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_contract_parses_all_entities(self):
        self.assertEqual(set(self.contract), set(MAPPING) | {'report_version'})

    def test_schema_states_never_exceed_contract(self):
        for entity, (table, column) in MAPPING.items():
            implemented = schema_states(self.store.db, table, column)
            self.assertTrue(
                implemented <= self.contract[entity],
                f'{entity}: schema invents non-contract states {implemented - self.contract[entity]}',
            )

    def test_known_gaps_match_exactly(self):
        gaps = {}
        for entity, (table, column) in MAPPING.items():
            implemented = schema_states(self.store.db, table, column)
            missing = self.contract[entity] - implemented
            if missing:
                gaps[entity] = missing
        gaps['report_version'] = set(self.contract['report_version'])
        self.assertEqual(gaps, KNOWN_GAPS)


if __name__ == '__main__':
    unittest.main()
