import unittest

import cv2
import numpy as np


class NeutralStencilRepairTests(unittest.TestCase):
    def setUp(self):
        self.clean=np.full((90,192,3),(38,25,32),np.uint8)
        cv2.fillPoly(self.clean,[np.array([[30,78],[102,9],[142,9],[65,78]])],(95,11,110))
        cv2.line(self.clean,(0,76),(191,76),(222,182,32),2)
        stencil=np.zeros((28,107),np.uint8)
        cv2.putText(stencil,'Kite 246',(3,21),cv2.FONT_HERSHEY_SIMPLEX,.68,139,2,cv2.LINE_AA)
        self.alpha=stencil.astype(np.float32)/255
        self.box=(38,28,145,56)
        a=np.zeros(self.clean.shape[:2],np.float32)
        a[29:57,39:146]=self.alpha
        self.observed=np.rint((1-a[:,:,None])*self.clean+a[:,:,None]*255).astype(np.uint8)

    def test_translucent_lettering_offset_on_slanted_product_edge(self):
        from mye_c_automation.neutral_stencil_repair import restore
        mask, out, info=restore(self.observed,self.box,self.alpha)
        active=mask>0
        self.assertGreater(active.sum(),200)
        np.testing.assert_array_equal(out[~active],self.clean[~active])
        orig_diff=np.abs(self.observed.astype(float)-self.clean)
        after_diff=np.abs(out.astype(float)-self.clean)
        self.assertLess(after_diff[active].mean(),orig_diff[active].mean()*.22)
        edge=cv2.Canny(cv2.cvtColor(self.clean,cv2.COLOR_RGB2GRAY),15,30)>0
        self.assertLess(after_diff[active&edge].mean(),12)
        self.assertGreater(info['registration_score'],.78)
        mask2,out2,_=restore(self.observed,self.box,self.alpha)
        np.testing.assert_array_equal(mask,mask2)
        np.testing.assert_array_equal(out,out2)

    def test_absent_or_similar_word_never_changes_clean_packaging(self):
        from mye_c_automation.neutral_stencil_repair import restore
        distractor=self.clean.copy()
        cv2.putText(distractor,'Kite 758',(41,49),cv2.FONT_HERSHEY_SIMPLEX,.68,(133,130,127),2,cv2.LINE_AA)
        for sample in (self.clean,distractor):
            with self.assertRaises(ValueError):
                restore(sample,self.box,self.alpha)

