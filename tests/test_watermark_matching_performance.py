import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.global_styles import matches


class WatermarkMatchingPerformanceTests(unittest.TestCase):
    def test_product_prefers_shop_then_learns_a_style_from_a_full_search(self):
        from mye_c_automation.ai_judge.staged_vision import prepare_watermark_decisions

        with TemporaryDirectory() as directory:
            root = Path(directory)
            rng = np.random.default_rng(57)
            tiles = [rng.integers(0, 256, (16, 16, 3), dtype=np.uint8) for _ in range(3)]
            rules = []
            for index, tile in enumerate(tiles):
                pixels = np.zeros((64, 64, 3), dtype=np.uint8)
                pixels[16:32, 16:32] = tile
                path = root / f'ref-{index}.png'
                Image.fromarray(pixels).save(path)
                sha = hashlib.sha256(path.read_bytes()).hexdigest()
                rules.append(dict(source=sha, stamp=sha, path=str(path), bbox=[.25,.25,.5,.5],
                                  style=f'style-{index}', source_only=False, source_store=f'shop-{index}'))
            contents = {}
            for seq, index in enumerate([0, 1, 1]):
                pixels = np.zeros((64, 64, 3), dtype=np.uint8)
                pixels[32:48, seq:seq+16] = tiles[index]
                path = root / f'image-{seq}.png'
                Image.fromarray(pixels).save(path)
                contents[hashlib.sha256(path.read_bytes()).hexdigest()] = {'file':str(path)}
            results = {sha:dict(decision='KEEP', observation={}) for sha in contents}
            with patch('mye_c_automation.global_styles.matches', wraps=matches) as scans:
                entries,_ = prepare_watermark_decisions(root, {'contents':contents}, results, None, {},
                    global_rules=rules, confirmed_only=True, whole_image_overlay_scan=True, source_store='shop-0')
            scopes = [call.kwargs.get('preferred_styles') for call in scans.call_args_list]
            self.assertEqual(scopes, [('style-0',), ('style-0',), None, ('style-0','style-1')])
            for (sha, entry), index in zip(entries.items(), [0, 1, 1]):
                self.assertEqual([hit['style'] for hit in entry['approved_matches']], [f'style-{index}'])
                replay = matches(contents[sha]['file'], rules, source_store='shop-0',
                                 preferred_styles=entry.get('match_search_styles'))
                self.assertEqual(replay, entry['approved_matches'])

            # With no shop identity, use one full search even if an exact
            # original elsewhere in this product already identifies one style.
            source = Path(rules[1]['path'])
            originals = {**contents, rules[1]['source']:{'file':str(source)}}
            model = {sha:dict(decision='KEEP', observation={}) for sha in originals}
            with patch('mye_c_automation.global_styles.matches', wraps=matches) as scans:
                prepare_watermark_decisions(root, {'contents':originals}, model, None, {},
                    global_rules=rules, confirmed_only=True, whole_image_overlay_scan=True)
            self.assertEqual([call.kwargs.get('preferred_styles') for call in scans.call_args_list],
                             [None] + [('style-0','style-1')] * 3)

    def test_reusable_two_colour_logo_matches_over_texture_at_multiple_positions(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'reference.png'
            target = Path(directory) / 'target.png'
            reference = np.full((160, 200, 3), 255, dtype=np.uint8)
            cv2.putText(reference, 'R', (33, 77), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (230, 12, 22), 5)
            cv2.putText(reference, 'B', (65, 94), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (15, 25, 230), 5)
            reference[98:100, 30:100] = 70
            Image.fromarray(reference).save(source)
            stamp = reference[40:100, 30:100]
            ink = (stamp.max(axis=2) - stamp.min(axis=2)) > 85
            texture = np.random.default_rng(45).integers(32, 230, (160, 200, 1), dtype=np.uint8)
            image = np.repeat(texture, 3, axis=2)
            for x, y in [(12, 16), (113, 89)]:
                image[y:y+60, x:x+70][ink] = stamp[ink]
            image[85:145, 27:97][ink] = (230, 12, 22)
            Image.fromarray(image).save(target)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            rule = dict(source=digest, stamp=digest, bbox=[.15, .25, .5, .625],
                        path=str(source), source_only=False, status='active', style='two-colour-logo',
                        content_type='TEXT_AND_GRAPHIC', global_reuse=True, reusable_sample=True,
                        approval_version='approved')
            self.assertEqual(
                sorted((round(hit['bbox'][0] * 200), round(hit['bbox'][1] * 160))
                       for hit in matches(target, [rule])),
                [(12, 16), (113, 89)],
            )
            pending_box = [21/200, 23/160, 73/200, 65/160]
            pending = dict(source=hashlib.sha256(target.read_bytes()).hexdigest(), bbox=pending_box,
                           status='review', source_only=True, unreviewed_detection=True)
            self.assertEqual(len(matches(target, [rule, pending])), 2)
            self.assertEqual(len(matches(target, [rule, dict(pending, status='rejected')])), 1)

    def test_identical_templates_share_scan_and_keep_distinct_rules(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'reference.png'
            target = Path(directory) / 'target.png'
            pixels = np.random.default_rng(11).integers(0, 256, (32, 40, 3), dtype=np.uint8)
            Image.fromarray(pixels).save(source)
            target_pixels = pixels.copy()
            target_pixels[0, 0] = 0
            Image.fromarray(target_pixels).save(target)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            rule = dict(source=digest, stamp=digest, bbox=[.25,.25,.75,.75],
                        path=str(source), source_only=False, status='active')
            with patch('cv2.matchTemplate', wraps=cv2.matchTemplate) as search:
                result = matches(target, [dict(rule, style='one'), dict(rule, style='two')])
            self.assertEqual([hit['style'] for hit in result], ['one', 'two'])
            self.assertEqual(search.call_count, 1)

    def test_impossible_color_distance_skips_only_direct_scan(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'reference.png'
            target = Path(directory) / 'target.png'
            pixels = np.random.default_rng(22).integers(120, 255, (28, 36, 3), dtype=np.uint8)
            Image.fromarray(pixels).save(source)
            Image.fromarray(pixels // 8).save(target)
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            rule = dict(source=digest, stamp=digest, bbox=[0,0,1,1], path=str(source),
                        source_only=False, status='active', style='label')
            with patch('cv2.matchTemplate', wraps=cv2.matchTemplate) as search:
                self.assertEqual(matches(target, [rule]), [])
            self.assertEqual(search.call_count, 0)

    def test_warm_matches_still_queue_new_watermarks_and_reject_changed_references(self):
        from mye_c_automation.ai_judge.staged_vision import prepare_watermark_decisions
        from mye_c_automation.watermark_library import list_samples
        from mye_c_automation.watermark_review_queue import collect_job

        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'reference.png'
            target = root / 'target.png'
            pixels = np.random.default_rng(24).integers(0, 256, (96, 120, 3), dtype=np.uint8)
            Image.fromarray(pixels).save(source)
            target_pixels = pixels.copy()
            target_pixels[0, 0] = 0
            Image.fromarray(target_pixels).save(target)
            target_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
            known = [.1,.1,.4,.25]
            unknown = [.6,.6,.9,.75]
            rule = dict(source=source_sha, stamp=source_sha, bbox=known, path=str(source),
                        source_only=False, status='active', style='known')
            images = {'contents':{target_sha:{'file':str(target)}}}
            model = {target_sha:dict(decision='KEEP', observation=dict(
                overlay_scan=dict(status='PRESENT',regions=[dict(bbox=known,content_type='TEXT'),
                                                            dict(bbox=unknown,content_type='TEXT')])))}

            def prepare(name):
                output = root / 'jobs' / name
                output.mkdir(parents=True)
                entries,_ = prepare_watermark_decisions(output,images,model,None,{},
                    global_rules=[rule],confirmed_only=True,whole_image_overlay_scan=True,discover_unresolved=True)
                return entries

            cold = prepare('first')
            self.assertEqual(len(cold[target_sha]['approved_matches']), 1)
            with patch('cv2.matchTemplate', side_effect=AssertionError('unexpected warm scan')):
                warm = prepare('second')
            self.assertEqual(cold, warm)
            queue = root / 'library'
            self.assertEqual(collect_job(images,warm,123,queue)['added'], 1)
            sample, = list_samples(queue)['samples']
            self.assertEqual(sample['status'], 'PENDING')
            self.assertEqual(sample['bbox'], unknown)
            source.write_bytes(b'changed')
            self.assertEqual(prepare('third')[target_sha]['reason'],
                             'WATERMARK_TEMPLATE_MATCH_FAILED:STYLE_REFERENCE_CHANGED')

    def test_window_color_bound_preserves_a_real_match_and_rejects_impossible_windows(self):
        from mye_c_automation.watermark_matching import ImageTemplateSearch

        template = np.random.default_rng(8).integers(120, 256, (100,100,3), dtype=np.uint8)
        image = np.full((210,220,3), 7, dtype=np.uint8)
        image[0,0] = 255
        sums = template.sum(axis=(0,1),dtype=np.int64)
        self.assertFalse(ImageTemplateSearch(image)._color_possible(template, sums))
        image[110:,120:] = template
        self.assertTrue(ImageTemplateSearch(image)._color_possible(template, sums))

    def test_high_scoring_color_mismatch_still_suppresses_neighbors(self):
        from mye_c_automation.watermark_matching import ImageTemplateSearch

        template = np.full((8,8,3), 240, dtype=np.uint8)
        image = np.zeros((28,28,3), dtype=np.uint8)
        image[4:12,4:12] = template
        image[17:25,17:25] = template
        scores = np.zeros((21,21), dtype=np.float32)
        scores[0,0] = .99
        scores[4,4] = .98
        scores[17,17] = .98
        with patch('cv2.matchTemplate', return_value=scores):
            self.assertEqual(list(ImageTemplateSearch(image)._direct(template)), [(17,17)])

    def test_write_verification_memo_reuses_scan_but_checks_reference_bytes(self):
        from mye_c_automation.watermark_matching import VerificationMatchMemo

        with TemporaryDirectory() as directory:
            original = Path(directory) / 'reference.png'
            target = Path(directory) / 'target.png'
            pixels = np.random.default_rng(36).integers(0, 256, (32,40,3), dtype=np.uint8)
            Image.fromarray(pixels).save(original)
            target_pixels = pixels.copy()
            target_pixels[0,0] = 0
            Image.fromarray(target_pixels).save(target)
            digest = hashlib.sha256(original.read_bytes()).hexdigest()
            rules = [dict(source=digest, stamp=digest, path=str(original), source_only=False,
                          bbox=[.25,.25,.75,.75], status='active', style='mark')]
            memo = VerificationMatchMemo()
            with patch('cv2.matchTemplate', wraps=cv2.matchTemplate) as scan:
                first = matches(target,rules,cache=memo.for_rules(rules,''))
                self.assertEqual(first,matches(target,rules,cache=memo.for_rules(rules,'')))
            self.assertTrue(first)
            self.assertEqual(scan.call_count,1)
            changed = [dict(rules[0],style='changed')]
            self.assertIsNot(memo.for_rules(rules,''),memo.for_rules(changed,''))
            self.assertIsNot(memo.for_rules(rules,''),memo.for_rules(rules,'other store'))
            original.write_bytes(b'changed reference')
            with self.assertRaisesRegex(ValueError,'STYLE_REFERENCE_CHANGED'):
                matches(target,rules,cache=memo.for_rules(rules,''))
