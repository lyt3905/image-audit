import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image


class WatermarkLibraryTests(unittest.TestCase):
    def test_official_keep_suppresses_only_the_matching_crop_across_shops(self):
        from mye_c_automation.global_styles import inventory,revision,save
        from mye_c_automation.watermark_review_queue import collect_candidates
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);library=root/'library'
            rng=np.random.default_rng(34)
            badge=rng.integers(0,255,(20,40,3),dtype=np.uint8)
            def photo(name,x):
                pixels=rng.integers(0,255,(100,200,3),dtype=np.uint8)
                pixels[10:30,x:x+40]=badge
                path=root/name
                Image.fromarray(pixels).save(path)
                return path
            def mark(left,kind):
                return dict(action='REVIEW',group_id='overlays',bbox=[left,.1,left+.2,.3],content_type=kind)
            first=dict(source=photo('first.png',10),source_store='store a',marks=[mark(.05,'LOGO')])
            collect_candidates([first],library)
            row,=inventory(library)
            save(library,dict(revision=revision([row]),edits={row['id']:{'action':'keep'}}),row_key=row['id'])
            for shop in ('store b',''):
                second=dict(source=photo('second.png',120),source_store=shop,marks=[mark(.6,'TEXT'),mark(.2,'TEXT')])
                report=collect_candidates([second],library)
                self.assertEqual(report['added'],1)
                self.assertEqual([hit['sample_id'] for hit in report['official_exemptions']],[row['sample']])
                new_id,=report['pending_style_ids']
                self.assertEqual(next(r['bbox'] for r in inventory(library) if r['id']==new_id),second['marks'][1]['bbox'])

    def test_approved_match_resolves_watermark_only_review_but_never_unknown_removals(self):
        from mye_c_automation.ai_judge.staged_vision import planned_observation
        from mye_c_automation.watermark_library import merge_matches
        initial=dict(decision='REVIEW',abstain=False)
        hit=dict(sample_id='approved-mark',action='REMOVE_TEXT',content_type='TEXT',
                 bbox=[.1,.1,.4,.22])
        base=dict(watermarks=[],preserve_regions=[],reason='Examined')
        self.assertEqual(planned_observation(initial,merge_matches(base,[hit]),[hit])['decision'],'REVIEW')
        base['initial_watermark_review_resolved']=True
        self.assertEqual(planned_observation(initial,merge_matches(base,[hit]),[hit])['decision'],'REMOVE_TEXT')
        base['watermarks']=[dict(action='REMOVE_TEXT',watermark_id='unapproved',bbox=[.6,.7,.9,.82])]
        self.assertEqual(planned_observation(initial,merge_matches(base,[hit]),[hit])['decision'],'REVIEW')

    def test_low_contrast_crop_is_reviewable_but_matches_only_its_original(self):
        from mye_c_automation.watermark_library import approve,list_samples,load_library,match
        from mye_c_automation.watermark_review_queue import collect_candidates
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'original.png';other=root/'other.png'
            image=Image.new('RGB',(160,120),'gray')
            image.save(source)
            image.putpixel((2,2),(100,100,100))
            image.save(other)
            library=root/'library'
            collect_candidates([dict(source=source,pid=12,marks=[
                dict(action='REVIEW',content_type='TEXT',bbox=[.1,.1,.4,.22])])],library)
            item=list_samples(library)['samples'][0]
            self.assertEqual(item['match_scope'],'SOURCE_ONLY')
            approve(library,item['id'],'KEEP',reviewer='operator',sample_sha256=item['sample_sha256'])
            approved=load_library(library)
            self.assertEqual(len(match(source,approved)),1)
            self.assertEqual(match(other,approved),[])

    def test_unknown_marks_queue_once_with_context_and_never_activate(self):
        from mye_c_automation.watermark_library import list_samples,load_library
        from mye_c_automation.watermark_review_queue import collect_candidates
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'photo.png'
            Image.fromarray(np.random.default_rng(24).integers(10,250,(130,260,3),dtype=np.uint8)).save(source)
            image={'source':source,'pid':5443,'marks':[
                dict(action='REVIEW',group_id='pattern',content_type='TEXT',bbox=[.1,.1,.3,.22]),
                dict(action='REVIEW',group_id='pattern',content_type='TEXT',bbox=[.5,.5,.7,.62]),
                dict(action='KEEP',group_id='factory',content_type='TEXT',bbox=[.2,.3,.4,.4]),
            ]}
            self.assertEqual(collect_candidates([image],root/'library')['added'],1)
            self.assertEqual(collect_candidates([image],root/'library')['added'],0)
            entries=list_samples(root/'library')['samples']
            self.assertEqual(len(entries),1)
            self.assertEqual(entries[0]['status'],'PENDING')
            self.assertEqual(entries[0]['origin']['pid'],5443)
            self.assertTrue((root/'library'/entries[0]['context']).is_file())
            self.assertEqual(load_library(root/'library'),[])

    def test_review_file_is_bound_to_samples_and_supports_rejection(self):
        import json
        from mye_c_automation.watermark_library import (
            add_sample, apply_review, export_review, list_samples, load_library,
        )
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); library=root/'library'
            source=root/'source.png'
            Image.fromarray(np.random.default_rng(12).integers(5,250,(100,160,3),dtype=np.uint8)).save(source)
            samples=[add_sample(library,name,source,[.1,.1,.3,.3]) for name in ('a','b','c')]
            table=root/'table.html'
            self.assertEqual(export_review(table,library)['pending'],3)
            for label in ('去除','保留','不通过'):
                self.assertIn(label,table.read_text(encoding='utf-8'))
            decisions=[dict(id=row['id'],sample_sha256=row['sample_sha256'],action=action)
                       for row,action in zip(samples,('KEEP','REJECT'))]
            result=root/'review.json'
            review=dict(schema='watermark-library-review/v1',reviewer='operator',decisions=decisions)
            decisions[1]['sample_sha256']='stale'
            result.write_text(json.dumps(review))
            with self.assertRaisesRegex(ValueError,'WATERMARK_APPROVAL_SAMPLE_MISMATCH'):
                apply_review(result,library)
            self.assertTrue(all(row['status']=='PENDING' for row in list_samples(library)['samples']))
            decisions[1]['sample_sha256']=samples[1]['sample_sha256']
            result.write_text(json.dumps(review))
            self.assertEqual(apply_review(result,library)['pending'],1)
            self.assertEqual([row['status'] for row in list_samples(library)['samples']],
                             ['APPROVED','REJECTED','PENDING'])
            self.assertEqual([entry['action'] for entry,_ in load_library(library)],['KEEP'])

    def test_matched_plan_uses_confirmed_bbox_and_blocks_conflict(self):
        from mye_c_automation.ai_judge.staged_vision import validate_phase
        from mye_c_automation.watermark_library import merge_matches
        hit=dict(sample_id='sample',action='REMOVE_TEXT',content_type='TEXT_AND_GRAPHIC',
                 bbox=[.07,.08,.30,.27])
        mark=dict(watermark_id='guess',group_id='guess',action='REMOVE_TEXT',owner='THIRD_PARTY_STORE',
                  kind='STORE_WATERMARK',content_type='TEXT',bbox=[.12,.1,.25,.20])
        plan=dict(watermarks=[mark],preserve_regions=[],reason='Fixture')
        merged=validate_phase('planning',merge_matches(plan,[hit]))
        self.assertEqual([m['bbox'] for m in merged['watermarks']],[hit['bbox']])
        keep=dict(mark,action='KEEP',owner='MANUFACTURER',kind='MANUFACTURER_LOGO')
        conflict=merge_matches(dict(plan,watermarks=[keep]),[hit])
        self.assertEqual([m['action'] for m in conflict['watermarks']],['KEEP','REVIEW'])
        kept=merge_matches(plan,[dict(hit,action='KEEP')])
        self.assertEqual([m['action'] for m in kept['watermarks']],['KEEP'])

    def test_only_approved_sample_matches_and_asset_changes_are_rejected(self):
        from mye_c_automation.watermark_library import add_sample, approve, load_library, match
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            pixels=np.full((160,240,3),155,np.uint8)
            pixels[18:40,26:79]=np.random.default_rng(4).integers(10,245,(22,53,3),dtype=np.uint8)
            source=root/'source.png'
            Image.fromarray(pixels).save(source)
            library=root/'library'
            entry=add_sample(library,'corner-mark',source,[26/240,18/160,79/240,40/160])
            self.assertEqual(match(source,load_library(library)),[])
            approve(library,'corner-mark','REMOVE_TEXT',reviewer='operator',sample_sha256=entry['sample_sha256'])
            hits=match(source,load_library(library))
            self.assertEqual(len(hits),1)
            self.assertEqual(hits[0]['action'],'REMOVE_TEXT')
            self.assertEqual(hits[0]['bbox'],[26/240,18/160,79/240,40/160])
            (library/entry['sample']).write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError,'WATERMARK_SAMPLE_CHANGED'):
                load_library(library)

    def test_audit_freezes_a_visual_match_with_the_model_plan(self):
        import json
        from unittest.mock import Mock,patch
        from mye_c_automation.ai_judge.staged_vision import VERSION,effective,prepare_watermark_decisions
        from mye_c_automation.candidate_quality import sha256
        from mye_c_automation.watermark_library import add_sample,approve,load_library,disable
        from test_staged_vision import initial

        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            pixels=np.full((180,300,3),122,np.uint8)
            pixels[20:50,30:100]=np.random.default_rng(1234).integers(5,240,(30,70,3),dtype=np.uint8)
            source=root/'source.png'
            Image.fromarray(pixels).save(source)
            sample=add_sample(root/'library','fixture',source,[.1,20/180,100/300,50/180])
            approve(root/'library','fixture','REMOVE_TEXT',reviewer='operator',sample_sha256=sample['sample_sha256'])
            digest=sha256(source)
            observation=dict(initial('REMOVE_TEXT'),schema_version=VERSION,
                image_sha256=digest,item_id='image',image_type='MAIN',evidence_ids=['SOURCE'])
            result=dict(decision='REMOVE_TEXT',observation=observation)
            judge=Mock()
            judge.request_vision_phase.return_value={'result':dict(watermarks=[],preserve_regions=[],reason='No other marks')}
            with patch('mye_c_automation.watermark_library.load_library',return_value=load_library(root/'library')):
                preflight,_=prepare_watermark_decisions(root,{'contents':{digest:{'file':str(source)}}},
                    {digest:result},judge,{})
            self.assertEqual(preflight[digest]['decision'],'REMOVE_TEXT')
            saved=effective(root,digest,result)
            self.assertEqual(saved['watermarks'][0]['bbox'],sample['bbox'])
            self.assertEqual(saved['watermarks'][0]['watermark_id'],'LIBRARY_fixture')
            response=json.loads((root/preflight[digest]['plan']).with_name('response.json').read_text())
            self.assertEqual(response['model_result']['watermarks'],[])
            self.assertEqual(response['approved_matches'][0]['sample_sha256'],sample['sample_sha256'])
            disable(root/'library','fixture')
            self.assertEqual(load_library(root/'library'),[])
