import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from mye_c_automation import global_styles as styles
from mye_c_automation.watermark_review_queue import collect_candidates


class StoreTemplateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.original = self.root / 'original.png'
        im = Image.new('RGB', (200, 120), 'white')
        draw = ImageDraw.Draw(im)
        draw.polygon([(142, 12), (171, 18), (153, 38)], fill='navy')
        im.save(self.original)
        self.box = [.68, .06, .90, .36]
        mark = dict(action='REVIEW', watermark_id='DISCOVERY_0',
                    content_type='GRAPHIC', bbox=self.box)
        sample = dict(source=self.original, marks=[mark], source_store='second shop', pid=5)
        collect_candidates([sample], self.root)

    def test_confirmed_graphic_matches_across_stores_and_backgrounds(self):
        rows = styles.inventory(self.root)
        row, = rows
        self.assertEqual(row['source_store'], 'second shop')
        self.assertFalse(any(r.get('source_store')=='second shop' and r.get('status')=='active'
                             for r in styles.frozen(self.root)))
        styles.save(self.root, dict(revision=styles.revision(rows), edits={row['id']:dict(
            action='active', bbox=self.box, complete=True, reading_target='graphic')}))
        rules = styles.frozen(self.root)
        hits = styles.matches(self.original, rules, source_store='second shop')
        self.assertEqual([(h['content_type'], h['reading_target']) for h in hits], [('GRAPHIC','graphic')])
        self.assertEqual(styles.matches(self.original, rules, source_store='different shop'), hits)
        rules = [r for r in rules if r.get('source_store')=='second shop']
        self.assertEqual(rules[0]['repair_protocol'], 'store-blind-v1')
        self.assertTrue(rules[0]['approval_version'])
        im = Image.open(self.original).convert('RGB')
        ImageDraw.Draw(im).rectangle((5, 85, 23, 102), fill='brown')
        other = self.root / 'other.png'
        im.save(other)
        self.assertEqual(len(styles.matches(other, rules)), 1)
        # Same graphic on a different-coloured export, shifted from its original corner.
        moved=Image.new('RGB',(200,120),(184,210,168))
        ImageDraw.Draw(moved).polygon([(82,32),(111,38),(93,58)],fill='navy')
        moved.save(other)
        hit, = styles.matches(other,rules,source_store='different shop')
        self.assertAlmostEqual(hit['bbox'][0], self.box[0]-.30, delta=.02)
        self.assertIn('reference',hit)
        repeated=[dict(rule,layout='repeated') for rule in rules]
        self.assertEqual(styles.matches(self.original,repeated,search_other_styles=False,source_store='second shop'),[])
        self.assertEqual(styles.matches(other,repeated,source_store='second shop'),[])
        ImageDraw.Draw(moved).polygon([(142,12),(171,18),(153,38)],fill='navy')
        moved.save(other)
        self.assertEqual(len(styles.matches(other,repeated,source_store='second shop')),2)

    def test_hash_bound_historical_styles_keep_the_named_store_as_provenance(self):
        from mye_c_automation.global_styles import source_store_name
        from mye_c_automation.watermark_library import _registry
        registry=_registry(self.root)
        key,item=next(iter(registry['items'].items()))
        registry['items'][key]=dict(item,status='APPROVED',action='REMOVE_TEXT',reviewer='fixture',
                                    approved_sha256=item['sample_sha256'],source_store='')
        seed=dict(style='dp-red',source_sha256=item['source_sha256'],sample_sha256=item['sample_sha256'])
        original_read=styles.read
        def read(path,default):
            return {key:seed} if path.name=='global-style-seeds.json' else original_read(path,default)
        with patch.object(styles,'_registry',return_value=registry),patch.object(styles,'read',side_effect=read):
            rules=styles.frozen(self.root)
            owner=source_store_name({'sourceShopName':'AliExpress DP ROBOT Store'})
            self.assertEqual(next(r for r in rules if r.get('style')=='dp-red')['source_store'],owner)
            self.assertTrue(styles.matches(self.original,rules,source_store=owner))
            self.assertEqual(styles.matches(self.original,rules,source_store='foreign shop'),
                             styles.matches(self.original,rules,source_store=owner))
            seed['source_sha256']='unrelated'
            self.assertFalse(any(r.get('style')=='dp-red' for r in styles.frozen(self.root)))

    def test_freeze_archives_historical_references_across_job_roots(self):
        from mye_c_automation.watermark_review_crop import source_path,find_originals
        sha=styles.digest(self.original)
        row=dict(source=sha,status='active',source_only=True,style='dp-red',bbox=self.box)
        archive=self.root/'isolated-library'
        with patch.object(styles,'inventory',return_value=[row]),patch.object(
                styles,'find_originals',return_value={sha:self.original}):
            rule=styles.frozen(archive)[0]
        expected=source_path(archive,sha)
        self.assertEqual(Path(rule['path']),expected)
        self.assertEqual(styles.digest(expected),sha)
        with patch('mye_c_automation.watermark_review_crop.data_root',return_value=self.root/'empty-job-root'):
            self.assertEqual(find_originals(archive,{sha}),{sha:expected})

    def test_bottom_edge_white_store_text_on_light_ground(self):
        import numpy as np
        from PIL import ImageFont
        from mye_c_automation.store_watermarks import initial_repair
        photo=Image.new('RGB',(420,160),(181,178,193))
        font=ImageFont.truetype('C:/Windows/Fonts/arial.ttf',22)
        ImageDraw.Draw(photo).text((59,139),'AliExpress: DP ROBOT Store',font=font,fill='white')
        rgb=np.array(photo)
        mark=dict(watermark_id='LIBRARY_GS_dp-white_0',bbox=[56/420,140/160,343/420,1])
        method,mask,candidate=initial_repair(rgb,mark)
        self.assertEqual(method,'LIGHT_EDGE_TEXT')
        self.assertTrue(mask.any())
        self.assertFalse(mask[:140].any())
        np.testing.assert_array_equal(candidate[mask==0],rgb[mask==0])
        self.assertLess(np.percentile(candidate[mask>0].max(axis=1),95),210)
        from mye_c_automation.global_styles import light_edge_text_repair
        textured=rgb.copy()
        textured[135:140,56:343:2]=0
        self.assertIsNone(light_edge_text_repair(textured,mark))

    def test_shadowed_approved_label_requires_a_supported_gradient(self):
        import numpy as np
        from PIL import ImageFont
        from mye_c_automation.global_styles import gradient_label_repair
        width,height=400,120
        ramp=np.linspace([160,110,80],[65,40,26],width)
        background=np.broadcast_to(ramp,(height,width,3)).astype(np.uint8)
        photo=Image.fromarray(background)
        draw=ImageDraw.Draw(photo)
        font=ImageFont.truetype('C:/Windows/Fonts/arialbd.ttf',20)
        draw.text((50,72),'Tomeka Tide Office Mall Store',font=font,fill=(46,31,24))
        draw.text((48,70),'Tomeka Tide Office Mall Store',font=font,fill=(244,223,198))
        rgb=np.array(photo)
        mark=dict(watermark_id='LIBRARY_GS_tomeka-store_0',bbox=[40/width,65/height,370/width,97/height])
        mask,result=gradient_label_repair(rgb,mark)
        np.testing.assert_array_equal(result[mask==0],rgb[mask==0])
        self.assertLessEqual(abs(result.astype(int)-background).max(),3)
        textured=rgb.copy()
        textured[65:97,348:355]=0
        self.assertIsNone(gradient_label_repair(textured,mark))

    def test_two_stores_do_not_share_pending_graphic(self):
        collect_candidates([dict(source=self.original, marks=[dict(action='REVIEW',
            watermark_id='DISCOVERY_1', content_type='GRAPHIC', bbox=self.box)],
            source_store='another shop', pid=10)], self.root)
        self.assertEqual({row['source_store'] for row in styles.inventory(self.root)},
                         {'second shop','another shop'})

    def test_logo_blind_read_binds_approved_crop_and_target(self):
        from mye_c_automation import store_watermarks
        from mye_c_automation.ai_judge.staged_vision import fingerprint
        class Inspector:
            @property
            def judge(self):
                return self
            def request_vision_phase(self, phase, item, context):
                self.targets = item['reading_targets']
                payload=dict(context={},crop_count=1,reading_targets=self.targets)
                return dict(phase=phase,source_sha256=item['sha256'],payload_sha256=fingerprint(payload),
                    result=dict(readings=[dict(position=1,status='UNREADABLE',text='')]))
            def inspect_v2(self, *args, **kwargs):
                return dict(ok=True)
        inspector=Inspector()
        marks=[dict(watermark_id='LIBRARY_GS_corner_0',bbox=self.box,reading_target='graphic')]
        dest=self.root/'repair'
        image,result=store_watermarks.repair(self.original,marks,dest,inspector,{'id':5},{},.20)
        self.assertEqual(inspector.targets,['graphic'])
        store_watermarks.verify_readings(image,result['repair'])
        result['repair']['positions'][0]['reading_target']='text'
        with self.assertRaisesRegex(ValueError,'TARGET_CONTEXT'):
            store_watermarks.verify_readings(image,result['repair'])

    def test_only_newly_approved_matching_jobs_reenter_the_queue(self):
        from mye_c_automation.watermark_rechecks import affected_sources
        row, = styles.inventory(self.root)
        styles.save(self.root, dict(revision=styles.revision([row]),edits={row['id']:dict(
            action='active',bbox=self.box,complete=True,reading_target='graphic')}))
        rules=[r for r in styles.frozen(self.root) if r.get('approval_version')]
        sha=styles.digest(self.original)
        job=self.root/'job'
        job.mkdir()
        def save(name, value):
            (job/name).write_text(json.dumps(value),encoding='utf8')
        entry=dict(source_store='second shop',overlay_review_reason='UNCONFIRMED_WATERMARK',
                   regional_decisions=[dict(action='REVIEW',bbox=self.box,content_type='GRAPHIC')])
        save('watermark_preflight.json',{'items':{sha:entry}})
        save('full_inventory.json',{'contents':{sha:{'file':str(self.original)}}})
        save('job.json',dict(global_style_rules=[]))
        self.assertEqual(affected_sources(job,rules),[sha])
        entry['source_store']='different shop'
        save('watermark_preflight.json',{'items':{sha:entry}})
        self.assertEqual(affected_sources(job,rules),[sha])
        entry['source_store']='second shop'
        save('watermark_preflight.json',{'items':{sha:entry}})
        save('job.json',dict(global_style_rules=rules))
        self.assertEqual(affected_sources(job,rules),[])
        # Another approval can arrive after a scoped job was queued. Its presence in
        # that job's frozen registry does not mean this image has already been repaired.
        save('job.json',dict(global_style_rules=rules,watermark_sources=['another-image']))
        save('full_ai_judgements.json',{sha:dict(assessed_approval_versions=[])})
        save('v2_quality.json',dict(watermark_results={sha:dict(status='MATCHED_NOT_REMOVED')}))
        self.assertEqual(affected_sources(job,rules),[sha])
        save('full_ai_judgements.json',{sha:dict(assessed_approval_versions=[rules[0]['approval_version']])})
        self.assertEqual(affected_sources(job,rules),[])

    def test_failed_residual_does_not_discard_a_cleared_neighbour(self):
        from mye_c_automation import store_watermarks
        from mye_c_automation.ai_judge.staged_vision import fingerprint
        with Image.open(self.original) as image:
            original=image.convert('RGB')
        ImageDraw.Draw(original).rectangle((21,20,31,30),fill='brown')
        original.save(self.original)
        boxes=[self.box,[.08,.10,.18,.32]]
        marks=[dict(watermark_id=f'LIBRARY_GS_corner_{i}',bbox=box,reading_target='graphic')
               for i,box in enumerate(boxes)]
        class Inspector:
            @property
            def judge(self):
                return self
            def request_vision_phase(self,phase,item,context):
                rows=[dict(position=1,status='UNREADABLE',text=''),dict(position=2,status='READABLE',text='emblem')]
                payload=dict(context={},crop_count=2,reading_targets=['graphic','graphic'])
                return dict(phase=phase,source_sha256=item['sha256'],payload_sha256=fingerprint(payload),
                            result=dict(readings=rows))
            def inspect_v2(self,*args,**kwargs):
                return dict(ok=True)
        with patch.object(store_watermarks,'residual_repair',side_effect=ValueError('MASK_AREA')):
            image,result=store_watermarks.repair(self.original,marks,self.root/'partial',Inspector(),{'id':5},{},.2)
        rows=result['repair']['positions']
        self.assertEqual([row['ok'] for row in rows],[True,False])
        self.assertEqual(rows[1]['reason'],'MASK_AREA')
        self.assertFalse(rows[1]['retried'])
        store_watermarks.verify_readings(image,result['repair'])
        with Image.open(image) as candidate:
            area=tuple(round(v*n) for v,n in zip(boxes[1],original.size*2))
            self.assertEqual(candidate.convert('RGB').crop(area).tobytes(),original.crop(area).tobytes())

    def test_recheck_reuses_only_sealed_unchanged_readings(self):
        from mye_c_automation.watermark_rechecks import previous_readings, record_result
        work=self.root/'jobs'
        prior=work/('JOB_'+'a'*32)
        prior.mkdir(parents=True)
        job=dict(account_fingerprint='account',pid=5,shop_id=7,mode='auto_apply',job_id=prior.name,input_state_sha256='state')
        (prior/'job.json').write_text(json.dumps(job),encoding='utf8')
        record_result(prior,job,dict(deferred_items=[dict(reasons=['UNCONFIRMED_WATERMARK'])]))
        sha=styles.digest(self.original)
        data=prior/'full_ai_judgements.json'
        data.write_text(json.dumps({sha:dict(decision='KEEP',observation=dict(image_sha256=sha))}),encoding='utf8')
        (prior/'full_audit_evidence_manifest.json').write_text(json.dumps(dict(source_sha256='state',
            files=[dict(path=data.name,sha256=styles.digest(data))])),encoding='utf8')
        current=work/('JOB_'+'b'*32)
        job=dict(job,job_id=current.name)
        readings=previous_readings(current,job,{sha,'new-image'})
        self.assertEqual(readings[sha]['reused_from_job'],prior.name)
        self.assertTrue(readings['new-image']['excluded_from_recheck'])
        data.write_text('{}',encoding='utf8')
        self.assertTrue(previous_readings(current,job,{sha})[sha]['excluded_from_recheck'])
