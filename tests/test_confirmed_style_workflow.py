import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
import test_v2_workflow as workflow


class ConfirmedStyleWorkflowTests(unittest.TestCase):
    def test_reusable_sample_on_a_different_canvas_without_a_named_style(self):
        import numpy as np
        from mye_c_automation.global_styles import digest, matches, flat_sample_repair
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            ref=Image.new('RGB',(160,80),'white')
            ImageDraw.Draw(ref).text((12,12),'ABC Market',fill='#913799')
            ref.save(root/'ref.png')
            tile=ref.crop((8,8,78,34))
            target=Image.new('RGB',(300,200),'navy')
            target.paste(tile,(111,40))
            target.save(root/'target.png')
            rule=dict(source=digest(root/'ref.png'),path=str(root/'ref.png'),status='active',
                      stamp='approved',style='new-sample',bbox=[8/160,8/80,78/160,34/80],
                      source_only=False,reusable_sample=True)
            hits=matches(root/'target.png',[rule])
            self.assertEqual([h['bbox'] for h in hits],[[111/300,40/200,181/300,66/200]])
            pixels=np.array(target)
            mask,out=flat_sample_repair(pixels,hits[0])
            self.assertLessEqual(int(255-out[40:66,111:181].min()),2)
            np.testing.assert_array_equal(out[mask==0],pixels[mask==0])
            self.assertFalse(matches(root/'target.png',[dict(rule,source_only=True)]))

    def test_pending_snapshot_resumes_same_pixels_and_rejects_tampering(self):
        from mye_c_automation.visual_quality import VisualQualityInspector
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            inspector=VisualQualityInspector(root,{},judge=Mock(config_sha256='model'))
            source=root/'source.png'
            candidate=root/'candidate.png'
            Image.new('RGB',(80,80),'white').save(source)
            Image.new('RGB',(80,80),'blue').save(candidate)
            receipt=inspector._queue_review(source,candidate,None,{},'REMOVE_TEXT',{})
            candidate.write_bytes(b'replaced')
            with patch.object(inspector,'inspect_v2',return_value={'ok':True}) as check:
                self.assertTrue(inspector.resume_review(receipt)['ok'])
                recovered=check.call_args.args[1]
                self.assertEqual(Image.open(recovered).getpixel((0,0)),(0,0,255))
                recovered.write_bytes(b'corrupt')
                with self.assertRaisesRegex(ValueError,'PENDING_INPUT_CHANGED'):
                    inspector.resume_review(receipt)

    def test_red_banner_uses_background_channels_and_preserves_foreground_edges(self):
        from mye_c_automation.global_styles import red_on_neutral_banner
        import numpy as np
        rgb=np.zeros((30,80,3),np.uint8)
        rgb[5:25,30:34]=[180,6,8]
        rgb[10:13,10:30]=220
        mask,result=red_on_neutral_banner(rgb,dict(watermark_id='LIBRARY_GS_mitu-black_0',bbox=[.1,0,.9,1]))
        np.testing.assert_array_equal(result[mask==0],rgb[mask==0])
        self.assertEqual(tuple(result[7,31]),(0,0,0))

    def test_say_logo_requires_white_surround(self):
        from mye_c_automation.global_styles import say_lower_on_white
        import numpy as np
        rgb=np.full((80,120,3),255,np.uint8)
        rgb[18:24,35:64]=[210,10,10]
        rgb[38:43,45:80]=[10,20,190]
        m=dict(watermark_id='LIBRARY_GS_say-lower_0',bbox=[.1,.1,.9,.9])
        mask,result=say_lower_on_white(rgb,m)
        self.assertTrue(mask.any())
        self.assertTrue((result==255).all())
        rgb[:17]=[100,100,100]
        self.assertIsNone(say_lower_on_white(rgb,m))

    def test_user_approved_diagonal_gcc_on_two_originals(self):
        import numpy as np
        from mye_c_automation.global_styles import gcc_diagonal_rule, matches, stroke_mask
        root=Path(__file__).parent
        for path in sorted((root/'fixtures/global_glyphs').glob('5173-main*.webp')):
            with self.subTest(name=path.name), Image.open(path) as photo:
                rgb=np.array(photo.convert('RGB'))
                hits=matches(path,[gcc_diagonal_rule()])
                self.assertEqual(len(hits),8)
                union=np.zeros(rgb.shape[:2],np.uint8)
                for hit in hits:
                    mask=stroke_mask(rgb,dict(bbox=hit['bbox'],watermark_id='LIBRARY_'+hit['sample_id']))
                    self.assertTrue(mask.any())
                    self.assertFalse((mask & union).any())
                    union|=mask
        self.assertEqual(matches(next(root.rglob('5085-detail-02--*.webp')),[gcc_diagonal_rule()]),[])

    def test_uniform_label_reconstructs_background_per_row(self):
        import numpy as np
        from mye_c_automation.global_styles import uniform_label_repair
        rgb=np.empty((40,120,3),np.uint8)
        rgb[:]=np.arange(40,dtype=np.uint8)[:,None,None]+165
        original=rgb.copy()
        rgb[12:28,35:40]=rgb[12:28,53:58]=[210,10,30]
        mark=dict(bbox=[.1,.2,.9,.8])
        mask,result=uniform_label_repair(rgb,mark)
        self.assertTrue(mask.any())
        np.testing.assert_array_equal(result,original)
        rgb[8:32,106:110]=0
        self.assertIsNone(uniform_label_repair(rgb,mark))

    def test_outlined_text_keeps_changes_inside_the_approved_box(self):
        import numpy as np
        from mye_c_automation.global_styles import outlined_text_repair
        rgb=np.full((45,130,3),230,np.uint8)
        rgb[9:30,30:34]=[200,40,40]
        rgb[9:30,66:70]=[200,40,40]
        rgb[10:30,3:5]=[200,40,40]
        mark=dict(watermark_id='LIBRARY_GS_dp-red_0',bbox=[.1,.1,.9,.9])
        mask,result=outlined_text_repair(rgb,mark)
        self.assertTrue(mask[15,31])
        self.assertFalse(mask[15,4])
        np.testing.assert_array_equal(result[mask==0],rgb[mask==0])

    def test_flat_banner_on_real_store_photo_rejects_nonuniform_border(self):
        import numpy as np
        from mye_c_automation.global_styles import flat_banner_repair
        source=next(Path(__file__).parent.rglob('5085-detail-02--*.webp'))
        with Image.open(source) as image:
            pixels=np.array(image.convert('RGB'))
        for style,box in [('blue-stock',[16,696,320,775]),('gk-yellow',[398,728,769,780])]:
            with self.subTest(style=style):
                l,t,r,b=box
                mark=dict(watermark_id='LIBRARY_GS_'+style+'_0',bbox=[v/800 for v in box])
                mask,output=flat_banner_repair(pixels,mark)
                self.assertTrue(mask.any())
                self.assertTrue(np.array_equal(output[mask==0],pixels[mask==0]))
                background=np.median(pixels[t-2:t,l:r],axis=(0,1))
                deviation=np.abs(output[t:b,l:r].astype(float)-background).max()
                self.assertLessEqual(deviation,18)
                textured=pixels.copy()
                textured[t-1,l:r:2]=0
                self.assertIsNone(flat_banner_repair(textured,mark))

    def test_new_photo_matches_repeated_approved_template(self):
        from mye_c_automation.global_styles import digest, matches
        with tempfile.TemporaryDirectory() as directory:
            ref = Path(directory) / 'reference.png'
            target = Path(directory) / 'new.png'
            image = Image.new('RGB', (160, 80), 'white')
            ImageDraw.Draw(image).text((10, 10), 'STORE', fill='red')
            image.save(ref)
            rule = dict(source=digest(ref), path=str(ref), status='active', style='dp-red',
                        stamp='reference', source_only=False, bbox=[0, 0, .3, .4])
            image.paste(image.crop((0, 0, 48, 32)), (96, 40))
            image.save(target)
            pending = dict(source=digest(target),status='review',source_only=True)
            hits = matches(target, [pending, dict(rule, status='rejected'), rule])
            self.assertEqual(len(hits), 2)
            self.assertEqual({tuple(hit['bbox']) for hit in hits},
                             {(0, 0, .3, .4), (.6, .5, .9, .9)})
            blocked = matches(target, [dict(pending, bbox=[0,0,.3,.4]), rule])
            self.assertEqual([h['bbox'] for h in blocked], [[.6,.5,.9,.9]])

    def run_case(self, root, boxes, reject=False, *, source_scan=None, candidate_scan=None, **options):
        source = root / 'original.png'
        image = Image.new('RGB', (800, 800), 'white')
        draw = ImageDraw.Draw(image)
        draw.rectangle((250, 200, 550, 600), fill='blue')
        for x in (30, 530):
            draw.text((x, 730), 'STORE', fill='red')
        image.save(source)
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        rules = [dict(source=digest, status='active', style='dp-red', stamp=digest,
                      source_only=True, bbox=box) for box in boxes]
        from mye_c_automation.visual_quality import VisualQualityInspector
        inspect = VisualQualityInspector.inspect_v2
        def inspect_candidate(inspector, before, after, *args, **kwargs):
            if reject == 'whole' and Path(after).name == 'candidate.png':
                return dict(ok=False, quality_status='FAIL_IDENTITY')
            if reject == 'second' and Path(after).name == 'position-1-after.png':
                return dict(ok=False, quality_status='FAIL_IDENTITY')
            return inspect(inspector, before, after, *args, **kwargs)
        def initial(row,item):
            if source_scan is not None and item['sha256']==digest:
                row['overlay_scan']=source_scan
            return row
        def quality(row,item):
            if candidate_scan is not None and item.get('whole_image_overlay_scan'):
                row['overlay_scan']=candidate_scan
            return row
        with patch('mye_c_automation.global_styles.frozen', return_value=rules), patch.object(
                VisualQualityInspector, 'inspect_v2', inspect_candidate):
            case = workflow.V2WorkflowTests().scenario(
                root, ['KEEP' if boxes else 'REMOVE_TEXT', 'KEEP'],
                asset_images={0: source}, quality_fail=reject is True, current_style_policy=True,
                two_sku_rows=True, observation_transform=initial, quality_transform=quality, **options)
        report = json.loads((case['root'] / 'v2_quality.json').read_bytes())
        self.assertNotIn('vision_planning', case['calls'])
        return report['watermark_results'][digest], case

    def test_confirmed_positions_through_save_and_readback(self):
        left = [25/800, 728/800, 70/800, 745/800]
        right = [525/800, 728/800, 570/800, 745/800]
        blank = [.2, .2, .25, .22]
        for boxes, reject, expected in [
                ([left, right], False, 'REMOVED'),
                ([left, blank], False, 'PARTIALLY_REMOVED'),
                ([left], True, 'MATCHED_NOT_REMOVED'),
                ([left, right], 'whole', 'MATCHED_NOT_REMOVED'),
                ([], False, 'NO_KNOWN_WATERMARK_MATCH')]:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                report, case = self.run_case(Path(directory), boxes, reject)
                self.assertEqual(report['status'], expected, report)
                deferred=json.loads((case['root']/'deferred_items.json').read_bytes())['items']
                residual=any('KNOWN_WATERMARK_REMAINS' in r['reason_codes'] for r in deferred)
                self.assertEqual(residual,expected in {'PARTIALLY_REMOVED','MATCHED_NOT_REMOVED'})
                if residual:
                    self.assertIn(case['result']['status'],{'DEFERRED','PARTIALLY_AUTO_FIXED'})
                url = case['product']['images']['main'][0]
                if expected in {'REMOVED', 'PARTIALLY_REMOVED'}:
                    self.assertNotEqual(url, case['original']['images']['main'][0])
                    self.assertEqual(hashlib.sha256(case['writer'].fetch_image(url)).hexdigest(),
                                     report['candidate_sha256'])
                    self.assertTrue(case['result']['content_validation']['ok'])
                    if expected == 'PARTIALLY_REMOVED':
                        import io
                        with Image.open(io.BytesIO(case['writer'].fetch_image(url))) as saved:
                            with Image.open(Path(directory) / 'original.png') as original:
                                box = (525, 728, 570, 745)
                                self.assertEqual(saved.convert('RGB').crop(box).tobytes(),
                                                 original.crop(box).tobytes())
                    self.assertEqual(sum(p['status']=='REMOVED' for p in report['positions']),
                                     1 if expected=='PARTIALLY_REMOVED' else 2)
                else:
                    self.assertEqual(url, case['original']['images']['main'][0])
                    self.assertIsNone(report['candidate_sha256'])

    def test_unbound_sku_does_not_report_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            report, case=self.run_case(Path(directory), [[25/800,728/800,70/800,745/800]],
                                       reference_only=True,missing_sku_id=True)
            self.assertEqual(case['writer'].uploads,0)
            self.assertEqual(report['status'],'MATCHED_NOT_REMOVED')
            self.assertIsNone(report['candidate_sha256'])
            self.assertEqual(case['product']['skus'][0],case['original']['skus'][0])

    def test_unmatched_and_unlocated_overlays_require_review_without_repair(self):
        scenarios=(
            (dict(status='PRESENT',regions=[dict(content_type='TEXT',bbox=[.65,.90,.73,.96])]),'UNCONFIRMED_WATERMARK'),
            (dict(status='UNCERTAIN',regions=[]),'OVERLAY_DETECTION_UNCERTAIN'),
        )
        for scan,reason in scenarios:
            with self.subTest(status=scan['status']), tempfile.TemporaryDirectory() as directory:
                report,case=self.run_case(Path(directory),[],source_scan=scan)
                deferred=json.loads((case['root']/'deferred_items.json').read_bytes())['items']
                self.assertEqual(report['status'],'OVERLAY_REVIEW_REQUIRED')
                self.assertEqual(report['overlay_scan'],scan)
                self.assertTrue(any(reason in row['reason_codes'] for row in deferred))
                self.assertEqual(case['writer'].uploads,0)
                self.assertEqual(case['product']['images']['main'][0],case['original']['images']['main'][0])

    def test_whole_candidate_separates_accepted_and_outstanding_positions(self):
        left=[25/800,728/800,70/800,745/800]
        right=[525/800,728/800,570/800,745/800]
        left_mark=dict(content_type='TEXT',bbox=left)
        right_mark=dict(content_type='TEXT',bbox=right)
        for rejected,found,expected,unknown in [
            (False,right_mark,'REMOVED',True),
            ('second',right_mark,'PARTIALLY_REMOVED',False),
            (False,left_mark,'MATCHED_NOT_REMOVED',False),
        ]:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                approved=[left,right] if rejected else [left]
                original=dict(status='PRESENT',regions=[left_mark,right_mark] if rejected else [left_mark])
                whole=dict(status='PRESENT',regions=[found])
                report,case=self.run_case(Path(directory),approved,rejected,source_scan=original,candidate_scan=whole)
                self.assertEqual(report['status'],expected)
                wrote=expected!='MATCHED_NOT_REMOVED'
                self.assertEqual(case['writer'].uploads,int(wrote))
                deferred=json.loads((case['root']/'deferred_items.json').read_bytes())['items']
                self.assertTrue(deferred)
                self.assertEqual('UNCONFIRMED_WATERMARK' in report['overlay_review_reasons'],unknown)
                if wrote:
                    self.assertEqual(report['candidate_overlay_scan'],whole)
                    import io
                    url=case['product']['images']['main'][0]
                    with Image.open(io.BytesIO(case['writer'].fetch_image(url))) as saved:
                        with Image.open(Path(directory)/'original.png') as source:
                            right_pixels=(525,728,570,745)
                            self.assertEqual(saved.convert('RGB').crop(right_pixels).tobytes(),
                                             source.crop(right_pixels).tobytes())
