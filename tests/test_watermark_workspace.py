import json
import re
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request,urlopen
from unittest.mock import patch
from mye_c_automation import global_styles as styles,watermark_events as events
from mye_c_automation.watermark_library import add_sample
from mye_c_automation.watermark_review_web import review_server
from mye_c_automation.watermark_workspace import queue_page
import test_manual_strokes as brush


class WorkspaceTests(unittest.TestCase):
    setUp=brush.BrushReviewTests.setUp

    def test_official_mark_confirmation_is_bound_to_the_open_candidate(self):
        row,=styles.inventory(self.root)
        styles.save(self.root,dict(revision=styles.revision([row]),edits={row['id']:dict(action='review')}))
        add_sample(self.root,'other-candidate',self.photo,self.box,content_type='TEXT')
        with review_server(self.root,0) as server:
            thread=Thread(target=server.serve_forever,daemon=True)
            thread.start()
            base=f'http://127.0.0.1:{server.server_port}'
            try:
                page=urlopen(base+'/watermarks/confirm/'+row['id']).read().decode()
                self.assertIn('官方标识，保留',page)
                form=json.loads(re.search(r'const form=(.+?);\n',page)[1])
                def submit(key):
                    body=json.dumps(dict(revision=form['revision'],edits={key:{'action':'keep'}})).encode()
                    headers={'Content-Type':'application/json','Origin':base,'X-Review-Token':form['token']}
                    return json.load(urlopen(Request(base+'/global-save',data=body,headers=headers)))
                with self.assertRaises(HTTPError):
                    submit('other-candidate')
                self.assertEqual(submit(row['id'])['next_url'],'/watermarks/confirm/other-candidate')
                official=urlopen(base+'/watermarks?stage=active&kind=keep').read().decode()
                self.assertIn('/watermarks/confirm/'+row['id'],official)
                pending=urlopen(base+'/watermarks').read().decode()
                self.assertIn('/watermarks/confirm/other-candidate',pending)
                self.assertNotIn('/watermarks/confirm/'+row['id'],pending)
            finally:
                server.shutdown()
                thread.join()

    def test_successful_confirmation_advances_in_queue_and_returns_when_empty(self):
        for key in ('first', 'second', 'third'):
            add_sample(self.root,key,self.photo,self.box,content_type='TEXT',label='same batch')
        add_sample(self.root,'outside',self.photo,self.box,content_type='TEXT',label='other batch')
        with review_server(self.root,0) as server:
            thread=Thread(target=server.serve_forever,daemon=True)
            thread.start()
            base=f'http://127.0.0.1:{server.server_port}'
            def form_for(path):
                page=urlopen(base+path).read().decode()
                return json.loads(re.search(r'const form=(.+?);\n',page)[1])
            def post(path,form,body):
                headers={'Content-Type':'application/json','Origin':base,'X-Review-Token':form['token']}
                return json.load(urlopen(Request(base+path,data=json.dumps(body).encode(),headers=headers)))
            def choose(form,action):
                return dict(revision=form['revision'],edits={form['key']:dict(action=action,bbox=self.box)
                    if action=='active' else dict(action=action)})
            try:
                with patch('mye_c_automation.watermark_review_groups.group_samples',
                           return_value=[[dict(id=key)] for key in ('third','second','first')]):
                    listing=urlopen(base+'/watermarks?q=same').read().decode()
                    self.assertIn('/watermarks/confirm/second?q=same',listing)
                    form=form_for('/watermarks/confirm/second?q=same')
                    approved=post('/global-save',form,choose(form,'active'))
                    self.assertEqual(approved['next_url'],'/watermarks/confirm/first?q=same')
                    first=form_for(approved['next_url'])
                    draft=post('/stroke-prepare',first,choose(first,'active'))
                    brush=form_for(draft['url'])
                    saved=post('/stroke-save',brush,dict(key=brush['key'],version=brush['version'],bits=self.bits))
                    self.assertEqual(saved['next_url'],'/watermarks/confirm/third?q=same')
                    third=form_for(saved['next_url'])
                    last=post('/global-save',third,choose(third,'rejected'))
                    self.assertEqual(last['next_url'],'/watermarks?stage=pending&q=same')
            finally:
                server.shutdown()
                thread.join()

    def test_scoped_confirmation_survives_new_arrivals_rejects_stale_or_foreign_edits(self):
        row,=styles.inventory(self.root)
        styles.save(self.root,dict(revision=styles.revision([row]),edits={row['id']:dict(action='review')}))
        with review_server(self.root,0) as server:
            t=Thread(target=server.serve_forever,daemon=True);t.start()
            base=f'http://127.0.0.1:{server.server_port}'
            def open_form():
                body=urlopen(base+'/watermarks/confirm/'+row['id']).read().decode()
                return json.loads(re.search(r'const form=(.+?);\n',body)[1])
            def post(f,key):
                body=json.dumps(dict(revision=f['revision'],edits={key:dict(action='active',bbox=self.box,complete=True,source_store='ct')})).encode()
                req=Request(base+'/global-save',data=body,headers={'Content-Type':'application/json','Origin':base,'X-Review-Token':f['token']})
                return json.load(urlopen(req))
            try:
                first,stale=open_form(),open_form()
                add_sample(self.root,'another',self.photo,self.box,content_type='TEXT')
                with self.assertRaises(HTTPError):post(first,'another')
                self.assertTrue(post(first,row['id'])['saved'])
                with self.assertRaises(HTTPError):post(stale,row['id'])
                self.assertIn('确认水印',urlopen(base+'/watermarks?stage=pending').read().decode())
            finally:server.shutdown();t.join()

    def test_empty_search_and_no_read_side_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            self.assertIn('没有水印记录',queue_page(root,dict(q='"><script>',page='99999')))
            self.assertIn('暂无派单记录',queue_page(root,dict(stage='rechecks')))
            self.assertFalse((root/'immediate').exists())

    def test_dispatch_records_only_images_belonging_to_each_style(self):
        with events.database(self.root) as db:
            context=events.register(db,self.root/'data',self.root/'config')
        rows=[dict(id=i,status='active',approval_version=v) for i,v in [('label-a','va'),('label-b','vb')]]
        with patch.object(events,'launch'):
            events.approved(self.root,rows)
        rounds=iter([dict(status='OK',items=[dict(pid=11,status='CLEAN',watermark_recheck={'x':{},'y':{}}),
                dict(pid=22,status='CLEAN',watermark_recheck={'z':{}})],approval_sources={'va':{'11':['x']},'vb':{'11':['y'],'22':['z']}}),
                dict(status='OK',items=[])])
        events.dispatch(self.root,context,lambda **kw:next(rounds))
        a=events.status(self.root,'label-a')[0]['outcome']
        b=events.status(self.root,'label-b')[0]['outcome']
        self.assertEqual((a['pids'],b['pids']),([11],[11,22]))
        self.assertEqual(set(a['items']['11']['watermark_recheck']),{'x'})
        self.assertEqual(set(b['items']['11']['watermark_recheck']),{'y'})

    def test_completed_receipts_survive_an_interrupted_dispatch(self):
        for error in (OSError('temporary failure'), SystemExit('worker stopped')):
            with self.subTest(failure=type(error).__name__):
                root=self.root/type(error).__name__
                with events.database(root) as db:
                    context=events.register(db,root/'data',root/'config')
                row=dict(id='label',status='active',approval_version='v1')
                with patch.object(events,'launch'):
                    events.approved(root,[row])
                result=dict(status='OK',items=[dict(pid=11,status='CLEAN')],approval_sources={'v1':{'11':['sha']}})
                rounds=iter([result,error])
                def interrupted(**options):
                    value=next(rounds)
                    if isinstance(value,BaseException):raise value
                    return value
                if isinstance(error,SystemExit):
                    with self.assertRaises(SystemExit):events.dispatch(root,context,interrupted)
                else:
                    events.dispatch(root,context,interrupted)
                retries=[]
                def restored(**options):
                    retries.append(options['skip_rechecked'])
                    return dict(status='OK',items=[])
                events.dispatch(root,context,restored)
                final,=events.status(root,'label')
                self.assertTrue(final['complete'])
                self.assertEqual(final['outcome']['pids'],[11])
                self.assertEqual(retries,[(11,)])
