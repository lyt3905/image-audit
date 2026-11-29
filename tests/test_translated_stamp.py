import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import cv2
import numpy as np
from PIL import Image

from mye_c_automation.global_styles import matches, BLIND_PROTOCOL


class TranslatedStampTests(unittest.TestCase):
    def test_translucent_shop_word_on_a_different_background(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)
            h,w=112,190
            ink=np.zeros((34,96),np.uint8)
            cv2.putText(ink,'Moss', (5,26),cv2.FONT_HERSHEY_SIMPLEX,.85,255,2,cv2.LINE_AA)
            def render(base, x,y):
                rgb=base.copy()
                area=rgb[y:y+34,x:x+96]
                opacity=.48*ink[:,:,None]/255
                area[:]=np.rint(area*(1-opacity)+np.array([32,32,32])*opacity)
                return rgb
            src=path/'src.png';Image.fromarray(render(np.full((h,w,3),255,np.uint8),3,4)).save(src)
            digest=hashlib.sha256(src.read_bytes()).hexdigest()
            rule=dict(status='active',source=digest,stamp=digest,source_store='example',style='monochrome',
                bbox=[3/w,4/h,99/w,38/h],source_only=False,path=str(src),reusable_sample=True,
                approval_version='example',repair_protocol=BLIND_PROTOCOL,content_type='TEXT')
            y,x=np.mgrid[:h,:w]
            scene=np.stack([60+.4*x,120+.2*y,195-.4*x],axis=-1).astype(np.uint8)
            for pos in [(5,65),(91,30),None]:
                target=path/'photo.png'
                Image.fromarray(render(scene,*pos) if pos else scene).save(target)
                hits=matches(target,[rule],source_store='example')
                self.assertEqual([(round(v['bbox'][0]*w),round(v['bbox'][1]*h)) for v in hits],
                                 [pos] if pos else [])

    def test_badge_at_an_intermediate_scale_away_from_its_original_corner(self):
        with TemporaryDirectory() as tmp:
            directory=Path(tmp)
            canvas=np.full((360,560,3),240,np.uint8)
            tile=canvas[12:70,13:180]
            cv2.putText(tile,'FOREST', (5,40),cv2.FONT_HERSHEY_TRIPLEX,1.0,(174,20,48),2,cv2.LINE_AA)
            cv2.circle(tile,(147,26),14,(22,98,181),3,cv2.LINE_AA)
            cv2.line(tile,(138,29),(153,18),(22,98,181),2,cv2.LINE_AA)
            path=directory/'reference.png';Image.fromarray(canvas).save(path)
            stamp=hashlib.sha256(path.read_bytes()).hexdigest()
            rule=dict(style='forest badge',source=stamp,stamp=stamp,status='active',source_store='shop a',
                    bbox=[13/560,12/360,180/560,70/360],path=str(path),source_only=False,
                    reusable_sample=True,approval_version='v1',repair_protocol=BLIND_PROTOCOL,content_type='TEXT_AND_GRAPHIC')
            target=np.full_like(canvas,185)
            resized=cv2.resize(tile,(112,39),interpolation=cv2.INTER_AREA)
            alpha=(240-resized.min(axis=2).astype(float))/240
            target[208:247,332:444]=np.uint8(np.clip(resized.astype(float)-(1-alpha[:,:,None])*55,0,255))
            target_path=directory/'photo.png';Image.fromarray(target).save(target_path)
            hits=matches(target_path,[rule],source_store='shop a')
            self.assertTrue(any(max(abs(a-b) for a,b in zip([round(x*n) for x,n in zip(h['bbox'],[560,360,560,360])],[332,208,444,247]))<=3 for h in hits))

            target[62:101,54:166]=target[208:247,332:444].copy()
            Image.fromarray(target).save(target_path)
            hits=matches(target_path,[rule],source_store='shop a')
            for left,top in [(54,62),(332,208)]:
                self.assertTrue(any(abs(round(h['bbox'][0]*560)-left)<=3 and
                                    abs(round(h['bbox'][1]*360)-top)<=3 for h in hits))
