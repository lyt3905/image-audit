import copy
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image
from test_template_glyph_repair import fixture


def global_observation():
    image,value,item=fixture()
    value['watermarks']=value['watermarks'][:1]
    value['watermarks'][0]['glyph_search_scope']='IMAGE'
    return image,value,item


class GlobalWatermarkTests(unittest.TestCase):
    def test_real_photo_flat_windows_cannot_be_accepted_as_matching_glyphs(self):
        from mye_c_automation.template_glyphs import repeated_template_strokes,_template_data
        image=np.array(Image.open(Path(__file__).parent/'fixtures/global_glyphs/5173-main2.webp').convert('RGB'))
        mark=dict(glyph_search_scope='IMAGE',glyph_template_bbox=[.735,.17,.985,.28])
        projected,template,_,_=_template_data(image,mark);proof={}
        repeated_template_strokes(image,mark,proof=proof)
        self.assertGreaterEqual(len(proof['matches']),3)
        for match in proof['matches']:
            x0,y0,x1,y1=match['bbox_pixels']
            self.assertGreater(float(projected[y0:y1,x0:x1].std()),0)
            self.assertNotIn((x0,y0),((583,319),(171,328),(618,412),(508,604)))

    def test_erased_sample_can_be_reused_from_original_for_remaining_copy(self):
        from mye_c_automation.image_repairs_v2 import mask_for
        image,value,_=global_observation();candidate=image.copy();candidate[25:60,20:120]=0
        value['watermarks'][0]['glyph_template_source']='ORIGINAL'
        mask,_=mask_for((320,240),value,image=candidate,template_image=image)
        self.assertGreater(np.count_nonzero(mask[125:160,145:245]),50)
        self.assertEqual(np.count_nonzero(mask[25:60,20:120]),0)

    def test_native_global_pipeline_one_review_and_one_bounded_residual_review(self):
        import json
        from PIL import ImageDraw
        from unittest.mock import patch
        from mye_c_automation.global_styles import digest, job_policy
        from test_v2_workflow import V2WorkflowTests
        for supplement in (False,True,'remain'):
            with self.subTest(supplement=supplement),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)
                source=root/'source.png'
                photo=Image.new('RGB',(320,240),'white')
                draw=ImageDraw.Draw(photo)
                draw.rectangle((120,90,200,165),fill='navy')
                boxes=[]
                for x in (20,190):
                    draw.text((x,30),'STORE',fill='red')
                    boxes.append([x/320,27/240,(x+37)/320,44/240])
                photo.save(source)
                sha=digest(source)
                rules=job_policy([dict(source=sha,stamp=sha,style='dp-red',status='active',source_only=True,
                                       source_store='aliexpress dp robot store',bbox=box) for box in boxes])
                batches=[]
                def read(crops):
                    batches.append(list(crops))
                    if supplement=='remain':return ['READABLE']*len(crops)
                    if supplement and len(batches)==1:return ['UNREADABLE','READABLE']
                    return ['UNREADABLE']*len(crops)
                def owner(product,assets,urls):
                    product['sourceShopName']='AliExpress DP ROBOT Store'
                with patch('mye_c_automation.global_styles.job_policy',return_value=rules):
                    case=V2WorkflowTests().scenario(root,['KEEP','KEEP'],asset_images={0:source},current_style_policy=True,
                                                    product_transform=owner,blind_statuses=read)
                self.assertEqual(batches[0],['CROP_1','CROP_2'])
                self.assertEqual([len(b) for b in batches[1:]],[] if not supplement else [2 if supplement=='remain' else 1])
                self.assertEqual(case['calls'].count('vision_initial'),2)
                self.assertNotIn('vision_planning',case['calls'])
                report=json.loads((case['root']/'v2_quality.json').read_bytes())['watermark_results'][sha]
                self.assertEqual(case['writer'].uploads,int(supplement!='remain'))
                if supplement=='remain':
                    self.assertEqual(report['status'],'MATCHED_NOT_REMOVED')
                    self.assertEqual(case['product']['images']['main'],case['original']['images']['main'])
                else:
                    self.assertEqual(report['status'],'REMOVED')
                    self.assertEqual(case['writer'].saves,1)
                    self.assertTrue(case['result']['content_validation']['ok'])

    def test_validated_model_cache_rebinds_new_job_ids_without_new_request(self):
        import json,hashlib
        from mye_c_automation.ai_judge.client import JudgeClient
        from mye_c_automation.ai_judge.image_action_decision import decide
        from mye_c_automation.budget_manager import BudgetManager
        from test_staged_vision import initial
        calls=[]
        def transport(model,item,context):
            calls.append(True)
            return dict(choices=[dict(message=dict(content=json.dumps(initial())))],usage=dict(prompt_tokens=1,completion_tokens=1,total_tokens=2))
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'source.png';Image.fromarray(fixture()[0]).save(source)
            digest=hashlib.sha256(source.read_bytes()).hexdigest()
            for label in ('old','new'):
                budget=BudgetManager(dict(ai_requests=2,full_resolution_images=2))
                budget.configure_model_budget(dict(mode='RECORD_ONLY',usage_source='FAKE_TRANSPORT'),label)
                try:
                    client=JudgeClient(budget,root/'cache',transport=transport,models=('deepseek-v4.1-flash',),retries=0)
                    item=dict(id=label,task_type='image_action_decision',local=str(source),sha256=digest,image_type='MAIN',evidence_ids=[label])
                    result=decide(client,item,dict(pid=1,shop=7))
                    self.assertEqual(result['observation']['item_id'],label)
                    self.assertEqual(result['observation']['evidence_ids'],[label])
                    if label=='new':self.assertEqual(client.metrics['requests'],0)
                finally:budget.close()
            self.assertEqual(len(calls),1)

    def test_residual_helper_preserves_legacy_protection_and_stops_other_failures(self):
        from mye_c_automation.ai_judge.image_quality_v2 import residual_observation
        _,value,_=global_observation()
        protected=dict(kind='MANUFACTURER_LOGO',owner='MANUFACTURER',confidence=.1,preserve_overlap_risk='LOW',bbox=[0,0,.1,.1])
        value['watermarks'].append(protected);before=copy.deepcopy(value)
        flags=dict(identity_preserved=True,packaging_preserved=True,protected_print_preserved=True,overlay_removed=False)
        row=dict(decision='MISMATCH',abstain=False,checks=flags,residual_watermarks=global_observation()[1]['watermarks'])
        quality=dict(judgement=dict(results=[row]))
        result=residual_observation(value,quality)
        self.assertIn(protected,result['watermarks']);self.assertEqual(value,before)
        for changes in (dict(abstain=True),dict(decision='UNCERTAIN'),dict(checks=dict(flags,identity_preserved=False)),dict(residual_watermarks=[])):
            self.assertIsNone(residual_observation(value,dict(judgement=dict(results=[dict(row,**changes)]))))

    def test_global_opt_in_finds_unlisted_copy_and_protects_print(self):
        from mye_c_automation.ai_judge.image_action_decision import validate
        from mye_c_automation.image_repairs_v2 import mask_for
        image,value,item=global_observation();self.assertEqual(validate(value,item),value)
        geometry=[];mask,_=mask_for((320,240),value,image=image,geometry=geometry)
        self.assertGreater(np.count_nonzero(mask[125:160,145:245]),50)
        self.assertEqual(len(geometry[0]['matches']),2)
        value['preserve_regions']=[dict(kind='PRINT',bbox=[.4,.48,.85,.74])]
        with self.assertRaisesRegex(ValueError,'PROTECTED_REGION_OVERLAP'):mask_for((320,240),value,image=image)

    def test_default_region_does_not_silently_search_whole_image(self):
        from mye_c_automation.image_repairs_v2 import mask_for
        image,value,_=global_observation();value['watermarks'][0].pop('glyph_search_scope')
        mask,_=mask_for((320,240),value,image=image)
        self.assertEqual(np.count_nonzero(mask[125:160,145:245]),0)

    def test_image_scope_requires_template_mode(self):
        from mye_c_automation.ai_judge.image_action_decision import validate
        _,value,item=global_observation();value['watermarks'][0]['repair_mode']='REGION'
        with self.assertRaises(ValueError):validate(value,item)

    def test_repair_cache_hit_and_tamper_falls_back_to_backend(self):
        from mye_c_automation.image_repairs_v2 import remove_text
        image,value,_=global_observation();calls=[]
        def lama(pixels,mask):calls.append(True);pixels[mask>0]=0;return pixels
        lama.model_sha256='a'*64
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'source.png';Image.fromarray(image).save(source)
            first=remove_text(source,value,root/'one',rights='OWNED_OR_LICENSED',lama=lama,cache_dir=root/'cache')
            second=remove_text(source,value,root/'two',rights='OWNED_OR_LICENSED',lama=lama,cache_dir=root/'cache')
            self.assertEqual(len(calls),1);self.assertTrue(second['cache_hit'])
            self.assertEqual(first['output_sha256'],second['output_sha256'])
            receipt=next((root/'cache').glob('*.json'));receipt.write_text('{}')
            remove_text(source,value,root/'three',rights='OWNED_OR_LICENSED',lama=lama,cache_dir=root/'cache')
            self.assertEqual(len(calls),2)
            lama.model_sha256='b'*64
            remove_text(source,value,root/'four',rights='OWNED_OR_LICENSED',lama=lama,cache_dir=root/'cache')
            self.assertEqual(len(calls),3)

    def test_supplemental_union_inpaints_original_not_candidate(self):
        from mye_c_automation.image_repairs_v2 import remove_text,deterministic_quality
        image,value,_=global_observation();seen=[]
        def lama(pixels,mask):seen.append(pixels.copy());pixels[mask>0]=0;return pixels
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);source=root/'source.png';Image.fromarray(image).save(source)
            first=remove_text(source,value,root/'one',rights='OWNED_OR_LICENSED',lama=lama)
            feedback=copy.deepcopy(value);feedback['watermarks']=[dict(kind='STORE_WATERMARK',action='REMOVE_TEXT',
                preserve_overlap_risk='LOW',bbox=[.8,.8,.9,.9],confidence=.1,repair_mode='REGION')]
            second=remove_text(source,feedback,root/'two',rights='OWNED_OR_LICENSED',lama=lama,algorithm='LAMA_INPAINT',
                mask_source=first['output_path'],prior_mask=first['mask_path'])
            self.assertTrue(np.array_equal(seen[0],seen[1]))
            self.assertTrue(deterministic_quality(source,second['output_path'],second['mask_path'])['ok'])
            self.assertGreater(second['mask_ratio'],first['mask_ratio'])

    def test_residual_feedback_is_optional_but_invalid_or_contradictory_is_rejected(self):
        from mye_c_automation.ai_judge.schemas import validate_result
        row=dict(task_type='image_quality_v2',item_id='Q',decision='MISMATCH',confidence=.1,abstain=False,evidence_ids=['S'],
            checks=dict(identity_preserved=True,packaging_preserved=True,protected_print_preserved=True,overlay_removed=False))
        self.assertEqual(validate_result(row,'image_quality_v2','Q'),row)
        changed=dict(row,residual_watermarks=[dict(action='DELETE',bbox=[0,0,1,1])])
        with self.assertRaises(ValueError):validate_result(changed,'image_quality_v2','Q')
        changed=dict(row,residual_watermarks=global_observation()[1]['watermarks'])
        validate_result(changed,'image_quality_v2','Q')
        changed['checks']=dict(row['checks'],overlay_removed=True)
        with self.assertRaises(ValueError):validate_result(changed,'image_quality_v2','Q')

