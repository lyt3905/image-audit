import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from mye_c_automation import global_styles


class ShopLetteringTests(unittest.TestCase):
    def test_authorized_footer_uses_complete_name_and_rejects_unrelated_text(self):
        from mye_c_automation.shop_lettering import classify
        rgb=np.full((200,400,3),170,np.uint8)
        rgb[190:196,135:260:3]=250
        box=[.32,.94,.68,.99]
        self.assertEqual(classify(rgb,"AliExpress: DP ROBOT Store",.97,box),"dp-white")
        self.assertIsNone(classify(rgb,"DP ROBOT",.99,box))
        self.assertIsNone(classify(rgb,"AliExpress: DP ROBOT Store",.51,box))
        self.assertIsNone(classify(rgb,"AliExpress: DP ROBOT Store",.99,[.32,.35,.68,.4]))

    def test_new_matching_requires_a_frozen_reusable_style_and_respects_blocks(self):
        from mye_c_automation.shop_lettering import LOCATOR
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            photo=root/"photo.png"
            Image.new("RGB",(200,100),"white").save(photo)
            ref=root/"ref.png"
            Image.new("RGB",(200,100),"gray").save(ref)
            rule=dict(status="active",style="dp-white",source=global_styles.digest(ref),stamp="approved",
                      path=str(ref),bbox=[.3,.94,.72,1],source_store="aliexpress dp robot store",
                      repair_protocol=global_styles.BLIND_PROTOCOL,source_only=False,shop_text_locator=LOCATOR)
            box=[.32,.94,.67,1]
            def run(rules,owner):
                return global_styles.matches(photo,rules,source_store=owner)
            with patch("mye_c_automation.shop_lettering.locate",return_value=[("dp-white",box)]):
                self.assertEqual(run([rule],rule["source_store"])[0]["bbox"],box)
                self.assertFalse(run([rule],"unrelated shop"))
                self.assertFalse(run([dict(rule,source_only=True)],rule["source_store"]))
                self.assertFalse(run([dict(rule,shop_text_locator="old")],rule["source_store"]))
                blocked=dict(source=global_styles.digest(photo),source_only=True,status="rejected",bbox=box)
                self.assertFalse(run([rule,blocked],rule["source_store"]))


    def test_fragment_join_requires_the_same_baseline(self):
        from mye_c_automation.shop_lettering import _line_candidates
        rows = [("Tomeka Tide", .96, [.31,.94,.55,.98]),
                ("Office Mall Store", .94, [.56,.94,.93,.98]),
                ("Product", .99, [.57,.82,.74,.87])]
        self.assertEqual(list(_line_candidates(rows)),
                         [("Tomeka Tide Office Mall Store",.94,[.31,.94,.93,.98])])

    def test_overlay_colour_separates_credit_from_store_name(self):
        from mye_c_automation.shop_lettering import locate
        image = np.full((200,400,3),235,np.uint8)
        image[188:198,65:335:3] = [230,20,20]
        box = [.16,.94,.84,.99]
        def band(rgb,digest,top,red_only=False):
            return [("AliExpress: DP ROBOT Store" if red_only else "AliExpress: Studio Photo", .96, box)]
        with patch("mye_c_automation.shop_lettering._band",side_effect=band):
            self.assertEqual(locate(image,"sha",{"dp-red"}),[("dp-red",box)])
        self.assertEqual(locate(image,"sha",set()),[])

    def test_partial_purple_tag_preserves_the_occluding_product(self):
        import cv2
        from mye_c_automation.shop_lettering import LOCATOR, purple_repair
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/"ref.png"
            im = np.full((50,200,3),(65,30,205),np.uint8)
            cv2.putText(im,"222Toy",(4,36),cv2.FONT_HERSHEY_SIMPLEX,1.2,(253,253,253),2)
            Image.fromarray(im).save(path)
            im[:,:53] = (145,150,158)
            mark = dict(watermark_id="LIBRARY_GS_222-purple_0",bbox=[0,0,1,1],
                        reference=dict(path=str(path),source=global_styles.digest(path),
                                       bbox=[0,0,1,1],locator=LOCATOR))
            mask, repaired = purple_repair(im,mark)
            self.assertTrue(mask.any())
            self.assertFalse(mask[:,:53].any())
            np.testing.assert_array_equal(repaired[mask==0],im[mask==0])
            self.assertLess(repaired[:,54:,0].max(),80)

    def test_diagonal_review_and_cross_image_approval_have_separate_outcomes(self):
        from mye_c_automation.shop_lettering import DIAGONAL
        with tempfile.TemporaryDirectory() as temp:
            ref=Path(temp)/"ref.png"
            pic=Path(temp)/"new.png"
            Image.new("RGB",(80,80),"gray").save(ref)
            Image.new("RGB",(80,80),"white").save(pic)
            box=[.25,.25,.65,.62]
            row=dict(status="active",style="222-diagonal",source=global_styles.digest(ref),stamp="sample",
                     path=str(ref),bbox=box,source_store="222toy",reading_target="diagonal_down",
                     repair_protocol=global_styles.BLIND_PROTOCOL,source_only=True,diagonal_locator=DIAGONAL)
            with patch("mye_c_automation.shop_lettering.diagonal_positions",return_value=[box]):
                self.assertFalse(global_styles.matches(pic,[row],source_store="222toy"))
                self.assertTrue(global_styles.unapproved_diagonals(pic,[row],"222toy",[]))
                self.assertFalse(global_styles.unapproved_diagonals(pic,[row],"other shop",[]))
                allowed=dict(row,source_only=False,reusable_sample=True,approval_version="approved-1")
                self.assertFalse(global_styles.matches(pic,[allowed],source_store=""))
                hits=global_styles.matches(pic,[allowed],source_store="222toy")
                self.assertEqual([h["bbox"] for h in hits],[box])
                self.assertFalse(global_styles.unapproved_diagonals(pic,[row,allowed],"222toy",hits))


    def test_ocr_bounding_boxes_satisfy_the_strict_workflow_contract(self):
        from mye_c_automation.ai_judge.image_action_decision import region
        from mye_c_automation.shop_lettering import _band
        row = (np.array([[21,40],[170,40],[170,56],[21,56]]),"shop name",.95)
        with patch("mye_c_automation.shop_lettering._reader",return_value=lambda *a,**k:([row],None)):
            found, = _band(np.zeros((200,300,3),np.uint8),"test-contract",False)
        self.assertTrue(region({"bbox":found[2]}))

    def test_gold_footer_removal_keeps_original_pixels_outside_letter_strokes(self):
        import cv2
        from mye_c_automation.shop_lettering import LOCATOR, tomeka_repair
        image = np.full((72,390,3),(17,15,12),np.uint8)
        cv2.putText(image,"Tomeka Tide Office Mall Store",(5,48),
                    cv2.FONT_HERSHEY_SIMPLEX,.8,(245,211,167),2)
        mark = dict(watermark_id="LIBRARY_GS_tomeka-store_0",bbox=[0,.34,.96,.76],reference=dict(locator=LOCATOR))
        mask,output = tomeka_repair(image,mark)
        self.assertFalse(mask[:24].any())
        np.testing.assert_array_equal(output[mask==0],image[mask==0])
        self.assertLess(np.max(output[mask>0]),40)
        self.assertIsNone(tomeka_repair(np.zeros_like(image),mark))

    def test_diagonal_support_scales_only_for_the_versioned_stencil(self):
        import cv2
        from mye_c_automation.shop_lettering import DIAGONAL, diagonal_stencil
        shape=cv2.resize(diagonal_stencil(),(92,68),interpolation=cv2.INTER_NEAREST)
        image=np.full((100,160,3),246,np.uint8)
        image[10:78,30:122][shape>0]=(221,234,236)
        mark=dict(watermark_id="LIBRARY_GS_222-diagonal_0",bbox=[30/160,.1,122/160,.78])
        with self.assertRaisesRegex(ValueError,"DIAGONAL_REFERENCE_SIZE"):
            global_styles.stroke_mask(image,mark)
        mask=global_styles.stroke_mask(image,dict(mark,reference=dict(locator=DIAGONAL)))
        self.assertTrue(mask.any())
        self.assertFalse(mask[:10].any())


    def test_red_letter_blind_read_and_text_only_badge_quality_are_scoped(self):
        import json
        from mye_c_automation.ai_judge.client import JudgeClient
        from mye_c_automation.budget_manager import BudgetManager
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            photo=root/"candidate.png"
            Image.new("RGB",(120,80),"white").save(photo)
            budget=BudgetManager({})
            self.addCleanup(budget.close)
            judge=JudgeClient(budget,root/"cache")
            item=dict(id="candidate",local=str(photo),sha256=global_styles.digest(photo))
            def prompt(phase, spec, response):
                raw=dict(choices=[dict(finish_reason="stop",message=dict(content=json.dumps(response)))])
                with patch.object(judge,"_invoke_adapter",return_value=raw) as call:
                    judge.request_vision_phase(phase,spec,{"pid":1})
                return call.call_args.args[1]["messages"][0]["content"][0]["text"]
            crop=dict(image_id="CROP_1",path=str(photo),sha256=item["sha256"])
            blind=dict(readings=[dict(position=1,status="UNREADABLE",text="")])
            sent=prompt("blind_read",dict(item,reading_targets=["red_text"],extra_images=[crop]),blind)
            self.assertIn("white photographer credit",sent)
            self.assertNotIn("DP ROBOT",sent)
            clean=dict(decision="MATCH",abstain=False,reason="Preserved",residual_watermarks=[],
                       checks=dict(identity_preserved=True,packaging_preserved=True,
                                   protected_print_preserved=True,overlay_removed=True))
            self.assertNotIn("background colour alone",prompt("quality",dict(item,badge_text_only=True),clean))
            self.assertIn("background colour alone",prompt("quality",dict(item,badge_text_only=True,blind_read_verified=True),clean))


