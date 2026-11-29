import tempfile
import unittest
from pathlib import Path

from PIL import Image
from mye_c_automation import global_styles as styles
from mye_c_automation.candidate_quality import sha256
from mye_c_automation.watermark_review_queue import collect_job
from mye_c_automation.watermark_workspace import confirmation


class UnlocatedTests(unittest.TestCase):
    def test_explicit_unlocated_finding_waits_for_operator_box_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'library'
            photo=Path(tmp)/'source.png'
            Image.new('RGB',(160,120),'gray').save(photo)
            sha=sha256(photo)
            inv={'contents':{sha:{'file':str(photo)}}}
            entry=dict(regional_decisions=[],overlay_scan=dict(status='PRESENT',regions=[]),
                       overlay_review_reason='UNCONFIRMED_WATERMARK',source_store='ct')
            first=collect_job(inv,{sha:entry},91,root)
            repeat=collect_job(inv,{sha:entry},91,root)
            self.assertEqual(first['added'],1)
            self.assertEqual(repeat['added'],0)
            row,=styles.inventory(root)
            self.assertEqual(first['pending_style_ids'],[row['id']])
            self.assertEqual(repeat['pending_style_ids'],[row['id']])
            self.assertIn('手动框选',confirmation(root,row['id'],'token'))
            self.assertFalse(any(r.get('source')==sha for r in styles.frozen(root)))
            for box in (None,[0,0,1,1]):
                edit=dict(action='active')
                if box:edit['bbox']=box
                with self.assertRaises(ValueError):
                    styles.save(root,dict(revision=styles.revision([row]),edits={row['id']:edit}))
            styles.save(root,dict(revision=styles.revision([row]),edits={row['id']:dict(action='active',bbox=[.2,.2,.6,.4])}))
            self.assertEqual(styles.inventory(root)[0]['bbox'],[.2,.2,.6,.4])

    def test_model_error_alone_does_not_create_a_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            self.assertEqual(collect_job({'contents':{}},{'no-image':dict(regional_decisions=[],overlay_scan=None,overlay_review_reason='OVERLAY_DETECTION_UNCERTAIN')},91,root)['added'],0)


    def test_owner_backfill_requires_the_same_product_and_bytes(self):
        from mye_c_automation.watermark_review_queue import reconcile_sources
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'library'
            photo=Path(tmp)/'original.png'
            Image.new('RGB',(64,64),'gray').save(photo)
            sha=sha256(photo)
            collect_job({'contents':{sha:{'file':str(photo)}}},{sha:dict(regional_decisions=[
                dict(action='REVIEW',bbox=[.1,.1,.3,.3])])},39,root)
            self.assertEqual(reconcile_sources(root,[(38,sha,'CT'),(39,'0'*64,'CT')]),[])
            self.assertEqual(reconcile_sources(root,[(39,sha,'CT'),(39,sha,'other')]),[])
            self.assertEqual(len(reconcile_sources(root,[(39,sha,'CT')])),1)
            row,=styles.inventory(root)
            self.assertEqual(row['source_store'],'ct')
            self.assertEqual(row['status'],'review')
            self.assertEqual(reconcile_sources(root,[(39,sha,'other')]),[])


    def test_malformed_region_with_a_known_hit_is_still_available_for_drawing(self):
        from mye_c_automation.watermark_library import approve
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'library'
            photo=Path(tmp)/'image.png'
            Image.new('RGB',(80,60),'gray').save(photo)
            sha=sha256(photo)
            entry=dict(regional_decisions=[dict(action='REVIEW',bbox=[1,1,0,0])],
                       approved_matches=[dict(bbox=[.1,.1,.2,.3])])
            self.assertEqual(collect_job({'contents':{sha:{'file':str(photo)}}},{sha:entry},39,root)['added'],1)
            row,=styles.inventory(root)
            with self.assertRaises(ValueError):
                approve(root,row['id'],'REMOVE_TEXT',reviewer='test',sample_sha256=row['stamp'])
