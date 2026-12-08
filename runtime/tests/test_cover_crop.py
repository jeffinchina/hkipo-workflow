"""Offline WeChat crop metadata, selected-cover binding and delivery identity."""
import copy
import unittest
from unittest.mock import patch

from hkipo.delivery import fingerprint, sha, verify_release
from hkipo.render_profile import draft_metadata, validate_cover_info
import test_delivery
import test_mobile


def crops():
    # Synthetic 2000x1000 source: wide landscape and central square.
    return {'crop_percent_list': [
        {'ratio': '2.35_1', 'x1': '0', 'y1': '0.074468', 'x2': '1', 'y2': '0.925532'},
        {'ratio': '1_1', 'x1': '0.25', 'y1': '0', 'x2': '0.75', 'y2': '1'},
    ]}


def profile(with_crop=True):
    value = {'author': '', 'need_open_comment': 1, 'only_fans_can_comment': 0,
             'thumb_media_id': 'default-cover'}
    if with_crop:
        value['cover_info'] = crops()
    return value


class CropMetadataTests(unittest.TestCase):
    def test_canonical_coordinates_order_and_rectangle_validation(self):
        value = crops()
        value['crop_percent_list'].reverse()
        value['crop_percent_list'][0]['x1'] = '0.250000'
        self.assertEqual(validate_cover_info(value), crops())
        invalid = [[], {'other': []}, {'crop_percent_list': []},
                   {'crop_percent_list': [crops()['crop_percent_list'][0]] * 2}]
        for key, value in [('x1', '-0.1'), ('x2', '1.1'), ('x1', 'NaN'),
                           ('y1', '0.1234567'), ('x1', 0), ('ratio', '16_9'),
                           ('x1', '1'), ('y2', '0')]:
            candidate = crops()
            candidate['crop_percent_list'][0][key] = value
            invalid.append(candidate)
        for candidate in invalid:
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                validate_cover_info(candidate)

    def test_default_crop_belongs_to_its_cover_only(self):
        with patch('hkipo.render_profile.defaults', return_value=profile()):
            self.assertEqual(draft_metadata(thumb_media_id='default-cover')['cover_info'], crops())
            self.assertNotIn('cover_info', draft_metadata(thumb_media_id='alternate-cover'))
            self.assertNotIn('cover_info', draft_metadata(thumb_media_id=None))
            self.assertNotIn('cover_info', draft_metadata(cover_info={}))
            self.assertEqual(draft_metadata(cover_info=crops(), thumb_media_id='alternate')['cover_info'], crops())


class CropDeliveryTests(unittest.TestCase):
    setUp = test_delivery.DeliveryTests.setUp
    tearDown = test_delivery.DeliveryTests.tearDown
    make_release = test_delivery.DeliveryTests.make_release

    def test_default_crop_reaches_add_update_and_payload_fingerprint(self):
        value = profile()
        with patch('hkipo.render_profile.defaults', return_value=value):
            first = self.d.draft(self.release, thumb_media_id='default-cover')
            self.assertEqual(first['status'], 'confirmed')
            article = self.wx.call.call_args.args[2]['articles'][0]
            self.assertEqual(article['cover_info'], crops())
            self.assertNotIn('pic_crop_235_1', article)
            value['cover_info']['crop_percent_list'].reverse()
            self.assertEqual(self.d.draft(self.release, thumb_media_id='default-cover')['status'], 'already_confirmed')
            self.assertEqual(self.wx.call.call_count, 1)
            value['cover_info']['crop_percent_list'][0]['x1'] = '0.2'
            value['cover_info']['crop_percent_list'][0]['x2'] = '0.7'
            self.wx.call.return_value = {'errcode': 0}
            updated = self.d.draft(self.release, thumb_media_id='default-cover', update_existing=True)
            self.assertEqual(updated['status'], 'confirmed')
            self.assertNotEqual(first['delivery_key'], updated['delivery_key'])
            self.assertEqual(self.wx.call.call_args.args[0], '/cgi-bin/draft/update')
            self.assertEqual(self.wx.call.call_args.args[2]['media_id'], 'draft-id')
            self.assertEqual(self.wx.call.call_args.args[2]['articles']['cover_info'], validate_cover_info(value['cover_info']))

    def test_omitted_crop_keeps_historical_payload_key_and_deduplication(self):
        with patch('hkipo.render_profile.defaults', return_value=profile(False)):
            frozen = verify_release(self.release)
            payload = {'title': frozen['article']['title'], 'content': frozen['html'], 'cover': 'default-cover',
                       'author': '', 'need_open_comment': 1, 'only_fans_can_comment': 0}
            expected = fingerprint([frozen['event_id'], 'wechat_draft', sha(b'fixture-account'), payload])
            result = self.d.draft(self.release, thumb_media_id='default-cover')
            self.assertEqual(result['delivery_key'], expected)
            self.assertNotIn('cover_info', self.wx.call.call_args.args[2]['articles'][0])
            self.assertEqual(self.d.draft(self.release, thumb_media_id='default-cover')['status'], 'already_confirmed')

    def test_explicit_crop_validation_happens_before_external_work(self):
        bad = {'crop_percent_list': [{'ratio': '1_1', 'x1': '0.8', 'y1': '0', 'x2': '0.2', 'y2': '1'}]}
        with self.assertRaises(ValueError):
            self.d.draft(self.release, thumb_media_id='default-cover', cover_info=bad)
        self.wx.token.assert_not_called()
        self.wx.call.assert_not_called()


class CropMobileTests(unittest.TestCase):
    setUp = test_mobile.MobileTests.setUp
    tearDown = test_mobile.MobileTests.tearDown
    smtp = test_mobile.MobileTests.smtp
    reply = test_mobile.MobileTests.reply
    process = test_mobile.MobileTests.process

    def test_mobile_uses_same_default_and_complete_reply_is_not_reopened(self):
        row = self.reply()
        with patch('hkipo.render_profile.defaults', return_value=profile()):
            result = self.process(row, thumb_media_id='default-cover', layout_approved=True)
            self.assertEqual(result['status'], 'confirmed')
            article = self.wechat.mutations()[0][1]['articles'][0]
            self.assertEqual(article['cover_info'], crops())
            self.assertEqual(result['receipt']['draft_payload_sha256'], fingerprint(article))
            changed = copy.deepcopy(crops())
            changed['crop_percent_list'][1]['x1'] = '0.2'
            self.assertEqual(self.process(row, thumb_media_id='default-cover', cover_info=changed)['status'], 'not_pending')
            self.assertEqual(len(self.wechat.mutations()), 1)


if __name__ == '__main__':
    unittest.main()
