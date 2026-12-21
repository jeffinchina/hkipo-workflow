"""Synthetic, network-free tests for official peer source collection."""
from datetime import date, datetime
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs

import fitz
from hkipo import peer_sources as peer
from hkipo.quota import QuotaDeferred


def _pdf(*lines):
    with fitz.open() as doc:
        page = doc.new_page(width=880, height=750)
        for i, line in enumerate(lines):
            page.insert_text((20, 40 + 30 * i), line, fontsize=10, fontname='china-s')
        return doc.tobytes(no_new_id=True)


def _data(payload):
    return json.dumps(payload, ensure_ascii=False).encode()


class PeerSourcesTests(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'issuer.pdf'
        self.proof = '我們向食品加工企業供應冷藏設備'
        self.path.write_bytes(_pdf(*[self.proof] * 7))
        self.plan = {'issuer_quote': self.proof, 'peers': [
            {'code': '002123', 'name': '测试冷机', 'product': '冷藏设备'}]}
        self.code = '002123'
        self.name = '测试冷机'
        self.quote_code = self.code
        self.quote_day = '2024-10-14'
        self.fx_day = self.quote_day
        self.fx_units = ['HKD/CNY']
        self.fx_rate = '0.9100'
        self.annual = '2023年年度报告摘要'
        self.annual_day = '2024-03-10'
        self.capital = '以当前公司总股本1,200,000,000股为基础'
        self.cap_title = '回购报告书'
        self.cap_day = '2024-10-12'
        self.pdf_code = self.code
        self.invalid_attachment = None
        self.transport = peer._fetch
        self.http = patch.object(peer, '_fetch', side_effect=self.fetch).start()
        self.editor = patch.object(peer.writer, 'run_codex', return_value=self.plan).start()
        self.addCleanup(patch.stopall)

    def catalog_row(self, title, day, number):
        ts = int(datetime.fromisoformat(day).replace(tzinfo=peer.HK).timestamp() * 1000)
        return dict(secCode=self.code, secName=self.name, orgId='fixture', announcementTime=ts,
                    announcementTitle=title, announcementId=str(number),
                    adjunctUrl=self.invalid_attachment or f'finalpage/{day}/{number}.PDF')

    def fetch(self, url, body):
        if url == peer.DIRECTORY:
            return _data({'stockList': [dict(code=self.code, category='A股', orgId='fixture', zwjc=self.name)]})
        if url.startswith(peer.SHENZHEN):
            return _data({'code': '0', 'data': {'code': self.quote_code, 'name': self.name,
                          'picupdata': [[self.quote_day, 21, 22, 20, 24, 1, 1, 400, 888],
                                        ['2024-10-15', 30, 32, 28, 34, 2, 2, 400, 888]]}})
        if url.startswith(peer.SHANGHAI):
            return _data({'code': self.quote_code, 'kline': [[20241014, 21, 24, 20, 23, 400, 888]]})
        if url.startswith(peer.CFETS):
            return _data(dict(head={'rep_code': '200'}, data=dict(searchlist=self.fx_units,
                              startDate=self.fx_day, endDate=self.fx_day),
                              records=[dict(date=self.fx_day, values=[self.fx_rate])]))
        if url == peer.DISCLOSURES:
            form = parse_qs(body.decode())
            self.assertEqual(form['stock'], [self.code + ',fixture'])
            if form.get('category'):
                rows = [self.catalog_row('2024年半年度报告摘要', '2024-08-01', 1000001),
                        self.catalog_row(self.annual, self.annual_day, 1000002)]
            else:
                rows = [self.catalog_row(self.cap_title, self.cap_day, 1000003)]
            return _data(dict(totalAnnouncement=len(rows), announcements=rows))
        if url.startswith(peer.PDF_ROOT):
            header = '证券代码：' + self.pdf_code + ' 证券简称：' + self.name
            if url.endswith('1000003.PDF'):
                if '月报表' in self.cap_title:
                    return _pdf(*self.capital)
                return _pdf(header, self.capital)
            return _pdf(header, '2024年半年度报告摘要' if url.endswith('1000001.PDF') else self.annual,
                        '主营业务为冷藏设备，营业收入，归属于上市公司股东的净利润')
        raise AssertionError('Unexpected network destination')

    def run_collection(self):
        return peer.collect_peer_sources(self.root, self.path, '2024-10-14T22:00:00+00:00',
                                         model='test', settings_path='settings')

    def test_shenzhen_cuts_off_same_day_and_freezes_only_verified_files(self):
        paths = self.run_collection()
        self.assertEqual(len(paths), 4)
        self.assertEqual(self.editor.call_args.kwargs['settings_path'], 'settings')
        with fitz.open(paths[-1]) as pdf:
            text = pdf[0].get_text()
            self.assertIn('2024-10-14 | A-share close CNY 22', text)
            self.assertIn('HKD 1 = CNY 0.9100', text)
            self.assertNotIn('2024-10-15', text)
        calls = self.http.call_count
        self.assertEqual(self.run_collection(), paths)
        self.assertEqual(self.http.call_count, calls)
        self.assertEqual(self.editor.call_count, 1)
        Path(paths[0]).write_bytes(b'bad')
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_cache_hash'):
            self.run_collection()

    def test_shanghai_uses_its_own_close_column(self):
        self.quote_code = self.code = self.pdf_code = self.plan['peers'][0]['code'] = '600123'
        with fitz.open(self.run_collection()[-1]) as doc:
            self.assertIn('Shanghai Stock Exchange | 600123 | 2024-10-14 | A-share close CNY 23',
                          doc[0].get_text())

    def test_fallback_candidate_and_official_name_match(self):
        self.plan['peers'].insert(0, dict(self.plan['peers'][0], name='另一家公司'))
        self.assertEqual(len(self.run_collection()), 4)

    def test_does_not_compare_issuer_to_itself(self):
        self.path.write_bytes(_pdf('A股代码：' + self.code, *[self.proof] * 7))
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_no_candidate'):
            self.run_collection()

    def test_cache_cannot_move_between_offers(self):
        source = Path(self.run_collection()[0]).parent / 'verified.json'
        metadata = json.loads(source.read_text())
        metadata['as_of'] = '2024-11-12'
        source.write_text(json.dumps(metadata))
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_cache_identity'):
            self.run_collection()

    def test_no_issuer_evidence_no_lookups(self):
        self.plan['issuer_quote'] = '不存在的文字构不成发行人证据'
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_unverified_issuer'):
            self.run_collection()
        self.http.assert_not_called()

    def test_arbitrary_code_never_becomes_url(self):
        self.plan['peers'][0]['code'] = '../../example.invalid'
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_code'):
            self.run_collection()
        self.assertEqual(self.http.call_count, 1)

    def test_wrong_code_in_quote_or_report_rejected(self):
        for field, reason in [('quote_code', 'peer_quote_code'), ('pdf_code', 'peer_pdf_identity')]:
            setattr(self, field, '002124')
            with self.assertRaisesRegex(peer.PeerSourceError, reason):
                self.run_collection()
            setattr(self, field, self.code)

    def test_no_wrong_currency_or_stale_input(self):
        for field, value in [('quote_day', '2024-09-15'), ('fx_day', '2024-10-10'),
                             ('fx_units', ['CNY/HKD']), ('fx_rate', '-0.91'),
                             ('cap_day', '2024-10-16'), ('invalid_attachment', 'https://example.invalid/a.pdf')]:
            old = getattr(self, field)
            setattr(self, field, value)
            with self.subTest(field=field), self.assertRaises(peer.PeerSourceError):
                self.run_collection()
            setattr(self, field, old)
        self.assertFalse(any(self.root.rglob('verified.json')))

    def test_peer_business_must_be_reported(self):
        self.plan['peers'][0]['product'] = '代工厂'
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_product_not_in_report'):
            self.run_collection()

    def test_a_plus_h_requires_both_classes_and_matching_mainland_code(self):
        self.cap_title = '股份发行人的证券变动月报表'
        self.capital = ['FF301 截至月份：2024年9月30日', 'II.已發行股份及/或庫存股份變動',
                        '普通股股份類別H已發行股份總數上月底結存1000000本月底結存1000000',
                        '普通股股份類別A於香港聯交所上市(註1)否證券代號(如上市)002124',
                        '已發行股份總數上月底結存2340000本月底結存2340000', 'III.']
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_monthly_identity'):
            self.run_collection()
        self.capital[3] = self.capital[3].replace('002124', self.code)
        self.assertEqual(len(self.run_collection()), 4)

    def test_no_guess_from_cash_dividend_capital_or_potential_changes(self):
        self.capital = '总股本预计变成120000000股，参与分派股份数为100000000股'
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_capital_missing'):
            self.run_collection()
        self.cap_title = '股份变动公告'
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_capital_change'):
            self.run_collection()

    def test_disclosure_current_total_ignores_later_offering_assumptions(self):
        self.cap_title = '测试冷机股份有限公司关于向特定对象发行股票摊薄即期回报的公告'
        self.capital = ('不考虑其他因素。截至本公告披露日，公司总股本为208,096,068股，'
                        '假设本次发行完成后，公司总股本将达到270,524,888股。')
        self.assertEqual(peer._current_shares(peer.normalize_quote(self.capital)), 208096068)
        self.assertEqual(len(self.run_collection()), 4)

    def test_explicit_exact_total_in_ten_thousand_shares(self):
        self.cap_title = '测试冷机股份有限公司关于补选董事及选举董事长的公告'
        self.capital = ('已完成交接。截至本公告披露之日，某女士直接持有公司股份4,914.54万股，'
                        '占公司当前总股本20,553.0420万股的23.91%。')
        self.assertEqual(peer._current_shares(peer.normalize_quote(self.capital)), 205530420)
        self.assertEqual(len(self.run_collection()), 4)

    def test_rounded_approximate_and_future_capital_do_not_pass(self):
        for tail in ('约20,553.0420万股', '20,553.04万股', '20,553.04201万股',
                     '将达到20,553.0420万股', '20,55.0420万股'):
            with self.subTest(tail=tail), self.assertRaisesRegex(peer.PeerSourceError, 'peer_capital_missing'):
                self.capital = '已完成交接。截至本公告披露日，某人持有公司股份100万股，占公司当前总股本' + tail + '的1%。'
                self.run_collection()
        for text in ('截至本公告披露日，公司总股本预计为260,000,000股',
                     '假设截至本公告披露日，公司总股本为260,000,000股',
                     '截至本公告披露日，公司总股本为约200,000,000股',
                     '截至本公告披露日，公司总股本为2,00,000,000股'):
            with self.subTest(text=text), self.assertRaisesRegex(peer.PeerSourceError, 'peer_capital_missing'):
                self.capital = text
                self.run_collection()

    def test_corporate_suffix_does_not_exhaust_capital_document_budget(self):
        def filings(url, body):
            if url == peer.DISCLOSURES and not parse_qs(body.decode()).get('category'):
                rows = [self.catalog_row('测试冷机股份有限公司董事会会议公告', self.cap_day, 1100000 + i)
                        for i in range(7)]
                rows.append(self.catalog_row('关于回购股份的公告', self.cap_day, 1000003))
                return _data(dict(totalAnnouncement=len(rows), announcements=rows))
            return self.fetch(url, body)
        self.http.side_effect = filings
        self.assertEqual(len(self.run_collection()), 4)
        self.assertEqual(sum(c.args[0].startswith(peer.PDF_ROOT) for c in self.http.call_args_list), 3)

    def test_share_changes_are_checked_before_ordinary_candidate_filter(self):
        for title in ('向特定对象发行结果', '股权激励行权', '回购注销限制性股票实施公告',
                      '完成注销', '完成股份註銷', '股份註銷完成', '配售完成', '完成新股配售',
                      '合併股份', '轉股結果', '新增股份上市', '翌日披露報表'):
            with self.subTest(title=title):
                self.assertTrue(peer._capital_event(title))
        for title in ('回购A股进展', '已回购尚未注销', '股份購回但尚未註銷', '已增持股份'):
            self.assertFalse(peer._capital_event(title))
        def filings(url, body):
            if url == peer.DISCLOSURES and not parse_qs(body.decode()).get('category'):
                rows = [self.catalog_row('关于回购股份的公告', self.cap_day, 1000003),
                        self.catalog_row('向特定对象发行结果', self.cap_day, 1000004)]
                return _data(dict(totalAnnouncement=2, announcements=rows))
            return self.fetch(url, body)
        self.http.side_effect = filings
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_capital_change'):
            self.run_collection()

    def hk_fixture(self):
        self.cap_title = 'H股公告-翌日披露报表'
        self.cap_day = '2024-09-28'
        self.lookup = b'callback({"stockInfo":[{"code":"02123","stockId":101}]});\r\n'
        self.monthly_link = '/listedco/listconews/sehk/2024/1004/2024100400105_c.pdf'
        self.hk_rows = [dict(NEWS_ID='12345678', STOCK_CODE='02123', STOCK_NAME=self.name,
                             TITLE='截至2024年9月30日止月份之股份發行人的證券變動月報表',
                             DATE_TIME='04/10/2024 14:30', FILE_LINK=self.monthly_link)]
        self.monthly = ['FF301 截至月份：2024年9月30日', 'II.已發行股份及/或庫存股份變動',
                        '普通股股份類別H於香港聯交所上市(註1)是證券代號(如上市)02123',
                        '已發行股份總數上月底結存1000000本月底結存1000000',
                        '普通股股份類別A於香港聯交所上市(註1)否證券代號(如上市)002123',
                        '已發行股份總數上月底結存2340000本月底結存2340000', 'III.']
        self.more = False

        def fetch(url, body):
            if url.startswith(peer.PDF_ROOT) and url.endswith(('1000001.PDF', '1000002.PDF')):
                return _pdf('证券代码：002123 证券简称：测试冷机',
                            '2024年半年度报告摘要' if url.endswith('1000001.PDF') else self.annual,
                            'H股 香港联交所 测试冷机 2123 不适用',
                            '主营业务为冷藏设备，营业收入，归属于上市公司股东的净利润')
            if url.startswith(peer.HKEX + '/search/prefix.do?'):
                self.assertIn('name=02123', url)
                return self.lookup
            if url.startswith(peer.HKEX + '/search/titleSearchServlet.do?'):
                self.assertIn('stockId=101', url)
                self.assertIn('toDate=20241014', url)
                return _data(dict(result=self.hk_rows, loadedRecord=len(self.hk_rows),
                                  recordCnt=len(self.hk_rows) + int(self.more), hasNextRow=self.more))
            if url == peer.HKEX + self.monthly_link:
                return _pdf(*self.monthly)
            return self.fetch(url, body)
        self.http.side_effect = fetch

    def test_direct_hk_monthly_verifies_both_listings_and_freezes_pdf(self):
        self.hk_fixture()
        paths = self.run_collection()
        self.assertEqual(len(paths), 4)
        folder = Path(paths[2]).parent
        self.assertEqual(Path(paths[2]).suffix, '.pdf')
        receipt = json.loads((folder / 'verified.json').read_text())
        self.assertEqual(receipt['sources'][Path(paths[2]).name]['url'], peer.HKEX + self.monthly_link)
        self.assertEqual(paths, self.run_collection())
        self.assertEqual(self.editor.call_count, 1)

    def test_hk_monthly_rejects_incomplete_history_stale_wrong_and_ambiguous_pdfs(self):
        for case in ('callback', 'issuer', 'redirect', 'duplicate', 'truncated', 'wrong_month',
                     'wrong_a', 'wrong_h', 'recent_mainland', 'recent_hk'):
            self.hk_fixture()
            if case == 'callback':
                self.lookup += b'not_json()'
            if case == 'issuer':
                self.hk_rows[0]['STOCK_CODE'] = '09999'
            if case == 'redirect':
                self.hk_rows[0]['FILE_LINK'] = 'https://fake.hkexnews.hk' + self.monthly_link
            if case == 'duplicate':
                self.hk_rows.append(dict(self.hk_rows[0], NEWS_ID='99'))
            if case == 'truncated':
                self.more = True
            if case == 'wrong_month':
                self.monthly[0] = 'FF301 截至月份：2024年9月29日'
            if case == 'wrong_a':
                self.monthly[4] = self.monthly[4].replace('002123', '002124')
            if case == 'wrong_h':
                self.monthly[2] = self.monthly[2].replace('02123', '02124')
            if case == 'recent_mainland':
                self.cap_day = '2024-10-08'
            if case == 'recent_hk':
                self.hk_rows.append(dict(self.hk_rows[0], NEWS_ID='99', TITLE='翌日披露報表',
                                         DATE_TIME='03/10/2024 09:00'))
            with self.subTest(case=case), self.assertRaises(peer.PeerSourceError):
                self.run_collection()
            self.assertFalse(any(self.root.rglob('verified.json')))

    def test_identical_fixing_reuses_response_in_same_run_only(self):
        archive = peer._Archive(self.root)
        first = archive.get(peer.CFETS)
        self.assertEqual(archive.get(peer.CFETS), first)
        self.assertEqual(self.http.call_count, 1)
        peer._Archive(self.root).get(peer.CFETS)
        self.assertEqual(self.http.call_count, 2)

    def test_dual_listing_history_covers_changes_on_later_catalog_pages(self):
        self.hk_fixture()
        normal = self.http.side_effect

        def filings(url, body):
            if url == peer.DISCLOSURES and not parse_qs(body.decode()).get('category'):
                page = int(parse_qs(body.decode())['pageNum'][0])
                rows = ([self.catalog_row('例行公告', '2024-10-12', 1100000 + i) for i in range(30)]
                        if page == 1 else [self.catalog_row('股份注销完成', '2024-10-02', 1200000)])
                return _data(dict(totalAnnouncement=31, announcements=rows))
            return normal(url, body)
        self.http.side_effect = filings
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_recent_capital_event'):
            self.run_collection()

    def test_untrusted_transport_error_redacted_and_quota_preserved(self):
        self.http.side_effect = RuntimeError('private material')
        with self.assertRaisesRegex(peer.PeerSourceError, '^peer_collection_unavailable$'):
            self.run_collection()
        self.path.write_bytes(_pdf('下一次独立发行', *[self.proof] * 7))
        self.editor.side_effect = QuotaDeferred({})
        with self.assertRaises(QuotaDeferred):
            self.run_collection()

    def test_empty_or_malformed_first_selection_uses_alternate_slot(self):
        for idx, first in enumerate([{}, json.JSONDecodeError('private', '', 0),
                                     {'issuer_quote': self.proof, 'peers': []},
                                     {'issuer_quote': self.proof, 'peers': [{'invalid': 'ignored'}]}]):
            self.path.write_bytes(_pdf('版本' + str(idx), *[self.proof] * 7))
            self.editor.side_effect = [first, self.plan]
            self.assertEqual(len(self.run_collection()), 4)
            self.assertEqual(self.editor.call_args.args[3], 'peer-alternative')

    def test_two_unusable_peers_trigger_only_one_more_selection(self):
        first = {'issuer_quote': self.proof, 'peers': [
            dict(self.plan['peers'][0], code='002124'),
            dict(self.plan['peers'][0], code='600125')]}
        self.editor.side_effect = [first, self.plan]
        self.assertEqual(len(self.run_collection()), 4)
        self.assertEqual(self.editor.call_count, 2)
        self.assertIn('002124,600125', self.editor.call_args.args[0])

    def test_http_rechecks_do_not_create_an_unbounded_sequence_of_model_calls(self):
        self.quote_code = '002999'
        for _ in range(4):
            with self.assertRaisesRegex(peer.PeerSourceError, 'peer_quote_code'):
                self.run_collection()
        self.assertEqual(self.editor.call_count, 2)
        self.quote_code = self.code
        self.assertEqual(len(self.run_collection()), 4)
        self.assertEqual(self.editor.call_count, 2)

    def test_bad_receipt_missing_file_and_corrupt_file_are_isolated_then_rebuilt(self):
        for case in ('receipt', 'missing', 'corrupt', 'raw'):
            items = self.run_collection()
            folder = Path(items[0]).parent
            receipt = folder / 'verified.json'
            if case == 'receipt':
                receipt.write_text('{')
            elif case == 'missing':
                Path(items[0]).unlink()
            elif case == 'raw':
                raw = next(s for s in json.loads(receipt.read_text())['sources'] if s.endswith('.json'))
                (folder / raw).write_text('{}')
            else:
                Path(items[-1]).write_bytes(b'corrupted')
            count = self.http.call_count
            with self.subTest(case=case), self.assertRaises(peer.PeerSourceError):
                self.run_collection()
            self.assertEqual(count, self.http.call_count)
            self.assertFalse(receipt.exists())
            self.assertFalse(any(Path(item).exists() for item in items))
            self.assertEqual(len(self.run_collection()), 4)
        self.assertEqual(len(list(folder.glob('quarantine-*/verified.json'))), 4)
        self.assertEqual(self.editor.call_count, 1)

    def test_candidate_specific_exceptions_try_the_next_peer(self):
        other = dict(self.plan['peers'][0], code='002124')
        self.plan['peers'].insert(0, other)
        def bad_first(url, body):
            if url == peer.DIRECTORY:
                listing = json.loads(self.fetch(url, body))
                listing['stockList'].append(dict(listing['stockList'][0], code='002124'))
                return _data(listing)
            if 'code=002124' in url:
                raise self.candidate_error
            return self.fetch(url, body)
        self.http.side_effect = bad_first
        for idx, exc in enumerate([HTTPError('example.invalid', 503, 'private', {}, None),
                                   TimeoutError('private'), KeyError('private')]):
            self.path.write_bytes(_pdf('版本' + str(idx), *[self.proof] * 7))
            self.candidate_error = exc
            paths = self.run_collection()
            manifest = (Path(paths[0]).parent / 'verified.json').read_text()
            self.assertEqual(json.loads(manifest)['code'], self.code)
            self.assertNotIn('private', manifest)
        self.assertEqual(self.editor.call_count, 3)
        self.path.write_bytes(_pdf('新版本', *[self.proof] * 7))
        self.candidate_error = QuotaDeferred({})
        with self.assertRaises(QuotaDeferred):
            self.run_collection()

    def test_declines_unapproved_hosts_before_connection(self):
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_unapproved_origin'):
            self.transport('https://www.szse.cn.example.invalid/')
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_redirect'):
            peer._NoRedirect().redirect_request(None, None, 302, '', {}, 'https://example.invalid')
        with self.assertRaisesRegex(peer.PeerSourceError, 'peer_future_offer'):
            peer.collect_peer_sources(self.root, self.path, date.max)
        self.editor.assert_not_called()
