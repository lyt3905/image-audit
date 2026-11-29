import sys
import unittest
from unittest.mock import Mock, patch

from mye_c_automation.ocr_runtime import create_ocr


class OcrRuntimeTests(unittest.TestCase):
    def test_disables_telemetry_before_constructing_engine(self):
        calls = []
        engine = object()
        def construct(**options):
            calls.append(options)
            return engine
        runtime = Mock(disable_telemetry_events=lambda: calls.append("disabled"))
        with patch.dict(sys.modules, {"onnxruntime": runtime,
                                      "rapidocr_onnxruntime": Mock(RapidOCR=construct)}):
            self.assertIs(create_ocr(det_use_dml=True), engine)
        self.assertEqual(calls, ["disabled", {"det_use_dml": True}])
