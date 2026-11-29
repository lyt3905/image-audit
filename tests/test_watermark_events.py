import json
import re
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.request import urlopen,Request
from urllib.error import HTTPError

from PIL import ImageDraw
from test_scheduled_audit import PendingReader
import test_manual_strokes as brushes
from mye_c_automation import global_styles as styles, watermark_events as events
from mye_c_automation.job_manager import atomic_json
from mye_c_automation.scheduled_audit import poll
from mye_c_automation.watermark_review_web import review_server


class EventTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)

    def test_save_racing_waiter_duplicate_and_worker_restart(self):
        row=dict(id='label',status='active',approval_version='v1')
        atomic_json(self.root/'global-style-decisions.json',{'label':row})
        with patch.object(events,'launch') as launch:
            events.approved(self.root,[row])
            events.waiting(self.root,self.root/'data',self.root/'config',dict(global_style_rules=[]))
            identity=launch.call_args.args[-1]
            calls=[]
            def runner(**args):
                calls.append(args)
                if len(calls)==1:return dict(status='ERROR',reason='network')
                if len(calls)==2:return dict(status='OK',items=[dict(pid=42,status='VERIFIED')])
                return dict(status='OK',items=[])
            events.dispatch(self.root,identity,runner)
            self.assertFalse(events.status(self.root,'label')[0]['complete'])
            events.dispatch(self.root,identity,runner)
            events.dispatch(self.root,identity,runner)
            self.assertEqual(len(calls),3)
            self.assertEqual(calls[-1]['skip_rechecked'],(42,))
            self.assertEqual(events.status(self.root,'label')[0]['outcome']['pids'],[42])
            events.waiting(self.root,self.root/'data',self.root/'config',dict(global_style_rules=[row]))
            self.assertTrue(events.status(self.root,'label')[0]['complete'])

    def test_event_processes_only_matching_waiters_within_policy(self):
        path=self.root/'ledger'/'scheduled-image-audit.json'
        path.parent.mkdir()
        reader=PendingReader([1,2,3,4,5])
        atomic_json(path,dict(account=reader.account_fingerprint(),shop=7,products={},browser_batch={'items':[3]}))
        executed=[]
        def runner(pid,resume,created,*,watermark_sources):
            executed.append((pid,watermark_sources));return dict(status='CLEAN')
        with patch('mye_c_automation.watermark_rechecks.ready',return_value={2:['sha']}) as ready:
            poll(path,reader,7,runner,limit=4,allowlist=[1,2,3,4],approval_versions=['v1'],skip_rechecked=[4])
            self.assertEqual(ready.call_args.args[-2],[1,2])
            self.assertEqual(ready.call_args.kwargs,dict(approval_versions=['v1']))
        self.assertEqual(executed,[(2,['sha'])])

    def test_saved_approval_survives_crash_before_dispatch(self):
        row=dict(id='entry',status='active',approval_version='v2')
        with patch.object(events,'launch'):
            events.waiting(self.root,self.root/'data',self.root/'cfg',dict(global_style_rules=[]))
            events.prepare(self.root,[row,dict(row,id='abandoned',approval_version='v3')])
            atomic_json(self.root/'global-style-decisions.json',{'entry':row})
            events.recover(self.root)
            self.assertEqual(len(events.status(self.root,'entry')),1)
            self.assertEqual(events.status(self.root,'abandoned'),[])
            with events.database(self.root) as db:
                self.assertEqual(list(db.execute('SELECT * FROM intents')),[])

    def test_verified_stamp_does_not_reenter_for_another_pending_overlay(self):
        from mye_c_automation.watermark_rechecks import affected_sources
        photo=self.root/'image';photo.write_bytes(b'source');sha=styles.digest(photo)
        hit=dict(sample_id='GS_ct_0',style='ct',source_store='ct',content_type='TEXT_AND_GRAPHIC',bbox=[.4,.9,.98,.966])
        atomic_json(self.root/'job.json',dict(global_style_rules=[]))
        entry=dict(overlay_review_reason='UNCONFIRMED_WATERMARK',approved_matches=[hit])
        atomic_json(self.root/'watermark_preflight.json',dict(items={sha:entry}))
        atomic_json(self.root/'full_inventory.json',dict(contents={sha:dict(file=str(photo))}))
        atomic_json(self.root/'v2_quality.json',dict(watermark_results={sha:dict(
            status='REMOVED',positions=[dict(id='LIBRARY_GS_ct_0',status='REMOVED')])}))
        atomic_json(self.root/'process_result.json',dict(watermark_publication={sha:'CANDIDATE_VERIFIED'}))
        with patch('mye_c_automation.watermark_rechecks.matches',return_value=[hit]):
            self.assertEqual(affected_sources(self.root,[dict(approval_version='new')]),[])
            atomic_json(self.root/'process_result.json',dict(watermark_publication={sha:'ORIGINAL_VERIFIED'}))
            self.assertEqual(affected_sources(self.root,[dict(approval_version='new')]),[sha])

    def test_notifications_are_deduplicated(self):
        rows=[dict(id='a',source_store='shop')]
        with patch.object(events,'launch'):
            events.discovered(self.root,rows,3);events.discovered(self.root,rows,4)
        with events.database(self.root) as db:
            self.assertEqual(list(db.execute('SELECT id,pid,shown FROM notices')),[('a',3,0)])


