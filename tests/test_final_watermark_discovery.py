import hashlib
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from mye_c_automation import watermark_discovery as discovery


class FinalReviewTests(unittest.TestCase):
    def test_worker_filters_confirmed_region_without_losing_unlocated_fallback(self):
        from mye_c_automation.job_manager import atomic_json
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            directory=root/'job'
            directory.mkdir()
            source=directory/'original.png'
            image=Image.new('RGB',(100,100),'white')
            ImageDraw.Draw(image).rectangle((14,15,24,35),fill='black')
            image.save(source)
            digest=hashlib.sha256(source.read_bytes()).hexdigest()
            box=[.1,.1,.4,.4]
            hit=dict(content_type='GRAPHIC',bbox=box,reference=dict(source=digest,path=str(source),bbox=box))
            job=dict(pid=2,shop_id=1,job_id='job',watermark_routing='source_store_v1',watermark_store='shop',
                     global_style_rules=[dict(status='active')],budget={})
            inventory=dict(contents={digest:dict(file=str(source),width=100,height=100)},
                           occurrences=[dict(id='MAIN_000',sha256=digest,pool='main')])
            atomic_json(directory/'audit_product.json',{})
            atomic_json(directory/'final_inventory.json',inventory)
            atomic_json(directory/'local_watermarks.json',dict(images={digest:dict(final_sha256=digest,matches=[hit])}))
            with patch.object(discovery.JobManager,'load',return_value=job), patch(
                    'mye_c_automation.ai_judge.JudgeClient') as judge, patch(
                    'mye_c_automation.ai_judge.staged_vision.decide') as decide:
                judge.return_value.metrics=dict(requests=1,cache_hits=0)
                decide.return_value=dict(observation=dict(overlay_scan=dict(status='PRESENT',regions=[
                    dict(bbox=box,content_type='GRAPHIC')])))
                result=discovery.review(directory,root/'library')
                self.assertEqual((result['status'],result['watermark_review']['added']),('COMPLETED',0))
                # The gateway can flag a credible overlay without locating it.
                Path(result['evidence']).unlink()
                decide.return_value=dict(observation=dict(overlay_scan=dict(status='UNCERTAIN',regions=[])))
                result=discovery.review(directory,root/'library')
                self.assertEqual(result['watermark_review']['added'],1)
                item,=json.loads((root/'library'/'registry.json').read_bytes())['items'].values()
                self.assertTrue(item['needs_box'])

    def test_worker_reads_final_image_and_refuses_substituted_bytes(self):
        from mye_c_automation.job_manager import atomic_json
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            directory=root/'job'
            directory.mkdir()
            final=directory/'candidate.png'
            Image.new('RGB',(100,100),'white').save(final)
            digest=hashlib.sha256(final.read_bytes()).hexdigest()
            job=dict(pid=2,shop_id=1,job_id='job',watermark_routing='source_store_v1',watermark_store='shop',
                     global_style_rules=[dict(status='active')],budget={})
            inventory=dict(contents={digest:dict(file=str(final),width=100,height=100)},
                           occurrences=[dict(id='MAIN_000',sha256=digest,pool='main')])
            atomic_json(directory/'audit_product.json',{})
            atomic_json(directory/'final_inventory.json',inventory)
            atomic_json(directory/'local_watermarks.json',dict(images={'original':dict(final_sha256=digest,matches=[])}))
            with patch.object(discovery.JobManager,'load',return_value=job), patch(
                    'mye_c_automation.ai_judge.JudgeClient') as judge, patch(
                    'mye_c_automation.ai_judge.staged_vision.decide') as decide:
                judge.return_value.metrics=dict(requests=1,cache_hits=0)
                decide.return_value=dict(observation=dict(overlay_scan=dict(status='PRESENT',regions=[
                    dict(bbox=[.1,.1,.6,.5],content_type='GRAPHIC')])))
                result=discovery.review(directory,root/'library')
                self.assertEqual((result['status'],result['reviewed'],result['watermark_review']['added']),('COMPLETED',1,1))
                self.assertEqual(decide.call_args.args[1]['sha256'],digest)
                items=json.loads((root/'library'/'registry.json').read_bytes())['items'].values()
                self.assertEqual([(r['status'],r['source_sha256']) for r in items],[('PENDING',digest)])
                final.write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError,'FINAL_IMAGE_CHANGED'):
                    discovery.review(directory,root/'library')
                self.assertEqual(decide.call_count,1)

    def test_final_ticket_is_distinct_and_idempotent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            job = dict(account_fingerprint='account', shop_id=1, pid=2, watermark_store='shop',
                       global_style_rules=[dict(status='active', stamp='template')])
            inventory = dict(contents={'final': {}}, occurrences=[dict(id='MAIN_000', sha256='final')])
            with patch.object(discovery, 'queue_directory', return_value=root), patch.object(discovery, 'wake'):
                original = discovery.enqueue(root, job, inventory)
                final = discovery.enqueue(root, job, inventory, final_images=True)
                job['global_style_rules'].append(dict(status='review',source='new-pending'))
                again = discovery.enqueue(root, job, inventory, final_images=True)
            self.assertNotEqual(original['result'], final['result'])
            self.assertEqual(final, again)
            self.assertEqual(final['reason'], 'FINAL_IMAGES')
            with closing(sqlite3.connect(root/'queue.sqlite')) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 2)

    def test_final_queue_uses_final_bytes_and_leaves_different_mark_at_same_position(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sample = root/'original.png'
            changed = root/'changed.png'
            im = Image.new('RGB',(100,100),'white')
            ImageDraw.Draw(im).polygon([(13,13),(20,39),(38,17)],fill='black')
            im.save(sample)
            im = Image.new('RGB',(100,100),'white')
            ImageDraw.Draw(im).ellipse((12,12,39,39),fill='red')
            im.save(changed)
            digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
            box = [.1,.1,.4,.4]
            hit = dict(bbox=box,content_type='GRAPHIC',style='approved',action='REMOVE_TEXT',
                       reference=dict(source=digest(sample),path=str(sample),bbox=box))
            mark = dict(bbox=box,content_type='GRAPHIC')
            self.assertTrue(discovery.confirmed_region(sample,mark,[hit]))
            self.assertTrue(discovery.confirmed_region(sample,dict(mark,bbox=[.115,.11,.42,.45]),[hit]))
            self.assertFalse(discovery.confirmed_region(changed,mark,[hit]))
            with Image.open(sample) as source:
                with_letter=source.copy()
            ImageDraw.Draw(with_letter).rectangle((41,20,43,26),fill='black')
            with_letter.save(sample)
            hit['reference']['source']=digest(sample)
            self.assertFalse(discovery.confirmed_region(sample,dict(mark,bbox=[.115,.11,.45,.45]),[hit]))
            inventory = dict(contents={digest(changed):dict(file=str(changed),width=100,height=100)},
                             occurrences=[dict(id='MAIN_000',pool='main',sha256=digest(changed))])
            item, = discovery.final_items(inventory)
            self.assertEqual((item['sha256'],item['local']),(digest(changed),str(changed)))
            self.assertTrue(item['whole_image_overlay_scan'])
