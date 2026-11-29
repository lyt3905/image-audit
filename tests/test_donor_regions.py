import hashlib
from pathlib import Path
import tempfile
import unittest

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.donor_regions import DonorRegionRepair


class RegionDonorsTests(unittest.TestCase):
    def test_unsupported_reference_is_skipped(self):
        original=np.full((180,180,3),255,np.uint8)
        box={'bbox':[.3,.3,.6,.6]}
        with self.assertRaises(ValueError):
            DonorRegionRepair({}).propose(original,'absent',box)

    def test_two_distinct_same_view_donors_and_an_independent_clean_reference(self):
        rng=np.random.default_rng(318)
        original=np.full((320,420,3),255,np.uint8)
        left=rng.integers(0,210,(240,135,3),dtype=np.uint8)
        right=rng.integers(0,200,(240,115,3),dtype=np.uint8)
        original[40:280,30:165]=left
        original[35:275,245:360]=right
        refs=[]
        for (x,patch) in [(50,left),(75,right)]:
            photo=np.full((310,285,3),160,np.uint8)
            photo[30:270,x:x+patch.shape[1]]=patch
            refs.append(photo)
        box={'bbox':[.28,.36,.74,.62]}
        mark=original.copy()
        cv2.putText(mark,'WATER',(124,170),cv2.FONT_HERSHEY_SIMPLEX,1.45,(0,0,0),3,cv2.LINE_AA)
        target=cv2.addWeighted(original,.72,mark,.28,0)
        with tempfile.TemporaryDirectory() as temp:
            sources={}
            for i,content in enumerate([target,*refs]):
                path=Path(temp)/f'{i}.png'
                Image.fromarray(content).save(path)
                digest=hashlib.sha256(path.read_bytes()).hexdigest()
                sources[digest]=(str(path),[])
                if not i:
                    target_sha=digest
            mask,repaired,evidence=DonorRegionRepair(sources).propose(target,target_sha,box)
            self.assertGreaterEqual(len(evidence['donors']),2)
            self.assertEqual(np.count_nonzero(repaired[mask==0]!=target[mask==0]),0)
            difference=lambda a:np.abs(a.astype(float)-original).mean()
            self.assertLess(difference(repaired),difference(target)*.8)
            single=dict(list(sources.items())[:2])
            with self.assertRaisesRegex(ValueError,'COMPLEMENTARY_SAME_VIEW'):
                DonorRegionRepair(single).propose(target,target_sha,box)
            clean_path=Path(temp)/'clean.png'
            Image.fromarray(original).save(clean_path)
            clean_sha=hashlib.sha256(clean_path.read_bytes()).hexdigest()
            clean_sources=dict(list(sources.items())[1:])
            clean_sources[clean_sha]=(str(clean_path),[])
            with self.assertRaisesRegex(ValueError,'ISOLATED_OVERLAY_STROKES'):
                DonorRegionRepair(clean_sources).propose(original,clean_sha,box)
