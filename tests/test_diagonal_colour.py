import unittest,cv2,numpy as np
from mye_c_automation.shop_lettering import diagonal_positions,diagonal_stencil

class DiagonalColourTests(unittest.TestCase):
    def test_locates_tinted_complete_glyph_on_dark_coloured_product(self):
        ref=diagonal_stencil();h,w=ref.shape
        plain=np.full((300,370,3),(82,99,148),np.uint8)
        plain[80:180,65:240]=(195,134,80)
        image=plain.copy();tile=image[70:70+h,90:90+w]
        stamp=cv2.GaussianBlur(ref.astype('float32'),(0,0),.7)[:,:,None]*.18
        tile[:]=np.rint((1-stamp)*tile+stamp*np.float32([8,162,220])).astype('uint8')
        expected=np.array([90,70,90+w,70+h])/[370,300,370,300]
        self.assertTrue(any(np.max(np.abs(np.asarray(b)-expected))<.008 for b in diagonal_positions(image)))
        self.assertFalse(diagonal_positions(plain))
        incomplete=plain.copy();incomplete[70:70+h,90:90+w//3]=tile[:,:w//3]
        self.assertFalse(diagonal_positions(incomplete))

    def test_inverse_keeps_text_and_hard_edges_against_known_clean_truth(self):
        from mye_c_automation.diagonal_colour import _profile,invert_cyan
        ref=diagonal_stencil()
        h,w=ref.shape
        clean=np.full((250,360,3),255,np.uint8)
        cv2.rectangle(clean,(80,46),(180,160),(50,69,94),-1)
        cv2.line(clean,(65,180),(200,70),(200,90,60),6)
        cv2.putText(clean,'RED',(80,110),cv2.FONT_HERSHEY_SIMPLEX,.6,(214,199,180),1)
        marked=clean.copy()
        tile=marked[45:45+h,40:40+w]
        shifted=cv2.warpAffine(_profile(),np.float32([[1,0,.35],[0,1,.2]]),(w,h))
        deficit=40*shifted
        alpha=deficit[:,:,:1]/255
        tile[:]=np.rint(tile*(1-alpha)+255*alpha-deficit).clip(0,255)
        mask,restored,_=invert_cyan(marked,[40,45,40+w,45+h],ref)
        error=lambda im: np.abs(im.astype(float)-clean).sum()
        self.assertLess(error(restored),.10*error(marked))
        np.testing.assert_array_equal(restored[mask==0],marked[mask==0])
        self.assertIsNone(invert_cyan(clean,[40,45,40+w,45+h],ref))

    def test_recorded_algorithm_replays_only_its_own_pixels(self):
        from mye_c_automation.diagonal_colour import _profile
        from mye_c_automation.shop_lettering import DIAGONAL
        from mye_c_automation.local_stroke_repair import approved_diagonal
        from mye_c_automation.local_watermark_pass import LocalMethodReplay,REPLAYABLE
        shape=diagonal_stencil()
        h,w=shape.shape
        mark=dict(bbox=[0,0,1,1],watermark_id='LIBRARY_GS_222-diagonal_0',reference=dict(locator=DIAGONAL))
        replay=LocalMethodReplay({'contents':{}},{},[])
        old='APPROVED_DIAGONAL_STROKES';new='CALIBRATED_CYAN_OVERPRINT'
        self.assertIn(new,REPLAYABLE)
        image=np.rint(255-40*_profile()).clip(0,255).astype('uint8')
        auto_mask,auto_output,meta=approved_diagonal(image,mark)
        self.assertEqual(meta['method'],new)
        mask,output=replay.reproduce(image,'source',mark,new)
        np.testing.assert_array_equal(mask,auto_mask)
        np.testing.assert_array_equal(output,auto_output)
        legacy_mask,legacy_output=replay.reproduce(image,'source',mark,old)
        self.assertTrue(np.any(legacy_mask!=mask) or np.any(legacy_output!=output))
        im=np.full((h,w,3),252,np.uint8);im[shape>0]=(226,239,243)
        with self.assertRaisesRegex(ValueError,'CALIBRATED_CYAN_OVERPRINT_UNAVAILABLE'):
            replay.reproduce(im,'source',mark,new)

    def test_replay_rejects_mismatched_method_receipt(self):
        from unittest.mock import patch
        from mye_c_automation.local_watermark_pass import LocalMethodReplay
        replay=LocalMethodReplay({'contents':{}},{},[])
        with patch('mye_c_automation.local_watermark_pass.approved_diagonal',
                   return_value=(None,None,dict(method='APPROVED_DIAGONAL_STROKES'))):
            with self.assertRaisesRegex(ValueError,'LOCAL_REPLAY_METHOD_CHANGED'):
                replay.reproduce(None,'source',{},'CALIBRATED_CYAN_OVERPRINT')
