import unittest
from mye_c_automation.automation_policy import AutomationPolicy
from test_auto_decision import CONFIG
from mye_c_automation.batch_scheduler import run_batch

class BatchTests(unittest.TestCase):
    def test_one_three_ten_products(self):
        for count in (1,3,10):
            calls=[]
            result=run_batch(list(range(1,count+1)),7,AutomationPolicy(CONFIG),lambda pid,shop: calls.append(pid) or {'status':'AUTO_VERIFIED'})
            self.assertEqual(calls,list(range(1,count+1)));self.assertFalse(result['halted'])
    def test_unknown_write_halts_remaining(self):
        calls=[]
        result=run_batch([1,2,3],7,AutomationPolicy(CONFIG),lambda pid,shop:calls.append(pid) or {'status':'APPLY_UNKNOWN' if pid==1 else 'CLEAN'})
        self.assertEqual(calls,[1]);self.assertTrue(result['halted']);self.assertEqual(result['not_started'],[2,3])

    def test_pending_status_is_skipped(self):
        for status in ('TRANSLATION_PENDING','RESERVED'):
            with self.subTest(status=status):
                result=run_batch([1,2],7,AutomationPolicy(CONFIG),lambda *_:{'technical_status':status})
                self.assertFalse(result['halted'])
                self.assertEqual(result['not_started'],[])
                self.assertEqual(result['skipped_ids'],[1,2])
    def test_failure_isolated_unless_integrity_fatal(self):
        result=run_batch([1,2,3],7,AutomationPolicy(CONFIG),lambda pid,shop:{'status':'DEFERRED' if pid==2 else 'AUTO_VERIFIED'})
        self.assertEqual(len(result['items']),3)
        result=run_batch([1,2,3],7,AutomationPolicy(CONFIG),lambda pid,shop:{'status':'BLOCKED_FATAL'})
        self.assertEqual(len(result['items']),1);self.assertTrue(result['halted'])
    def test_parallel_entry_starts_next_group_after_product_failure(self):
        import json
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from mye_c_automation.one_command import process_batch

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / 'site.local.json').write_text(json.dumps({'base': 'https://fake'}), encoding='utf-8')
            (path / 'automation.local.json').write_text(json.dumps(CONFIG), encoding='utf-8')
            urls = [f'https://fake/products/{pid}' for pid in range(1, 7)]

            def run(url, **options):
                return {'status': 'FAILED' if url.endswith('/1') else 'CLEAN'}

            with patch('mye_c_automation.one_command._reader', return_value=SimpleNamespace(current_shop=lambda: 7)), \
                 patch('mye_c_automation.one_command._run_batch_product', side_effect=run):
                result = process_batch(urls, config_dir=path, shop=7)
            self.assertFalse(result['halted'])
            self.assertEqual(result['skipped_ids'], [1])
            self.assertEqual([row['pid'] for row in result['items']], list(range(1, 7)))

    def test_oversized_and_duplicate_batches_rejected_before_any_job(self):
        for pids in ([1,1],list(range(1,12))):
            calls=[]
            with self.assertRaises(ValueError):run_batch(pids,7,AutomationPolicy(CONFIG),lambda *args:calls.append(args))
            self.assertFalse(calls)
