"""Offline integration tests for live offer intake, dispatch and recovery.

Real: title pagination and raw snapshots, PDF parser and identity matching,
SQLite queues, worker claims, notice scheduling, publication selection,
MIME, channel reservations, retry and deduplication. Synthetic: PDF bytes,
article/QA and renderer output, covers, HTTP, SMTP and WeChat responses.
No production files, service processes, model or network are required.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import fitz
from hkipo.delivery import BeforeArticleDelivery, Deliverer
from hkipo.downloads import PDFDownloader
from hkipo.offer_notice import HONG_KONG, OfferNotices
from hkipo.publisher import Publisher, PublisherSettings
from hkipo.release_worker import RenderUnavailable
from hkipo.service import LocalService, ServiceSettings
from hkipo.sources import TitleSearchSource


class OfferReliabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        # Keep the simulated issue inside the rolling live-notice window.
        self.start = (datetime.now(HONG_KONG) - timedelta(days=1)).replace(
            hour=6, minute=0, second=0, microsecond=0)
        self.now = self.start + timedelta(minutes=10)
        self.mail = self.root / 'test-config.json'
        self.mail.write_text(json.dumps({
            'email': dict(user='test@example.invalid', password='fixture', smtp_port=465,
                          smtp_host='mail.invalid', recipients=['test@example.invalid']),
            'wechat': dict(appid='simulator', appsecret='fixture')}))
        self.settings = ServiceSettings(
            str(self.root), enable_writer=True, skill_paths={'offer': 'fixture'},
            offer_notice_config=str(self.mail), offer_notice_enabled_since=self.start.isoformat(),
            max_worker_groups=100, max_classification_groups=100)
        self.rows, self.pdfs = [], {}
        self.timeline = defaultdict(list)
        self.requests, self.discoveries, self.emails, self.drafts = [], [], [], []
        self.not_sent, self.uncertain, self.missing = set(), set(), set()
        self.failed_render = set()
        self.http = Mock()
        self.http.get.side_effect = self.response
        self.wx = Mock()
        self.wx.token.return_value = 'fixture'
        self.wx.cover.side_effect = lambda token, name, data: name
        self.wx.call.side_effect = self.draft
        self.ip = Mock()
        self.ip.probe.return_value = {'status': 'ok'}
        self.ip.recovery_candidates.return_value = []
        self.substitute('hkipo.sources.utcnow', side_effect=lambda: self.now.isoformat())
        self.writer = self.substitute('hkipo.writer.write_article', side_effect=self.write_article)
        self.substitute('hkipo.delivery.verify_release', side_effect=lambda release: release)
        self.substitute('hkipo.delivery.personal_qr_source', return_value='fixture-qr')
        self.substitute('hkipo.delivery.draft_metadata', return_value={})
        self.restart()
        self.assertTrue(self.service.cycle(now=self.start)['scan']['ok'])

    def substitute(self, name, **kwargs):
        replacement = patch(name, **kwargs)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def restart(self):
        self.service = LocalService(self.settings, sources=[TitleSearchSource(client=self.http)])
        self.store = self.service.store
        self.service.downloader = PDFDownloader(
            self.root / 'pdf', self.store, fetcher=lambda url: (self.pdfs[url], url))
        self.notices = OfferNotices(self.store, self.root / 'classification',
                                    self.mail, self.start, sender=self.discovery)

    def response(self, url):
        limit = int(parse_qs(urlsplit(url).query)['rowRange'][0])
        self.requests.append(limit)
        page = self.rows[:limit]
        return json.dumps(dict(recordCnt=len(self.rows), loadedRecord=len(page),
                               hasNextRow=len(page) < len(self.rows), result=json.dumps(page)))

    def add_pdf(self, code, prospectus, *, show_date=True, cover_offset=0, variant=False, preliminary=None):
        number = int(code) * 2 + int(prospectus)
        link = self.now.strftime('/listedco/listconews/sehk/%Y/%m%d/') + f'{number}_c.pdf'
        self.rows.append(dict(NEWS_ID=str(number), FILE_LINK=link, STOCK_CODE=code,
                              STOCK_NAME='Example ' + code, TITLE='全球發售',
                              DATE_TIME=self.start.strftime('%d/%m/%Y 06:05'),
                              LONG_TEXT='上市文件 - [發售以供認購]' if prospectus
                              else '公告及通告 - [正式通告]'))
        url = 'https://www1.hkexnews.hk' + link
        with fitz.open() as doc:
            page = doc.new_page()
            label = ' '.join(code) if int(code) % 2 else code
            role = 'IMPORTANT NOTICE\n342C' if prospectus else 'This announcement is not a prospectus'
            if variant:
                company = f'示例（測試）{code}股份有限公司'
                if prospectus:
                    company = '（' + company + '）'
                paragraphs = [company, '（於中國註冊成立的股份有限公司）', f'股份代號﹕{code}',
                              '全球發', '售', '香港發售股份數目', '申請時繳足', '重要提示', '第342C條']
                if not prospectus:
                    paragraphs += ['除本公告另有界定外，本公告所用詞彙與本公司刊發的招股章程相同。',
                                   '本公告僅供參考，並不構成收購、購買或認購證券的邀請或要約。']
                if preliminary:
                    paragraphs.insert(0, preliminary)
                page.insert_text((30, 30), '\n'.join(paragraphs), fontname='china-t', fontsize=9)
            else:
                page.insert_text((35, 45), f'Example {code} Limited\n(incorporated in Hong Kong)\n'
                                 f'Stock Code: {label}\nGLOBAL OFFERING\nNumber of Offer Shares\n'
                                 f'payable in full on application\n{role}')
            day = self.now + timedelta(days=cover_offset)
            weekday = '一二三四五六日'[day.weekday()]
            page.insert_text((35, 210), day.strftime('%Y 年 %m 月 %d 日') + f'（星期{weekday}）',
                             fontname='china-t')
            if show_date:
                page.insert_text((35, 260), '香港公開發售開始 . . . ' + self.now.strftime('%Y年%m月%d日'),
                                 fontname='china-t')
            self.pdfs[url] = doc.tobytes()
        return url

    def discovery(self, config, message, recipient):
        code = re.search(r'（([0-9]{5})）', str(message['Subject']))[1]
        self.timeline[code].append('notice')
        if code in self.not_sent:
            self.not_sent.remove(code)
            raise BeforeArticleDelivery('preflight')
        self.discoveries.append((code, message))
        if code in self.uncertain:
            raise TimeoutError()
        return {'smtp_accepted': True, 'message_id': message['Message-ID']}

    def write_article(self, *, event, pdf_paths, job_dir, **unused):
        code = event['stock_code']
        self.timeline[code].append('write')
        self.assertEqual(len(set(event['source_event_ids'])), 2)
        self.assertEqual(len(set(pdf_paths)), 2)
        if code in self.missing:
            return {'status': 'needs_source'}
        job_dir.mkdir(exist_ok=True)
        result = {'status': 'ready_for_delivery', 'request_id': 'fixture-' + code}
        (job_dir / 'status.json').write_text(json.dumps(result))
        (job_dir / 'fixture.json').write_text(json.dumps(event))
        return result

    def render(self, job, **unused):
        event = json.loads((job / 'fixture.json').read_text())
        code = event['stock_code']
        self.timeline[code].append('render')
        if code in self.failed_render:
            self.failed_render.remove(code)
            raise RenderUnavailable([('office', 'RuntimeError')])
        return dict(event_id=event['event_id'], request_id='fixture-' + code,
                    kind='offer', article={'title': code, 'blocks': [
                        {'role': 'hook', 'text': code + ' 的看点在哪里？'},
                        {'role': 'heading', 'text': '一、基本情况'}]},
                    text=code, html='<p>' + code + '</p>',
                    files={'article.docx': code.encode()})

    def email(self, config, message, recipient):
        code = str(message['Subject'])
        self.timeline[code].append('email')
        self.emails.append((code, next(message.iter_attachments()).get_payload(decode=True)))
        return {'smtp_accepted': True, 'message_id': message['Message-ID']}

    def draft(self, path, params, payload):
        self.assertEqual(path, '/cgi-bin/draft/add')
        article, = payload['articles']
        code = article['title']
        self.assertEqual(article['digest'], code + ' 的看点在哪里？')
        self.timeline[code].append('draft')
        self.drafts.append((code, article['thumb_media_id']))
        return {'media_id': 'simulated-' + code}

    def publisher(self, count):
        alternates = []
        for n in range(1, count):
            path = self.root / f'cover-{n}.png'
            path.write_bytes(path.name.encode())
            alternates.append(str(path))
        settings = PublisherSettings(
            str(self.root / 'publisher'), self.store.dbpath, str(self.root / 'research'),
            str(self.mail), production_accepted=True, enable_deliveries=True, max_jobs=10,
            thumb_media_id='first', offer_cover_paths=alternates)
        sender = Deliverer(self.store, config_path=self.mail, smtp_sender=self.email,
                           wechat_client=self.wx)
        return Publisher(settings, preparer=self.render, deliverer=sender, ip_watch=self.ip)

    def run_pipeline(self):
        return self.service.cycle(now=self.now, classify=True, work=True,
                                  on_offer=lambda: self.notices.cycle(self.now))

    def test_hundred_pairs_from_paginated_titles_to_distinct_deliveries(self):
        codes = [str(80000 + i) for i in range(100)]
        for prospectus in (False, True):
            for code in codes:
                self.add_pdf(code, prospectus, variant=int(code) % 4 == 0)
        self.assertEqual(len(set(self.pdfs.values())), 200)
        result = self.run_pipeline()
        self.assertEqual(self.requests[-2:], [100, 200])
        self.assertEqual(result['scan']['sources'][0]['new_events'], 200)
        self.assertEqual(Counter(d['decision'] for d in result['classification']['decisions']),
                         {'confirmed': 100})
        self.assertEqual(Counter(r['status'] for r in result['work']['results']),
                         {'ready_for_delivery': 100})
        self.assertEqual(Counter(code for code, _ in self.discoveries), Counter(codes))
        self.assertEqual(self.writer.call_count, 100)
        pub = self.publisher(100)
        for batch in range(10):
            if batch == 5:
                self.restart()
                pub = self.publisher(100)
            self.assertEqual([r['status'] for r in pub.cycle()['results']], ['delivered'] * 10)
        self.now += timedelta(minutes=1)
        replay = self.run_pipeline()
        self.assertEqual(replay['scan']['sources'][0]['new_events'], 0)
        self.assertFalse(replay['classification']['decisions'])
        self.assertFalse(replay['work']['results'])
        self.assertFalse(self.notices.cycle(self.now)['results'])
        self.assertFalse(pub.cycle()['results'])
        for code in codes:
            self.assertEqual(self.timeline[code], ['notice', 'write', 'render', 'email', 'draft'])
        self.assertCountEqual(self.emails, [(code, code.encode()) for code in codes])
        self.assertCountEqual([c for c, cover in self.drafts], codes)
        self.assertEqual(self.drafts[0][1], 'first')
        self.assertEqual(len({cover for c, cover in self.drafts}), 100)
        with self.store.connect() as db:
            receipts = db.execute('SELECT channel, status, COUNT(*) FROM deliveries GROUP BY 1,2')
            self.assertCountEqual([tuple(r) for r in receipts], [
                ('offer_opening_email', 'confirmed', 100), ('email', 'confirmed', 100),
                ('wechat_draft', 'confirmed', 100)])

    def test_notice_attempt_precedes_writing_even_across_restart_and_failures(self):
        for code in ('81001', '81002', '81003'):
            self.add_pdf(code, False, show_date=False)
        self.run_pipeline()
        self.writer.assert_not_called()
        self.assertFalse(self.discoveries)
        self.now += timedelta(minutes=1)
        for code in ('81001', '81002', '81003'):
            self.add_pdf(code, True, show_date=False)
        self.not_sent.add('81001')
        self.uncertain.add('81002')
        self.missing.add('81003')
        self.service.cycle(now=self.now, classify=True)
        self.restart()
        self.assertFalse(self.service.work_cycle()['results'])
        self.writer.assert_not_called()
        notice = self.notices.cycle(self.now)
        self.assertIn('offer_timetable_not_verified', notice['attention'])
        self.assertIn('offer_email_outcome_unconfirmed', notice['attention'])
        self.assertCountEqual([x['status'] for x in notice['results']],
                              ['retryable', 'needs_reconciliation', 'confirmed'])
        statuses = [r['status'] for r in self.service.work_cycle()['results']]
        self.assertCountEqual(statuses, ['ready_for_delivery'] * 2 + ['awaiting_source'])
        self.restart()
        self.assertFalse(self.notices.cycle(self.now + timedelta(seconds=59))['results'])
        self.notices.cycle(self.now + timedelta(seconds=60))
        self.assertFalse(self.notices.cycle(self.now + timedelta(minutes=6))['results'])
        self.assertCountEqual([c for c, msg in self.discoveries], ['81001', '81002', '81003'])
        for code, msg in self.discoveries:
            self.assertIn('招股日期待核验', msg.get_content())
            self.assertEqual(self.timeline[code][:2], ['notice', 'write'])
        self.assertEqual(self.timeline['81001'].count('notice'), 2)
        self.assertEqual(self.timeline['81002'].count('notice'), 1)

    def test_alternate_formal_notice_and_bilingual_name_not_confused_with_hearing(self):
        for n, preliminary in enumerate((None, '聆 訊 後 資 料 集', 'PHIP', '申請版本', '通過聆訊')):
            code = str(82010+n)
            self.add_pdf(code, False, variant=True)
            self.add_pdf(code, True, variant=True, preliminary=preliminary)
        result = self.run_pipeline()
        self.assertEqual([code for code, msg in self.discoveries], ['82010'])
        self.assertEqual(self.timeline['82010'], ['notice','write'])
        notice = self.discoveries[0][1].get_content().replace('\r\n','\n')
        self.assertIn('示例(測試)82010股份有限公司', notice)
        self.assertIn('正式发售公告\nhttps://', notice)
        self.assertIn('招股书\nhttps://', notice)
        waiting = result['classification']['offer_attention']
        self.assertEqual(len(waiting), 4)
        for item in waiting:
            self.assertTrue(any(e.startswith('excluded_cover_type:') for e in item['details']))
        self.assertEqual(self.writer.call_count, 1)
        self.restart()
        self.now += timedelta(minutes=1)
        self.assertEqual(self.service.classify_cycle(self.now)['offer_attention'], waiting)
        self.assertFalse(self.notices.cycle(self.now)['results'])

    def test_compare_official_pairs_to_receipts_even_if_the_parser_or_mailer_stalls(self):
        for code in ('82030','82031'):
            self.add_pdf(code,False)
            self.add_pdf(code,True,cover_offset=int(code=='82031'))
        self.add_pdf('82032',False)
        self.service.cycle(now=self.now, classify=True)
        def coverage(after):
            with self.store.connect() as db:
                return {r['stock_code']:(r['status'],r['overdue']) for r in
                        self.service._offer_coverage(db,self.now+timedelta(minutes=after))}
        self.assertEqual(coverage(4),{'82030':('notice_unconfirmed',False),
                                      '82031':('classification_unconfirmed',False)})
        self.assertTrue(all(overdue for state,overdue in coverage(5).values()))
        self.notices.cycle(self.now)
        self.assertEqual(coverage(5),{'82030':('confirmed',False),
                                      '82031':('classification_unconfirmed',True)})
        self.assertEqual(len(self.discoveries),1)

    def test_missing_classification_file_rebuilt_without_replaying_delivery(self):
        for prospectus in (False,True):
            self.add_pdf('82035',prospectus)
        self.run_pipeline()
        path, = (self.root/'classification').glob('*.json')
        path.unlink()
        self.restart()
        self.now+=timedelta(minutes=1)
        result=self.run_pipeline()
        self.assertTrue(path.is_file())
        self.assertEqual(result['classification']['decisions'][0]['decision'],'confirmed')
        self.assertEqual(self.timeline['82035'],['notice','write'])

    def test_morning_unresolved_pair_rechecks_in_quarter_hour_and_recovers(self):
        self.add_pdf('82020', False)
        self.add_pdf('82020', True, cover_offset=1)
        for interval in (5, 15, 15, 15):
            result = self.run_pipeline()
            pending, = result['classification']['offer_attention']
            self.assertEqual(datetime.fromisoformat(pending['retry_at']), self.now+timedelta(minutes=interval))
            self.assertFalse(self.discoveries)
            self.now += timedelta(minutes=interval)
        self.rows.pop()
        self.add_pdf('82020', True)
        self.run_pipeline()
        self.assertEqual(self.timeline['82020'], ['notice','write'])

    def test_bad_cover_and_invalid_download_back_off_then_recover_same_urls(self):
        for code in ('82001', '82002'):
            self.add_pdf(code, False)
        bad = self.add_pdf('82001', True, cover_offset=1)
        flaky = self.add_pdf('82002', True)
        original = self.pdfs[flaky]
        self.pdfs[flaky] = b'<html>temporary failure</html>'
        result = self.service.cycle(now=self.now, classify=True)
        self.assertEqual([x['stock_code'] for x in result['classification']['offer_attention']], ['82001'])
        self.assertEqual(len(result['classification']['download_failures']), 1)
        self.assertFalse(result['health']['ok'])
        self.rows.pop(2)
        self.assertEqual(self.add_pdf('82001', True), bad)
        self.pdfs[flaky] = original
        self.restart()
        self.assertFalse(self.service.classify_cycle(self.now + timedelta(seconds=299))['decisions'])
        self.now += timedelta(minutes=5)
        result = self.run_pipeline()
        self.assertTrue(result['health']['ok'], result['classification'])
        self.assertCountEqual([c for c, _ in self.discoveries], ['82001', '82002'])
        self.assertEqual(self.writer.call_count, 2)

    def test_rotated_title_window_and_replaced_pdf_require_new_proof_before_writing(self):
        code='82003'
        self.add_pdf(code,False)
        self.run_pipeline()
        self.rows.clear()
        self.now+=timedelta(minutes=2)
        url=self.add_pdf(code,True)
        self.missing.add(code)
        self.assertEqual(self.run_pipeline()['work']['results'][0]['status'],'awaiting_source')
        self.missing.clear()
        self.rows.clear()
        self.assertEqual(self.add_pdf(code,True,cover_offset=1),url)
        with self.store.connect() as db:
            db.execute('UPDATE jobs SET retry_after=NULL')
        self.assertEqual(self.service.work_cycle()['results'][0]['reason'],'classified_pdf_changed')
        self.restart()
        self.now+=timedelta(minutes=2)
        self.assertFalse(self.run_pipeline()['health']['ok'])
        self.assertEqual(self.writer.call_count,1)
        self.rows.clear()
        self.assertEqual(self.add_pdf(code,True),url)
        self.now+=timedelta(minutes=6)
        self.assertTrue(self.run_pipeline()['health']['ok'])
        self.assertEqual(self.writer.call_count,2)
        self.assertEqual(len(self.discoveries),1)

    def test_renderer_and_draft_preflight_retry_preserve_confirmed_article_mail(self):
        for code in ('83001', '83002'):
            self.add_pdf(code, False)
            self.add_pdf(code, True)
        self.run_pipeline()
        self.failed_render.add('83001')
        self.wx.token.side_effect = [TimeoutError(), 'second', 'third']
        pub = self.publisher(2)
        self.assertCountEqual([r['reason'] for r in pub.cycle()['results']],
                              ['word_render_unavailable', 'delivery_preflight_retry'])
        self.assertEqual(self.emails, [('83002', b'83002')])
        self.assertFalse(self.drafts)
        self.restart()
        pub = self.publisher(2)
        self.assertFalse(pub.cycle()['results'])
        with self.store.connect() as db:
            db.execute("UPDATE publication_runs SET retry_at=0 WHERE status='deferred'")
        self.assertEqual([r['status'] for r in pub.cycle()['results']], ['delivered', 'delivered'])
        self.assertCountEqual([c for c, _ in self.emails], ['83001', '83002'])
        self.assertCountEqual([c for c, _ in self.drafts], ['83001', '83002'])
        self.assertEqual(len({cover for c, cover in self.drafts}), 2)
        self.assertEqual(self.writer.call_count, 2)
