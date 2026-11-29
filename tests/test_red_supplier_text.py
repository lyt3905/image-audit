import unittest

import cv2
import numpy as np

from mye_c_automation import supplier_text_locator


class RedSupplierTests(unittest.TestCase):
    def test_recovers_product_seams_under_a_translucent_name_and_replays(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from hashlib import sha256
        from PIL import Image
        from mye_c_automation.local_watermark_pass import LocalMethodReplay

        h, w = 110, 280
        stencil = np.zeros((h, w), np.uint8)
        cv2.putText(stencil, 'Northern Toy Store', (24, 64), 0, .65, 180, 2, cv2.LINE_AA)
        alpha = stencil[:, :, None].astype(np.float32)/255
        def overlay(photo):
            return np.rint(photo*(1-alpha) + np.array([206, 19, 28])*alpha).astype(np.uint8)
        clean = np.full((h,w,3), (164, 168, 171), np.uint8)
        for x in range(30, 226, 25):
            cv2.line(clean, (x,20), (x+8,90), (62,68,70), 2)
        source = overlay(clean)
        box = [19/w, 42/h, 224/w, 73/h]
        with TemporaryDirectory() as folder:
            supports = []
            for i, value in enumerate([22, 64, 126, 208, 243]):
                path = Path(folder) / f'{i}.png'
                Image.fromarray(overlay(np.full_like(clean,value))).save(path)
                supports.append(dict(path=str(path), source=sha256(path.read_bytes()).hexdigest(),
                                     bbox=box))
            mark = dict(content_type='TEXT', bbox=box, reference=dict(supports[0], red_supplier_support=supports))
            replay = object.__new__(LocalMethodReplay)
            mask, fixed = replay.reproduce(source, 'new', mark, 'CALIBRATED_RED_SUPPLIER_TEXT')
            np.testing.assert_array_equal(source[mask == 0], fixed[mask == 0])
            before = np.abs(source.astype(float)-clean).sum()
            self.assertLess(np.abs(fixed.astype(float)-clean).sum(), .2*before)
            # Faint translucency has too few opaque calibration points; it must
            # decline normally so other production methods can still be tried.
            alpha *= .3
            for value, sample in zip([22,64,126,208,243], supports):
                path = Path(sample['path'])
                Image.fromarray(overlay(np.full_like(clean,value))).save(path)
                sample['source'] = sha256(path.read_bytes()).hexdigest()
            mark['reference'] = dict(supports[0], red_supplier_support=supports)
            with self.assertRaisesRegex(ValueError,'RED_'):
                replay.reproduce(overlay(clean), 'faint', mark, 'CALIBRATED_RED_SUPPLIER_TEXT')

    def test_shifted_name_matches_two_references_and_rejects_wrong_words_or_scope(self):
        store = "Northern Toy Store"
        text = "Northern Toy Store"
        width, height = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, .6, 1)[0]
        size = (height + 12, width + 8)

        def photo(background, words):
            tile = np.full((*size, 3), background, np.uint8)
            cv2.putText(tile, words, (4, height+3), cv2.FONT_HERSHEY_SIMPLEX,
                        .6, (193, 34, 42), 1, cv2.LINE_AA)
            return tile

        references = [photo((31, 94, 143), text), photo((200, 184, 137), text)]
        rows = [dict(style='red-name', source_store=store, label=text, content_type='TEXT',
                     status='active', reusable_sample=True, approval_version='approved',
                     source_only=False, path=str(i), source=str(i), bbox=[0, 0, 1, 1])
                for i in range(2)]

        class Templates:
            def crop(self, path, digest, box):
                return references[int(path)]

        def locate(words, rules=rows, shop=store):
            scene = np.full((148, 380, 3), (155, 161, 164), np.uint8)
            scene[89:89+size[0], 134:134+size[1]] = photo((155, 161, 164), words)
            return supplier_text_locator.locate_red_supplier(
                scene, 'new', rules, shop, Templates(), [])

        found = locate(text)
        self.assertEqual(len(found), 1)
        np.testing.assert_allclose(found[0][1], np.array([134,89,134+size[1],89+size[0]]) /
                                   [380,148,380,148], atol=.007)
        self.assertFalse(locate('Northern Toy Stand'))
        self.assertFalse(locate(text, shop='Unrelated store'))
        self.assertFalse(locate(text, rules=[rows[0],rows[0]]))
        self.assertFalse(locate(text, rules=[dict(row, source_only=True) for row in rows]))
        self.assertFalse(locate(text, rules=[dict(row, label="Toy packaging") for row in rows]))

