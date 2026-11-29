"""The public product entry releases the foreground before a gateway is available."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_process_workflow as fixtures


class KnownStoreHandoffTests(unittest.TestCase):
    def test_read_only_returns_local_final_images_without_network_judgement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = fixtures.ProcessWorkflowTests()
            product = fixture.fixture(root)
            with patch('mye_c_automation.watermark_discovery.wake'):
                _, result, _ = fixture.invoke(root, product, '--audit-only')
            self.assertEqual(result['status'], 'FINAL_REVIEW_QUEUED')
            self.assertNotIn('formal_processing', result)
            self.assertEqual(product['counters']['model_calls'], 0)
            self.assertEqual(product['counters']['saves'], 0)
            directory = Path(result['evidence_directory'])
            final = json.loads((directory/'final_inventory.json').read_bytes())
            self.assertEqual(len(final['contents']), result['final_review']['unique_images'])
            self.assertTrue(Path(result['final_review']['result']).is_file())

    def test_scheduler_reads_completed_formal_ticket_without_resubmission(self):
        from mye_c_automation.scheduled_audit import sync_formal_results
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); ticket=root/'ticket.json'
            ticket.write_text(json.dumps(dict(status='PARTIALLY_AUTO_FIXED',parent_job_id='JOB_parent',
                child='JOB_child',formal_result=dict(pid=1,shop=7,job_id='JOB_child',status='PARTIALLY_AUTO_FIXED'))))
            state=dict(shop=7,products={'1':dict(job_id='JOB_parent',status='FINAL_REVIEW_QUEUED',
                formal_processing=dict(parent_job_id='JOB_parent',result=str(ticket)))})
            sync_formal_results(root/'state.json',state)
            item=state['products']['1']
            self.assertEqual((item['status'],item['job_id'],item['resume']),('PARTIALLY_AUTO_FIXED','JOB_child',False))

    def test_missing_gateway_key_does_not_prevent_local_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            suite=fixtures.ProcessWorkflowTests()
            product=suite.fixture(root)
            (product['cfg']/'model-key.local.json').unlink()
            _,result,_=suite.invoke(root,product,'--audit-only')
            self.assertEqual(result['status'],'FINAL_REVIEW_QUEUED')
            self.assertEqual(product['counters']['model_calls'],0)
