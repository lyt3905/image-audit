import unittest

import cv2
import numpy as np

from mye_c_automation.strip_restore import restore


class StripRestoreTests(unittest.TestCase):
    def test_removes_fill_and_outlined_shadow_without_smearing_background(self):
        y,x=np.mgrid[:220,:360]
        clean=np.stack([20+.12*x,80+.15*x,46+.10*x],axis=2).astype(np.uint8)
        source=clean.copy()
        cv2.putText(source,'Bright Shop',(29,64),cv2.FONT_HERSHEY_SIMPLEX,.63,(18,16,12),3,cv2.LINE_AA)
        cv2.putText(source,'Bright Shop',(29,63),cv2.FONT_HERSHEY_SIMPLEX,.63,(230,235,229),1,cv2.LINE_AA)
        mask,result=restore(source,dict(content_type='TEXT',bbox=[24/360,44/220,155/360,74/220]))
        self.assertTrue(mask.any())
        self.assertLess(np.abs(result.astype(int)-clean).max(),6)
        np.testing.assert_array_equal(result[mask==0],source[mask==0])

    def test_never_interpolates_a_textured_package(self):
        rng=np.random.default_rng(240)
        source=rng.integers(0,255,(120,230,3),dtype=np.uint8)
        cv2.putText(source,'Shop',(33,63),cv2.FONT_HERSHEY_SIMPLEX,.63,(240,0,25),2)
        with self.assertRaises(ValueError):
            restore(source,dict(content_type='TEXT',bbox=[.10,.32,.62,.62]))

    def test_footer_at_image_edge_uses_its_own_colour_and_keeps_vertical_trim(self):
        clean=np.full((180,350,3),(183,186,190),np.uint8)
        clean[144:]=(139,103,209)
        clean[144:,318:]=(80,36,60)
        source=clean.copy()
        for colour,thickness in [((12,17,36),4),((240,80,174),2)]:
            cv2.putText(source,'Bright Model Store',(5,170),cv2.FONT_HERSHEY_SIMPLEX,.94,colour,thickness,cv2.LINE_AA)
        mask,result=restore(source,dict(content_type='TEXT',bbox=[0,145/180,324/350,1]))
        self.assertTrue(mask.any())
        self.assertLess(np.abs(result.astype(int)-clean).mean(),.3)
        np.testing.assert_array_equal(result[:,318:],clean[:,318:])

    def test_caption_with_an_internal_gap_cannot_erase_only_the_two_ends(self):
        from mye_c_automation.strip_restore import _banner_surface
        photo=np.full((110,300,3),28,np.uint8)
        photo[:,128:159]=(145,139,131)
        cv2.putText(photo,'Bright Model Store',(14,66),0,.88,(152,65,36),2,cv2.LINE_AA)
        self.assertIsNone(_banner_surface(photo,6,40,273,78))
