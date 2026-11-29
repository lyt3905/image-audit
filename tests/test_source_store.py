import tempfile
import unittest
from pathlib import Path

from mye_c_automation.source_store import resolve_store


class SourceStoreTests(unittest.TestCase):
    def test_item_url_requires_ownership_evidence_and_ignores_tracking_parameters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            product={'sourceUrl':'https://item.taobao.com/item.htm?id=123&spm=abc','shopId':7}
            self.assertEqual(resolve_store(product,root,'a'),'')
            self.assertEqual(resolve_store(dict(product,sourceShopName='Say Hi'),root,'a'),'say hi toys')
            self.assertEqual(resolve_store(dict(product,sourceUrl=product['sourceUrl']+'&skuId=8'),root,'a'),'say hi toys')
            self.assertEqual(resolve_store(product,root,'b'),'')

    def test_identifiable_store_url_can_own_pending_styles_without_a_display_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            keyed={'sourceUrl':'https://www.aliexpress.com/store/12345'}
            self.assertEqual(resolve_store(keyed,root,'a'),'aliexpress store 12345')
            product={'sourceUrl':'https://www.aliexpress.com/item/876.html','sourceStoreId':'12345'}
            self.assertEqual(resolve_store(product,root,'a'),'aliexpress store 12345')
