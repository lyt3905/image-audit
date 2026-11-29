import csv
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import URLError

from PIL import Image, ImageDraw

from mye_c_automation.ai_judge.image_quality_v2 import CHECKS
from mye_c_automation.historical_review import review_candidates
from mye_c_automation.model_config import fingerprint
from mye_c_automation.visual_quality import VisualQualityInspector


class HistoricalReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.profile = dict(schema='model-gateway/v1', base_url='http://127.0.0.1:8788/v1',
                            models=['deepseek-v4.1-flash'], max_output_tokens=8192, retries=0, timeout=5)
        (self.root / 'model.local.json').write_text(json.dumps(self.profile), encoding='utf-8')
        self.manifest = self.root / 'manifest.csv'
        self.output = self.root / 'output'
        self.receipts = []
        for index, color in enumerate(('blue', 'green')):
            folder = self.root / str(index)
            folder.mkdir()
            candidate = Image.new('RGB', (80, 60), 'white')
            ImageDraw.Draw(candidate).rectangle((35, 20, 55, 45), fill=color)
            source = candidate.copy()
            ImageDraw.Draw(source).rectangle((4, 4, 12, 10), fill='red')
            mask = Image.new('L', candidate.size)
            ImageDraw.Draw(mask).rectangle((4, 4, 12, 10), fill=255)
            paths = [folder / f'{name}.png' for name in ('source', 'candidate', 'mask')]
            for image, path in zip((source, candidate, mask), paths):
                image.save(path)
            inspector = VisualQualityInspector(folder, dict(watermark_policy='confirmed_styles_v1'),
                                               judge=SimpleNamespace(config_sha256=fingerprint(self.profile)))
            receipt = Path(inspector._queue_review(*paths, {}, 'REMOVE_TEXT', {'watermarks': []}))
            entry = json.loads(receipt.read_bytes())
            self.receipts.append(dict(receipt=str(receipt), **{key: entry[key] for key in ('source', 'candidate', 'mask')}))
        with self.manifest.open('w', encoding='utf-8', newline='') as file:
            writer = csv.DictWriter(file, fieldnames=list(self.receipts[0]))
            writer.writeheader()
            writer.writerows(self.receipts)

    def test_verifies_all_inputs_before_a_model_call(self):
        self.assertEqual(review_candidates(self.manifest, self.output, self.root, verify_only=True)['locally_eligible'], 2)
        second = self.receipts[1]
        path = Path(second['receipt']).parent / 'images' / second['mask']
        path.write_bytes(b'changed')
        with patch('mye_c_automation.historical_review.model_api_key') as key:
            with self.assertRaisesRegex(ValueError, 'PENDING_INPUT_CHANGED'):
                review_candidates(self.manifest, self.output, self.root)
        key.assert_not_called()

    def test_counts_whole_image_verdicts_and_reuses_completed_rows(self):
        calls = []

        def send(request, timeout):
            body = json.loads(request.data)
            self.assertIn('overlay_scan', body['messages'][0]['content'][0]['text'])
            status = 'NONE' if not calls else 'PRESENT'
            calls.append(body['model'])
            row = dict(decision='MATCH', abstain=False, checks=dict.fromkeys(CHECKS, True),
                       residual_watermarks=[], reason='Fixture review', overlay_scan=dict(status=status, regions=[]))
            return _Response(dict(choices=[dict(finish_reason='stop', message=dict(content=json.dumps(row)))]))

        with patch('mye_c_automation.historical_review.model_api_key', return_value='test-key'), \
                patch('mye_c_automation.ai_judge.client._open_model_request', side_effect=send):
            summary = review_candidates(self.manifest, self.output, self.root)
            self.assertEqual(review_candidates(self.manifest, self.output, self.root), summary)
        self.assertEqual(summary['status'], 'COMPLETE')
        self.assertEqual((summary['reviewed'], summary['deepseek_pass'], summary['passed']), (2, 1, 1))
        self.assertEqual(len(calls), 2)

    def test_gateway_failure_records_pending_and_stops_batch_dispatch(self):
        with patch('mye_c_automation.historical_review.model_api_key', return_value='test-key'), \
                patch('mye_c_automation.ai_judge.client._open_model_request', side_effect=URLError('unreachable')) as send:
            summary = review_candidates(self.manifest, self.output, self.root)
        self.assertEqual(summary['status'], 'GATEWAY_UNREACHABLE')
        self.assertEqual((summary['reviewed'], summary['unreviewed'], summary['request_attempts']), (0, 2, 1))
        send.assert_called_once()


class _Response:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self.value).encode()
