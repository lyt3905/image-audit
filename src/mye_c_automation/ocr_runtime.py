"""Create project OCR engines with ONNX Runtime telemetry disabled."""
def create_ocr(**options):
    from onnxruntime import disable_telemetry_events
    disable_telemetry_events()
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR(**options)
