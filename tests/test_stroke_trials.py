import json
import base64
from io import BytesIO
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from threading import Thread
import re

from PIL import Image
import unittest
import test_manual_strokes as brush_tests
from mye_c_automation import global_styles, manual_strokes, stroke_trials as trials
from mye_c_automation.watermark_review_web import review_server


class TrialTests(unittest.TestCase):
    setUp = brush_tests.BrushReviewTests.setUp

    def test_http_trial_uses_distinct_unseen_products_and_persists(self):
        row, = global_styles.inventory(self.root)
        manual_strokes.save(self.root, row['id'],global_styles.revision([row]), self.bits)
        photos = {}
        for idx,pid in enumerate([10, 11, 11, 12, 13]):
            p = self.root/f'img{idx}.png'
            Image.new('RGB',(100,80),(60*idx,50,90)).save(p)
            sha = global_styles.digest(p)
            dest = self.root/'originals'/sha
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(p.read_bytes())
            photos[sha] = dict(pids=[pid],positions=[dict(store='other' if pid==13 else 'ct', reference=row['id'])])
        photos[row['source']] = dict(pids=[10],positions=[dict(store='ct',reference=row['id'])])
        (self.root/'collections').mkdir()
        (self.root/'collections'/'inventory.json').write_text(json.dumps(dict(schema='watermark-image-membership/v1', images=photos)))
        with review_server(self.root, port=0) as server, patch.object(trials,'launch') as launch:
            t = Thread(target=server.serve_forever,daemon=True)
            t.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                form = json.loads(re.search(r'const form=(.+?);\n',urlopen(base+'/stroke-trial/shop-seed').read().decode()).group(1))
                self.assertEqual({r['pid'] for r in form['cases']},{11,12})
                request = dict(key=row['id'], version=form['version'], cases=[dict(pid=x['pid'],sha=x['sha']) for x in form['cases']])
                def submit(origin):
                    return json.load(urlopen(Request(base+'/stroke-trial-start',data=json.dumps(request).encode(),headers={'Content-Type':'application/json','Origin':origin,'X-Review-Token':form['token']})))
                with self.assertRaises(HTTPError):
                    submit('http://elsewhere')
                run = submit(base)['run']
                self.assertEqual(launch.call_count,1)
                page = urlopen(base+'/stroke-result/'+run).read().decode()
                self.assertIn('等待',page)
                self.assertEqual({r['pid'] for r in trials.read_run(self.root,run)['cases']},{11,12})
                self.assertIn(run,urlopen(base+'/stroke-trial/shop-seed').read().decode())
            finally:
                server.shutdown();t.join()

    def test_local_files_without_membership_and_stale_or_duplicate_inputs(self):
        row, = global_styles.inventory(self.root)
        key = row['id']
        version = global_styles.revision([row])
        def upload(pid, color):
            f = BytesIO()
            Image.new('RGB',(102,87),color).save(f,format='PNG')
            return dict(pid=pid,data=base64.b64encode(f.getvalue()).decode())
        a,b = upload(100,'red'),upload(101,'green')
        with self.assertRaisesRegex(ValueError,'确认店铺'):
            trials.start(self.root,key,version,[a,b])
        manual_strokes.save(self.root,key,version,self.bits)
        with self.assertRaisesRegex(ValueError,'变更'):
            trials.start(self.root,key,version,[a,b])
        version = global_styles.revision(global_styles.inventory(self.root))
        for inputs in ([a,dict(a,pid=101)], [a,dict(b,pid=100)],
                       [a,dict(pid=101,data=base64.b64encode(self.photo.read_bytes()).decode())]):
            with self.assertRaises(ValueError):
                trials.start(self.root,key,version,inputs)
        with patch.object(trials,'launch'):
            run=trials.start(self.root,key,version,[a,b])
            self.assertEqual(run,trials.start(self.root,key,version,[b,a]))
        report=trials.read_run(self.root,run)
        self.assertEqual([r['selection'] for r in report['cases']],['operator']*2)
        self.assertEqual(set(r['source_store'] for r in report['cases']),{'ct'})
        with self.assertRaises(ValueError):
            trials.preview(self.root,run,'../registry.json')


    def test_worker_resumes_only_interrupted_cases_and_exports_offline(self):
        from contextlib import nullcontext
        from mye_c_automation import stroke_trial_worker as worker
        from mye_c_automation.job_manager import atomic_json
        row, = global_styles.inventory(self.root)
        manual_strokes.save(self.root,row['id'],global_styles.revision([row]),self.bits)
        row, = global_styles.inventory(self.root)
        run = 'a'*64
        folder = trials.run_dir(self.root,run)
        folder.mkdir(parents=True)
        trials.snapshot(self.root,folder/'library')
        cases = [dict(pid=i,sha=str(i)*64,boxes=[[0,0,.5,.5]]) for i in (1,2)]
        atomic_json(folder/'result.json',dict(key=row['id'],version=global_styles.revision([row]),run=run,
                    label='trial',status='等待运行',started='2026-01-01',cases=cases))
        seen=[]
        def process(folder,case,index,*args):
            seen.append(case['pid'])
            if seen == [1,2]:
                raise ValueError('temporary')
            for stage in ('before','after'):
                Image.new('RGB',(32,32),'green').save(folder/f'{index}-{stage}.png')
            return dict(hits=1,blind=1,removed=1,requests=1,cached=0,outcome='已验证')
        with (patch.dict('os.environ',{}), patch.object(worker,'_runtime_environment',return_value=nullcontext()),
              patch.object(worker,'load_config',return_value={}),patch.object(worker,'load_image_options',return_value={}),
              patch.object(worker,'run_case',side_effect=process),patch.object(worker.traceback,'print_exc')):
            worker.work(self.root,run)
            self.assertIn('可重试',trials.read_run(self.root,run)['status'])
            worker.work(self.root,run)
            worker.work(self.root,run)
        self.assertEqual(seen,[1,2,2])
        self.assertEqual(trials.read_run(self.root,run)['status'],'已完成')
        offline=(folder/'对照.html').read_text(encoding='utf-8')
        self.assertTrue((folder/'1-after-detail.png').is_file())
        self.assertIn('1-after-detail.png',offline)
        self.assertNotIn('/stroke-picture',offline)
