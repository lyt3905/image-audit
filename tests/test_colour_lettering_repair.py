import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.colour_lettering_repair import restore


class ColourLetteringTests(unittest.TestCase):
    def test_reconstructs_a_word_shared_by_two_different_scenes(self):
        with TemporaryDirectory() as directory:
            y,x=np.mgrid[:115,:305]
            clean=np.uint8(np.stack([215-.3*x,220-.2*x,217-.4*x],axis=2))
            cv2.line(clean,(96,10),(129,109),(49,58,62),12)
            reference=np.full_like(clean,(55,100,149))
            original=clean.copy()
            for image in (original,reference):
                cv2.putText(image,'Northern Toy Store',(22,73),0,.83,(192,44,53),2,cv2.LINE_AA)
            path=Path(directory)/'ref.png'
            Image.fromarray(reference).save(path)
            bounds=[19/305,51/115,265/305,82/115]
            mark=dict(content_type='TEXT',bbox=bounds,reference=dict(
                path=str(path),bbox=bounds,source=hashlib.sha256(path.read_bytes()).hexdigest()))
            mask,candidate=restore(original,mark)
            before=np.abs(original.astype(int)-clean).sum()
            after=np.abs(candidate.astype(int)-clean).sum()
            self.assertLess(after,.27*before)
            np.testing.assert_array_equal(candidate[mask==0],clean[mask==0])
            with self.assertRaises(ValueError):
                restore(clean,mark)
            with self.assertRaisesRegex(ValueError,'INDEPENDENT'):
                restore(reference,mark)

    def test_metal_seams_must_continue_through_the_repaired_strip(self):
        from mye_c_automation.colour_lettering_repair import _broken_edges
        clean=np.full((130,220,3),48,np.uint8)
        for x in (45,66,92,121,146,161):
            cv2.line(clean,(x,12),(x+10,116),(210,210,210),2)
        mask=np.zeros(clean.shape[:2],np.uint8)
        mask[57:73,29:191]=255
        self.assertFalse(_broken_edges(clean,mask,(25,54,195,77)))
        smeared=clean.copy()
        smeared[57:73,29:191]=cv2.blur(clean[57:73,29:191],(13,3))
        self.assertTrue(_broken_edges(smeared,mask,(25,54,195,77)))
