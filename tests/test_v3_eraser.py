import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from mye_c_automation.watermark_engine import eraser


class EraserTests(unittest.TestCase):
    def setUp(self):
        self.rgb = np.full((89, 127, 3), (43, 100, 187), np.uint8)
        self.mask = np.zeros(self.rgb.shape[:2], np.uint8)
        self.mask[10:15, 8:30] = 255
        self.mask[51:58, 84:98] = 255
        self.rgb[self.mask > 0] = 255

    def test_all_backends_composite_only_native_mask(self):
        before = self.rgb.copy()
        for method in ("ns", "telea"):
            for strategy in ("full", "crop"):
                r = eraser.repair(self.rgb, self.mask, backend=method, strategy=strategy)
                np.testing.assert_array_equal(r.image[self.mask == 0], before[self.mask == 0])
                self.assertGreater(np.count_nonzero(r.changed), 0)
                self.assertEqual(r.metrics["outside_changed"], 0)
        np.testing.assert_array_equal(before, self.rgb)

    def test_lama_sees_neighbors_but_never_writes_context(self):
        def mock_backend(image, mask, policy, meta):
            meta.update(device="cuda:0", gpu_peak_allocated_mib=123)
            return np.zeros_like(image)
        with patch.object(eraser.engine, "_lama", side_effect=mock_backend):
            r = eraser.repair(self.rgb, self.mask, backend="lama", context=60)
        np.testing.assert_array_equal(r.changed, self.mask)
        self.assertEqual(len(r.metrics["regions"]), 2)

    def test_limit_dilation_to_confirmed_area(self):
        allowed = self.mask.copy()
        allowed[9:16, 8:30] = 255
        r = eraser.repair(self.rgb, self.mask, allowed_mask=allowed, backend="ns",
                          mask_mode="EXPANDED_MASK", expansion_radius=4)
        np.testing.assert_array_equal(r.mask, allowed)
        self.assertFalse(r.changed[allowed == 0].any())

    def test_regions_are_half_open_and_can_come_from_detection(self):
        r = eraser.repair(self.rgb, regions=[{"bbox": [8, 10, 30, 15]}, [84, 51, 98, 58]],
                          backend="telea", mask_mode="region")
        np.testing.assert_array_equal(r.mask, self.mask)
        with self.assertRaises(ValueError):
            eraser.repair(self.rgb, regions=[[-2, 0, 55, 11]])

    def test_transparent_mask_does_not_expand_edit_extent(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "mask.png"
            im = Image.new("RGBA", (7, 5), (255, 255, 255, 0))
            im.putpixel((3, 2), (255, 255, 255, 255))
            im.save(path)
            with self.assertRaisesRegex(ValueError, "transparent"):
                eraser.read_mask(path)

    def test_cpu_dependency_error_is_reportable(self):
        with patch.object(eraser.engine, "_cpu_lama", side_effect=ImportError("torch")):
            with self.assertRaisesRegex(ValueError, "TORCH_UNAVAILABLE"):
                eraser.repair(self.rgb, self.mask, backend="lama_cpu")

    def test_repeated_saves_and_invalid_mask(self):
        with tempfile.TemporaryDirectory() as td:
            r = eraser.repair(self.rgb, self.mask, backend="telea")
            a = eraser.save_result(Path(td), self.rgb, r)
            b = eraser.save_result(Path(td), self.rgb, r)
            self.assertNotEqual(a, b)
            np.testing.assert_array_equal(np.array(Image.open(a / "result.png")), r.image)
        for mask in (self.mask[:-1], self.mask * 0, np.ones_like(self.mask) * 30):
            with self.assertRaises(ValueError):
                eraser.repair(self.rgb, mask)