class BlueHeaderTests(unittest.TestCase):
    def test_repair_selects_purple_strokes_only_on_a_blue_header(self):
        import cv2
        import numpy as np
        from mye_c_automation.shop_lettering import mr_blue_header
        image=np.full((240,460,3),230,np.uint8)
        image[:26,80:382]=[55,150,250]
        cv2.putText(image,'Mr. Li Studio Store',(95,21),cv2.FONT_HERSHEY_SIMPLEX,.65,(155,65,245),2)
        mark=dict(watermark_id='LIBRARY_GS_mr-tan_0',bbox=[.19,.005,.63,.113])
        mask,pixels=mr_blue_header(image,mark)
        self.assertGreater(np.count_nonzero(mask),100)
        self.assertTrue(np.array_equal(image[mask==0],pixels[mask==0]))
        self.assertTrue(np.array_equal(image[28:],pixels[28:]))
        self.assertIsNone(mr_blue_header(np.full_like(image,128),mark))

class AdminWatermarkRegressionTests(unittest.TestCase):
    def test_diagonal_can_use_confirmed_same_image_badge_when_shop_is_missing(self):
        from mye_c_automation.shop_lettering import DIAGONAL, LOCATOR
        with tempfile.TemporaryDirectory() as directory:
            photo = Path(directory) / 'photo.png'
            reference = Path(directory) / 'reference.png'
            Image.new('RGB', (100, 100), 'white').save(photo)
            Image.new('RGB', (100, 100), 'gray').save(reference)
            diagonal = [.15, .24, .48, .50]
            badge = [.68, .9, .98, .98]
            shared = dict(status='active', source=global_styles.digest(reference), stamp='approved',
                          path=str(reference), source_store='222toy', repair_protocol=global_styles.BLIND_PROTOCOL,
                          source_only=False, reusable_sample=True, approval_version='v1')
            slant = dict(shared, style='222-diagonal', bbox=diagonal, diagonal_locator=DIAGONAL)
            purple = dict(shared, style='222-purple', bbox=badge, shop_text_locator=LOCATOR)
            with patch('mye_c_automation.shop_lettering.diagonal_positions', return_value=[diagonal]),                     patch('mye_c_automation.shop_lettering.locate', return_value=[('222-purple', badge)]):
                def styles(rules, owner=''):
                    return {h['style'] for h in global_styles.matches(photo, rules, source_store=owner)}
                self.assertEqual(styles([slant]), set())
                self.assertEqual(styles([slant, purple], 'different shop'), set())
                self.assertEqual(styles([dict(slant, source_only=True), purple]), {'222-purple'})
                blocked = dict(status='rejected', bbox=diagonal, source=global_styles.digest(photo), source_only=True)
                self.assertEqual(styles([slant, purple, blocked]), {'222-purple'})
                self.assertEqual(styles([slant, purple]), {'222-purple', '222-diagonal'})

    def test_ct_repair_uses_only_yellow_strokes_on_confirmed_red_footer(self):
        import cv2
        from mye_c_automation.store_watermarks import initial_repair

        height, width = 200, 580
        rgb = np.zeros((height, width, 3), np.uint8)
        rgb[170:200, 85:570, 0] = np.linspace(190, 250, 485).astype(np.uint8)
        rgb[170:200, 85:570, 1:3] = 22
        rgb[171:196, 20:70] = (248, 222, 151)
        cv2.putText(rgb, 'CT Figure Hobby Store', (98, 192), cv2.FONT_HERSHEY_SIMPLEX,
                    .87, (255, 230, 155), 2, cv2.LINE_AA)
        mark = dict(watermark_id='LIBRARY_GS_ct_0', bbox=[85/width, .85, 385/width, 1.],
                    reference=dict(locator='ct-red-footer/v1'))
        method, mask, repaired = initial_repair(rgb, mark)
        self.assertEqual(method, 'CT_RED_FOOTER')
        self.assertGreater(np.count_nonzero(mask), 1000)
        np.testing.assert_array_equal(repaired[mask == 0], rgb[mask == 0])
        self.assertFalse(mask[:, :85].any())
        self.assertLess(repaired[mask > 0, 1].max(), 65)
        from mye_c_automation.shop_lettering import ct_red_footer
        self.assertIsNone(ct_red_footer(rgb, dict(mark, reference={})))
        self.assertIsNone(ct_red_footer(np.zeros_like(rgb), mark))

