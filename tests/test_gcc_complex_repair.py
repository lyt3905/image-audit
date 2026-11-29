from pathlib import Path
import unittest

import numpy as np
from PIL import Image

from mye_c_automation.global_styles import _GCC_REFERENCE, gcc_diagonal_positions
from mye_c_automation.local_watermark_pass import LocalMethodReplay, REPLAYABLE


class GccComplexRepairTests(unittest.TestCase):
    def test_translucent_print_preserves_underlying_coloured_seams(self):
        with Image.open(_GCC_REFERENCE) as im:
            ink = np.asarray(im.convert('RGB')).astype(np.float32)
        h,w = ink.shape[:2]
        yy,xx = np.indices((h+40,w+40))
        clean = np.where(((xx+yy//4)%24<8)[:,:,None],np.uint8([45,100,135]),np.uint8([190,194,202]))
        marked = clean.copy()
        patch = marked[20:20+h,20:20+w]
        alpha = np.clip(ink.mean(2,keepdims=True)/155,0,.8)
        patch[:] = np.rint(ink+(1-alpha)*patch).clip(0,255).astype(np.uint8)
        mark = dict(watermark_id='LIBRARY_GS_gcc-diagonal_0',
                    bbox=[20/(w+40),20/(h+40),(20+w)/(w+40),(20+h)/(h+40)])
        replay = LocalMethodReplay({'contents': {}}, {}, [])
        mask, repaired = replay.reproduce(marked, 'source', mark, 'GCC_STENCIL_INPAINT')
        error = np.abs(repaired.astype(float)-clean)[mask>0].mean()
        self.assertLess(error, 15)

    def test_calibrated_lettering_and_broader_duplicate_share_the_repair(self):
        self.assertIn('GCC_STENCIL_INPAINT', REPLAYABLE)
        source = Path(__file__).parent / 'fixtures/global_glyphs/5173-main3.webp'
        rgb = np.asarray(Image.open(source).convert('RGB'))
        height, width = rgb.shape[:2]
        boxes = gcc_diagonal_positions(rgb, known_store=True)
        self.assertEqual(len(boxes), 8)
        replay = LocalMethodReplay({'contents': {}}, {}, [])
        for box in boxes:
            mark = dict(watermark_id='LIBRARY_GS_gcc-diagonal_0', bbox=box)
            mask, candidate = replay.reproduce(rgb, 'source', mark, 'GCC_STENCIL_INPAINT')
            self.assertTrue(mask.any())
            np.testing.assert_array_equal(candidate[mask == 0], rgb[mask == 0])
            l,t,r,b = box
            wider = dict(watermark_id='LIBRARY_GS_library-sample_1', content_type='TEXT',
                         reading_target='diagonal_down', source_store='gcc-model-store',
                         bbox=[l-7/width,t-7/height,r+7/width,b+7/height])
            alias, pixels = replay.reproduce(rgb, 'source', wider, 'GCC_STENCIL_INPAINT')
            np.testing.assert_array_equal(mask, alias)
            np.testing.assert_array_equal(candidate, pixels)
        with self.assertRaises(ValueError):
            replay.reproduce(np.full_like(rgb, (85,40,65)), 'blank', mark, 'GCC_STENCIL_INPAINT')
        with self.assertRaises(ValueError):
            replay.reproduce(rgb, 'source', dict(wider, source_store='other'), 'GCC_STENCIL_INPAINT')