class BrushEventTests(unittest.TestCase):
    setUp=brushes.BrushReviewTests.setUp

    def test_pending_draft_only_dispatches_after_valid_atomic_save(self):
        row,=styles.inventory(self.root)
        styles.save(self.root,dict(revision=styles.revision([row]),edits={row['id']:dict(action='review')}))
        row,=styles.inventory(self.root);version=styles.revision([row])
        with review_server(self.root,port=0) as server,patch.object(events,'approved',wraps=events.approved) as emitted:
            thread=Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                base=f'http://127.0.0.1:{server.server_port}'
                def post(route,token,body):
                    return json.load(urlopen(Request(base+route,data=json.dumps(body).encode(),headers={
                        'Origin':base,'Content-Type':'application/json','X-Review-Token':token})))
                page=urlopen(base+'/global?view=pending').read().decode()
                token=json.loads(re.search(r', token=(".*?"), revision=',page)[1])
                draft=post('/stroke-prepare',token,dict(revision=version,edits={row['id']:dict(
                    action='active',complete=True,bbox=self.box,source_store='ct')}))
                form=json.loads(re.search(r'const form=(.+?);\n',urlopen(base+draft['url']).read().decode())[1])
                self.assertEqual(styles.inventory(self.root)[0]['status'],'review')
                self.assertEqual(emitted.call_count,0)
                body=dict(key=row['id'],version=version,bits='AA==')
                with self.assertRaises(HTTPError):post('/stroke-save',form['token'],body)
                self.assertEqual(emitted.call_count,0)
                body['bits']=self.bits
                self.assertGreater(post('/stroke-save',form['token'],body)['pixels'],0)
                self.assertEqual(emitted.call_count,1)
                with self.assertRaises(HTTPError):post('/stroke-save',form['token'],body)
                self.assertIn('manual_strokes',styles.inventory(self.root)[0])
            finally:
                server.shutdown();thread.join()

    def test_machine_box_may_contain_same_shop_brush_human_restriction_still_wins(self):
        from mye_c_automation import manual_strokes
        row,=styles.inventory(self.root)
        manual_strokes.save(self.root,row['id'],styles.revision([row]),self.bits)
        rule=next(r for r in styles.frozen(self.root) if r.get('id')==row['id'])
        from PIL import Image
        with Image.open(self.photo) as photo:
            other=photo.copy()
        ImageDraw.Draw(other).rectangle((75,4,108,46),fill='navy')
        path=self.root/'other.png';other.save(path)
        restriction=dict(source=styles.digest(path),status='review',source_store='ct',bbox=[0,0,.5,.8],source_only=True)
        def hits(r):
            return styles.matches(path,[rule,r],source_store='ct')
        self.assertFalse(hits(restriction))
        self.assertTrue(hits(dict(restriction,unreviewed_detection=True)))
        self.assertTrue(hits(dict(restriction,unreviewed_detection=True,bbox=[0,.3,.5,.8])))
        self.assertFalse(hits(dict(restriction,unreviewed_detection=True,bbox=[0,.55,.5,.8])))
        self.assertFalse(hits(dict(restriction,unreviewed_detection=True,status='rejected')))