class IsolatedColorOverlayTests(unittest.TestCase):
    def test_red_outline_requires_complete_confirmed_vertical_boundary(self):
        import cv2
        import numpy as np
        from mye_c_automation.shop_lettering import isolated_color_overlay

        image=np.full((160,460,3),(178,174,186),np.uint8)
        cv2.putText(image,'ALIEXPRESS STORE',(34,111),cv2.FONT_HERSHEY_SIMPLEX,1.05,(243,46,30),5,cv2.LINE_AA)
        cv2.putText(image,'ALIEXPRESS STORE',(34,111),cv2.FONT_HERSHEY_SIMPLEX,1.05,(253,238,240),1,cv2.LINE_AA)
        valid=dict(bbox=[.06,.49,.71,.76],content_type='TEXT',reference={'path':'confirmed'})
        clipped=dict(valid,bbox=[.06,.49,.71,.65])
        mask,result=isolated_color_overlay(image,valid)
        self.assertTrue(mask.any())
        np.testing.assert_array_equal(result[mask==0],image[mask==0])
        self.assertIsNone(isolated_color_overlay(image,clipped))

class RefinedWatermarkTests(unittest.TestCase):
    def test_dp_locator_requires_full_name_and_distinguishes_red_outline(self):
        import numpy as np
        from mye_c_automation.shop_lettering import classify
        rgb=np.full((200,400,3),155,np.uint8)
        box=[.15,.91,.85,.98]
        rgb[182:196,60:340]=(245,40,35)
        rgb[185:190,65:335:3]=(245,240,235)
        self.assertEqual(classify(rgb,'AliExpress: DP ROBOT Store',.96,box),'dp-red-outline')
        self.assertIsNone(classify(rgb,'AliExpress DP',.96,box))

    def test_soda_removal_cannot_touch_the_matching_large_logo_or_frame(self):
        from pathlib import Path
        import cv2
        import numpy as np
        from mye_c_automation.shop_lettering import soda_badge

        rgb=np.full((200,260,3),255,np.uint8)
        cv2.rectangle(rgb,(168,148),(231,180),(25,20,22),-1)
        rgb[152:158,181:201]=(20,215,222)
        rgb[165:173,176:194]=(237,199,42)
        rgb[165:173,203:221]=(236,30,220)
        rgb[139:196,248:252]=(128,37,224)
        rgb[:60,:80]=(180,37,180)
        mark=dict(watermark_id='LIBRARY_GS_soda-small-badge_0',bbox=[.62,.70,.92,.94])
        mask,edited=soda_badge(rgb,mark)
        self.assertFalse(mask[:100,:100].any())
        self.assertFalse(mask[:,248:252].any())
        np.testing.assert_array_equal(edited[mask==0],rgb[mask==0])
        self.assertIsNone(soda_badge(rgb,dict(mark,bbox=[.05,.04,.25,.16])))
