import copy
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image


class LocalWatermarkPassTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / 'job'
        self.directory.mkdir()
        self.rgb = np.full((100, 100, 3), 255, np.uint8)
        self.rgb[42:49, 44:55] = [200, 10, 10]
        self.hit = dict(style='store-text', sample_id='GS_store-text_0', action='REMOVE_TEXT',
                        bbox=[.38,.36,.61,.55], content_type='TEXT')
        self.job = dict(pid=123, watermark_store='store', image_options={'rights':'OWNED_OR_LICENSED','max_mask_area':.25},
                        global_style_rules=[dict(source_store='store',status='active')])

    def inventory(self):
        path = self.directory / 'original.png'
        Image.fromarray(self.rgb).save(path)
        key = sha256(path.read_bytes()).hexdigest()
        positions = [dict(id=i, sha256=key,url=i) for i in ['MAIN_000','SKU_000']]
        positions.append(dict(id='DETAIL_000',sha256=None,url='missing'))
        return key,dict(contents={key:dict(file=str(path),sha256=key,width=100,height=100,
                                           format='PNG',urls=['MAIN_000','SKU_000'],
                                           occurrence_ids=['MAIN_000','SKU_000'])},occurrences=positions)

    def run_pass(self, inv):
        from mye_c_automation.local_watermark_pass import prepare_local_watermarks
        with patch('mye_c_automation.local_watermark_pass.matches',return_value=[self.hit]), \
             patch('mye_c_automation.local_watermark_pass.initial_repair',side_effect=self.ink):
            return prepare_local_watermarks(self.directory,self.job,inv)

    def ink(self,rgb,mark):
        mask = np.zeros(rgb.shape[:2],np.uint8)
        mask[42:49,44:55] = 255
        return 'GLYPHS',mask,rgb.copy()

    def test_white_background_references_point_to_repaired_bytes(self):
        key,inv = self.inventory()
        original=copy.deepcopy(inv)
        final,report = self.run_pass(inv)
        self.assertEqual(original,inv)
        rec=report['images'][key]
        self.assertEqual(rec['status'],'REPAIRED')
        dst=rec['final_sha256']
        self.assertNotEqual(dst,key)
        for evidence in [rec,rec['positions'][0]]:
            mask_path=Path(evidence['mask_path'])
            self.assertEqual(sha256(mask_path.read_bytes()).hexdigest(),evidence['mask_sha256'])
            with Image.open(mask_path) as mask:
                self.assertEqual(np.count_nonzero(np.asarray(mask)),77)
        self.assertEqual(rec['positions'][0]['match_index'],0)
        self.assertEqual(rec['candidate_path'],final['contents'][dst]['file'])
        self.assertEqual([o['sha256'] for o in final['occurrences']], [dst,dst,None])
        self.assertEqual(final['contents'][dst]['urls'],['MAIN_000','SKU_000'])
        path=Path(final['contents'][dst]['file'])
        self.assertEqual(sha256(path.read_bytes()).hexdigest(),dst)
        with Image.open(path) as result:
            self.assertTrue(np.all(np.asarray(result.convert('RGB'))==255))

    def test_no_same_view_on_subject_keeps_original_bytes(self):
        self.rgb[38:42,35:65] = 12
        key,inv = self.inventory()
        final,report = self.run_pass(inv)
        self.assertEqual(final,inv)
        rec=report['images'][key]
        self.assertEqual(rec['status'],'SKIPPED')
        self.assertIn('CLEAN_SAME_VIEW_REQUIRED',str(rec))


    def test_keep_region_overrides_watermark_hit(self):
        key,inv = self.inventory()
        with patch('mye_c_automation.local_watermark_pass.protected_positions',
                   return_value=[dict(action='KEEP',bbox=self.hit['bbox'])]):
            final,report = self.run_pass(inv)
        self.assertEqual(final,inv)
        rec=report['images'][key]
        self.assertEqual(rec['reason'],'PROTECTED_REGION')
        self.assertFalse(any(self.directory.rglob('candidate.png')))

    def test_equal_final_images_merge_metadata_and_missing_reference_is_preserved(self):
        key,inv = self.inventory()
        self.rgb[42:49,44:55] = [165,30,30]
        path = self.directory / 'second.png'
        Image.fromarray(self.rgb).save(path)
        other = sha256(path.read_bytes()).hexdigest()
        inv['contents'][other] = dict(inv['contents'][key],sha256=other,file=str(path),
                                      occurrence_ids=['MAIN_001'],urls=['second'])
        inv['occurrences'].append(dict(id='MAIN_001',url='second',sha256=other))
        final,report=self.run_pass(inv)
        self.assertEqual(len(final['contents']),1)
        content=next(iter(final['contents'].values()))
        self.assertEqual(content['urls'],['MAIN_000','SKU_000','second'])
        self.assertEqual(content['occurrence_ids'],['MAIN_000','SKU_000','MAIN_001'])
        self.assertEqual(final['occurrences'][2]['sha256'],None)
        self.assertEqual(report['images'][key]['final_sha256'],report['images'][other]['final_sha256'])

    def test_formal_reuse_needs_identical_per_position_mask_pixels_and_scope(self):
        from mye_c_automation.store_watermarks import reuse_parent_pixels
        key,inv=self.inventory()
        final,manifest=self.run_pass(inv)
        rec=manifest['images'][key]
        original=Image.open(inv['contents'][key]['file']).convert('RGBA')
        candidate=Path(rec['candidate_path'])
        formal=self.directory/'formal.png'
        import shutil
        shutil.copy2(candidate,formal)
        mark=dict(watermark_id='LIBRARY_'+self.hit['sample_id'],bbox=self.hit['bbox'])
        mask=np.zeros(self.rgb.shape[:2],np.uint8)
        mask[42:49,44:55]=255
        self.assertTrue(reuse_parent_pixels(rec,self.directory,formal,np.asarray(original),[mark],{0:(np.s_[:,:],mask,None)}))
        changed=mask.copy()
        changed[41,48]=255
        self.assertFalse(reuse_parent_pixels(rec,self.directory,formal,np.asarray(original),[mark],{0:(np.s_[:,:],changed,None)}))
        rec['mask_sha256']='f'*64
        with self.assertRaisesRegex(ValueError,'LOCAL_CANDIDATE_EVIDENCE_CHANGED'):
            reuse_parent_pixels(rec,self.directory,formal,np.asarray(original),[mark],{0:(np.s_[:,:],mask,None)})

    def test_reused_candidate_bytes_undergo_blind_and_whole_image_quality(self):
        from mye_c_automation.store_watermarks import repair
        key,inv = self.inventory()
        _,manifest = self.run_pass(inv)
        rec = manifest['images'][key]
        source = inv['contents'][key]['file']
        mark = dict(self.hit,watermark_id='LIBRARY_'+self.hit['sample_id'])
        inspector = Mock()
        inspector.inspect_v2.return_value = dict(ok=True,quality_status='PASSED')
        def formal_pixels(rgb,mark):
            method,mask,result = self.ink(rgb,mark)
            result[mask>0] = 255
            return method,mask,result
        def reading(path,*args):
            self.assertEqual(sha256(path.read_bytes()).hexdigest(),rec['final_sha256'])
            return {0:dict(status='UNREADABLE')}
        with patch('mye_c_automation.store_watermarks.initial_repair',side_effect=formal_pixels), \
             patch('mye_c_automation.store_watermarks.blind_read',side_effect=reading) as blind:
            path,receipt=repair(source,[mark],self.directory/'formal',inspector,dict(id=123),{},
                                .25,parent_candidate=(self.directory,rec))
        blind.assert_called_once()
        inspector.inspect_v2.assert_called_once()
        self.assertEqual(receipt['repair']['parent_candidate_sha256'],rec['final_sha256'])
        self.assertEqual(sha256(path.read_bytes()).hexdigest(),rec['final_sha256'])
        inspector.reset_mock()
        with patch('mye_c_automation.store_watermarks.initial_repair',side_effect=formal_pixels), \
             patch('mye_c_automation.store_watermarks.blind_read',return_value={0:dict(status='READABLE')}) as blind:
            with self.assertRaisesRegex(ValueError,'LOCAL_CANDIDATE_BLIND_READ_FAILED'):
                repair(source,[mark],self.directory/'failed',inspector,dict(id=123),{},
                       .25,parent_candidate=(self.directory,rec))
        blind.assert_called_once()
        inspector.inspect_v2.assert_not_called()

    def test_unverified_textured_template_cannot_smear_subject_edge(self):
        self.rgb[:50,:]=(20,115,65)
        key,inv=self.inventory()
        from mye_c_automation.local_watermark_pass import prepare_local_watermarks
        def texture_proposal(rgb,mark):
            _,mask,_=self.ink(rgb,mark)
            return 'TEMPLATE_STROKES',mask,np.zeros_like(rgb)
        with patch('mye_c_automation.local_watermark_pass.matches',return_value=[self.hit]), \
             patch('mye_c_automation.local_watermark_pass.initial_repair',side_effect=texture_proposal):
            final,report=prepare_local_watermarks(self.directory,self.job,inv)
        self.assertEqual(report['images'][key]['status'],'SKIPPED')
        self.assertEqual(final,inv)

    def test_formal_replays_new_colour_repair_and_rejects_rehashed_altered_pixels(self):
        from mye_c_automation.local_watermark_pass import prepare_local_watermarks, LocalMethodReplay
        from mye_c_automation.store_watermarks import repair
        from mye_c_automation import global_styles
        self.rgb[:]=246
        self.rgb[42:49,44:55]=[23,132,75]
        self.rgb[48:52,52:57]=[194,20,70]
        self.hit.update(content_type='TEXT_AND_GRAPHIC',reading_target='text_and_graphic')
        key,inv=self.inventory()
        with patch('mye_c_automation.local_watermark_pass.matches',return_value=[self.hit]), \
             patch('mye_c_automation.local_watermark_pass.initial_repair',side_effect=ValueError('NO_MASK')):
            _,manifest=prepare_local_watermarks(self.directory,self.job,inv)
        rec=manifest['images'][key]
        self.assertEqual(rec['positions'][0]['method'],'SOLID_COLOUR_BACKGROUND')
        mark=dict(self.hit,watermark_id='LIBRARY_'+self.hit['sample_id'])
        replay=LocalMethodReplay(inv,{key:dict(approved_matches=[self.hit])},self.job['global_style_rules'])
        inspector=Mock()
        inspector.inspect_v2.return_value=dict(ok=True,quality_status='PASSED')
        source=inv['contents'][key]['file']
        params=dict(parent_candidate=(self.directory,rec),local_replay=replay)
        with patch('mye_c_automation.store_watermarks.blind_read',return_value={0:dict(status='UNREADABLE')}):
            path,result=repair(source,[mark],self.directory/'formal-v2',inspector,dict(id=123),{},.25,**params)
            inspector.inspect_v2.assert_called_once()
            receipt=result['repair']
            self.assertEqual(receipt['parent_candidate_sha256'],rec['final_sha256'])
            entry=dict(decision='REMOVE_TEXT',repair_protocol=global_styles.BLIND_PROTOCOL,
                       regional_decisions=[mark],approved_matches=[self.hit],source_store='store')
            with patch('mye_c_automation.store_watermarks.verify_readings'), \
                 patch('mye_c_automation.global_styles.matches',return_value=[self.hit]):
                global_styles.verify_pixels(source,path,receipt,entry,[],local_replay=replay)
            inspector.inspect_v2.return_value=dict(ok=False,quality_status='REJECTED')
            with self.assertRaisesRegex(ValueError,'REJECTED'):
                repair(source,[mark],self.directory/'quality-reject',inspector,dict(id=123),{},.25,**params)
            img=Path(rec['candidate_path'])
            with Image.open(img) as photo:
                corrupted=np.array(photo)
            corrupted[44,48,:3]=0
            Image.fromarray(corrupted).save(img)
            rec['final_sha256']=sha256(img.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError,'LOCAL_REPLAY_DID_NOT_REPRODUCE_CANDIDATE'):
                repair(source,[mark],self.directory/'tamper-reject',inspector,dict(id=123),{},.25,**params)

    def test_two_approved_overlapping_samples_count_one_edit_and_replay_once(self):
        from mye_c_automation.local_watermark_pass import prepare_local_watermarks, LocalMethodReplay
        from mye_c_automation.store_watermarks import repair
        self.rgb[:]=246
        self.rgb[42:49,44:55]=[23,132,75]
        key,inv=self.inventory()
        self.hit.update(content_type='TEXT_AND_GRAPHIC',reading_target='text_and_graphic')
        hits=[self.hit,dict(self.hit,sample_id='GS_second_1')]
        with patch('mye_c_automation.local_watermark_pass.matches',return_value=hits), \
             patch('mye_c_automation.local_watermark_pass.initial_repair',side_effect=ValueError('NO_MASK')):
            _,manifest=prepare_local_watermarks(self.directory,self.job,inv)
        rec=manifest['images'][key]
        a,b=rec['positions']
        self.assertTrue(a['applied'])
        self.assertFalse(b['applied'])
        self.assertEqual(b['covered_by'],a['id'])
        self.assertNotIn('method',b)
        replay=LocalMethodReplay(inv,{key:dict(approved_matches=hits)},self.job['global_style_rules'])
        marks=[dict(hit,watermark_id='LIBRARY_'+hit['sample_id']) for hit in hits]
        inspector=Mock()
        inspector.inspect_v2.return_value=dict(ok=True,quality_status='PASSED')
        with patch('mye_c_automation.store_watermarks.blind_read',return_value={0:dict(status='UNREADABLE')}) as blind:
            _,checked=repair(inv['contents'][key]['file'],marks,self.directory/'formal',inspector,dict(id=123),{},.25,
                             parent_candidate=(self.directory,rec),local_replay=replay)
        self.assertEqual(blind.call_args.args[2],[0])
        self.assertEqual(checked['repair']['parent_candidate_sha256'],rec['final_sha256'])
