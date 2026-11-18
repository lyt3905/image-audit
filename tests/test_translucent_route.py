import unittest

from mye_c_automation.ai_judge.staged_vision import validate_phase


def synthetic_image(path):
    from PIL import Image, ImageDraw, ImageFont

    photo = Image.new('RGB',(800,800),(184,184,184))
    draw = ImageDraw.Draw(photo)
    draw.rounded_rectangle((325,302,435,482), radius=15, fill=(229,224,215))
    draw.line((340,309,340,467),fill=(136,125,99),width=3)
    text = 'Demo Hobby Store'
    mask = Image.new('L',photo.size)
    face = ImageFont.load_default(size=60)
    box = face.getbbox(text)
    ImageDraw.Draw(mask).text((65-box[0],360-box[1]),text,font=face,fill=255)
    bounds = mask.getbbox()
    photo = Image.composite(Image.new('RGB',photo.size,(155,155,155)),
                            photo,mask.point(lambda value:round(value*.8)))
    photo.save(path)
    mark = dict(watermark_id='w',group_id='g',action='REMOVE_TEXT',
                kind='STORE_WATERMARK',owner='THIRD_PARTY_STORE',content_type='TEXT',
                bbox=[value/800 for value in bounds])
    return dict(watermarks=[mark],preserve_regions=[
        dict(kind='PRODUCT_FOREGROUND',scope='EXACT_REGION',bbox=[.4,.374,.55,.609])
    ],translucent_text=dict(watermark_id='w',text=text),reason='Visible translucent store lettering')


class TranslucentRouteTests(unittest.TestCase):
    def test_planning_accepts_a_bound_translucent_text_hint(self):
        mark = dict(watermark_id='w', group_id='g', action='REMOVE_TEXT',
                    kind='STORE_WATERMARK', owner='THIRD_PARTY_STORE',
                    content_type='TEXT', bbox=[.03,.35,.97,.61])
        plan = dict(watermarks=[mark], preserve_regions=[], reason='Added text',
                    translucent_text=dict(watermark_id='w', text='Demo Store'))
        self.assertEqual(validate_phase('planning', plan), plan)
        plan['translucent_text']['watermark_id'] = 'different'
        with self.assertRaisesRegex(ValueError, 'TRANSLUCENT_TARGET_UNBOUND'):
            validate_phase('planning', plan)

    def test_unavailable_foreground_protection_does_not_try_broad_removal(self):
        from mye_c_automation.watermark_processing.translucent import select_target

        mark = dict(watermark_id='w', action='REMOVE_TEXT', content_type='TEXT',
                    bbox=[.03,.35,.97,.61])
        observation = dict(watermarks=[mark], preserve_regions=[],
                           translucent_text=dict(watermark_id='w', text='Demo Store'))
        with self.assertRaisesRegex(ValueError, 'TRANSLUCENT_FOREGROUND_UNBOUND'):
            select_target(observation)
        observation.pop('translucent_text')
        self.assertIsNone(select_target(observation))

    def test_background_correction_keeps_foreground_and_actual_mask_exact(self):
        from pathlib import Path
        import tempfile
        from mye_c_automation.candidate_quality import sha256
        from mye_c_automation.watermark_processing.translucent import try_repair, verify_protection

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'input.png'
            observation = synthetic_image(path)
            observation['image_sha256'] = sha256(path)
            repair = try_repair(path,observation,Path(temp)/'candidate',max_mask_area=.25)
            verify_protection(path,repair['output_path'],repair['mask_path'],observation)
            self.assertNotEqual(repair['output_sha256'],repair['input_sha256'])

    def test_blank_background_does_not_admit_invented_glyphs(self):
        from pathlib import Path
        import tempfile
        from PIL import Image
        from mye_c_automation.candidate_quality import sha256
        from mye_c_automation.watermark_processing.translucent import try_repair

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'input.png'
            observation = synthetic_image(path)
            Image.new('RGB',(800,800),(184,184,184)).save(path)
            observation['image_sha256'] = sha256(path)
            with self.assertRaisesRegex(ValueError,'TRANSLUCENT_GLYPH_FIT_UNRELIABLE'):
                try_repair(path,observation,Path(temp)/'candidate',max_mask_area=.25)

    def test_clipped_text_hint_recovers_visibly_matching_trailing_glyphs(self):
        from pathlib import Path
        import tempfile
        import numpy as np
        from PIL import Image
        from mye_c_automation.candidate_quality import sha256
        from mye_c_automation.watermark_processing.translucent import try_repair,verify_protection

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'input.png'
            observation = synthetic_image(path)
            observation['image_sha256'] = sha256(path)
            box = observation['watermarks'][0]['bbox']
            box[2] -= .05*(box[2]-box[0])
            repair = try_repair(path,observation,Path(temp)/'candidate',max_mask_area=.25)
            verify_protection(path,repair['output_path'],repair['mask_path'],observation)
            mask = np.asarray(Image.open(repair['mask_path'])) > 0
            right = int(np.ceil(box[2]*800))
            self.assertGreater(int(mask[:,right:].sum()),25)
            self.assertFalse(mask[:,right+40:].any())

    def test_same_source_with_jittered_planning_has_identical_pixels(self):
        from copy import deepcopy
        from pathlib import Path
        import tempfile
        from mye_c_automation.candidate_quality import sha256
        from mye_c_automation.watermark_processing.translucent import try_repair

        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            path=root/'input.png'
            a=synthetic_image(path)
            a['image_sha256']=sha256(path)
            b=deepcopy(a)
            b['watermarks'][0]['bbox'][1] += .007
            b['watermarks'][0]['bbox'][2] -= .021
            b['preserve_regions'][0]['bbox']=[.385,.37,.57,.62]
            first=try_repair(path,a,root/'a',max_mask_area=.25)
            second=try_repair(path,b,root/'b',max_mask_area=.25)
            self.assertEqual(first['mask_sha256'],second['mask_sha256'])
            self.assertEqual(first['output_sha256'],second['output_sha256'])
