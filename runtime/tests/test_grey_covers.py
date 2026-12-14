"""Synthetic profiles. Never use a live account or a personal cover."""
import unittest

from hkipo.grey_covers import choose_tone, grey_cover


def covers():
    def profile(key):
        return {'thumb_media_id': 'test-' + key, 'cover_info': {'crop_percent_list': [
            {'ratio': '2.35_1', 'x1': '0', 'x2': '1', 'y1': '0', 'y2': '1'},
            {'ratio': '1_1', 'x1': '0.2', 'x2': '0.625532', 'y1': '0', 'y2': '1'}]}}
    return {key: profile(key) for key in ('surprise', 'tears')}


class GreyCoverTests(unittest.TestCase):
    def test_title_lead_default_and_manual(self):
        for title, body, expected in (
                ('今天有惊喜', '另一只亏了', ('surprise', 'title')),
                ('心慌的一天', '下一只大涨', ('tears', 'title')),
                ('虚惊一场，没有破发', '不爽', ('surprise', 'title')),
                ('大涨后又破发', '正文', ('tears', 'title')),
                ('收盘随笔', '今天不太开心。\n另一只大涨', ('tears', 'lead')),
                ('收盘随笔', '中签吃肉\n另一只破发', ('surprise', 'lead')),
                ('收盘短评', '先记一笔。\n另一只破发', ('surprise', 'default'))):
            with self.subTest(title=title, body=body):
                row = {'title': title, 'body': body}
                self.assertEqual(choose_tone(row), expected)
                self.assertEqual(choose_tone(dict(row, cover_choice='tears')), ('tears', 'author'))

    def test_no_offer_image_or_cross_profile_fallback(self):
        row = {'title': '失望', 'body': '短评'}
        self.assertIsNone(grey_cover(row, None))
        self.assertIsNone(grey_cover(row, {'surprise': covers()['surprise']}))
        self.assertIsNone(grey_cover(row, covers(), ('test-tears',)))
        profiles = covers()
        profiles['tears']['thumb_media_id'] = 'test-surprise'
        self.assertIsNone(grey_cover(row, profiles))
        profiles = covers()
        profiles['tears']['cover_info']['crop_percent_list'].pop()
        self.assertIsNone(grey_cover(row, profiles))
        profiles = covers()
        profiles['tears']['cover_info']['crop_percent_list'][0]['x1'] = '-1'
        self.assertIsNone(grey_cover(row, profiles))
        self.assertEqual(grey_cover(row, covers())['thumb_media_id'], 'test-tears')
