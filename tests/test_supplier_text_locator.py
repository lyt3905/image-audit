import unittest
from unittest.mock import patch

import cv2
import numpy as np

from mye_c_automation.supplier_text_locator import locate, _similar, _near_copy


class SupplierTextTests(unittest.TestCase):
    def test_exact_full_name_requires_approved_appearance_and_one_target_scan(self):
        tile=np.full((35,245,3),250,np.uint8)
        cv2.putText(tile,'Sample Toy Store',(7,28),cv2.FONT_HERSHEY_SIMPLEX,.8,(30,38,155),2,cv2.LINE_AA)
        target=np.full((150,400,3),250,np.uint8)
        target[55:90,18:263]=tile
        row=dict(style='wordmark',source_store='sample toy store',content_type='TEXT',source_only=False,
                 reusable_sample=True,approval_version='confirmed',status='active',source='ref',path='p',
                 bbox=[0,0,1,1],reading_target='text',label='Sample Toy Store')
        class Templates:
            def crop(self,*args):
                return tile
        seen=[]
        def readings(image,**options):
            seen.append(image.shape[:2])
            if image is target:
                return [('Sample Toy Store',.99,(18,55,263,90)),('Sample Toy Store Gifts',.99,(18,100,263,135))]
            return [('Sample Toy Store',.99,(0,0,245,35))]
        with patch('mye_c_automation.supplier_text_locator.readings',side_effect=readings):
            hits=locate(target,'test-image',[row,dict(row,source='other')],'sample toy store',Templates())
            self.assertEqual(len(hits),1)
            self.assertEqual(seen.count(target.shape[:2]),1)
            self.assertFalse(locate(target,'another', [row],'other shop',Templates()))
            self.assertFalse(locate(target,'unapproved', [dict(row,reusable_sample=False)],'sample toy store',Templates()))
        # Same seller characters printed by the manufacturer in another colour/font.
        alternative=np.full_like(tile,250)
        cv2.putText(alternative,'Sample Toy Store',(4,29),cv2.FONT_HERSHEY_SCRIPT_SIMPLEX,.9,(160,24,32),1,cv2.LINE_AA)
        self.assertFalse(_similar(tile,alternative))

    def test_caption_and_body_copy_are_excluded(self):
        box=(30,50,200,74)
        self.assertTrue(_near_copy(box,[box,(9,50,27,74)]))
        self.assertTrue(_near_copy(box,[box,(29,78,184,98)]))
        self.assertFalse(_near_copy(box,[box,(250,92,330,113)]))

    def test_readable_final_name_rejects_the_actual_masked_candidate(self):
        from mye_c_automation.supplier_text_locator import verify_removed_name
        source=np.full((50,130,3),81,np.uint8)
        pixels=np.full_like(source,255)
        mask=np.zeros(source.shape[:2],np.uint8)
        mask[9,15]=255
        mark=dict(bbox=[.1,.12,.9,.72],ocr_verified_supplier_name='Sample Toy Store')
        def read(tile):
            self.assertEqual((tile==255).all(axis=2).sum(),1)
            return [('Sample Toy Store',.99,(0,0,80,30))]
        with patch('mye_c_automation.supplier_text_locator.readings',side_effect=read):
            with self.assertRaisesRegex(ValueError,'VISIBLE_APPROVED_SUPPLIER_NAME_REMAINS'):
                verify_removed_name(source,pixels,mask,mark)
        with patch('mye_c_automation.supplier_text_locator.readings',return_value=[]):
            verify_removed_name(source,pixels,mask,mark)

    def test_clipped_initial_requires_an_exact_second_read(self):
        from mye_c_automation.supplier_text_locator import _complete_supplier_line
        im=np.full((70,200,3),91,np.uint8)
        box=(18,12,187,39)
        with patch('mye_c_automation.supplier_text_locator.readings',return_value=[('Growing Toy Store',.97,box)]):
            self.assertEqual(_complete_supplier_line(im,box,'rowingtoystore','growingtoystore'),(12,12,187,39))
            self.assertIsNone(_complete_supplier_line(im,box,'growingtaystore','growingtoystore'))
        with patch('mye_c_automation.supplier_text_locator.readings',return_value=[('Rowing Toy Store',.99,box)]):
            self.assertIsNone(_complete_supplier_line(im,box,'rowingtoystore','growingtoystore'))
