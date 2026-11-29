import unittest
from unittest.mock import Mock, patch

import sys
from pathlib import Path
from mye_c_automation.site_client import ReadOnlySiteClient, _SiteTransport


class CurrentShopAdapterTests(unittest.TestCase):
    def test_transport_verifies_selected_shop_before_using_session(self):
        transport = object.__new__(_SiteTransport)
        transport.call = Mock(return_value={'success': True})
        transport.current_shop = Mock(side_effect=[7, 4])
        transport.select_shop(4)
        transport.call.assert_called_once_with('/api/admin/shops/current', {'shopId': 4}, method='PUT')
        transport.current_shop = Mock(side_effect=[7, 7])
        with self.assertRaisesRegex(ValueError, 'SHOP_SELECTION_UNVERIFIED'):
            transport.select_shop(4)

    def test_current_shop_uses_auth_me_selected_shop(self):
        client = object.__new__(ReadOnlySiteClient)
        with patch.object(client, 'call', return_value={'success': True, 'data': {'selectedShopId': 7, 'selectedShopName': 'shana1'}}) as call:
            self.assertEqual(client.current_shop(), 7)
        call.assert_called_once_with('/api/auth/me')

    def test_current_shop_fails_closed_when_selection_missing(self):
        client = object.__new__(ReadOnlySiteClient)
        with patch.object(client, 'call', return_value={'success': True, 'data': {}}):
            with self.assertRaisesRegex(ValueError, 'SHOP_CONTEXT_UNVERIFIED'):
                client.current_shop()


if __name__ == '__main__':
    unittest.main()