class OfficialOverlayRegressionTests(unittest.TestCase):
    def test_saved_keep_is_frozen_and_only_resolves_covered_detection(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from unittest.mock import patch
        from PIL import Image, ImageDraw
        from mye_c_automation import global_styles, watermark_library
        from mye_c_automation.ai_judge.staged_vision import prepare_watermark_decisions

        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/'image.png'
            photo=Image.new('RGB',(120,100),'white')
            ImageDraw.Draw(photo).rectangle((37,34,49,49),fill='black')
            photo.save(source)
            box=[.25,.3,.5,.6]
            sample=watermark_library.add_sample(root,'official-mark',source,box,content_type='LOGO')
            watermark_library.approve(root,'official-mark','KEEP',reviewer='human',sample_sha256=sample['sample_sha256'])
            rules=global_styles.frozen(root)
            digest=sample['source_sha256']
            inventory={'contents':{digest:{'file':str(source)}}}
            mark=dict(bbox=box,content_type='TEXT_AND_GRAPHIC')
            new_mark=dict(bbox=[.6,.65,.9,.8],content_type='TEXT')
            def run(status, regions):
                results={digest:dict(decision='KEEP',observation={'overlay_scan':dict(status=status,regions=regions)})}
                with patch('mye_c_automation.global_styles.matches',return_value=[]):
                    entries,_=prepare_watermark_decisions(root,inventory,results,None,{},global_rules=rules,
                         confirmed_only=True,whole_image_overlay_scan=True)
                    return entries[digest]
            covered=run('PRESENT',[mark])
            self.assertEqual(covered['decision'],'KEEP')
            self.assertEqual(len(covered['protected_matches']),1)
            self.assertFalse(covered['overlay_review_reason'])
            self.assertFalse(covered['regional_decisions'])
            self.assertEqual(run('PRESENT',[mark,new_mark])['regional_decisions'][0]['bbox'],new_mark['bbox'])
            self.assertEqual(run('UNCERTAIN',[])['overlay_review_reason'],'OVERLAY_DETECTION_UNCERTAIN')

class GlobalReuseTests(unittest.TestCase):
    def test_confirmed_visual_rule_matches_without_matching_source_store(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import cv2
        import numpy as np
        from PIL import Image
        from mye_c_automation import global_styles as styles

        with TemporaryDirectory() as tmp:
            original=Path(tmp)/'original.png'
            new=Path(tmp)/'new.png'
            source=np.full((160,320,3),245,np.uint8)
            cv2.putText(source,'BOOK SHOP',(88,140),cv2.FONT_HERSHEY_SIMPLEX, .70,(35,80,163),2)
            Image.fromarray(source).save(original)
            copied=source.copy()
            copied[:80,:120]=(210,160,45)
            Image.fromarray(copied).save(new)
            rule=dict(source=styles.digest(original),path=str(original),bbox=[.25,.70,.75,.94],stamp='human-reviewed',
                      status='active',style='sample',source_store='supplier A',source_only=False,reusable_sample=True,
                      approval_version='approved',repair_protocol=styles.BLIND_PROTOCOL,global_reuse=True)
            for shop in ('supplier A','supplier B',''):
                self.assertTrue(styles.matches(new,[rule],source_store=shop))
            unrelated=Path(tmp)/'unrelated.png'
            Image.fromarray(np.full_like(copied,245)).save(unrelated)
            self.assertFalse(styles.matches(unrelated,[rule],source_store='supplier B'))
            self.assertFalse(styles.matches(new,[dict(rule,source_only=True)],source_store='supplier B'))
