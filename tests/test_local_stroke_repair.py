from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import cv2
import numpy as np
from PIL import Image


class LocalStrokeRepairTests(unittest.TestCase):
    def test_compact_text_can_sample_beyond_its_tight_crop(self):
        from mye_c_automation.local_stroke_repair import solid_logo
        clean=np.full((120,180,3),242,np.uint8)
        image=clean.copy()
        cv2.putText(image,'ABC',(52,70),0,.83,(175,15,33),2,cv2.LINE_AA)
        y,x=np.where((image!=clean).any(2))
        l,t,r,b=x.min(),y.min(),x.max()+1,y.max()+1
        box=[l/180,t/120,r/180,b/120]
        mask,repaired=solid_logo(image,dict(content_type='TEXT',bbox=box))
        self.assertTrue(np.any(mask))
        np.testing.assert_array_equal(clean,repaired)

    def test_flat_coloured_logo_at_two_locations_preserves_lettering_and_frame(self):
        from mye_c_automation.local_stroke_repair import solid_logo
        for left,top in ((8,20),(113,97)):
            original=np.full((160,200,3),248,np.uint8)
            cv2.line(original,(0,top+45),(199,top+45),(30,10,160),2)
            cv2.putText(original,'BOX',(left-2,top+65),0,.35,(0,0,0),1)
            input=original.copy()
            cv2.circle(input,(left+16,top+19),12,(220,95,30),-1)
            cv2.putText(input,'K',(left+32,top+27),0,.7,(15,58,211),2)
            box=[left/200,top/160,(left+53)/200,(top+47)/160]
            mask,result=solid_logo(input,dict(content_type='TEXT_AND_GRAPHIC',bbox=box))
            np.testing.assert_array_equal(result,original)
            self.assertFalse(mask[top+45].any())

    def test_repeated_faint_strokes_improve_without_changing_packaging_edges(self):
        from mye_c_automation.local_stroke_repair import RepeatedStrokes
        with TemporaryDirectory() as tmp:
            contents={};entries={};originals={}
            for i in range(6):
                rgb=np.full((170,240,3),180+8*i,np.uint8)
                cv2.rectangle(rgb,(50+i*19,9),(66+i*19,160),(30+13*i,64,110),-1)
                cv2.putText(rgb,'PRODUCT',(i*12,106-i*8),0,.55,(190,90,145),1)
                ink=np.zeros(rgb.shape[:2],np.uint8)
                x=15 if i%2 else 120
                cv2.putText(ink,'LABEL',(x+1,70),0,.63,255,1,cv2.LINE_AA)
                sample=np.rint(rgb*(1-.115*ink[:,:,None]/255)).astype(np.uint8)
                p=Path(tmp)/f'{i}.png';Image.fromarray(sample).save(p);key=sha256(p.read_bytes()).hexdigest()
                contents[key]=dict(file=str(p),width=240,height=170)
                originals[key]=(rgb,sample,ink)
                entries[key]=dict(approved_matches=[dict(style='stamp',bbox=[x/240,47/170,(x+70)/240,76/170],content_type='TEXT')])
            instance=RepeatedStrokes(dict(contents=contents),entries)
            for key,(rgb,sample,ink) in originals.items():
                mark=entries[key]['approved_matches'][0]
                mask,result,details=instance.propose(sample,mark,key)
                hit=ink>32
                before=np.abs(sample.astype(float)-rgb)[hit].mean()
                after=np.abs(result.astype(float)-rgb)[hit].mean()
                self.assertLess(after,.60*before)
                self.assertLess(np.abs(result.astype(float)-rgb)[ink==0].mean(),.15)
                self.assertGreaterEqual(details['independent_views'],3)
                self.assertTrue(np.array_equal(result[mask==0],sample[mask==0]))


    def test_translucent_stamp_over_sharp_green_product_keeps_its_edge(self):
        from mye_c_automation.local_stroke_repair import reference_strokes
        with TemporaryDirectory() as tmp:
            clean=np.full((150,220,3),248,np.uint8)
            shape=np.array([[39,130],[72,15],[150,105],[198,127]],np.int32)
            cv2.fillPoly(clean,[shape],(12,123,36))
            cv2.line(clean,(80,38),(138,103),(248,212,19),3)
            cv2.line(clean,(55,94),(165,119),(7,16,8),2)
            ink=np.zeros(clean.shape[:2],np.uint8)
            cv2.putText(ink,'SAMPLE',(50,95),0,.75,255,2,cv2.LINE_AA)
            alpha=(ink.astype(float)/255*.38)[:,:,None]
            sample=np.rint((1-alpha)*clean+alpha*32).astype(np.uint8)
            ref=np.rint(np.full_like(clean,255)*(1-alpha)+alpha*32).astype(np.uint8)
            path=Path(tmp)/'ref.png';Image.fromarray(ref).save(path)
            box=[48/220,71/150,144/220,101/150]
            mark=dict(bbox=box,reference=dict(path=str(path),source=sha256(path.read_bytes()).hexdigest(),bbox=box))
            mask,output,info=reference_strokes(sample,mark)
            on=ink>20
            self.assertLess(np.abs(output.astype(float)-clean)[on].mean(),.45*np.abs(sample.astype(float)-clean)[on].mean())
            self.assertLess(np.abs(output.astype(float)-clean)[ink==0].mean(),.1)
            edge=cv2.Canny(clean,30,100)>0
            self.assertLess(np.abs(output.astype(float)-clean)[on&edge].mean(),.7*np.abs(sample.astype(float)-clean)[on&edge].mean())

    def test_both_positive_and_reversed_readable_residuals_are_rejected(self):
        from mye_c_automation.local_stroke_repair import _residual_read
        background=np.full((42,190,3),164,np.uint8)
        ink=np.zeros(background.shape[:2],np.uint8)
        cv2.putText(ink,'SUPPLIER',(4,30),0,.8,255,2,cv2.LINE_AA)
        template=ink.astype(np.float32)/255
        source=np.rint(background+65*template[:,:,None]).astype(np.uint8)
        for sign in (-1,1):
            ghost=np.rint(background+sign*32*template[:,:,None]).astype(np.uint8)
            with self.assertRaisesRegex(ValueError,'STROKE_RESIDUAL'):
                _residual_read(source,ghost,template,background)
        _residual_read(source,background,template,background)

    def test_adjacent_frame_reconstruction_at_all_four_corners(self):
        from mye_c_automation.local_stroke_repair import framed_logo
        clean=np.full((240,300,3),251,np.uint8)
        cv2.rectangle(clean,(0,0),(299,239),(185,20,30),7)
        sample=clean.copy()
        cv2.ellipse(sample,(272,216),(15,10),0,0,360,(25,134,150),-1)
        cv2.putText(sample,'X',(278,234),0,.35,(25,12,220),1)
        for sx in (-1,1):
            for sy in (-1,1):
                image=sample[::sy,::sx].copy()
                x0,x1=(252,296) if sx==1 else (4,48)
                y0,y1=(201,230) if sy==1 else (10,39)
                mark=dict(bbox=[x0/300,y0/240,x1/300,y1/240],content_type='GRAPHIC')
                mask,repaired=framed_logo(image,mark)
                np.testing.assert_array_equal(repaired,clean[::sy,::sx])
                self.assertFalse(np.any(mask[:3]))
                self.assertFalse(np.any(mask[-3:]))
                # The adjacent coloured frame has to be visible along BOTH axes.
                no_side=image.copy(); edge=slice(-5,None) if sx==1 else slice(0,5)
                no_side[:,edge]=251
                with self.assertRaises(ValueError):
                    framed_logo(no_side,mark)

    def test_versioned_diagonal_stencil_removes_tinted_ink_without_shifting_box_edge(self):
        from mye_c_automation.local_stroke_repair import approved_diagonal
        from mye_c_automation.shop_lettering import DIAGONAL,diagonal_stencil
        stamp=cv2.resize(diagonal_stencil(),(185,135),interpolation=cv2.INTER_NEAREST)>0
        clean=np.full((210,300,3),252,np.uint8)
        cv2.fillPoly(clean,[np.array([[0,0],[150,0],[0,125]],np.int32)],(24,38,96))
        marked=clean.copy()
        tile=marked[35:170,36:221]
        ink=stamp&(tile.min(axis=2)>245)
        tile[ink]=(226,239,243)
        mark=dict(watermark_id='LIBRARY_GS_222-diagonal_0',bbox=[36/300,35/210,221/300,170/210],reference={'locator':DIAGONAL})
        mask,result,metadata=approved_diagonal(marked,mark)
        support=np.zeros(marked.shape[:2],bool);support[35:170,36:221]=ink
        self.assertLess(np.abs(result.astype(float)-clean)[support].mean(),.24*np.abs(marked.astype(float)-clean)[support].mean())
        np.testing.assert_array_equal(result[~support],clean[~support])
        with self.assertRaises(ValueError):
            approved_diagonal(clean,mark)
        with self.assertRaises(ValueError):
            approved_diagonal(marked,dict(mark,reference={}))

    def test_gcc_approved_stencil_requires_tinted_ink_with_background_support(self):
        from mye_c_automation.local_stroke_repair import approved_diagonal
        from mye_c_automation.global_styles import _GCC_REFERENCE
        from mye_c_automation.local_watermark_pass import LocalMethodReplay
        tile=np.asarray(Image.open(_GCC_REFERENCE).convert('RGB'))
        h,w=tile.shape[:2]
        clean=np.zeros((h+60,w+70,3),np.uint8)
        marked=clean.copy();marked[25:25+h,40:40+w]=tile
        mark=dict(watermark_id='LIBRARY_GS_gcc-diagonal_0',
                  bbox=[40/(w+70),25/(h+60),(40+w)/(w+70),(25+h)/(h+60)])
        mask,result,meta=approved_diagonal(marked,mark)
        self.assertLess(np.abs(result.astype(float)-clean).mean(),.16*np.abs(marked.astype(float)-clean).mean())
        replay=LocalMethodReplay({'contents':{}},{},[])
        replay_mask,replay_image=replay.reproduce(marked,'original',mark,meta['method'])
        np.testing.assert_array_equal(replay_mask,mask)
        np.testing.assert_array_equal(replay_image,result)
        with self.assertRaises(ValueError):
            approved_diagonal(np.full_like(clean,(75,45,50)),mark)
