import copy,hashlib,json,tempfile,unittest
from pathlib import Path
from PIL import Image
from unittest.mock import patch

def initial(action='KEEP',box=False):
    return dict(decision=action,visual_class='RETAIL_BOX_ONLY' if box else 'TOY_PRODUCT',retail_box_status='PRESENT' if box else 'ABSENT',
        sku_suitability=dict(is_toy_photo=not box,is_retail_box_photo=box,recommended_group='WITH_RETAIL_BOX' if box else 'WITHOUT_RETAIL_BOX'),abstain=False,reason='Visible source evidence')

class StagedVisionTests(unittest.TestCase):
    def scenario(self,root,*,quality_bad=False,planning_bad=False,all_keep=False,ocr=False,translucent=False,
                 invalid_geometry=False, uncertain_mark=False, keep_all=False, overlapping_keep=False, mode='auto_apply'):
        from test_v2_workflow import V2WorkflowTests
        from test_template_glyph_repair import fixture
        from mye_c_automation.ai_judge.client import JudgeClient
        image,old,_=fixture();source=root/'source.png';Image.fromarray(image).save(source);digest=hashlib.sha256(source.read_bytes()).hexdigest()
        special_plan = None
        if translucent:
            from test_translucent_route import synthetic_image
            special_plan = synthetic_image(source)
            digest=hashlib.sha256(source.read_bytes()).hexdigest()
        model=root/'fake.pt';model.write_bytes(b'fake');events=[];constructor=JudgeClient.__init__
        def init(client,*args,**kw):
            transport=kw.get('transport')
            if transport:
                def staged(model,item,context):
                    task=item['task_type'];events.append(task)
                    if task=='vision_initial':value=initial('KEEP' if all_keep or item['sha256']!=digest else 'REMOVE_TEXT')
                    elif task=='vision_planning':
                        marks=[dict(watermark_id='w'+str(i),group_id='g',action='REMOVE_TEXT',kind='STORE_WATERMARK',owner='THIRD_PARTY_STORE',content_type='TEXT',bbox=m['bbox']) for i,m in enumerate(old['watermarks'])]
                        value=dict(watermarks=marks,preserve_regions=[],reason='Added store text')
                        if uncertain_mark:
                            marks[-1].update(action='REVIEW',owner='UNKNOWN')
                        if keep_all:
                            for mark in marks:
                                mark.update(action='KEEP',owner='MANUFACTURER',kind='MANUFACTURER_LOGO')
                        if overlapping_keep:
                            marks.append(dict(marks[0],watermark_id='keep',action='KEEP',owner='MANUFACTURER',
                                              kind='MANUFACTURER_LOGO'))
                        if special_plan:
                            value = special_plan
                        if planning_bad:value['watermarks'][0]['owner']='PRODUCT'
                        if invalid_geometry and events.count('vision_planning')==1:
                            value['watermarks'][0].pop('bbox')
                            value['watermarks'][0]['polygon']=[[.1,.1],[.2,.1],[.2,.2],[.1,.1]]
                    elif task=='vision_quality':
                        checks={k:True for k in ['identity_preserved','packaging_preserved','protected_print_preserved','overlay_removed']}
                        bad=quality_bad and (quality_bad!='once' or events.count('vision_quality')==1)
                        if bad:checks['identity_preserved']=False
                        value=dict(decision='MISMATCH' if bad else 'MATCH',abstain=False,checks=checks,residual_watermarks=[],reason='Actual candidate comparison')
                    elif task=='ocr_watermark_selection':value=dict(remove_groups=[dict(text='GCC',ids=['T1'])],keep_ids=[],uncertain_ids=[],missed_texts=[])
                    else:return transport(model,item,context)
                    return dict(choices=[dict(finish_reason='stop',message=dict(content=json.dumps(value)))],usage=dict(prompt_tokens=2,completion_tokens=3,total_tokens=5))
                kw['transport']=staged
            constructor(client,*args,**kw)
        def backend(pixels,mask):pixels[mask>0]=0;return pixels
        box=old['watermarks'][0]['glyph_template_bbox'];w,h=Image.open(source).size
        region=dict(id='T1',polygon=[[box[0]*w,box[1]*h],[box[2]*w,box[1]*h],[box[2]*w,box[3]*h],[box[0]*w,box[3]*h]],observations=[dict(text='GCC',score=.3)])
        with patch.object(JudgeClient,'__init__',init),patch('mye_c_automation.image_repairs_v2.lama_torchscript',return_value=backend),patch('mye_c_automation.watermark_processing.ocr_fallback.extract_regions',return_value=dict(regions=[region],passes=[])):
            result=V2WorkflowTests().scenario(root,['KEEP' if all_keep else 'REMOVE_TEXT','KEEP'],mode=mode,asset_images={0:source},image_options={'lama_model_path':str(model),'watermark_processing':{'ocr_fallback':ocr}})
        return result,events

    def test_translucent_candidate_passes_the_same_publication_gate(self):
        for bad in (False,True):
            with self.subTest(quality_rejected=bad), tempfile.TemporaryDirectory() as directory:
                result, calls = self.scenario(Path(directory),translucent=True,quality_bad=bad,ocr=True)
                from mye_c_automation.watermark_processing.translucent import ALGORITHM
                evidence = json.loads((result['root']/'v2_quality.json').read_text())['items']
                self.assertEqual(evidence[0]['repair']['algorithm'],ALGORITHM)
                if bad:
                    self.assertIn('ocr_watermark_selection',calls)
                    self.assertGreater(len(evidence),1)
                else:
                    self.assertEqual(len(evidence),1)
                    self.assertEqual(calls.count('vision_quality'),1)
                    self.assertNotIn('ocr_watermark_selection',calls)
                self.assertEqual(result['writer'].uploads,0 if bad else 1)
                if not bad:
                    self.assertTrue(result['result']['content_validation']['ok'])

    def test_translucent_mask_failure_continues_to_local_and_ocr(self):
        with tempfile.TemporaryDirectory() as d, patch(
            'mye_c_automation.watermark_processing.translucent.try_repair',
            side_effect=ValueError('TRANSLUCENT_GLYPH_FIT_UNRELIABLE'),
        ):
            result,calls=self.scenario(Path(d),translucent=True,quality_bad=True,ocr=True)
            quality=json.loads((result['root']/'v2_quality.json').read_text())['items']
            self.assertEqual([item['route'] for item in quality[:4]],['translucent','local','cross_image','ocr'])
            self.assertEqual(quality[2]['reason'],'CROSS_IMAGE_NO_CONSENSUS_TEMPLATE')
            self.assertIn('ocr_watermark_selection',calls)
            self.assertEqual(result['writer'].uploads,0)

    def test_invalid_polygon_gets_a_new_plan_then_repairs(self):
        with tempfile.TemporaryDirectory() as d:
            result,calls=self.scenario(Path(d),invalid_geometry=True)
            self.assertEqual(calls.count('vision_planning'),2)
            self.assertEqual(result['writer'].uploads,1)

    def test_opencv_fallback_uses_original_pixels_to_check_unclassified_background(self):
        from types import SimpleNamespace
        import numpy as np
        from mye_c_automation.watermark_processing.contracts import policy_options
        from mye_c_automation.watermark_processing.engine import RepairRouter

        pixels=np.full((100,100,3),235,dtype=np.uint8)
        mask=np.zeros((100,100),dtype=np.uint8)
        mask[45:55,40:60]=255
        region=dict(mask=mask,roi=(36,41,64,59),marks=[{}])
        parsed=SimpleNamespace(request={'background_complexity':'UNKNOWN'},pixels=pixels)
        router=RepairRouter()
        for algorithm in ('OPENCV_TELEA','OPENCV_NS'):
            self.assertEqual(router.select(parsed,region,policy_options(),algorithm)[0],algorithm)
        pixels[:,50:]=30
        with self.assertRaisesRegex(ValueError,'UNSUITABLE_ALGORITHM'):
            router.select(parsed,region,policy_options(),'OPENCV_TELEA')

    def test_native_keep_has_only_initial_requests(self):
        with tempfile.TemporaryDirectory() as d:
            result,calls=self.scenario(Path(d),all_keep=True)
            self.assertEqual(calls,['vision_initial','vision_initial']);self.assertEqual(result['writer'].uploads,0)

    def test_native_repair_conditionally_plans_and_reviews_then_reads_back(self):
        with tempfile.TemporaryDirectory() as d:
            result,calls=self.scenario(Path(d))
            self.assertEqual(calls,['vision_initial','vision_initial','vision_planning','vision_quality'])
            self.assertEqual(result['writer'].uploads,1);self.assertEqual(result['writer'].saves,1)
            self.assertTrue(result['result']['content_validation']['ok'])
            originals=json.loads((result['root']/'full_ai_judgements.json').read_text())
            o=next(v['observation'] for v in originals.values() if v['decision']=='REMOVE_TEXT')
            self.assertNotIn('watermarks',o);self.assertNotIn('confidence',o)
            self.assertTrue(list((result['root']/'v2_candidates').glob('*/planning/binding.json')))

    def test_preflight_is_saved_before_execution_and_defers_uncertain_marks(self):
        with tempfile.TemporaryDirectory() as d:
            result,calls=self.scenario(Path(d),uncertain_mark=True,mode='audit')
            root=result['root']
            preflight=json.loads((root/'watermark_preflight.json').read_text())
            entry=next(item for item in preflight['items'].values() if item['decision']=='REVIEW')
            self.assertEqual(entry['regions'],{'REMOVE_TEXT':1,'KEEP':0,'REVIEW':1})
            self.assertEqual([mark['action'] for mark in entry['regional_decisions']],['REMOVE_TEXT','REVIEW'])
            manifest=json.loads((root/'full_audit_evidence_manifest.json').read_text())
            self.assertIn('watermark_preflight.json',{item['path'] for item in manifest['files']})
            self.assertNotIn('vision_quality',calls)
            self.assertEqual(result['writer'].uploads,0)

    def test_planning_can_keep_all_marks_after_the_initial_removal_proposal(self):
        with tempfile.TemporaryDirectory() as d:
            result,calls=self.scenario(Path(d),keep_all=True)
            preflight=json.loads((result['root']/'watermark_preflight.json').read_text())
            entry=next(item for item in preflight['items'].values() if item['plan'])
            self.assertEqual(entry['decision'],'KEEP')
            self.assertEqual(entry['regions']['KEEP'],2)
            self.assertNotIn('vision_quality',calls)
            self.assertEqual(result['writer'].uploads,0)

    def test_automatic_keep_region_does_not_block_visual_quality(self):
        from mye_c_automation.candidate_quality import sha256

        def repair(source,observation,directory,**options):
            target=Path(directory)/'candidate.png'
            mask_path=Path(directory)/'mask.png'
            with Image.open(source) as image:
                candidate=image.convert('RGB')
            position=(candidate.width//10,candidate.height//10)
            candidate.putpixel(position,tuple(255-value for value in candidate.getpixel(position)))
            candidate.save(target)
            mask=Image.new('L',candidate.size)
            mask.putpixel(position,255)
            mask.save(mask_path)
            return dict(output_path=str(target),output_sha256=sha256(target),
                        mask_path=str(mask_path),mask_sha256=sha256(mask_path),
                        algorithm='TEST_LOCAL',execution_observation=observation)

        with tempfile.TemporaryDirectory() as d, patch(
            'mye_c_automation.image_repairs_v2.remove_text',side_effect=repair
        ), patch('mye_c_automation.visual_versions.find_versions',return_value={'matches':{}}):
            result,calls=self.scenario(Path(d),overlapping_keep=True)
            candidates=json.loads((result['root']/'v2_quality.json').read_text())['items']
            self.assertNotIn('WATERMARK_PLAN_PROTECTION_CHANGED',{item.get('reason') for item in candidates})
            self.assertIn('vision_quality',calls,[(q.get('route'),q.get('reason')) for q in candidates])

    def test_watermark_execution_retains_only_library_keep_for_new_jobs(self):
        from mye_c_automation.v2_remediation import _watermark_execution_observation
        shape=dict(bbox=[.1,.1,.4,.24])
        removal=dict(shape,kind='STORE_WATERMARK',action='REMOVE_TEXT',watermark_id='remove')
        retain=dict(shape,kind='PACKAGING_PRINT',action='KEEP',watermark_id='model-box')
        confirmed=dict(shape,kind='UNKNOWN_TEXT',action='KEEP',watermark_id='LIBRARY_approved')
        observation=dict(watermarks=[removal,retain,confirmed],
                         preserve_regions=[dict(shape,kind='PRODUCT_FOREGROUND')],
                         translucent_text={'watermark_id':'remove','text':'store'})
        result=_watermark_execution_observation(observation,{'watermark_geometry':'library_keep_only'})
        self.assertEqual(result['watermarks'],[removal,confirmed])
        self.assertEqual(result['preserve_regions'],[])
        self.assertNotIn('translucent_text',result)
        self.assertEqual(observation['watermarks'],[removal,retain,confirmed])
        self.assertIs(_watermark_execution_observation(observation,{}),observation)

    def test_preflight_continues_after_a_failed_image_and_preserves_mixed_decisions(self):
        from mye_c_automation.ai_judge.staged_vision import VERSION, prepare_watermark_decisions
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            files={};judgements={}
            for value in ('one','two','three'):
                source=root/value;source.write_bytes(value.encode())
                digest=hashlib.sha256(source.read_bytes()).hexdigest()
                files[digest]={'file':str(source)}
                judgements[digest]={'decision':'REMOVE_TEXT','observation':dict(
                    initial('REMOVE_TEXT'),schema_version=VERSION,image_sha256=digest,
                    item_id=value,image_type='MAIN',evidence_ids=['SOURCE'])}
            marks=[
                dict(watermark_id='store',group_id='store',action='REMOVE_TEXT',kind='STORE_WATERMARK',
                     owner='THIRD_PARTY_STORE',content_type='TEXT',bbox=[.1,.1,.3,.2]),
                dict(watermark_id='factory',group_id='factory',action='KEEP',kind='PACKAGING_PRINT',
                     owner='PACKAGING',content_type='TEXT',bbox=[.4,.4,.6,.6]),
            ]
            from unittest.mock import Mock
            judge=Mock()
            judge.request_vision_phase.side_effect=[
                ValueError('fake failure'),
                {'result':dict(watermarks=marks,preserve_regions=[],reason='Separate store and factory marks')},
                {'result':dict(watermarks=[dict(marks[0],owner='UNKNOWN')],preserve_regions=[],
                               reason='Ownership could not be determined')},
            ]
            with patch('mye_c_automation.watermark_library.load_library',return_value=[]):
                entries,_=prepare_watermark_decisions(root,{'contents':files},judgements,judge,{})
            failed,approved,unproven=entries.values()
            self.assertEqual(failed['decision'],'REVIEW')
            self.assertEqual(approved['decision'],'REMOVE_TEXT')
            self.assertEqual(approved['regions'],{'REMOVE_TEXT':1,'KEEP':1,'REVIEW':0})
            saved=json.loads((root/approved['plan']).read_text())
            self.assertEqual([mark['action'] for mark in saved['watermarks']],['REMOVE_TEXT','KEEP'])
            self.assertEqual(unproven['decision'],'REVIEW')
            self.assertEqual(unproven['regional_decisions'][0]['action'],'REVIEW')

    def test_frozen_targets_allow_local_glyph_edges_but_block_unrelated_edits(self):
        from mye_c_automation.v2_remediation import _check_watermark_scope
        with tempfile.TemporaryDirectory() as d:
            source,target=[Path(d)/name for name in ('source.png','candidate.png')]
            image=Image.new('RGB',(100,100),'white')
            image.save(source)
            observation={'watermarks':[dict(action='REMOVE_TEXT',content_type='TEXT',
                                             bbox=[.1,.1,.3,.2])]}
            image.putpixel((31,16),(30,30,30))
            image.save(target)
            _check_watermark_scope(source,target,observation)
            image.putpixel((80,80),(0,0,0))
            image.save(target)
            with self.assertRaisesRegex(ValueError,'WATERMARK_PLAN_OUTSIDE_TARGETS'):
                _check_watermark_scope(source,target,observation)

    def test_native_planning_business_conflict_does_not_repair(self):
        with tempfile.TemporaryDirectory() as d:
            result,calls=self.scenario(Path(d),planning_bad=True,invalid_geometry=True)
            self.assertEqual(calls.count('vision_planning'),1);self.assertNotIn('vision_quality',calls);self.assertEqual(result['writer'].uploads,0)

    def test_native_second_quality_failure_never_uploads(self):
        with tempfile.TemporaryDirectory() as d:
            result,calls=self.scenario(Path(d),quality_bad=True)
            self.assertEqual(result['writer'].uploads,0);self.assertEqual(calls.count('vision_quality'),1)

    def test_staged_ocr_fallback_does_not_rejudge_identical_pixels(self):
        with tempfile.TemporaryDirectory() as d:
            result,calls=self.scenario(Path(d),quality_bad='once',ocr=True)
            self.assertEqual(calls.count('ocr_watermark_selection'),1);self.assertEqual(calls.count('vision_quality'),1)
            self.assertEqual(result['writer'].uploads,0)
            quality=json.loads((result['root']/'v2_quality.json').read_text())['items']
            ocr=next(row for row in quality if row['route']=='ocr')
            self.assertEqual(ocr['reason'],'DUPLICATE_CANDIDATE_PIXELS')
            self.assertEqual(ocr['duplicate_of'],'local')
            self.assertEqual(ocr['candidate_pixel_sha256'],quality[0]['candidate_pixel_sha256'])
            self.assertNotIn('confidence',quality[0]['repair']['execution_observation'])

    def test_modified_planning_evidence_cannot_reapprove_asset(self):
        from mye_c_automation.v2_remediation import verify
        with tempfile.TemporaryDirectory() as d:
            result,_=self.scenario(Path(d))
            proofs=json.loads((result['root']/'v2_action_proofs.json').read_text())['candidates'];row=next(p for p in proofs if p['action']=='REMOVE_TEXT')
            file=next((result['root']/'v2_candidates').glob('*/planning/response.json'));file.write_text('{}')
            with self.assertRaisesRegex(ValueError,'FULL_AUDIT_EVIDENCE_CHANGED'):verify(result['root'],row,result['original'])

    def test_configured_client_rejects_old_protocol(self):
        from mye_c_automation.ai_judge.client import JudgeClient
        from mye_c_automation.model_config import load_config
        from mye_c_automation.budget_manager import BudgetManager
        import mye_c_automation
        package=Path(mye_c_automation.__file__).resolve().parent
        config=load_config(package/'config/model.gateway8788.example.json')
        with tempfile.TemporaryDirectory() as d:
            budget=BudgetManager({'ai_requests':2,'full_resolution_images':2})
            try:
                JudgeClient(budget,Path(d)/'new',config=config)
                with self.assertRaisesRegex(ValueError, 'INVALID_MODEL_CONFIG:vision_protocol'):
                    JudgeClient(budget,Path(d)/'old',config=dict(config,vision_protocol='legacy-v2'))
            finally:budget.close()

    def test_initial_six_fields_and_no_legacy_score_padding(self):
        from mye_c_automation.ai_judge.staged_vision import bind_initial,validate_phase
        row=initial();validate_phase('initial',row)
        out=bind_initial(row,dict(id='x',sha256='a'*64,image_type='MAIN',evidence_ids=['SOURCE']))
        for name in ['confidence','toy_present','angle','clear','product_identity','box_relation','retail_box_bbox']:self.assertNotIn(name,out)
        self.assertEqual(out['image_sha256'],'a'*64);self.assertEqual(row,initial())

    def test_missing_extra_enum_and_wrong_type_rejected(self):
        from mye_c_automation.ai_judge.staged_vision import validate_phase
        values=[dict(initial(),confidence=.9),dict(initial(),decision='ERASE'),dict(initial(),abstain='false')]
        value=initial();value.pop('reason');values.append(value)
        for row in values:
            with self.assertRaises(ValueError):validate_phase('initial',row)

    def test_planning_cannot_remove_product_print_or_use_invalid_coordinates(self):
        from mye_c_automation.ai_judge.staged_vision import validate_phase
        mark=dict(watermark_id='w',group_id='g',action='REMOVE_TEXT',kind='PRODUCT_PRINT',owner='PRODUCT',content_type='TEXT',bbox=[.1,.1,.3,.3])
        for change in [{},{'kind':'STORE_WATERMARK','owner':'THIRD_PARTY_STORE','bbox':[.1,.1,1.1,.3]}]:
            with self.assertRaises(ValueError):validate_phase('planning',dict(watermarks=[dict(mark,**change)],preserve_regions=[],reason='target'))

    def test_quality_requires_four_checks_and_consistent_decision(self):
        from mye_c_automation.ai_judge.staged_vision import phase_prompt, validate_phase
        checks={k:True for k in ['identity_preserved','packaging_preserved','protected_print_preserved','overlay_removed']}
        row=dict(decision='MATCH',abstain=False,checks=checks,residual_watermarks=[],reason='Actual result preserved')
        validate_phase('quality',row)
        self.assertNotIn('no_new_artifacts',phase_prompt('quality'))
        for key in checks:
            value=copy.deepcopy(row);value['checks'][key]=False
            with self.assertRaises(ValueError):validate_phase('quality',value)

    def test_first_prompt_is_under_six_thousand_characters(self):
        from mye_c_automation.ai_judge.staged_vision import phase_prompt
        self.assertLess(len(phase_prompt('initial')),6000)
        self.assertNotIn('glyph_template',phase_prompt('initial'))
        self.assertNotIn('confidence',phase_prompt('initial'))

    def test_staged_request_uses_same_ledger_and_never_legacy_fallback(self):
        from mye_c_automation.ai_judge.client import JudgeClient
        from mye_c_automation.budget_manager import BudgetManager
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);path=root/'source.png';Image.new('RGB',(80,80),'white').save(path)
            budget=BudgetManager({'ai_requests':4,'full_resolution_images':8},root/'budget.sqlite');budget.configure_model_budget({'mode':'RECORD_ONLY','usage_source':'FAKE_TRANSPORT'},'staged')
            calls=[]
            def transport(model,item,context):
                calls.append(item['task_type']);return dict(choices=[dict(finish_reason='stop',message=dict(content=json.dumps(initial())))],usage=dict(prompt_tokens=2,completion_tokens=3,total_tokens=5))
            try:
                client=JudgeClient(budget,root/'cache',transport=transport,retries=0)
                item=dict(id='i',sha256=hashlib.sha256(path.read_bytes()).hexdigest(),local=str(path),image_type='MAIN',evidence_ids=['SOURCE'])
                value=client.request_vision_phase('initial',item,{})
                self.assertEqual(value['result'],initial());self.assertEqual(calls,['vision_initial'])
                self.assertEqual(budget.model_snapshot()['known_tokens'],5)
                client.request_vision_phase('initial',item,{})
                self.assertEqual(len(calls),1)
            finally:budget.close()

if __name__=='__main__':unittest.main()
