"""A foreground watermark job can hand off formal work exactly once."""
from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from mye_c_automation.job_manager import JobManager, atomic_json
from mye_c_automation import watermark_continuation as queue


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / 'data'
        self.cfg = Path(tmp.name) / 'cfg'
        self.cfg.mkdir()
        self.manager = JobManager(self.data / 'jobs')
        patches = [patch.object(queue, 'shared_gate_root', return_value=self.data / 'gate'),
                   patch.object(queue, 'wake')]
        for mock in patches:
            mock.start()
            self.addCleanup(mock.stop)

    def parent(self, pid, mode='auto_apply', rules=None):
        options = dict(image_workflow='v2', fake_watermark_rules=rules,
                       model_budget={'usage_source':'FAKE_TRANSPORT'}) if rules is not None else {}
        job = self.manager.create(pid, 7, {}, mode=mode, **options)
        job = self.manager.bind_account(job['job_id'], 'a' * 64)
        job = self.manager.bind_input(job['job_id'], {'id': pid, 'title': 'fixture'})
        work = self.manager.directory(job['job_id'])
        atomic_json(work / 'process_invocation.json', dict(url='https://fixture/products/'+str(pid),
                    config_directory=str(self.cfg), policy_sha256='b'*64, scheduled_account=None))
        return work, job

    def put(self, parent):
        return queue.enqueue(*parent, config_dir=self.cfg, data_dir=self.data)

    def test_durable_dedup_for_same_snapshot_and_no_recursive_dispatch(self):
        parent = self.parent(4163)
        first = self.put(parent)
        self.assertEqual(self.put(self.parent(4163))['result'], first['result'])
        with patch('mye_c_automation.one_command.process_product', return_value={'status':'AUTO_VERIFIED'}) as run:
            queue.drain(Path(first['queue']))
            queue.drain(Path(first['queue']))
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs['_local_parent'], parent[0])
        self.assertEqual(run.call_args.kwargs['expected_policy_sha256'],'b'*64)
        self.assertEqual(json.loads(Path(first['result']).read_bytes())['status'], 'AUTO_VERIFIED')

    def test_audit_mode_never_authorizes_continuation(self):
        with self.assertRaisesRegex(ValueError, 'FORMAL'):
            self.put(self.parent(4163,'audit'))

    def test_unknown_write_pauses_later_products_across_configurations(self):
        first = self.put(self.parent(4163))
        self.cfg = self.cfg.parent / 'another'
        self.cfg.mkdir()
        next_job = self.put(self.parent(4164))
        with patch('mye_c_automation.one_command.process_product', return_value={'status':'APPLY_UNKNOWN'}) as run:
            queue.drain(Path(first['queue']))
            queue.drain(Path(next_job['queue']))
        self.assertEqual(run.call_count,1)
        self.assertEqual(json.loads(Path(first['result']).read_bytes())['status'], 'APPLY_UNKNOWN')
        self.assertEqual(json.loads(Path(next_job['result']).read_bytes())['status'], 'QUEUED')



    def test_crash_during_write_preserves_original_owner_across_profiles(self):
        first = self.put(self.parent(4163))
        def interrupted(*args, **kwargs):
            Path(kwargs['batch_marker']).touch()
            raise KeyboardInterrupt
        with patch('mye_c_automation.one_command.process_product', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                queue.drain(Path(first['queue']))
        self.cfg = self.cfg.parent / 'another'
        self.cfg.mkdir()
        second = self.put(self.parent(4164))
        with patch('mye_c_automation.one_command.process_product') as run:
            queue.drain(Path(second['queue']))
            run.assert_not_called()
        self.assertEqual(json.loads(Path(second['result']).read_bytes())['status'], 'QUEUED')
        self.assertEqual(json.loads(Path(first['result']).read_bytes())['status'], 'APPLY_UNKNOWN')


    def test_background_launch_uses_parent_library_after_process_restart(self):
        pilot=str(self.data/'pilot-library')
        with patch.dict(os.environ,{'MYEC_WATERMARK_LIBRARY':pilot}):
            ticket=self.put(self.parent(4163))
        seen=[]
        def run(*args,**options):
            seen.append(os.environ['MYEC_WATERMARK_LIBRARY'])
            return {'status':'AUTO_VERIFIED'}
        with patch.dict(os.environ,{'MYEC_WATERMARK_LIBRARY':'another-library'}), patch(
                'mye_c_automation.one_command.process_product',side_effect=run):
            queue.drain(Path(ticket['queue']))
            self.assertEqual(os.environ['MYEC_WATERMARK_LIBRARY'],'another-library')
        self.assertEqual(seen,[pilot])


    def test_pending_style_changes_do_not_repeat_formal_write_but_new_final_bytes_do(self):
        approved = {'style':'test','status':'active'}
        def put(rules,digest):
            parent = self.parent(4163,rules=rules)
            atomic_json(parent[0]/'final_inventory.json',dict(contents={digest:{}},
                        occurrences=[dict(id='MAIN_000',sha256=digest)]))
            return self.put(parent)['result']
        first = put([approved],'1'*64)
        refreshed = put([approved,{'style':'discovery','status':'review'}],'1'*64)
        repaired = put([approved],'2'*64)
        self.assertEqual(first,refreshed)
        self.assertNotEqual(first,repaired)
