import json
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from mye_c_automation.desktop import AuditWindow, format_log_line, process_command, shop_profiles
from mye_c_automation.one_command import process_batch
from mye_c_automation.resources import resource_path


class DesktopCommandTests(unittest.TestCase):
    def test_pending_watermark_button_opens_review_without_a_product_id(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        self.addCleanup(root.destroy)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            window = AuditWindow(root, directory, directory)
            self.assertEqual(window.pending_watermarks_button.cget('text'), '审核待确认水印')
            with patch('mye_c_automation.desktop.subprocess.Popen') as start:
                window.pending_watermarks_button.invoke()
            self.assertEqual(start.call_args.args[0][-2:], ['watermark-library', 'review'])
            self.assertEqual(start.call_args.kwargs['env']['MYEC_CONFIG_DIR'], str(directory))

    def test_selected_shop_changes_both_configuration_and_data_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'config'
            data = Path(tmp) / 'data'
            shop62 = base / 'shops' / '4'
            shop62.mkdir(parents=True)
            for path in (base, shop62):
                (path / 'site.local.json').write_text('{"base":"https://store.example/"}', encoding='utf8')
            with patch('mye_c_automation.desktop.config_root', side_effect=lambda value=None, **kw: value or base), \
                 patch('mye_c_automation.desktop.data_root', side_effect=lambda value=None, **kw: value or data):
                profiles, initial = shop_profiles(shop62, None)
            self.assertEqual(initial, '62 店')
            self.assertEqual(profiles['shana1'], (7, base, data))
            shop, config, destination = profiles[initial]
            command = process_command('5474,5511', config, shop=shop, data_directory=destination, audit_only=True)
            self.assertEqual(command[command.index('--data-root')+1], str(data / 'shops' / '4'))
            self.assertEqual(command[-3:], ['--shop', '4', '--select-shop'])

    def test_id_and_url_use_same_existing_read_only_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            (config / 'site.local.json').write_text(
                json.dumps({'base': 'https://store.example:8443/'}), encoding='utf-8'
            )
            url = 'https://store.example:8443/products/5182'
            command = process_command(' 5182 ', config, audit_only=True)
            self.assertEqual(process_command(url, config, audit_only=True), command)
            self.assertEqual(command[1:], [
                '-u', '-m', 'mye_c_automation', 'process', url,
                '--config-dir', str(config), '--audit-only',
            ])
            self.assertNotIn('--audit-only', process_command('5182', config))

    def test_mixed_batch_normalizes_and_deduplicates_in_input_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            (config / 'site.local.json').write_text(
                json.dumps({'base': 'https://store.example/'}), encoding='utf-8'
            )
            (config / 'automation.local.json').write_bytes(
                resource_path('config/automation.v2.example.json').read_bytes()
            )
            command = process_command(
                '5182\nhttps://store.example/products/5182/，5183, https://store.example/products/5184',
                config,
            )
            self.assertEqual(command[4:], [
                'process-batch',
                'https://store.example/products/5182',
                'https://store.example/products/5183',
                'https://store.example/products/5184',
                '--config-dir', str(config),
            ])

    def test_gui_accepts_more_than_one_wave(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            (config / 'site.local.json').write_text('{"base":"https://store.example/"}', encoding='utf-8')
            (config / 'automation.local.json').write_bytes(
                resource_path('config/automation.v2.example.json').read_bytes()
            )
            self.assertEqual(process_command('1,2,3,4,5,1', config)[4], 'process-batch')
            command = process_command(','.join(map(str, range(1, 16))), config)
            self.assertEqual(len(command[5:command.index('--config-dir')]), 15)

    def test_error_log_decodes_chinese_message(self):
        line = json.dumps({'status': 'ERROR', 'message': '每批最多 5 件。'})
        self.assertEqual(format_log_line(line), '错误：每批最多 5 件。\n')
        self.assertEqual(format_log_line('普通进度\n'), '普通进度\n')

    def test_batch_json_is_displayed_as_short_completion_summary(self):
        line = json.dumps({
            'schema': 'auto-batch/v1',
            'items': [{'result': {'status': 'AUTO_VERIFIED', 'details': 'x' * 10000}}],
            'halted': True, 'not_started': [7, 8],
        })
        summary = format_log_line(line)
        self.assertIn('已返回 1 件结果', summary)
        self.assertIn('未启动 2 件', summary)
        self.assertLess(len(summary), 200)

    def test_rejects_invalid_input_before_starting_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            (config / 'site.local.json').write_text(
                json.dumps({'base': 'https://store.example/'}), encoding='utf-8'
            )
            for value in ('', '0', '--audit-only', 'https://other.example/products/5182'):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    process_command(value, config)


class ProductBatchTests(unittest.TestCase):
    def test_background_reviews_release_a_slot_while_another_product_is_busy(self):
        from threading import Event
        for status, skipped in [('DISCOVERY_QUEUED',[1]), ('FINAL_REVIEW_QUEUED',[])]:
            with self.subTest(status=status):
                third_started=Event()
                def run(url,**options):
                    if url==self.urls[0]:
                        return {'status':status}
                    if url==self.urls[1]:
                        self.assertTrue(third_started.wait(2))
                    else:
                        third_started.set()
                    return {'status':'AUTO_VERIFIED'}
                with patch('mye_c_automation.one_command._reader',return_value=Mock(current_shop=lambda:7)), \
                     patch('mye_c_automation.one_command._run_batch_product',side_effect=run):
                    batch=process_batch(self.urls,config_dir=self.config)
                self.assertFalse(batch['halted'])
                self.assertEqual(batch['skipped_ids'],skipped)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name)
        (self.config / 'site.local.json').write_text('{"base":"https://store.example/"}', encoding='utf-8')
        self.policy = json.loads(resource_path('config/automation.v2.example.json').read_text(encoding='utf-8'))
        self.policy.update(enabled=True, max_products_per_run=2, pid_allowlist=list(range(1, 16)))
        (self.config / 'automation.local.json').write_text(json.dumps(self.policy), encoding='utf-8')
        self.urls = [f'https://store.example/products/{pid}' for pid in (1, 2, 3)]

    def test_batches_use_full_flow_in_order_and_stop_before_third_product(self):
        def run(url, **options):
            if url == self.urls[1]:
                return {'status': 'APPLY_UNKNOWN', 'job_id': 'JOB_pending'}
            return {'status': 'AUTO_VERIFIED'}
        with patch('mye_c_automation.one_command._reader', return_value=Mock(current_shop=lambda: 7)), \
             patch('mye_c_automation.one_command._run_batch_product', side_effect=run) as process:
            batch = process_batch(self.urls, config_dir=self.config)
        self.assertTrue(batch['halted'])
        self.assertEqual(batch['not_started'], [3])
        self.assertCountEqual([call.args[0] for call in process.call_args_list], self.urls[:2])
        for call in process.call_args_list:
            self.assertEqual(call.kwargs['shop'], 7)
            self.assertEqual(call.kwargs['product_count'], 2)
            self.assertFalse(call.kwargs['audit_only'])

    def test_batch_uses_shared_policy_even_with_old_product_file(self):
        scoped = self.config / 'products' / '3'
        scoped.mkdir(parents=True)
        (scoped / 'automation.local.json').write_text(
            json.dumps(dict(self.policy, max_products_per_run=1)), encoding='utf-8'
        )
        with patch('mye_c_automation.one_command._reader', return_value=Mock(current_shop=lambda: 7)), \
             patch('mye_c_automation.one_command._run_batch_product', return_value={'status': 'AUTO_VERIFIED'}) as process:
            batch = process_batch(self.urls, config_dir=self.config)
        self.assertFalse(batch['halted'])
        self.assertEqual(process.call_count, 3)

    def test_batch_finishes_later_products_and_lists_watermark_queue(self):
        def run(url, **options):
            if url == self.urls[0]:
                return {'status': 'DEFERRED', 'watermark_review': {'pending_style_ids': ['found-1']}}
            if url == self.urls[1]:
                return {'status': 'PARTIALLY_AUTO_FIXED', 'watermark_review': {'pending_style_ids': ['found-1','found-2']}}
            return {'status': 'AUTO_VERIFIED'}
        with patch('mye_c_automation.one_command._reader', return_value=Mock(current_shop=lambda: 7)), \
             patch('mye_c_automation.one_command._run_batch_product', side_effect=run):
            batch=process_batch(self.urls,config_dir=self.config)
        self.assertFalse(batch['halted'])
        self.assertEqual(batch['not_started'],[])
        self.assertEqual([row['pid'] for row in batch['items']],[1,2,3])
        summary=format_log_line(json.dumps(batch))
        self.assertIn('2 条待确认水印记录',summary)
        self.assertIn('商品 1、2',summary)
        self.assertIn('审核待确认水印',summary)

    def test_fifteen_products_run_as_three_waves_of_five(self):
        from threading import Barrier

        (self.config / 'automation.local.json').write_text(
            json.dumps(dict(self.policy, max_products_per_run=5)), encoding='utf-8'
        )
        started = []
        finished = []
        barrier = Barrier(5, timeout=4)
        urls = [f'https://store.example/products/{pid}' for pid in range(1, 16)]
        def run(url, **options):
            number = int(url.rsplit('/', 1)[1])
            self.assertEqual(options['product_count'], 5)
            self.assertTrue(set(range(1, (number - 1) // 5 * 5 + 1)).issubset(finished))
            started.append(number)
            barrier.wait()
            finished.append(number)
            return {'status': 'AUTO_VERIFIED'}
        with patch('mye_c_automation.one_command._reader', return_value=Mock(current_shop=lambda: 7)), \
             patch('mye_c_automation.one_command._run_batch_product', side_effect=run):
            batch = process_batch(urls, config_dir=self.config)
        self.assertFalse(batch['halted'])
        self.assertCountEqual(started, range(1, 16))
        self.assertEqual([item['pid'] for item in batch['items']], list(range(1, 16)))

    def test_same_account_audits_overlap(self):
        from concurrent.futures import ThreadPoolExecutor
        from functools import partial
        from threading import Barrier

        from mye_c_automation.account_coordination import account_lock
        from mye_c_automation.automation_policy import AutomationPolicy
        from mye_c_automation.job_manager import JobManager
        from mye_c_automation.workflow_runner import run_automatic

        class Writer:
            def account_fingerprint(self):
                return 'a' * 64

        class AuditReached(Exception):
            pass

        manager = JobManager(self.config / 'jobs')
        jobs = [manager.create(pid, 7, {}, mode='auto_apply', image_workflow='v2') for pid in (1, 2)]
        barrier = Barrier(2, timeout=4)

        def audit(*args, **kwargs):
            barrier.wait()
            raise AuditReached

        execute = partial(
            run_automatic, manager, policy=AutomationPolicy(self.policy), writer=Writer(),
            auditor=audit, full_audit_reader=object(), parallel_audit=True,
        )
        local_lock = partial(account_lock, directory=self.config / 'locks')
        with patch('mye_c_automation.account_coordination.account_lock', local_lock), \
             patch('mye_c_automation.full_product_audit.run_full_audit', side_effect=audit), \
             patch('mye_c_automation.auto_workflow.report'), ThreadPoolExecutor(2) as workers:
            futures = [workers.submit(execute, job) for job in jobs]
            for future in futures:
                with self.assertRaises(AuditReached):
                    future.result(timeout=8)

    def test_unauthorized_queue_lists_blocked_ids_before_connecting(self):
        with patch('mye_c_automation.one_command._reader') as reader, \
             self.assertRaisesRegex(ValueError, '16, 17'):
            process_batch(self.urls + [
                'https://store.example/products/16', 'https://store.example/products/17',
            ], config_dir=self.config)
        reader.assert_not_called()

    def test_waiting_batch_emits_progress_before_a_slow_worker_finishes(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from threading import Event

        heartbeat = Event()

        class Log(StringIO):
            def write(self, value):
                if '仍在处理' in value:
                    heartbeat.set()
                return super().write(value)

        def slow_worker(*args, **kwargs):
            if not heartbeat.wait(timeout=4):
                raise AssertionError('No progress while worker was running')
            return {'status': 'AUTO_VERIFIED'}

        with redirect_stderr(Log()), \
             patch('mye_c_automation.one_command.BATCH_PROGRESS_INTERVAL', 0.05), \
             patch('mye_c_automation.one_command._reader', return_value=Mock(current_shop=lambda: 7)), \
             patch('mye_c_automation.one_command._run_batch_product', side_effect=slow_worker):
            result = process_batch(self.urls[:2], config_dir=self.config)
        self.assertTrue(heartbeat.is_set())
        self.assertFalse(result['halted'])
