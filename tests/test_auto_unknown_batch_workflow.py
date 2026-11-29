import tempfile,unittest,json
from pathlib import Path
from mye_c_automation.batch_scheduler import run_batch
from mye_c_automation.automation_policy import AutomationPolicy
from test_auto_decision import CONFIG
import test_auto_real_auditor_workflow as helpers
from functools import partial
from unittest.mock import patch

class UnknownBatchWorkflowTests(unittest.TestCase):
    def test_unknown_write_blocks_upload_of_an_already_auditing_batch_member(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            marker=root/'batch-write'
            run=partial(helpers.run_automatic,batch_marker=marker)
            fixture=helpers.RealAuditorWorkflowTests()
            with patch.object(helpers,'run_automatic',side_effect=run):
                with self.assertRaisesRegex(TimeoutError,'Fake commit'):
                    fixture.execute(root/'first','erase',pid=1,save_timeout=True)
                second,writer,_=fixture.execute(root/'second','erase',pid=2)
            first=next((root/'first'/'jobs').glob('JOB_*/automatic_result.json'))
            self.assertEqual(json.loads(first.read_text(encoding='utf-8'))['status'],'APPLY_UNKNOWN')
            self.assertEqual(second['status'],'BATCH_WRITE_BLOCKED')
            self.assertEqual((writer.uploads,writer.saves),(0,0))

    def test_E24_E35_unknown_committed_save_gets_readback_and_stops_batch(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root);calls=[]
            def run_one(pid,shop):
                calls.append(pid)
                return helpers.RealAuditorWorkflowTests().execute(root/str(pid),'erase',pid=pid,save_timeout=True)[0]
            result=run_batch([1,2,3],7,AutomationPolicy(CONFIG),run_one)
            self.assertTrue(result['halted']);self.assertEqual(result['not_started'],[2,3]);self.assertEqual(calls,[1])
            job=next((root/'1'/'jobs').glob('JOB_*'))
            self.assertEqual(json.loads((job/'state.json').read_text())['state'],'APPLY_UNKNOWN')
            self.assertEqual(json.loads((job/'recovery_readback.json').read_text())['write_outcome'],'MATCHED')
            self.assertFalse((root/'2').exists())
