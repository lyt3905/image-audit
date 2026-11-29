from datetime import datetime, timezone
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from mye_c_automation.scheduled_audit import inside_window, pending_product_ids, poll, run_scheduled_audit


class PendingReader:
    def __init__(self, ids):
        self.ids = ids

    def account_fingerprint(self):
        return 'fixture-account'

    def current_shop(self):
        return 7

    def call(self, path):
        from urllib.parse import parse_qs, urlsplit
        query = parse_qs(urlsplit(path).query)
        self.assert_pending(query)
        size, page = int(query['size'][0]), int(query['page'][0])
        ids = self.ids[(page - 1) * size:page * size]
        return {'data': dict(page=page, size=size, total=len(self.ids),
                             items=[dict(status='PENDING', id=pid) for pid in ids])}

    def assert_pending(self, query):
        assert query['status'] == ['PENDING']


class ScheduledAuditTests(unittest.TestCase):
    def test_review_report_keeps_missing_detail_without_reporting_a_main_image_limit(self):
        from mye_c_automation.job_manager import atomic_json
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = 'JOB_' + 'a' * 32
            ledger = root / 'ledger' / 'scheduled-image-audit.json'
            ledger.parent.mkdir()
            path = root / 'jobs' / job
            path.mkdir(parents=True)
            atomic_json(ledger, dict(shop=7, products={'1': dict(status='DEFERRED', job_id=job)}))
            atomic_json(path / 'process_result.json', dict(pid=1, shop=7, deferred_items=[
                dict(target={}, reasons=['EXISTING_IMAGE_STRUCTURE_REQUIRES_REVIEW'])]))
            atomic_json(path / 'audit_product.json', dict(images={'main': list(range(7)), 'detail': []}))
            policy = path / 'automation_policy_summary.json'
            for accepts_excess in (True, False):
                atomic_json(policy, {'config': {'allow_main_excess_in_scheduled_audit': accepts_excess}})
                report = run_scheduled_audit(data_dir=root, review_report_only=True)
                text = Path(report['review_report']).read_text(encoding='utf-8')
                self.assertIn('\u7f3a\u5c11\u8be6\u60c5\u56fe', text)
                self.assertNotIn('\u4e3b\u56fe\u6570\u91cf\u8d85\u8fc7 6 \u5f20', text)

    def test_review_report_rebuilds_from_local_jobs_without_site_access(self):
        from mye_c_automation.job_manager import atomic_json
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / 'ledger' / 'scheduled-image-audit.json'
            ledger.parent.mkdir()
            job = 'JOB_' + 'a' * 32
            job_path = root / 'jobs' / job
            job_path.mkdir(parents=True)
            (job_path / 'report.md').write_text('Job details', encoding='utf-8')
            Image.new('RGB',(20,20),'black').save(job_path / 'original.bin',format='PNG')
            Image.new('RGB',(20,20),'white').save(job_path / 'candidate.png')
            atomic_json(job_path / 'full_inventory.json', dict(contents={'source': dict(file='original.bin')},
                occurrences=[dict(id='MAIN_000',pool='main',index=0,sha256='source')]))
            atomic_json(job_path / 'full_ai_judgements.json', {'source': dict(decision='REMOVE_TEXT',
                observation=dict(reason='Visible <store> watermark'), raw_response='PRIVATE_REASONING')})
            atomic_json(job_path / 'v2_quality.json', dict(items=[dict(source_sha256='source',action='REMOVE_TEXT',
                attempt=1,ok=False,quality_status='FAIL_WATERMARK_REMAINS',repair=dict(output_path='candidate.png'),
                judgement=dict(results=[dict(reason='Letters remain',checks=dict(overlay_removed=False))]))]))
            atomic_json(job_path / 'process_result.json', dict(pid=5421, shop=7, deferred_items=[
                dict(target={}, reasons=['SKU_IMAGE_POOL_EMPTY'])]))
            atomic_json(job_path / 'audit_product.json', dict(images={'sku': []}, skus=[
                dict(skuImageUrl='first'), dict(imageUrl='second')]))
            state = dict(shop=7, products={'5421': dict(status='DEFERRED', job_id=job),
                                           '5422': dict(status='AUTO_VERIFIED')})
            atomic_json(ledger, state)

            with patch('mye_c_automation.scheduled_audit._reader', side_effect=AssertionError('online access')):
                report = run_scheduled_audit(data_dir=root, review_report_only=True)
                self.assertEqual(report['review_count'], 1)
                rendered = Path(report['review_report']).read_text(encoding='utf-8')
                self.assertIn('5421', rendered)
                self.assertIn('商品级 SKU 图片列表为空', rendered)
                self.assertIn('2/2 个 SKU 规格有图片引用', rendered)
                self.assertIn(f'../jobs/{job}/report.md', rendered)
                self.assertNotIn('5422', rendered)
                gallery = Path(report['review_gallery']).read_text(encoding='utf-8')
                self.assertEqual(gallery.count('data:image/jpeg;base64,'), 2)
                self.assertIn('Visible &lt;store&gt; watermark', gallery)
                self.assertIn('Letters remain', gallery)
                self.assertIn('去水印尝试 1', gallery)
                self.assertNotIn('PRIVATE_REASONING', gallery)
                summary_path = job_path / 'process_result.json'
                summary = dict(pid=5421, shop=7, independent_verification={'ok': True}, deferred_items=[
                    dict(target={}, reasons=['SKU_IMAGE_POOL_EMPTY'])])
                atomic_json(summary_path, summary)
                self.assertEqual(run_scheduled_audit(data_dir=root, review_report_only=True)['review_count'], 0)
                summary['deferred_items'].append(dict(target={}, reasons=['SKU_REFERENCE_MISSING']))
                atomic_json(summary_path, summary)
                report = run_scheduled_audit(data_dir=root, review_report_only=True)
                rendered = Path(report['review_report']).read_text(encoding='utf-8')
                self.assertEqual(report['review_count'], 1)
                self.assertIn('SKU 规格未挂图片', rendered)
                self.assertNotIn('商品级 SKU 图片列表为空', rendered)
                state['products']['5421']['status'] = 'AUTO_VERIFIED'
                atomic_json(ledger, state)
                self.assertEqual(run_scheduled_audit(data_dir=root, review_report_only=True)['review_count'], 0)

    def test_targeted_rerun_continues_after_partial_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            reader = PendingReader([])
            poll(path, reader, 7, self.fail, limit=5)
            reader.ids = [1, 2, 3]
            poll(path, reader, 7, lambda *_: dict(status='BLOCKED_FATAL'), limit=1)
            calls = []

            def run(pid, resume, created):
                calls.append((pid, resume))
                return dict(status='PARTIALLY_AUTO_FIXED' if pid == 1 else 'AUTO_VERIFIED')

            result = poll(path, reader, 7, run, limit=5, product_ids=[1, 2])
            self.assertEqual(calls, [(1, None), (2, None)])
            self.assertEqual(result['status'], 'OK')

    def test_baseline_check_updates_review_membership_without_a_rerun(self):
        from mye_c_automation.job_manager import atomic_json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'ledger' / 'scheduled-image-audit.json'
            path.parent.mkdir()
            atomic_json(path, dict(account='fixture-account', shop=7, products={
                '1': dict(status='DEFERRED', job_id='old-job'),
                '2': dict(status='DEFERRED'),
            }))
            reader = PendingReader([2])
            poll(path, reader, 7, self.fail, limit=5, baseline_only=True)
            report = run_scheduled_audit(data_dir=root, review_report_only=True)
            self.assertEqual(report['review_count'], 1)
            self.assertNotIn('商品 1', Path(report['review_report']).read_text(encoding='utf-8'))
            self.assertIn('old-job', path.read_text(encoding='utf-8'))

    def test_outside_window_requires_explicit_manual_run(self):
        with patch('mye_c_automation.scheduled_audit.inside_window', return_value=False), \
             patch('mye_c_automation.scheduled_audit.config_root', side_effect=ValueError('test configuration reached')):
            self.assertEqual(run_scheduled_audit()['status'], 'OUTSIDE_WINDOW')
            with self.assertRaisesRegex(ValueError, 'test configuration reached'):
                run_scheduled_audit(run_now=True)

    def test_beijing_window(self):
        cases = [(1, 29, False), (1, 30, True), (12, 59, True), (13, 0, True), (13, 1, False)]
        for hour, minute, expected in cases:
            with self.subTest(hour=hour, minute=minute):
                self.assertEqual(inside_window(datetime(2026, 11, 20, hour, minute, tzinfo=timezone.utc)), expected)

    def test_all_pages_are_read_and_drift_is_rejected(self):
        reader = PendingReader([3, 2, 1])
        self.assertEqual(pending_product_ids(reader, 7, page_size=2), [1, 2, 3])
        reader.ids = [3, 2, 3]
        with self.assertRaisesRegex(ValueError, 'PENDING_LIST_DRIFT'):
            pending_product_ids(reader, 7, page_size=2)

    def test_baseline_recovery_and_partial_results_are_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            reader = PendingReader([5, 6])
            calls = []

            def run(pid, resume, created):
                calls.append((pid, resume))
                if resume:
                    return dict(status='AUTO_VERIFIED', job_id=resume)
                created(f'job-{pid}')
                return dict(status='APPLY_UNKNOWN' if pid == 7 else 'PARTIALLY_AUTO_FIXED', job_id=f'job-{pid}')

            def scan():
                return poll(path, reader, 7, run, limit=5)

            self.assertEqual(scan()['status'], 'BASELINE_CREATED')
            reader.ids = [8, 7, 6, 5]
            result = scan()
            self.assertEqual(result['status'], 'RECOVERY_REQUIRED')
            self.assertTrue(result['halted'])
            self.assertEqual(calls, [(7, None)])
            reader.ids = [8, 6, 5]
            scan()
            scan()
            self.assertEqual(calls, [(7, None), (7, 'job-7'), (8, None)])

    def test_failed_scan_does_not_create_partial_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            with patch('mye_c_automation.scheduled_audit.pending_product_ids', side_effect=ValueError('drift')):
                with self.assertRaisesRegex(ValueError, 'drift'):
                    poll(path, PendingReader([]), 7, self.fail, limit=1)
            self.assertFalse(path.exists())

    def test_interrupted_job_resumes_with_original_job_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            reader = PendingReader([1])
            poll(path, reader, 7, self.fail, limit=1)
            reader.ids.append(2)

            def interrupted(pid, resume, created):
                created('original-job')
                raise KeyboardInterrupt()

            with self.assertRaises(KeyboardInterrupt):
                poll(path, reader, 7, interrupted, limit=1)

            def recover(pid, resume, created):
                self.assertEqual((pid, resume), (2, 'original-job'))
                return dict(status='PARTIALLY_AUTO_FIXED')

            self.assertEqual(poll(path, reader, 7, recover, limit=1)['items'][0]['job_id'], 'original-job')
            self.assertEqual(poll(path, reader, 7, self.fail, limit=1)['items'], [])

    def test_prejob_failure_does_not_starve_later_products(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            reader = PendingReader([])
            poll(path, reader, 7, self.fail, limit=1)
            reader.ids = [1, 2, 3]
            calls = []

            def run(pid, resume, created):
                calls.append(pid)
                if pid == 1:
                    raise ConnectionError()
                return dict(status='AUTO_VERIFIED')

            poll(path, reader, 7, run, limit=3)
            poll(path, reader, 7, run, limit=3)
            self.assertEqual(calls, [1, 2, 3, 1])

    def test_pending_list_failure_does_not_prevent_save_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'state.json'
            reader = PendingReader([])
            poll(path, reader, 7, self.fail, limit=1)
            reader.ids = [1]

            def start(pid, resume, created):
                created('saved-job')
                return dict(status='APPLY_UNKNOWN')

            poll(path, reader, 7, start, limit=1)

            def recover(pid, resume, created):
                self.assertEqual((pid, resume), (1, 'saved-job'))
                return dict(status='AUTO_VERIFIED')

            with patch('mye_c_automation.scheduled_audit.pending_product_ids', side_effect=ConnectionError):
                result = poll(path, reader, 7, recover, limit=1)
            self.assertEqual(result['reason'], 'PENDING_SCAN_FAILED')
            self.assertEqual(result['items'][0]['status'], 'AUTO_VERIFIED')
