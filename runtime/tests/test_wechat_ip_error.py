import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from hkipo.delivery import Deliverer, DeliveryError, WeChatClient, WeChatIPWhitelistError
from hkipo.store import StateStore


class WeChatIPErrorTests(unittest.TestCase):
    def test_token_error_extracts_deduplicated_pure_ips_without_raw_message(self):
        message = ('invalid ip 192.0.2.10 ipv6 ::ffff:192.0.2.10, '
                   'not in whitelist rid: PRIVATE_RESPONSE_MARKER')
        client = WeChatClient(Mock(return_value={'errcode': 40164, 'errmsg': message}))
        with self.assertRaises(WeChatIPWhitelistError) as caught:
            client.token({'appid': 'fixture-account', 'appsecret': 'fixture-secret'})
        error = caught.exception
        self.assertIsInstance(error, DeliveryError)
        self.assertEqual(error.errcode, 40164)
        self.assertEqual(error.required_ips, ('192.0.2.10',))
        self.assertEqual(str(error), 'wechat_ip_whitelist_required')
        serialized = repr(error) + json.dumps(vars(error))
        for forbidden in [message, 'PRIVATE_RESPONSE_MARKER', 'fixture-secret']:
            self.assertNotIn(forbidden, serialized)

    def test_string_error_code_and_native_ipv6_are_normalized(self):
        client = WeChatClient(Mock(return_value={'errcode': '40164',
            'errmsg': 'invalid IP: [2001:DB8::5], ipv6 2001:db8::5; ip 198.51.100.7'}))
        with self.assertRaises(WeChatIPWhitelistError) as caught:
            client.call('/cgi-bin/token')
        self.assertEqual(caught.exception.required_ips, ('2001:db8::5', '198.51.100.7'))

    def test_missing_malformed_and_non_ip_values_do_not_become_required_ips(self):
        messages = [None, {'ip': '192.0.2.1'}, 'address 192.0.2.1',
            ('ip https://192.0.2.1 ip 192.0.2.2/24 ipv6 fe80::1%en0 '
             'ip 999.1.1.1 ip 192.0.2.3:443 ip 192.0.2.4evil')]
        for message in messages:
            with self.subTest(message=message):
                client = WeChatClient(Mock(return_value={'errcode': 40164, 'errmsg': message}))
                with self.assertRaises(WeChatIPWhitelistError) as caught:
                    client.call('/cgi-bin/token')
                self.assertEqual(caught.exception.required_ips, ())

    def test_other_api_errors_keep_safe_code(self):
        client = WeChatClient(Mock(return_value={'errcode': 40001, 'errmsg': 'PRIVATE_RESPONSE_MARKER'}))
        with self.assertRaises(DeliveryError) as caught:
            client.call('/cgi-bin/token')
        self.assertNotIsInstance(caught.exception, WeChatIPWhitelistError)
        self.assertEqual(str(caught.exception), 'wechat_api_error_40001')

    def test_draft_releases_unsent_reservation_and_can_retry_after_whitelist_update(self):
        requester = Mock(side_effect=[
            {'errcode': 40164, 'errmsg': 'invalid ip 192.0.2.10 ipv6 ::ffff:192.0.2.10,'},
            {'access_token': 'fixture-token'}, {'media_id': 'fixture-draft'}])
        client = WeChatClient(requester)
        frozen = {'event_id': 'event-1', 'article': {'title': 'Offline fixture'}, 'html': '<p>Body</p>'}
        config = {'wechat': {'appid': 'fixture-account', 'appsecret': 'fixture-secret'}}
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / 'state.sqlite3')
            deliverer = Deliverer(store, config=config, wechat_client=client)
            with patch('hkipo.delivery.verify_release', return_value=frozen), \
                 patch('hkipo.delivery.wechat_body_preview', side_effect=lambda body: body), \
                 patch('hkipo.delivery.upload_personal_qr', side_effect=lambda body, *_: body):
                result = deliverer.draft({}, thumb_media_id='fixture-cover')
                self.assertEqual(result['status'], 'retryable')
                self.assertEqual(result['error'], 'wechat_ip_whitelist_required')
                self.assertEqual(result['errcode'], 40164)
                self.assertEqual(result['required_ips'], ['192.0.2.10'])
                self.assertIsNone(store.delivery(result['delivery_key']))
                self.assertEqual(requester.call_count, 1)
                recovered = deliverer.draft({}, thumb_media_id='fixture-cover')
                self.assertEqual(recovered['status'], 'confirmed')
                self.assertEqual(recovered['delivery_key'], result['delivery_key'])
                self.assertEqual(requester.call_count, 3)

    def test_other_token_failures_keep_existing_retryable_contract(self):
        frozen = {'event_id': 'event-1', 'article': {'title': 'Offline fixture'}, 'html': '<p>Body</p>'}
        client = Mock()
        client.token.side_effect = DeliveryError('wechat_api_error_40001')
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / 'state.sqlite3')
            deliverer = Deliverer(store, config={'wechat': {'appid': 'fixture-account',
                'appsecret': 'fixture-secret'}}, wechat_client=client)
            with patch('hkipo.delivery.verify_release', return_value=frozen), \
                 patch('hkipo.delivery.wechat_body_preview', side_effect=lambda body: body):
                result = deliverer.draft({}, thumb_media_id='fixture-cover')
            self.assertEqual(result['status'], 'retryable')
            self.assertEqual(result['error'], 'wechat_token_unavailable')
            self.assertNotIn('required_ips', result)
            self.assertIsNone(store.delivery(result['delivery_key']))
            client.call.assert_not_called()


if __name__ == '__main__':
    unittest.main()
