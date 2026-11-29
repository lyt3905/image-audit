from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mye_c_automation.account_coordination import account_lock
from mye_c_automation.browser_audit import run_browser_audit
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.one_command import _load
from mye_c_automation.scheduled_audit import run_scheduled_audit
from test_scheduled_audit import PendingReader


class BrowserAuditTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.job = self.root / 'downloads' / 'audit-fixture'
        self.config = self.root / 'config'
        self.config.mkdir()
        self.data = self.root / 'data'
        (self.data / 'ledger').mkdir(parents=True)
        self.ledger = self.data / 'ledger' / 'scheduled-image-audit.json'
        atomic_json(self.ledger, dict(account='fixture-account', shop=7, products={'1': {'status': 'BASELINE'}}))
        atomic_json(self.config / 'site.local.json', dict(base='https://fixture.invalid'))
        self.policy = self.config / 'automation.local.json'
        from mye_c_automation.resources import resource_path
        example = _load(resource_path('config/automation.v1.example.json'))
        atomic_json(self.policy, dict(example, enabled=True, shop_allowlist=[7], max_products_per_run=5))
        self.reader = PendingReader([1, *range(10, 23)])

    def invoke(self, worker, shop=7):
        with patch('mye_c_automation.scheduled_audit._reader', return_value=self.reader), \
                patch('mye_c_automation.scheduled_audit.process_product', side_effect=worker):
            return run_browser_audit(expected_shop=shop, job_dir=self.job, config_dir=self.config, data_dir=self.data)

    def test_freezes_snapshot_and_delivers_each_round_of_5_5_3(self):
        rounds = {}
        def work(url, **kwargs):
            pid = int(url.rsplit('/', 1)[1])
            status = _load(self.job / 'status.json')
            rounds.setdefault(status['round'], []).append(pid)
            self.assertEqual('running', status['state'])
            self.reader.ids.append(1000 + pid)
            return dict(status='REVIEW_REQUIRED' if pid == 13 else 'AUTO_VERIFIED')

        result = self.invoke(work)
        self.assertEqual({1:list(range(10, 15)), 2:list(range(15, 20)), 3:list(range(20, 23))}, rounds)
        self.assertEqual(('done', 13, 13, 1, 'index.html'),
                         tuple(result[k] for k in ['state','total','processed','review','report']))
        self.assertIn('商品 22', (self.job/'index.html').read_text(encoding='utf-8'))
        self.assertNotIn('browser_batch', _load(self.ledger))
        self.assertEqual(self.invoke(self.fail), result)

    def test_uncertain_write_pauses_both_queues_until_original_job_is_verified(self):
        self.reader.ids = [1, 10, 11, 12]
        calls = []
        original = 'JOB_' + 'a' * 32

        def work(url, **kwargs):
            pid = int(url.rsplit('/', 1)[1])
            calls.append((pid, kwargs['resume']))
            if pid == 11 and not kwargs['resume']:
                kwargs['on_job_created'](original)
                return dict(status='APPLY_UNKNOWN', job_id=original)
            return dict(status='AUTO_VERIFIED')

        result = self.invoke(work)
        self.assertEqual(('paused', False, 1, 1),
                         tuple(result[k] for k in ('state', 'finished', 'processed', 'review')))
        self.assertEqual([(10, None), (11, None)], calls)
        self.assertTrue(_load(self.ledger)['products']['11']['resume'])
        self.reader.ids.append(22)
        with patch('mye_c_automation.scheduled_audit._reader', return_value=self.reader), \
                patch('mye_c_automation.scheduled_audit.process_product', side_effect=self.fail):
            scheduled = run_scheduled_audit(run_now=True, config_dir=self.config, data_dir=self.data)
        self.assertTrue(scheduled['halted'])
        self.assertEqual('done', self.invoke(work)['state'])
        self.assertEqual([(10, None), (11, None), (11, original), (12, None)], calls)

    def test_shop_change_stops_batch_and_preserves_the_same_product_for_resume(self):
        self.reader.ids = [1, 10, 11]
        calls = []

        def work(url, **kwargs):
            calls.append(int(url.rsplit('/', 1)[1]))
            if len(calls) == 1:
                raise ValueError('SHOP_CONTEXT_CHANGED')
            return dict(status='CLEAN')

        self.assertEqual(self.invoke(work)['state'], 'paused')
        self.assertEqual(calls, [10])
        self.assertEqual(self.invoke(work)['state'], 'done')
        self.assertEqual(calls, [10, 10, 11])

    def test_unexpected_halt_preserves_original_job_while_scheduled_runs_other_products(self):
        self.reader.ids = [1, 10, 11]
        first = 'JOB_' + 'b' * 32
        def interrupt(url, **kwargs):
            kwargs['on_job_created'](first)
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.invoke(interrupt)
        self.reader.ids.append(22)
        scheduled_calls = []
        def scheduled_worker(url, **kwargs):
            scheduled_calls.append((url, kwargs['resume']))
            return dict(status='AUTO_VERIFIED')
        with patch('mye_c_automation.scheduled_audit._reader', return_value=self.reader), \
                patch('mye_c_automation.scheduled_audit.process_product', side_effect=scheduled_worker):
            scheduled = run_scheduled_audit(run_now=True, config_dir=self.config, data_dir=self.data)
        self.assertEqual('OK', scheduled['status'])
        self.assertEqual([('https://fixture.invalid/products/22', None)], scheduled_calls)
        self.assertEqual(2, scheduled['browser_reserved_count'])
        (self.job / 'queue.json').unlink()
        calls = []
        def resume(url, **kwargs):
            calls.append((int(url.rsplit('/', 1)[1]), kwargs['resume']))
            return dict(status='AUTO_VERIFIED')
        self.assertEqual('done', self.invoke(resume)['state'])
        self.assertEqual([(10, first), (11, None)], calls)

    def test_interruption_before_final_ledger_write_uses_same_job(self):
        self.reader.ids = [1, 10]
        first = 'JOB_' + 'c' * 32
        calls = []
        def worker(url, **kwargs):
            calls.append(kwargs['resume'])
            if not kwargs['resume']:
                kwargs['on_job_created'](first)
            return dict(status='AUTO_VERIFIED')
        def interrupted_write(path, doc):
            if doc.get('browser_batch', {}).get('results'):
                raise KeyboardInterrupt()
            atomic_json(path, doc)
        with patch('mye_c_automation.scheduled_audit.atomic_json', side_effect=interrupted_write):
            with self.assertRaises(KeyboardInterrupt):
                self.invoke(worker)
        self.assertEqual('STARTED', _load(self.ledger)['products']['10']['status'])
        self.assertEqual('done', self.invoke(worker)['state'])
        self.assertEqual([None, first], calls)

    def test_terminal_failed_item_is_not_written_again_or_reported_as_success(self):
        self.reader.ids = [1, 10, 11]
        calls = []
        def worker(url, **kwargs):
            pid = int(url.rsplit('/', 1)[1])
            calls.append(pid)
            return dict(status='FAILED' if pid == 10 else 'AUTO_VERIFIED')
        terminal = self.invoke(worker)
        self.assertEqual(('error', False, True, 2, 'index.html'),
                         tuple(terminal[k] for k in ('state', 'retryable', 'finished', 'processed', 'report')))
        self.assertEqual([10, 11], calls)
        self.assertEqual(terminal, self.invoke(self.fail))
        self.assertNotIn('browser_batch', _load(self.ledger))

    def test_report_failure_does_not_restart_a_completed_queue(self):
        self.reader.ids = [1, 10]
        with patch('mye_c_automation.browser_audit._write_report', side_effect=OSError('disk unavailable')):
            parts = self.invoke(lambda *_args, **_kwargs: dict(status='AUTO_VERIFIED'))
        self.assertEqual(('error', True, False, None),
                         tuple(parts[k] for k in ('state', 'retryable', 'finished', 'report')))
        with patch('mye_c_automation.scheduled_audit._reader', side_effect=AssertionError('unexpected network call')):
            final = run_browser_audit(expected_shop=7, job_dir=self.job, config_dir=self.config, data_dir=self.data)
        self.assertEqual(('done', True, 'index.html'),
                         tuple(final[k] for k in ('state', 'finished', 'report')))

    def test_report_embeds_sanitized_local_image_evidence(self):
        from PIL import Image
        self.reader.ids = [1, 10]
        original = 'JOB_' + 'd' * 32
        folder = self.data / 'jobs' / original
        folder.mkdir(parents=True)
        atomic_json(folder / 'job.json', dict(shop_id=7, pid=10))
        Image.new('RGB', (20, 20), 'white').save(folder / 'original.png')
        atomic_json(folder / 'full_inventory.json', dict(
            contents={'source': {'file': 'original.png'}},
            occurrences=[dict(id='MAIN_000', pool='main', index=0, sha256='source')],
        ))
        atomic_json(folder / 'full_ai_judgements.json', {'source': {'decision': 'REVIEW',
            'observation': {'reason': '<unsafe>'}, 'raw_response': 'PRIVATE_REASONING'}})
        def worker(url, **kwargs):
            kwargs['on_job_created'](original)
            return dict(status='REVIEW_REQUIRED')
        self.assertEqual('done', self.invoke(worker)['state'])
        html = (self.job / 'index.html').read_text(encoding='utf-8')
        self.assertIn('data:image/jpeg;base64,', html)
        self.assertIn('&lt;unsafe&gt;', html)
        self.assertNotIn('PRIVATE_REASONING', html)
        self.assertNotIn('../jobs/', html)

    def test_scheduled_lock_contention_does_not_touch_site(self):
        with account_lock('scheduled-image-audit', directory=self.data/'ledger', timeout=0), \
                patch('mye_c_automation.scheduled_audit._reader', side_effect=AssertionError('unexpected network call')):
            result = run_browser_audit(expected_shop=7, job_dir=self.job, config_dir=self.config, data_dir=self.data)
        self.assertEqual('paused', result['state'])
        self.assertTrue(result['retryable'])

    def test_shop_mismatch_stops_before_writing_or_creating_job(self):
        from unittest.mock import Mock
        reader = Mock()
        reader.current_shop.return_value = 4
        self.reader = reader
        original = self.ledger.read_bytes()
        result = self.invoke(self.fail)
        self.assertEqual('paused', result['state'])
        self.assertTrue(result['retryable'])
        reader.call.assert_not_called()
        self.assertEqual(original, self.ledger.read_bytes())

    def test_no_products_still_outputs_report(self):
        self.reader.ids = [1]
        result = self.invoke(self.fail)
        self.assertEqual(('done', 0, 0, 'index.html'), tuple(result[k] for k in ['state','total','processed','report']))
        self.assertIn('无新商品', (self.job/'index.html').read_text(encoding='utf-8'))

