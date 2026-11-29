import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from mye_c_automation import store_watermarks as gcc
from mye_c_automation.ai_judge.client import JudgeClient
from mye_c_automation.budget_manager import BudgetManager
from mye_c_automation.global_styles import digest, gcc_diagonal_rule, matches, source_store_name


SOURCE = Path(__file__).parent/'fixtures/global_glyphs/5173-main2.webp'


class GCCBlindWatermarkTests(unittest.TestCase):
    def test_source_store_and_visual_evidence(self):
        rules=[gcc_diagonal_rule()]
        self.assertEqual(source_store_name({'sourceShopName':'  GCC Model Store  ','shopId':7}),'gcc-model-store')
        self.assertEqual(source_store_name({'shopName':'GCC Model Store','shopId':7}),'')
        self.assertEqual(len(matches(SOURCE,rules,source_store='gcc-model-store')),8)
        self.assertEqual(matches(SOURCE,rules,source_store='other shop'),[])
        clean=Path(__file__).parent/'fixtures/visual_versions/clean.bin'
        self.assertEqual(matches(clean,rules,source_store='gcc-model-store'),[])
        with tempfile.TemporaryDirectory() as temp, Image.open(SOURCE) as photo:
            canvas=Image.new('RGB',(photo.width+100,photo.height))
            canvas.paste(photo,(50,0))
            path=Path(temp)/'wide.png'
            canvas.save(path)
            self.assertEqual(len(matches(path,rules,source_store='gcc-model-store')),8)

    def test_blind_wire_excludes_source_and_store(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            budget=BudgetManager({})
            self.addCleanup(budget.close)
            judge=JudgeClient(budget,root/'cache')
            image=root/'candidate.png'
            crop=root/'crop.png'
            Image.new('RGB',(120,80),'white').save(image)
            Image.new('RGB',(20,20),'black').save(crop)
            item=dict(id='blind',local=str(image),sha256=digest(image),extra_images=[
                dict(image_id='CROP_1',path=str(crop),sha256=digest(crop))])
            output={'readings':[{'position':1,'status':'UNREADABLE','text':''}]}
            raw=dict(choices=[dict(finish_reason='stop',message=dict(content=json.dumps(output)))])
            with patch.object(judge,'_invoke_adapter',return_value=raw) as call:
                response=judge.request_vision_phase('blind_read',item,{'pid':1,'title':'GCC Model Store'})
            self.assertEqual(response['result'],output)
            content=call.call_args.args[1]['messages'][0]['content']
            text=' '.join(p['text'] for p in content if 'text' in p)
            self.assertNotIn('GCC',text)
            self.assertNotIn('SOURCE',text)
            self.assertEqual(call.call_args.kwargs['images'],[digest(image),digest(crop)])
            item['extra_images'][0]['image_id']='SOURCE'
            with self.assertRaisesRegex(ValueError,'CANDIDATE_CROPS_REQUIRED'):
                judge.request_vision_phase('blind_read',item,{})

    def test_only_readable_position_is_repaired_again(self):
        hits=matches(SOURCE,[gcc_diagonal_rule()])[:3]
        marks=[dict(watermark_id='LIBRARY_'+h['sample_id'],bbox=h['bbox']) for h in hits]
        class Inspector:
            calls=0
            @property
            def judge(self): return self
            def request_vision_phase(self,phase,item,context):
                self.calls+=1
                statuses=['UNREADABLE','READABLE','UNCERTAIN'] if self.calls==1 else ['UNREADABLE']
                self_test.assertEqual(len(item['extra_images']),len(statuses))
                from mye_c_automation.ai_judge.staged_vision import fingerprint
                payload=dict(context={},crop_count=len(statuses),reading_targets=item['reading_targets'])
                return dict(phase=phase,source_sha256=item['sha256'],payload_sha256=fingerprint(payload),result={'readings':[
                    dict(position=i,status=s,text='GCC' if s=='READABLE' else '')
                    for i,s in enumerate(statuses,1)]})
            def inspect_v2(self,*args,**kwargs):
                return dict(ok=True,quality_status='PASS',overlay_scan=dict(status='NONE',regions=[]))
        self_test=self
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp)
            with patch.object(gcc,'residual_repair',wraps=gcc.residual_repair) as retry:
                image,result=gcc.repair(SOURCE,marks,folder,Inspector(),{'id':1},{},.25)
            self.assertEqual([c.args[1]['watermark_id'] for c in retry.call_args_list],[marks[1]['watermark_id']])
            records=result['repair']['positions']
            self.assertEqual([r['ok'] for r in records],[True,True,False])
            gcc.verify_readings(image,result['repair'])
            with Image.open(image) as f, Image.open(SOURCE) as original:
                box=tuple(round(n*v) for n,v in zip(f.size*2,marks[2]['bbox']))
                np.testing.assert_array_equal(np.array(f.convert('RGB').crop(box)),np.array(original.convert('RGB').crop(box)))
            records[0]['ok']=False
            with self.assertRaisesRegex(ValueError,'GCC_BLIND_RESULT_CHANGED'):
                gcc.verify_readings(image,result['repair'])
