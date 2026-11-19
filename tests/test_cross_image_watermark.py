import unittest
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from mye_c_automation.watermark_processing.cross_image import consensus_templates, match_mark


class CrossImageTests(unittest.TestCase):
    def test_requires_two_unique_sources_and_finds_shifted_matching_text(self):
        ink = np.zeros((30, 150), np.uint8)
        cv2.putText(ink, 'SHOP SAMPLE', (3, 22), cv2.FONT_HERSHEY_SIMPLEX, .64, 55, 1)
        ink = ink.astype(np.float32)
        mark = dict(watermark_id='store', action='REMOVE_TEXT', owner='THIRD_PARTY_STORE',
                    kind='STORE_WATERMARK', content_type='TEXT', bbox=[.32, .45, .69, .53])
        details = dict(ink=ink, box=mark['bbox'], owner=mark['owner'], polarity=1, size=(400, 400))
        a = SimpleNamespace(digest='a', **details)
        duplicate = SimpleNamespace(digest='a', **details)
        b = SimpleNamespace(digest='b', **details)
        self.assertEqual(consensus_templates([a, duplicate]), [])
        bank = consensus_templates([a, b])
        response = np.zeros((400, 400), np.float32)
        response[184:214, 126:276] = ink
        matched = match_mark({1: response}, mark, bank)
        self.assertIsNotNone(matched)
        stroke_mask, evidence = matched
        self.assertGreater(np.count_nonzero(stroke_mask), 100)
        self.assertEqual(set(evidence['references']), {'a', 'b'})
        self.assertIsNone(match_mark({1: np.zeros_like(response)}, mark, bank))
        response[184:214, 281:400] = ink[:, :119]
        self.assertIsNone(match_mark({1: response}, dict(mark,owner='MANUFACTURER'), bank))

    def test_first_image_can_use_later_successes_and_proof_is_verified(self):
        from mye_c_automation.image_repairs_v2 import remove_text
        from mye_c_automation.v2_remediation import verify
        from test_v2_workflow import V2WorkflowTests

        with TemporaryDirectory() as directory:
            root = Path(directory)
            assets = {}
            for index in range(3):
                image = np.full((800, 800, 3), 245, dtype=np.uint8)
                image[110:320, 180:440] = (60 + 40*index, 35, 155)
                cv2.putText(image,'STUDIO STORE',(270+index,407),cv2.FONT_HERSHEY_SIMPLEX, .65, (35,35,35), 1)
                assets[index] = root/f'{index}.png'
                Image.fromarray(image).save(assets[index])
            first_digest = hashlib.sha256(assets[0].read_bytes()).hexdigest()

            def planning(row, item):
                if row['decision']=='REMOVE_TEXT':
                    row['watermarks']=[dict(kind='STORE_WATERMARK', action='REMOVE_TEXT',
                        owner='THIRD_PARTY_STORE',content_type='TEXT',bbox=[.32,.48,.57,.52])]
                return row

            def local(source, *args, **kwargs):
                if hashlib.sha256(Path(source).read_bytes()).hexdigest()==first_digest:
                    raise ValueError('EMPTY_MASK')
                return remove_text(source,*args,**kwargs)

            with patch('mye_c_automation.image_repairs_v2.remove_text', side_effect=local):
                result = V2WorkflowTests().scenario(
                    root,['REMOVE_TEXT','REMOVE_TEXT','REMOVE_TEXT','KEEP'], asset_images=assets,
                    observation_transform=planning,
                )
            evidence = json.loads((result['root']/'v2_quality.json').read_text())['items']
            first = [record for record in evidence if record['source_sha256']==first_digest]
            self.assertEqual([record['route'] for record in first],['local','cross_image'])
            self.assertTrue(first[-1]['ok'])
            self.assertEqual(result['writer'].uploads,3)
            self.assertTrue(result['result']['content_validation']['ok'])
            candidates = json.loads((result['root']/'v2_action_proofs.json').read_text())['candidates']
            row = next(row for row in candidates if row['action']=='REMOVE_TEXT' and row['target']['image_id']=='MAIN_000')
            verify(result['root'],row,result['original'])
            proof = Path(first[-1]['repair']['cross_image_proof']['path'])
            proof.write_text('{}',encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'CROSS_IMAGE_PROOF_CHANGED'):
                verify(result['root'],row,result['original'])
