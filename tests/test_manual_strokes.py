import base64
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np
from PIL import Image, ImageDraw

from mye_c_automation import global_styles as styles
from mye_c_automation import manual_strokes
from mye_c_automation.store_watermarks import initial_repair, residual_repair
from mye_c_automation.watermark_library import add_sample
from mye_c_automation.watermark_review_web import review_server


class BrushReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        image = Image.new('RGB', (120, 80), '#791a1c')
        draw = ImageDraw.Draw(image)
        draw.rectangle((25, 24, 29, 42), fill='#ebd155')
        draw.rectangle((25, 38, 44, 42), fill='#ebd155')
        self.photo = self.root/'original.png'
        image.save(self.photo)
        self.box = [20/120,20/80,52/120,48/80]
        add_sample(self.root,'shop-seed',self.photo,self.box,content_type='TEXT')
        styles.save(self.root,dict(revision=styles.revision(styles.inventory(self.root)),
                    edits={'shop-seed':dict(action='active', bbox=self.box, complete=True,source_store='ct')}))
        tile = manual_strokes.crop(image,self.box)
        self.mask = (np.asarray(tile)[:,:,1] > 180).astype(np.uint8)
        self.bits = base64.b64encode(np.packbits(self.mask.ravel(),bitorder='little')).decode()

    def test_http_brush_save_cross_photo_and_exact_pixel_boundary(self):
        with review_server(self.root,port=0) as server:
            worker=Thread(target=server.serve_forever,daemon=True)
            worker.start()
            try:
                base='http://127.0.0.1:'+str(server.server_port)
                page=urlopen(base+'/strokes/shop-seed').read().decode()
                form=json.loads(re.search(r'const form=(.+?);\n',page).group(1))
                tile=urlopen(base+'/stroke-crop/shop-seed?'+form['version']).read()
                self.assertTrue(tile.startswith(b'\x89PNG'))
                body=json.dumps(dict(key=form['key'],version=form['version'],bits=self.bits)).encode()
                req=Request(base+'/stroke-save',data=body,headers={'Content-Type':'application/json',
                          'Origin':base,'X-Review-Token':form['token']})
                self.assertEqual(json.load(urlopen(req))['pixels'],int(self.mask.sum()))
                with self.assertRaises(HTTPError):
                    urlopen(req)
            finally:
                server.shutdown();worker.join()
        rules=[r for r in styles.frozen(self.root) if r.get('style')=='shop-seed']
        with Image.open(self.photo) as im:
            other=im.copy()
        ImageDraw.Draw(other).rectangle((75,5,110,45),fill='navy')
        path=self.root/'other.png';other.save(path)
        hit,=styles.matches(path,rules)
        mark=dict(hit,watermark_id='LIBRARY_'+hit['sample_id'])
        rgb=np.asarray(other)
        method,mask,result=initial_repair(rgb,mark)
        self.assertEqual(method,'MANUAL_STROKES')
        expected=np.zeros(rgb.shape[:2],np.uint8);expected[20:48,20:52]=self.mask*255
        np.testing.assert_array_equal(mask,expected)
        self.assertTrue(np.any(result[mask>0]!=rgb[mask>0]))
        np.testing.assert_array_equal(result[mask==0],rgb[mask==0])
        np.testing.assert_array_equal(residual_repair(rgb,mark)[0],expected)
        # Check the independent pixel reconstruction with the matched frozen reference.
        final_path=self.root/'candidate.png'
        mask_path=self.root/'mask.png'
        Image.fromarray(result).save(final_path)
        Image.fromarray(mask).save(mask_path)
        position=dict(id=mark['watermark_id'],bbox=hit['bbox'],ok=True,method=method)
        receipt=dict(algorithm='GLOBAL_STYLE_GLYPHS',mask_path=str(mask_path),positions=[position])
        entry=dict(decision='REMOVE_TEXT',match_version=2,approved_matches=[hit],regional_decisions=[mark])
        styles.verify_pixels(path,final_path,receipt,entry,rules)
        corrupt=result.copy()
        corrupt[0,0]=0
        Image.fromarray(corrupt).save(final_path)
        with self.assertRaisesRegex(ValueError,'OUTPUT_CHANGED'):
            styles.verify_pixels(path,final_path,receipt,entry,rules)
        with self.assertRaisesRegex(ValueError,'NOT_ALIGNED'):
            initial_repair(np.zeros_like(rgb),mark)
        row,=styles.inventory(self.root)
        styles.save(self.root,dict(revision=styles.revision([row]),edits={row['id']:dict(
            action='active',bbox=[.1,.1,.5,.5],complete=True)}))
        self.assertNotIn('manual_strokes',styles.inventory(self.root)[0])
        self.assertIn('manual_strokes',rules[0])

    def test_invalid_or_stale_mask_preserves_approval(self):
        row,=styles.inventory(self.root)
        for version,bits in [('stale',self.bits),(styles.revision([row]),'AA=='),
                             (styles.revision([row]),self.bits.replace(self.bits[0],'#',1))]:
            with self.assertRaises(ValueError):
                manual_strokes.save(self.root,row['id'],version,bits)
        self.assertEqual(styles.inventory(self.root),[row])
