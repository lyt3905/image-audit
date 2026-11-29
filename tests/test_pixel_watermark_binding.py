import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont


class PixelWatermarkBindingTests(unittest.TestCase):
    def test_finds_a_whole_line_outside_the_local_search(self):
        from mye_c_automation.watermark_processing.pixel_binding import bind_text
        image = Image.new('RGB', (800, 800), (215, 215, 215))
        draw = ImageDraw.Draw(image)
        draw.text((220, 454), 'Consistent colored text spans the complete row',
                  fill=(175, 27, 36), font=ImageFont.load_default(size=19))
        observed = dict(schema_version='image-review.staged-v1', preserve_regions=[],
                        watermarks=[dict(action='REMOVE_TEXT', owner='THIRD_PARTY_STORE',
                            kind='STORE_WATERMARK', content_type='TEXT', repair_mode='REGION',
                            bbox=[.29,.71,.72,.74], watermark_id='w', group_id='g')])
        execution, bindings = bind_text(np.array(image), observed)
        self.assertTrue(bindings)
        self.assertLess(execution['watermarks'][0]['bbox'][1],.60)

    def test_top_edge_hint_is_not_rebound_to_an_interior_label(self):
        from mye_c_automation.watermark_processing.pixel_binding import bind_text
        image = Image.new('RGB', (800, 800), (215, 215, 215))
        ImageDraw.Draw(image).text((250,145),'Interior product labels in a row',
            fill=(175,27,36),font=ImageFont.load_default(size=20))
        hint = dict(action='REMOVE_TEXT',owner='THIRD_PARTY_STORE',kind='STORE_WATERMARK',
                    content_type='TEXT',repair_mode='REGION',bbox=[.30,.01,.68,.05],
                    watermark_id='w',group_id='g')
        observation = dict(schema_version='image-review.staged-v1',preserve_regions=[],watermarks=[hint])
        execution, bindings = bind_text(np.array(image),observation)
        self.assertEqual(execution['watermarks'][0]['bbox'],hint['bbox'])
        self.assertFalse(bindings)

    def test_top_edge_lateral_correction_preserves_original_vertical_span(self):
        from mye_c_automation.watermark_processing.pixel_binding import bind_text
        image = Image.new('RGB',(800,800),(215,215,215))
        ImageDraw.Draw(image).text((224,12),'Long identifier text at the edge',
            fill=(28,40,176),font=ImageFont.load_default(size=19))
        hint=dict(action='REMOVE_TEXT',owner='OWN_STORE',kind='STORE_WATERMARK',
                  content_type='TEXT',repair_mode='REGION',bbox=[.37,.004,.67,.04],
                  watermark_id='id',group_id='id')
        original=dict(schema_version='image-review.staged-v1',preserve_regions=[],watermarks=[hint])
        execution, bindings = bind_text(np.array(image),original)
        self.assertTrue(bindings)
        corrected=execution['watermarks'][0]['bbox']
        self.assertLess(corrected[0],hint['bbox'][0])
        self.assertLessEqual(corrected[1],hint['bbox'][1]+1/800)
        self.assertGreaterEqual(corrected[3],hint['bbox'][3]-1/800)

    def test_protection_conflict_keeps_source_evidence_for_residual_check(self):
        from unittest.mock import patch
        from mye_c_automation.watermark_processing.pixel_binding import bind_text
        pixels=np.zeros((800,800,3),dtype=np.uint8)
        hint=dict(action='REMOVE_TEXT',owner='OWN_STORE',kind='STORE_WATERMARK',
                  content_type='TEXT',repair_mode='REGION',bbox=[.28,.62,.75,.66],
                  watermark_id='id',group_id='id')
        protected=dict(kind='PACKAGING_PRINT',bbox=[.43,.58,.47,.61])
        original=dict(schema_version='image-review.staged-v1',preserve_regions=[protected],watermarks=[hint])
        line=(90,(252,462,585,480),0,np.ones((18,333),dtype=bool))
        with patch('mye_c_automation.watermark_processing.pixel_binding._lines',return_value=[line]):
            execution, bindings = bind_text(pixels,original)
        self.assertEqual(execution['watermarks'][0]['bbox'],hint['bbox'])
        self.assertEqual(len(bindings),1)
        self.assertFalse(bindings[0].relocates)

    def test_uses_end_to_end_evidence_and_does_not_shorten_the_search_hint(self):
        from mye_c_automation.watermark_processing.pixel_binding import bind_text
        image = Image.new('RGB', (800, 800), (215, 215, 215))
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=19)
        draw.text((210,460),'First segment',fill=(176,28,39),font=font)
        draw.text((390,460),'continues to the end',fill=(176,28,39),font=font)
        observed = dict(schema_version='image-review.staged-v1', preserve_regions=[],
                        watermarks=[dict(action='REMOVE_TEXT', owner='THIRD_PARTY_STORE',
                            kind='STORE_WATERMARK', content_type='TEXT', repair_mode='REGION',
                            bbox=[.24,.51,.67,.546], watermark_id='w', group_id='g')])
        execution, bindings = bind_text(np.array(image), observed)
        self.assertTrue(bindings)
        self.assertGreater(execution['watermarks'][0]['bbox'][2],.67)
        self.assertLess(execution['watermarks'][0]['bbox'][1],.59)

    def test_shifted_chromatic_text_binds_to_source_and_proves_residual(self):
        from mye_c_automation.watermark_processing.pixel_binding import bind_text, retained_strokes
        image = Image.new('RGB', (800, 800), (215, 215, 215))
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=19)
        draw.text((236, 458), 'Verified overlay appears on this row', fill=(180, 20, 30), font=font)
        pixels = np.array(image)
        original = dict(schema_version='image-review.staged-v1', preserve_regions=[],
                        watermarks=[dict(action='REMOVE_TEXT', owner='THIRD_PARTY_STORE',
                            kind='STORE_WATERMARK', content_type='TEXT', repair_mode='REGION',
                            bbox=[.29,.50,.59,.54], watermark_id='w', group_id='g')])
        execution, bindings = bind_text(pixels, original)
        self.assertEqual(len(bindings), 1)
        self.assertGreater(execution['watermarks'][0]['bbox'][1], .55)
        self.assertEqual(original['watermarks'][0]['bbox'][1], .50)
        self.assertTrue(retained_strokes(pixels, bindings, source=pixels))
        self.assertFalse(retained_strokes(np.full_like(pixels, 215), bindings, source=pixels))
        left, top, right, bottom = bindings[0].box
        smear = np.full_like(pixels, 215)
        for fill in ((177, 105, 112), (180, 20, 30)):
            with self.subTest(smear_color=fill):
                smear[top:bottom, left:right] = fill
                self.assertFalse(retained_strokes(smear, bindings, source=pixels))
        partial = np.full_like(pixels, 215)
        x = bindings[0].box[0]
        partial[:,x:x+32] = pixels[:,x:x+32]
        self.assertTrue(retained_strokes(partial,bindings,source=pixels)[0].get('unchanged_segment'))
        original['watermarks'][0]['bbox'] = [.235,.50,.785,.53]
        execution, bindings = bind_text(pixels, original)
        self.assertEqual(len(bindings),1)
        self.assertGreater(execution['watermarks'][0]['bbox'][1],.55)
        original['preserve_regions'] = [dict(kind='PACKAGING_PRINT',bbox=[.16,.55,.90,.64])]
        self.assertFalse(bind_text(pixels, original)[1])

    def test_pixel_identity_ignores_png_encoding(self):
        from mye_c_automation.watermark_processing.pixel_binding import pixel_digest
        with tempfile.TemporaryDirectory() as d:
            paths = [Path(d) / f'{i}.png' for i in range(2)]
            image = Image.new('RGB', (30, 30), 'white')
            for path, level in zip(paths, (0, 9)):
                image.save(path, compress_level=level)
            self.assertNotEqual(paths[0].read_bytes(), paths[1].read_bytes())
            self.assertEqual(pixel_digest(paths[0]), pixel_digest(paths[1]))

    def test_verified_telea_requires_stroke_coverage_and_preserves_outside(self):
        from mye_c_automation.candidate_quality import sha256
        from mye_c_automation.image_repairs_v2 import deterministic_quality
        from mye_c_automation.watermark_processing.pixel_binding import TextBinding, telea_from_verified_mask

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source, mask_path = root/'source.png', root/'mask.png'
            original = np.full((100,100,3),210,dtype=np.uint8)
            original[48:53,30:65] = (170,30,30)
            original[0,0] = (0,0,0)
            Image.fromarray(original).save(source)
            strokes = np.ones((5,35),dtype=bool)
            binding = TextBinding('w',(30,48,65,53),0,strokes,False)
            mask = np.zeros((100,100),dtype=np.uint8)
            repair = dict(input_sha256=sha256(source),mask_path=str(mask_path),execution_observation={})
            Image.fromarray(mask).save(mask_path)
            repair['mask_sha256'] = sha256(mask_path)
            with self.assertRaisesRegex(ValueError,'VERIFIED_TELEA_MASK_UNSUITABLE'):
                telea_from_verified_mask(source,repair,[binding],root,None)
            mask[47:54,29:66] = 255
            Image.fromarray(mask).save(mask_path)
            repair['mask_sha256'] = sha256(mask_path)
            candidate = telea_from_verified_mask(source,repair,[binding],root,None)
            self.assertTrue(deterministic_quality(source,candidate['output_path'],mask_path)['ok'])
