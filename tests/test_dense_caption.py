import unittest
import cv2
import numpy as np

from mye_c_automation.dense_caption import restore


class DenseCaptionTests(unittest.TestCase):
    def test_tightly_cropped_outlined_caption_on_bottom_band(self):
        clean=np.full((140,370,3),245,np.uint8)
        clean[96:]=(99,81,213)
        image=clean.copy()
        for thickness,colour in ((6,(33,19,45)),(3,(229,120,192))):
            cv2.putText(image,'Shop Studio',(44,131),cv2.FONT_HERSHEY_TRIPLEX,1.04,colour,thickness,cv2.LINE_AA)
        yy,xx=np.where((clean!=image).any(axis=2))
        mark=dict(content_type='TEXT',bbox=[(xx.min()+3)/370,(yy.min()+3)/140,(xx.max()+4)/370,yy.max()/140])
        mask,result=restore(image,mark)
        self.assertTrue(mask.any())
        self.assertLess(np.abs(clean.astype(int)-result).max(),12)
        np.testing.assert_array_equal(result[mask==0],image[mask==0])

    def test_product_part_crossing_the_caption_is_preserved(self):
        photo=np.full((130,330,3),(100,79,212),np.uint8)
        cv2.line(photo,(140,8),(169,129),(35,57,61),14)
        cv2.putText(photo,'Toy Studio',(22,86),0,.96,(240,80,150),3,cv2.LINE_AA)
        with self.assertRaises(ValueError):
            restore(photo,dict(content_type='TEXT',bbox=[.06,.47,.59,.69]))
