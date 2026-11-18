import unittest
from unittest.mock import patch

from mye_c_automation.ai_judge.image_action_decision import decide
from mye_c_automation.model_config import validate_config


class SingleVisionProtocolTests(unittest.TestCase):
    def test_decision_always_dispatches_staged(self):
        with patch('mye_c_automation.ai_judge.staged_vision.decide') as staged:
            client = object()
            self.assertIs(decide(client, {}, {}), staged.return_value)
            staged.assert_called_once_with(client, {}, {})

    def test_old_protocol_is_rejected_by_configuration(self):
        profile = dict(schema='model-gateway/v1', base_url='http://localhost:8788',
                       models=['deepseek-v4.1-flash'], max_output_tokens=1024,
                       retries=0, timeout=10, vision_protocol='legacy-v2')
        with self.assertRaisesRegex(ValueError, 'INVALID_MODEL_CONFIG:vision_protocol'):
            validate_config(profile)


class RuntimeBackendTests(unittest.TestCase):
    def test_available_lama_is_preferred_for_small_smooth_regions(self):
        from types import SimpleNamespace
        import numpy as np
        from mye_c_automation.watermark_processing.contracts import policy_options
        from mye_c_automation.watermark_processing.engine import RepairRouter

        pixels = np.zeros((100, 100), dtype=np.uint8)
        pixels[10:15, 10:15] = 255
        region = dict(mask=pixels, roi=[8, 8, 17, 17], marks=[{}])
        source = SimpleNamespace(request={'background_complexity': 'SMOOTH'})
        router = RepairRouter()
        self.assertEqual(router.select(source, region, policy_options(None), prefer_lama=True)[0],
                         'LAMA_INPAINT')

    def test_gpu_ocr_fails_when_only_cpu_is_available(self):
        from mye_c_automation.watermark_processing.ocr_fallback import gpu_ocr

        with patch('onnxruntime.get_available_providers', return_value=['CPUExecutionProvider']):
            with self.assertRaisesRegex(ValueError, 'OCR_GPU_PROVIDER_UNAVAILABLE'):
                gpu_ocr()
