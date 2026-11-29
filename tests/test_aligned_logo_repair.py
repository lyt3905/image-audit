from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.aligned_logo_repair import (
    AlignedLogoRepair, _features, _same_view_patch, consensus_mask, residual_line, subject_contacts, white_background,
)
from mye_c_automation.store_watermarks import repair


class AlignedLogoRepairTests(unittest.TestCase):
    def test_residual_line_requires_reference_agreement_and_preserves_print(self):
        candidate = np.full((40, 64, 3), 30, dtype=np.uint8)
        source = candidate.copy()
        source[16:20, 9:55] = 1
        source[20, 9:55] = 72
        source[20:25, 30:34] = 160
        candidate[20:] = source[20:]
        seed = np.any(source != candidate, axis=2)
        reference = np.full_like(source, 254)
        reference[16:20, 9:55] = 1
        reference[20, 9:55] = 162
        witnesses = [reference] * 6
        protected = np.zeros(seed.shape, dtype=bool)
        protected[:, 18:22] = True
        picked, cleaned = residual_line(source, candidate, seed, witnesses, protected)
        self.assertEqual(np.unique(np.where(picked)[0]).tolist(), [20])
        self.assertFalse(picked[:, 28:36].any())
        self.assertFalse(picked[protected].any())
        self.assertTrue(np.array_equal(cleaned[~picked], candidate[~picked]))
        self.assertEqual(cleaned[20, 26].tolist(), [30, 30, 30])
        self.assertFalse(residual_line(source, candidate, seed, witnesses[:2], protected)[0].any())

    def test_white_fill_requires_neutral_white_around_the_mask(self):
        image = np.full((150, 150, 3), 254, dtype=np.uint8)
        mask = np.zeros((150, 150), dtype=np.uint8)
        mask[40:100, 40:100] = 255
        self.assertEqual(white_background(image, mask).tolist(), [254, 254, 254])
        image[75:105, 100:110] = (30, 70, 128)
        self.assertIsNone(white_background(image, mask))
        image[:] = (180, 180, 180)
        self.assertIsNone(white_background(image, mask))

    def test_same_view_patch_uses_clean_aligned_pixels_and_rejects_overlap(self):
        reference = np.full((280, 300, 3), 255, dtype=np.uint8)
        random = np.random.default_rng(27)
        for x, y in random.integers(28, 240, size=(240, 2)):
            colour = tuple(int(c) for c in random.integers(15, 210, 3))
            cv2.circle(reference, (int(x), int(y)), int(random.integers(2, 7)), colour, -1)
        target = reference.copy()
        target[80:132, 75:129] = (245, 12, 10)
        mask = np.zeros(target.shape[:2], dtype=np.uint8)
        mask[80:132, 75:129] = 255
        box = (70, 75, 134, 137)
        target_features = _features(target, [box])
        features = _features(reference, [])
        aligned = _same_view_patch(target, mask, target_features, reference, features, [])
        self.assertIsNotNone(aligned)
        self.assertTrue(np.array_equal(aligned[mask > 0], reference[mask > 0]))
        self.assertIsNone(_same_view_patch(target, mask, target_features, reference, features, [box]))

    def test_consensus_keeps_logo_and_excludes_changing_product_pixels(self):
        images = []
        for index in range(8):
            image = np.full((100, 100, 3), 255, dtype=np.uint8)
            cv2.rectangle(image, (15, 15), (44, 40), (230, 15, 10), -1)
            cv2.rectangle(image, (49, 15), (70, 40), (15, 20, 230), -1)
            image[60:65, index*10:index*10+10] = 0
            images.append(image)
        mask = consensus_mask(images)
        self.assertTrue(mask[20, 20])
        self.assertTrue(mask[20, 60])
        self.assertFalse(mask[62].any())
        self.assertIsNone(consensus_mask(images[:5]))

    def test_consensus_refuses_unproven_or_non_white_graphics(self):
        tiles = [np.full((50, 50, 3), 255, dtype=np.uint8)] * 6
        self.assertIsNone(consensus_mask(tiles))
        dark = np.zeros((90, 90, 3), dtype=np.uint8)
        dark[20:40, 10:40] = (230, 15, 10)
        dark[20:40, 50:80] = (15, 20, 230)
        self.assertIsNone(consensus_mask([dark] * 6))

    def test_subject_contacts_distinguishes_white_background_from_a_continuous_edge(self):
        image = np.full((400, 400, 3), 255, dtype=np.uint8)
        mask = np.zeros((400, 400), dtype=np.uint8)
        mask[40:180, 40:180] = 255
        mark = {'watermark_id': 'logo', 'bbox': [.1, .1, .45, .45]}
        image[180, 55] = 0
        self.assertEqual(subject_contacts(image, mask, [mark]), [])
        image[180:200, 60:140] = (32, 42, 50)
        self.assertEqual(subject_contacts(image, mask, [mark]), ['logo'])

    def test_store_repair_uses_aligned_logo_and_requests_strict_quality(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            inventory = {'contents': {}}
            entries = {}
            hit = dict(style='logo', bbox=[.1, .1, .9, .9], content_type='TEXT_AND_GRAPHIC',
                       reference={'path': str(root/'0.png')})
            for index in range(6):
                image = np.full((100, 100, 3), 255, dtype=np.uint8)
                image[20:35, 20:40] = (230, 15, 10)
                image[20:35, 45:70] = (15, 20, 230)
                image[-1, -1, 0] = index
                path = root/f'{index}.png'
                Image.fromarray(image).save(path)
                key = sha256(path.read_bytes()).hexdigest()
                inventory['contents'][key] = dict(file=str(path), width=100, height=100)
                entries[key] = {'approved_matches': [hit]}
            aligned = AlignedLogoRepair(inventory, entries,
                                        {'rights': 'OWNED_OR_LICENSED', 'lama_model_sha256': 'bound'})
            inspector = Mock()
            inspector.judge.request_vision_phase.return_value = {
                'result': {'readings': [{'position': 1, 'status': 'UNREADABLE'}]}}
            inspector.inspect_v2.return_value = {'ok': True, 'overlay_scan': {'status': 'NONE'}}
            candidate, receipt = repair(root/'0.png', [dict(hit, watermark_id='LIBRARY_GS_logo_0')],
                                        root/'repair', inspector, {'id': 5443}, {}, .25, aligned_logos=aligned)
            self.assertEqual(receipt['repair']['positions'][0]['method'], aligned.method)
            self.assertTrue(inspector.inspect_v2.call_args.kwargs['observation']['aligned_logo_repair'])
            with Image.open(candidate) as image:
                self.assertEqual(image.getpixel((25, 25))[:3], (255, 255, 255))
                self.assertEqual(image.getpixel((99, 99))[:3], (0, 255, 255))

            def proposed_touchup(source, pixels, mask, *args, diagnostics=None):
                edited = pixels.copy()
                revised = mask.copy()
                edited[55,50] = 240
                revised[55,50] = 255
                return revised, edited, 1

            inspector.inspect_v2.reset_mock()
            inspector.inspect_v2.side_effect = [{'ok': False, 'quality_status': 'FAIL_IDENTITY'},
                                                {'ok': True, 'overlay_scan': {'status': 'NONE'}}]
            with patch.object(aligned,'refine_residual',side_effect=proposed_touchup):
                rolled_back, fallback = repair(root/'0.png',[dict(hit,watermark_id='LIBRARY_GS_logo_0')],
                    root/'fallback',inspector,{'id':5443},{},.25,aligned_logos=aligned)
            self.assertEqual(rolled_back.read_bytes(),candidate.read_bytes())
            self.assertNotIn('refined_residual_pixels',fallback['repair']['positions'][0])
            self.assertTrue(inspector.inspect_v2.call_args_list[0].kwargs['observation']['residual_refinement_regions'])
            self.assertFalse(inspector.inspect_v2.call_args_list[1].kwargs['observation']['residual_refinement_regions'])
            rollback = json.loads((root/'fallback/repair-log.json').read_bytes())
            self.assertEqual((rollback['stage'],rollback['status'],rollback['reason']),
                             ('rollback','BASE_REPAIR_ACCEPTED','FAIL_IDENTITY'))
            self.assertEqual(rollback['positions'][0]['residual_refinement']['changed_pixels'],1)
            fallback_log = json.loads((root/'fallback'/rollback['fallback_log']).read_bytes())
            self.assertEqual(fallback_log['positions'][0]['residual_refinement']['reason'],'DISABLED_FOR_FALLBACK')
            with Image.open(root/'0.png') as photo:
                overlap = np.array(photo)
            overlap[34:54, 20:40] = (15, 35, 55)
            Image.fromarray(overlap).save(root/'overlap.png')
            with self.assertRaisesRegex(ValueError, 'NO_REPAIRABLE_WATERMARK_POSITIONS'):
                repair(root/'overlap.png', [dict(hit, watermark_id='LIBRARY_GS_logo_0')],
                       root/'overlap-review', inspector, {'id': 5443}, {}, .25, aligned_logos=aligned)
            record, = json.loads((root/'overlap-review/positions.json').read_bytes())
            self.assertEqual(record['reason'], 'CLEAN_SAME_VIEW_REQUIRED')
            self.assertEqual(record['residual_refinement']['reason'],'NO_BASE_CANDIDATE')
