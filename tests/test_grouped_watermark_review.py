import unittest


class GroupedWatermarkReviewTests(unittest.TestCase):
    def test_original_group_keeps_conflicting_decisions_and_shows_larger_crop(self):
        from mye_c_automation.watermark_review_web import _position_groups
        partial=dict(id='partial',source_sha256='one',bbox=[.21,.21,.39,.37],action='KEEP',content_type='TEXT')
        full=dict(partial,id='full',bbox=[.2,.2,.4,.4])
        another=dict(full,id='another',source_sha256='two')
        conflict=dict(partial,id='conflict',action='REMOVE_TEXT')
        groups=_position_groups([partial,another,full,conflict])
        self.assertEqual([[row['id'] for row in group] for group in groups],
                         [['full','partial'],['conflict'],['another']])

    def test_complete_link_groups_require_every_pair_and_keep_source_only_separate(self):
        from mye_c_automation.watermark_review_groups import partition
        rows=[dict(id=value,match_scope='SOURCE_ONLY' if value=='d' else None) for value in 'abcd']
        similar={frozenset('ab'),frozenset('bc'),frozenset('ad')}
        result=partition(rows,lambda a,b:frozenset((a['id'],b['id'])) in similar)
        self.assertEqual([[row['id'] for row in group] for group in result],[['a','b'],['c'],['d']])

    def test_local_save_only_updates_signed_group_members(self):
        import json,re,tempfile,threading
        from pathlib import Path
        from urllib.error import HTTPError
        from urllib.request import Request,urlopen
        from unittest.mock import patch
        from PIL import Image
        import numpy as np
        from mye_c_automation.watermark_library import add_sample,list_samples
        from mye_c_automation.watermark_review_web import review_server

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);src=root/'input.png'
            Image.fromarray(np.random.default_rng(7).integers(20,240,(120,160,3),dtype=np.uint8)).save(src)
            library=root/'library'
            first,second,other=[add_sample(library,item,src,[.1,.1,.35,.35]) for item in ('first','second','other')]
            first['previous_review']={'action':'KEEP'}
            with patch('mye_c_automation.watermark_review_web.group_samples',return_value=[[first,second],[other]]):
                with review_server(library,port=0) as server:
                    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                    try:
                        base='http://127.0.0.1:'+str(server.server_port)
                        with urlopen(base+'/?view=grouped',timeout=4) as page:
                            body=page.read().decode()
                        self.assertNotIn('id="reviewer"',body)
                        self.assertIn('不完整',body)
                        self.assertIn('原选择保留',body)
                        token=re.search(r"'X-Review-Token':\"([^\"]+)\"",body).group(1)
                        data=json.dumps(dict(choices={'g0':'KEEP'})).encode()
                        headers={'Content-Type':'application/json','X-Review-Token':token}
                        with self.assertRaises(HTTPError) as cross:
                            urlopen(Request(base+'/save',data,headers|{'Origin':'http://example.invalid'}),timeout=4)
                        self.assertEqual(cross.exception.code,403)
                        with urlopen(Request(base+'/save',data,headers|{'Origin':base}),timeout=4) as saved:
                            self.assertEqual(json.load(saved),{'groups':1,'updated':2})
                        statuses=[row['status'] for row in list_samples(library)['samples']]
                        self.assertEqual(statuses,['APPROVED','APPROVED','PENDING'])
                        with self.assertRaises(HTTPError) as replay:
                            urlopen(Request(base+'/save',data,headers|{'Origin':base}),timeout=4)
                        self.assertEqual(replay.exception.code,409)
                    finally:
                        server.shutdown()
                        thread.join()

    def test_incomplete_one_sample_reopens_bigger_crop_and_keeps_other_group_members(self):
        import json,re,tempfile,threading
        from pathlib import Path
        from urllib.error import HTTPError
        from urllib.request import Request,urlopen
        from unittest.mock import patch
        from PIL import Image
        import numpy as np
        from mye_c_automation.watermark_library import add_sample,list_samples,load_library
        from mye_c_automation.watermark_review_web import review_server

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'original.png';library=root/'library'
            Image.fromarray(np.random.default_rng(45).integers(5,250,(120,160,3),dtype=np.uint8)).save(source)
            box=[.2,.2,.4,.35]
            first,second=[add_sample(library,item,source,box) for item in ('first','second')]
            source.unlink()
            with patch('mye_c_automation.watermark_review_web.group_samples',return_value=[[first,second]]):
                with review_server(library,port=0) as server:
                    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                    try:
                        base='http://127.0.0.1:'+str(server.server_port)
                        with urlopen(base+'/?view=grouped',timeout=4) as page:
                            body=page.read().decode()
                        token=re.search(r"'X-Review-Token':\"([^\"]+)\"",body).group(1)
                        headers={'Content-Type':'application/json','X-Review-Token':token,'Origin':base}
                        with urlopen(base+'/original/first',timeout=4) as original:
                            self.assertEqual(original.status,200)
                        data=json.dumps(dict(choices={'g0':'KEEP'},incomplete=['first'])).encode()
                        with urlopen(Request(base+'/save',data,headers),timeout=4) as saved:
                            self.assertEqual(json.load(saved)['recropped'],1)
                        cropped,kept=list_samples(library)['samples']
                        self.assertEqual((cropped['id'],cropped['status'],kept['status']),('first','PENDING','APPROVED'))
                        self.assertNotEqual(cropped['sample_sha256'],first['sample_sha256'])
                        self.assertLess(cropped['bbox'][1],box[1])
                        self.assertGreater(cropped['bbox'][3],box[3])
                        self.assertTrue((library/cropped['context']).is_file())
                        self.assertEqual([row['id'] for row,_ in load_library(library)],['second'])
                        with self.assertRaises(HTTPError) as stale:
                            urlopen(Request(base+'/save',data,headers),timeout=4)
                        self.assertEqual(stale.exception.code,409)
                    finally:
                        server.shutdown()
                        thread.join()

    def test_sequential_review_can_change_approved_sample_and_detect_stale_decision(self):
        import json,re,tempfile,threading
        from pathlib import Path
        from urllib.error import HTTPError
        from urllib.request import Request,urlopen
        import numpy as np
        from PIL import Image
        from mye_c_automation.watermark_library import add_sample,approve,list_samples
        from mye_c_automation.watermark_review_web import review_server

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'original.png';library=root/'library'
            Image.fromarray(np.random.default_rng(95).integers(5,250,(120,160,3),dtype=np.uint8)).save(source)
            first=add_sample(library,'first',source,[.2,.2,.4,.4])
            partial=add_sample(library,'partial',source,[.2,.21,.39,.36])
            second=add_sample(library,'second',source,[.5,.5,.8,.8])
            pending=add_sample(library,'pending',source,[.1,.5,.3,.7])
            for entry in (first,partial,second):
                approve(library,entry['id'],'KEEP',reviewer='previous',sample_sha256=entry['sample_sha256'])
            with review_server(library,port=0) as server:
                thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
                try:
                    base='http://127.0.0.1:'+str(server.server_port)
                    def page(path):
                        with urlopen(base+path,timeout=4) as response:
                            return response.read().decode()
                    def save(body,action):
                        token=re.search(r"'X-Review-Token':\"([^\"]+)\"",body).group(1)
                        data=json.dumps({'choices':{'g0':action}}).encode()
                        return urlopen(Request(base+'/save',data,{'Content-Type':'application/json',
                                       'X-Review-Token':token,'Origin':base}),timeout=4)
                    first_page=page('/?view=approved')
                    stale_page=page('/?view=approved')
                    self.assertEqual(first_page.count('alt="商品原图"'),1)
                    self.assertEqual(first_page.count('data-position='),2)
                    self.assertIn('/sample/first',first_page)
                    self.assertNotIn('/sample/partial',first_page)
                    self.assertIn('/sample/second',first_page)
                    self.assertIn('data-review-mode="single"',first_page)
                    for key in ('1','2','3'):
                        self.assertIn(f'aria-keyshortcuts="{key}"',first_page)
                    self.assertIn('value="INCOMPLETE" aria-keyshortcuts="4"><kbd>4</kbd> 不完整',first_page)
                    self.assertIn('"4": "INCOMPLETE"',first_page)
                    self.assertIn('id="review-next"',first_page)
                    self.assertIn('/sample/pending',page('/'))
                    with save(first_page,'REMOVE_TEXT') as response:
                        self.assertEqual(set(json.load(response)['reviewed']),{'first','partial'})
                    current=list_samples(library)['samples']
                    self.assertEqual([r.get('action') for r in current],['REMOVE_TEXT','REMOVE_TEXT','KEEP',None])
                    with self.assertRaises(HTTPError) as stale:
                        save(stale_page,'REJECT')
                    self.assertEqual(stale.exception.code,409)
                    with save(page('/?view=approved'),'REJECT') as response:
                        self.assertEqual(json.load(response)['updated'],2)
                    self.assertEqual(list_samples(library)['samples'][0]['status'],'REJECTED')
                finally:
                    server.shutdown()
                    thread.join()

    def test_incomplete_approved_keep_protects_until_manual_crop_is_approved(self):
        import tempfile
        from pathlib import Path
        import numpy as np
        from PIL import Image
        from mye_c_automation.watermark_library import add_sample,apply_review_data,approve,load_library

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'original.png';library=root/'library'
            Image.fromarray(np.random.default_rng(67).integers(5,250,(120,160,3),dtype=np.uint8)).save(source)
            first=add_sample(library,'first',source,[.2,.23,.4,.35])
            approve(library,'first','KEEP',reviewer='previous',sample_sha256=first['sample_sha256'])

            def decide(entry, action, **changes):
                return apply_review_data(dict(schema='watermark-library-review/v1',reviewer='local',
                    decisions=[dict(id=entry['id'],sample_sha256=entry['sample_sha256'],action=action,**changes)]),library)

            replacement=decide(first,'INCOMPLETE')['updated'][0]
            self.assertEqual([row['id'] for row,_ in load_library(library)],['first'])
            precise=[.18,.16,.47,.4]
            edited=decide(replacement,'INCOMPLETE',bbox=precise)['updated'][0]
            self.assertEqual(edited['bbox'],precise)
            self.assertEqual(edited['status'],'PENDING')
            decide(edited,'KEEP')
            self.assertEqual([(row['id'],row['bbox']) for row,_ in load_library(library)],
                             [(replacement['id'],precise)])
