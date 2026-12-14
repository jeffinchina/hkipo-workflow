"""Synthetic phrases only. No stored mail or issuer lookup is required."""
import unittest

from hkipo.mobile_names import company_name_changes, correct_company_names


class MobileNameTests(unittest.TestCase):
    def test_name_in_title_and_next_to_chinese_words(self):
        self.assertEqual(correct_company_names('宝济元和'), '保济元和')
        self.assertEqual(correct_company_names('再看宝济元和的公告和另一只新股'),
                         '再看保济元和的公告和另一只新股')

    def test_prose_numbers_script_and_image_positions_are_preserved(self):
        source = '  宝济元和涨了1.25%，我仍观望。\r\n\r\n寶濟元和(TCM)有限公司\t\n宝济元和？'
        expected = '  保济元和涨了1.25%，我仍观望。\r\n\r\n保濟元和(TCM)有限公司\t\n保济元和？'
        self.assertEqual(correct_company_names(source), expected)
        self.assertEqual(len(source), len(expected))
        self.assertEqual(company_name_changes(source), [
            {'from': '宝济元和', 'to': '保济元和', 'count': 2, 'stock_code': '07682'},
            {'from': '寶濟元和', 'to': '保濟元和', 'count': 1, 'stock_code': '07682'}])
        self.assertEqual(correct_company_names(expected), expected)
        self.assertEqual(company_name_changes(expected), [])

    def test_no_single_character_fuzzy_or_unrelated_changes(self):
        for source in ('', '宝济、元和、保济元和、保濟元和、宝济元合、宝济远和、宝济生物',
                       '保济丸和另一家公司，宝济元和食品股份有限公司', '原文：宝济元和', '写成了宝济元和',
                       '保济元和还是宝济元和？', '宝济元和与保济元和', '不是宝济元和，而是保济元和',
                       '“宝济元和今天”是直接引用', '宝济元和是笔误', '宝济元和 → 保济元和',
                       'https://example.test/宝济元和/1', 'www.example.test/?s=宝济元和',
                       '用户 @宝济元和 和 `宝济元和`', '宝济元和（02437）', '02437 宝济元和'):
            with self.subTest(source=source):
                self.assertEqual(correct_company_names(source), source)
                self.assertEqual(company_name_changes(source), [])

    def test_mixed_context_counts_only_actual_corrections(self):
        source = '「宝济元和」；07682 宝济元和（7682.HK）；链接 https://example.test/宝济元和，宝济元和上市'
        self.assertEqual(correct_company_names(source),
                         '「宝济元和」；07682 保济元和（7682.HK）；链接 https://example.test/宝济元和，保济元和上市')
        self.assertEqual(company_name_changes(source), [
            {'from': '宝济元和', 'to': '保济元和', 'count': 2, 'stock_code': '07682'}])
