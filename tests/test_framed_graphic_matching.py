from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.global_styles import BLIND_PROTOCOL, matches
from mye_c_automation.local_watermark_pass import prepare_local_watermarks


class FramedGraphicTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.field = np.full((170, 320, 3), 255, np.uint8)
        self.graphic = np.full((48, 130, 3), 255, np.uint8)
        cv2.circle(self.graphic, (24, 24), 17, (240, 121, 15), -1)
        cv2.circle(self.graphic, (24, 24), 12, (70, 26, 8), 2)
        cv2.line(self.graphic, (15, 14), (32, 33), (254, 221, 22), 2)
        cv2.ellipse(self.graphic, (47, 13), (9, 5), -20, 0, 360, (12, 132, 48), -1)
        cv2.putText(self.graphic, 'ABC', (61, 36), cv2.FONT_HERSHEY_SIMPLEX, .90, (182, 16, 6), 2)
        ref = self.field.copy()
        ref[4:52, 4:134] = cv2.GaussianBlur(self.graphic, (5, 5), 1.1)
        ref[52:55, :136] = (186, 30, 16)
        ref[:55, 134:136] = (186, 30, 16)
        refpath = self.save('reference', ref)
        digest = sha256(refpath.read_bytes()).hexdigest()
        self.rule = dict(source=digest, stamp=digest, style='approved badge', status='active',
                         source_store='supplier', bbox=[0, 0, 136/320, 55/170], path=str(refpath),
                         source_only=False, reusable_sample=True, approval_version='v1',
                         repair_protocol=BLIND_PROTOCOL, content_type='TEXT_AND_GRAPHIC')

    def save(self, name, rgb):
        path = self.directory / (name + '.png')
        Image.fromarray(rgb).save(path)
        return path

    def photo(self, graphic):
        rgb = self.field.copy()
        rgb[90:138, 151:281] = graphic
        rgb[143:147] = (205, 33, 16)
        return rgb

    def test_translated_reencoded_mark_is_removed_and_nearby_line_is_preserved(self):
        rgb = self.photo(self.graphic)
        path = self.save('photo', rgb)
        key = sha256(path.read_bytes()).hexdigest()
        inv = dict(contents={key: dict(sha256=key, width=320, height=170, file=str(path),
                                       urls=[], occurrence_ids=[])}, occurrences=[])
        job = dict(pid=1, watermark_store='supplier', global_style_rules=[self.rule],
                   image_options=dict(rights='OWNED_OR_LICENSED', max_mask_area=.25))
        _, result = prepare_local_watermarks(self.directory, job, inv)
        row = result['images'][key]
        self.assertEqual(len(row['matches']), 1)
        self.assertEqual(row['status'], 'REPAIRED')
        final = np.asarray(Image.open(row['candidate_path']).convert('RGB'))
        np.testing.assert_array_equal(final, self.photo(np.full_like(self.graphic, 255)))

    def test_missing_letter_or_leaf_and_foreign_store_do_not_authorize_removal(self):
        for name, rows, columns in [('letter', slice(None), slice(95, None)),
                                    ('leaf', slice(3, 22), slice(38, 60))]:
            graphic = self.graphic.copy()
            graphic[rows, columns] = 255
            path = self.save(name, self.photo(graphic))
            with self.subTest(name=name):
                self.assertEqual(matches(path, [self.rule], source_store='supplier'), [])
        path = self.save('other', self.photo(self.graphic))
        self.assertEqual(matches(path, [self.rule], source_store='other'), [])

