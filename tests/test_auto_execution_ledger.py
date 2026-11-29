import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from mye_c_automation.account_coordination import account_lock, execution_scope
from mye_c_automation.execution_ledger import ExecutionLedger, bind_existing_ledger

class LedgerTests(unittest.TestCase):
    def test_explicit_runtime_root_keeps_old_jobs_recoverable(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / 'startup'
            active = Path(folder) / 'custom'
            with patch.dict('os.environ', {'MYEC_DATA_ROOT': str(base)}):
                with closing(ExecutionLedger()) as old:
                    old.claim('account', 7, 1, 'JOB_old', 'before', 'operation')
                    old.begin_side_effect('account', 7, 1, 'JOB_old')
                with execution_scope(active), patch.dict('os.environ', {'MYEC_DATA_ROOT': str(active)}):
                    with account_lock('account'):
                        for root in (base, active):
                            self.assertEqual(len(list((root / 'ledger' / 'execution_locks').glob('*.lock'))), 1)
                    with bind_existing_ledger('account', 7, 1), closing(ExecutionLedger()) as ledger:
                        self.assertEqual(ledger.claim('account', 7, 1, 'JOB_new', 'new', 'other')['status'], 'APPLY_UNKNOWN')
                    with bind_existing_ledger('account', 7, 2), closing(ExecutionLedger()) as ledger:
                        self.assertTrue(ledger.claim('account', 7, 2, 'JOB_new', 'before', 'operation')['ok'])
                    with closing(ExecutionLedger()) as primary:
                        primary.claim('account', 7, 1, 'JOB_conflict', 'before', 'operation')
                    with self.assertRaisesRegex(ValueError, 'EXECUTION_LEDGER_CONFLICT'):
                        with bind_existing_ledger('account', 7, 1):
                            self.fail('conflicting prior writes must block a new job')
                    with bind_existing_ledger('account', 7, 1, 'JOB_old'), closing(ExecutionLedger()) as ledger:
                        ledger.finish('account', 7, 1, 'JOB_old', 'AUTO_VERIFIED')
                with closing(ExecutionLedger()) as old:
                    self.assertEqual(old.state('account', 7, 1, 'JOB_old'), 'AUTO_VERIFIED')
                    self.assertIsNone(old.latest('account', 7, 2))

    def test_unknown_write_blocks_new_job_for_same_pid(self):
        with tempfile.TemporaryDirectory() as root:
            ledger=ExecutionLedger(Path(root)/'ledger.sqlite')
            self.assertTrue(ledger.claim('account',7,1,'JOB_a','before','operation')['ok'])
            ledger.begin_side_effect('account',7,1,'JOB_a')
            blocked=ledger.claim('account',7,1,'JOB_b','different','other')
            self.assertFalse(blocked['ok']);self.assertEqual(blocked['previous_job_id'],'JOB_a')
            self.assertEqual(blocked['status'],'APPLY_UNKNOWN');ledger.close()
    def test_completed_operation_is_not_replayed_from_same_snapshot(self):
        with tempfile.TemporaryDirectory() as root:
            ledger=ExecutionLedger(Path(root)/'ledger.sqlite')
            ledger.claim('account',7,1,'JOB_a','before','operation')
            ledger.finish('account',7,1,'JOB_a','AUTO_VERIFIED')
            self.assertFalse(ledger.claim('account',7,1,'JOB_b','before','operation')['ok'])
            self.assertTrue(ledger.claim('account',7,1,'JOB_c','new-before','new-operation')['ok'])
            ledger.close()
