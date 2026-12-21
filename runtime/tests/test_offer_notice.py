from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

import fitz
from hkipo.delivery import BeforeArticleDelivery, sha
from hkipo.models import DocumentEvent
from hkipo.offer_notice import OfferNotices, opening_dates, official_timetable
from hkipo.store import StateStore


class OfferNoticeTests(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.store=StateStore(self.root/'state.db')
        self.activation=datetime(2026,11,27,0,0,tzinfo=timezone.utc)
        self.now=self.activation+timedelta(hours=1)
        self.config=self.root/'mail.json'
        self.config.write_text(json.dumps({'email': dict(smtp_host='mail.example.test',smtp_port=465,
                                                        user='owner@example.test',password='fixture')}))
        self.recipient=patch('hkipo.offer_notice.DEFAULT_RECIPIENT','test@example.test');self.recipient.start()
        self.addCleanup(self.recipient.stop)
        self.sender=Mock(side_effect=lambda cfg,msg,recipient: {'smtp_accepted':True,'message_id':msg['Message-ID']})
        self.notices=self.worker()

    def worker(self):
        return OfferNotices(self.store,self.root,self.config,self.activation,sender=self.sender)

    def add(self,code,opening='2026年11月27日',*,historic=False,baseline=False,other_day=None):
        minute=self.activation+timedelta(minutes=-1 if historic else 1)
        episode='offer-'+code
        audit=[]
        for index,role in enumerate(('announcement','prospectus')):
            pdf=self.root/f'{code}-{role}.pdf'
            with fitz.open() as document:
                page=document.new_page()
                page.insert_text((25,50),'香港公開發售開始 . . . '+(other_day if index and other_day else opening),fontname='china-t')
                document.save(pdf)
            url=f'https://www1.hkexnews.hk/listedco/{code}{index}.pdf'
            event=DocumentEvent('','fixture',str(index),code,'測試公司','offer','Formal document',url,minute.isoformat(),minute.isoformat())
            self.store.ingest([event],baseline=baseline)
            self.store.confirm_classification(event.event_id,'common_equity','ipo_offer',role,episode)
            audit.append({'cover':{'pass':True,'document_role':role,'path':str(pdf),'sha256':sha(pdf.read_bytes())},
                          'official_evidence':[{'url':url,'role':role,'stock_code':code}]})
        (self.root/f'{episode}.json').write_text(json.dumps({'decision':'confirmed','prospectus_public_date':'2026-11-27',
              'episode_id':episode,'stock_code':code,'issuer':'測試公司','audit':audit}))

    def test_progress_distinguishes_peer_wait_from_missing_official_offer(self):
        from hkipo.offer_article_status import current_article
        self.add('09812')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET status='awaiting_source',reason='peer_sources_unavailable'")
        message,article=current_article(self.store,'offer-09812')
        self.assertIsNone(article)
        self.assertIn('正式招股文件已确认',message)
        self.assertIn('同行估值资料',message)

    def test_verified_today_notice_sends_once_without_writer_or_article(self):
        self.add('09991');self.add('09992',historic=True);self.add('09993',baseline=True)
        result=self.notices.cycle(self.now)
        self.assertEqual(result['attention'],[])
        self.assertEqual([r['status'] for r in result['results']],['confirmed'])
        message=self.sender.call_args.args[1]
        self.assertIn('09991',message['Subject'])
        self.assertIn('港交所正式文件',message.get_content())
        self.assertIn('新股分析流程已进入处理队列',message.get_content())
        self.assertEqual(self.worker().cycle(self.now)['results'],[])
        self.sender.assert_called_once()

    def test_both_role_links_and_confirmed_closing_date_appear_in_reminder(self):
        self.add('09811', opening='2026年11月27日\n截止辦理申請登記 . . . 2026年12月1日')
        self.notices.cycle(self.morning())
        self.notices.cycle(self.morning()+timedelta(minutes=15))
        self.assertEqual(self.sender.call_count, 2)
        for call in self.sender.call_args_list:
            text=call.args[1].get_content().replace('\r\n','\n')
            self.assertIn('香港公开发售截止登记日为 2026-12-01', text)
            self.assertIn('正式发售公告\nhttps://www1.hkexnews.hk/listedco/098110.pdf', text)
            self.assertIn('招股书\nhttps://www1.hkexnews.hk/listedco/098111.pdf', text)

    def test_separate_registration_date_is_excluded_and_conflict_blocks_only_date_reminders(self):
        dates=opening_dates('香港公開發售開始 . . .\n2026年11月27日\n香港公開發售開始辦理認購申請登記. . . 2026年12月2日')
        self.assertEqual([day.isoformat() for day in dates],['2026-11-27'])
        self.add('09991',other_day='2026年11月28日')
        self.assertIn('offer_timetable_not_verified',self.notices.cycle(self.now)['attention'])
        message = self.sender.call_args.args[1]
        self.assertIn('发现港交所正式招股文件，招股日期待核验', message.get_content())
        self.assertNotIn('2026-11-27', message.get_content())
        self.assertNotIn('2026-11-28', message.get_content())
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM offer_notice_reminders').fetchone()[0], 0)
        self.assertEqual(self.worker().cycle(self.now)['results'], [])
        self.sender.assert_called_once()

    def test_missing_timetable_sends_discovery_despite_blocked_article_and_never_replays(self):
        self.add('09991', opening='日期格式待核驗')
        self.store.research_run('a' * 64, {'event': {'episode_id': 'offer-09991', 'kind': 'offer'},
                                         'writer_result': {'status': 'needs_source'}}, 'blocked')
        with patch('hkipo.offer_notice.current_article', side_effect=AssertionError('discovery must not wait for writing')):
            result = self.notices.cycle(self.now)
        self.assertEqual(result['results'][0]['status'], 'confirmed')
        self.assertIn('offer_timetable_not_verified', result['attention'])
        message = self.sender.call_args.args[1]
        self.assertIn('新股发现提醒', message['Subject'])
        self.assertIn('发现港交所正式招股文件，招股日期待核验', message.get_content())
        self.assertIn('文章经独立审核后将另行发送', message.get_content())
        self.assertIn('https://www1.hkexnews.hk/listedco/099910.pdf', message.get_content())
        self.assertNotIn('公开招股开始日期为', message.get_content())
        self.assertEqual(self.worker().cycle(self.now + timedelta(minutes=5))['results'], [])
        self.sender.assert_called_once()

    def test_later_timetable_same_classification_schedules_without_resending_discovery(self):
        start = self.morning()
        self.add('09991', opening='日期格式待核驗')
        self.notices.cycle(start)
        self.sender.assert_called_once()
        self.add('09991')
        self.assertEqual(self.worker().cycle(start + timedelta(minutes=5))['results'], [])
        self.sender.assert_called_once()
        with self.store.connect() as db:
            notice = db.execute('SELECT payload,status,attempts FROM offer_notices').fetchone()
            reminders = db.execute('SELECT slot,status FROM offer_notice_reminders ORDER BY slot').fetchall()
        self.assertEqual(notice['status'], 'confirmed')
        self.assertEqual(notice['attempts'], 1)
        self.assertEqual(json.loads(notice['payload'])['opening_date'], '2026-11-27')
        self.assertEqual([(r['slot'], r['status']) for r in reminders], [('07:15', 'pending'), ('08:45', 'pending')])
        with patch('hkipo.offer_notice.current_article', return_value=('尚未完成：等待补充或重新核实正式来源。', None)):
            result = self.worker().cycle(start + timedelta(minutes=15))
        self.assertEqual([r.get('slot') for r in result['results']], ['07:15'])
        self.assertIn('等待补充或重新核实正式来源', self.sender.call_args.args[1].get_content())
        self.assertEqual(self.sender.call_count, 2)

    def test_unverified_document_bytes_cannot_be_used_for_new_discovery(self):
        self.add('09991', opening='日期格式待核驗')
        (self.root / '09991-prospectus.pdf').write_bytes(b'changed evidence')
        result = self.notices.cycle(self.now)
        self.assertIn('offer_discovery_not_verified', result['attention'])
        self.sender.assert_not_called()

    def test_unknown_discovery_outcome_stays_ambiguous_when_dates_are_later_verified(self):
        self.add('09991', opening='日期格式待核驗')
        self.sender.side_effect = TimeoutError
        self.assertEqual(self.notices.cycle(self.now)['results'][0]['status'], 'needs_reconciliation')
        self.add('09991')
        result = self.worker().cycle(self.now + timedelta(minutes=5))
        self.assertEqual(result['results'], [])
        self.assertIn('offer_email_outcome_unconfirmed', result['attention'])
        with self.store.connect() as db:
            row = db.execute('SELECT payload,status FROM offer_notices').fetchone()
        self.assertEqual(json.loads(row['payload'])['opening_date'], '2026-11-27')
        self.assertEqual(row['status'], 'needs_reconciliation')
        self.sender.assert_called_once()

    def test_public_and_preferential_offer_timetable_uses_offer_opening_not_registration(self):
        # Synthetic version of a formal combined public/preferential-offer
        # timetable: application registration opens on the closing day.
        opening = '香港公開發售及優先發售開始 . . . 2026年12月8日\n（星期二）上午九時正'
        registration = '開始辦理香港公開發售及優先發售申請登記\n(3) . . . 2026年12月11日\n（星期五）上午十一時四十五分'
        closing = '截止辦理香港公開發售及優先發售申請登記\n(3) . . . 2026年12月11日\n（星期五）中午十二時正'
        self.assertEqual({day.isoformat() for day in opening_dates(opening + '\n' + registration)}, {'2026-12-08'})
        self.assertEqual(opening_dates(registration), set())
        self.assertEqual(opening_dates('香港公開發售及優先發售開始辦理認購申請登記 . . . 2026年12月11日'), set())
        self.assertEqual({day.isoformat() for day in opening_dates('香港公开发售及优先发售开始 . . . 2026年12月8日')}, {'2026-12-08'})
        audit = []
        for role in ('announcement', 'prospectus'):
            path = self.root / f'combined-{role}.pdf'
            with fitz.open() as document:
                # Split the announcement's timetable across pages; the
                # prospectus keeps opening and registration rows together.
                sections = [opening + '\n' + registration, closing] if role == 'announcement' else [opening + '\n' + registration + '\n' + closing]
                for section in sections:
                    document.new_page().insert_text((25, 50), section, fontname='china-t')
                document.save(path)
            url = f'https://www1.hkexnews.hk/listedco/combined-{role}.pdf'
            audit.append({'cover': {'pass': True, 'document_role': role, 'path': str(path), 'sha256': sha(path.read_bytes())},
                          'official_evidence': [{'url': url, 'role': role, 'stock_code': '09991'}]})
        start, close, sources = official_timetable({'stock_code': '09991', 'audit': audit})
        self.assertEqual(start.isoformat(), '2026-12-08')
        self.assertEqual(close.isoformat(), '2026-12-11')
        self.assertEqual(len(sources), 2)

    def test_future_opening_sends_discovery_immediately_with_actual_date(self):
        self.add('09991',opening='2026年11月28日')
        self.assertEqual(self.notices.cycle(self.now)['results'][0]['status'], 'confirmed')
        message = self.sender.call_args.args[1]
        self.assertIn('2026-11-28', message.get_content())
        self.assertNotIn('今天', message.get_content())
        self.assertNotIn('补发', message['Subject'])
        result = self.worker().cycle(self.now + timedelta(days=1))
        self.assertEqual([r.get('slot') for r in result['results']], ['08:45'])
        self.assertEqual(self.sender.call_count, 2)

    def test_discovery_preflight_retry(self):
        self.add('09991')
        self.sender.side_effect=BeforeArticleDelivery('temporary')
        self.assertEqual(self.notices.cycle(self.now)['results'][0]['status'],'retryable')
        self.assertEqual(self.worker().cycle(self.now+timedelta(seconds=30))['results'],[])
        self.sender.side_effect=lambda cfg,msg,recipient: {'smtp_accepted':True,'message_id':msg['Message-ID']}
        self.assertEqual(self.worker().cycle(self.now+timedelta(seconds=61))['results'][0]['status'],'confirmed')

    def test_ambiguous_delivery_never_replays(self):
        self.add('09991')
        self.sender.side_effect=TimeoutError
        self.assertEqual(self.notices.cycle(self.now)['results'][0]['status'],'needs_reconciliation')
        self.assertIn('offer_email_outcome_unconfirmed',self.worker().cycle(self.now+timedelta(hours=1))['attention'])
        self.sender.assert_called_once()

    def morning(self, hour=7, minute=0):
        # The previous UTC day is Hong Kong's early morning.
        self.activation = datetime(2026, 11, 26, 0, tzinfo=timezone.utc)
        self.notices = self.worker()
        return datetime(2026, 11, 26, hour + 16, minute, tzinfo=timezone.utc) if hour < 8 else datetime(2026, 11, 27, hour - 8, minute, tzinfo=timezone.utc)

    def test_morning_slots_send_once_across_restart_and_refresh_article(self):
        start = self.morning()
        self.add('09991')
        self.assertEqual(len(self.notices.cycle(start)['results']), 1)
        with patch('hkipo.offer_notice.current_article', return_value=('尚未完成：正在写作。', None)):
            first = self.worker().cycle(start + timedelta(minutes=15))
        self.assertEqual([r.get('slot') for r in first['results']], ['07:15'])
        self.assertIn('尚未完成：正在写作', self.sender.call_args.args[1].get_content())
        self.assertNotIn('文章全文', self.sender.call_args.args[1].get_content())
        self.assertEqual(self.worker().cycle(start + timedelta(minutes=16))['results'], [])
        with patch('hkipo.offer_notice.current_article', return_value=('文章已写好并通过内容审核。', '文章标题\n\n完整正文第一段\n\n完整正文最后一段')):
            second = self.worker().cycle(start + timedelta(minutes=105))
        self.assertEqual([r.get('slot') for r in second['results']], ['08:45'])
        message = self.sender.call_args.args[1]
        self.assertIn('08:45', message['Subject'])
        self.assertIn('文章全文\n\n文章标题\n\n完整正文第一段\n\n完整正文最后一段', message.get_content().replace('\r\n', '\n'))
        self.assertEqual(self.worker().cycle(start + timedelta(minutes=106))['results'], [])
        self.assertEqual(self.sender.call_count, 3)

    def test_first_late_discovery_skips_elapsed_slot(self):
        start = self.morning(8, 0)
        self.add('09991')
        self.notices.cycle(start)
        self.assertEqual(self.sender.call_count, 1)
        self.worker().cycle(start + timedelta(minutes=45))
        self.assertEqual(self.sender.call_count, 2)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM offer_notice_reminders WHERE slot='07:15'").fetchone()[0], 'expired')

    def test_restart_after_next_slot_does_not_send_both_overdue_reminders(self):
        start = self.morning()
        self.add('09991')
        self.notices.cycle(start)
        result = self.worker().cycle(start + timedelta(hours=2))
        self.assertEqual([r.get('slot') for r in result['results']], ['08:45'])
        self.assertEqual(self.sender.call_count, 2)
        self.worker().cycle(start + timedelta(days=1))
        self.assertEqual(self.sender.call_count, 2)

    def test_morning_preflight_retry_reads_fresh_article_but_unknown_never_resends(self):
        start = self.morning()
        self.add('09991')
        self.notices.cycle(start)
        self.sender.side_effect = BeforeArticleDelivery('temporary')
        with patch('hkipo.offer_notice.current_article', return_value=('正在写作', None)):
            self.assertEqual(self.notices.cycle(start + timedelta(minutes=15))['results'][0]['status'], 'retryable')
        self.sender.side_effect = lambda cfg, msg, recipient: {'smtp_accepted': True, 'message_id': msg['Message-ID']}
        with patch('hkipo.offer_notice.current_article', return_value=('已完成', '重试时的最新文章全文')):
            result = self.worker().cycle(start + timedelta(minutes=16, seconds=1))
        self.assertEqual(result['results'][0]['status'], 'confirmed')
        self.assertIn('重试时的最新文章全文', self.sender.call_args.args[1].get_content())
        self.sender.side_effect = TimeoutError
        result = self.worker().cycle(start + timedelta(minutes=105))
        self.assertEqual(result['results'][0]['status'], 'needs_reconciliation')
        count = self.sender.call_count
        self.assertIn('offer_reminder_outcome_unconfirmed', self.worker().cycle(start + timedelta(minutes=106))['attention'])
        self.assertEqual(self.sender.call_count, count)

    def test_in_place_timetable_correction_reschedules_without_reopening_immediate_notice(self):
        start = self.morning()
        self.add('09991'); self.notices.cycle(start)
        self.add('09991', opening='2026年11月28日')
        self.assertEqual(self.worker().cycle(start + timedelta(minutes=15))['results'], [])
        self.assertEqual(self.sender.call_count, 1)
        result = self.worker().cycle(start + timedelta(days=1, minutes=15))
        self.assertEqual([r.get('slot') for r in result['results']], ['07:15'])
        self.assertEqual(self.sender.call_count, 2)

    def test_new_classification_timetable_correction_updates_confirmed_notice(self):
        start = self.morning()
        self.add('09991'); self.notices.cycle(start)
        old = self.root / 'offer-09991.json'
        old_bytes = old.read_bytes()
        old_time = old.stat().st_mtime_ns
        self.add('09991', opening='2026年11月28日')
        newer = self.root / 'new-classification.json'
        old.rename(newer)
        old.write_bytes(old_bytes)
        os.utime(old, ns=(old_time, old_time))
        os.utime(newer, ns=(old_time + 10_000_000_000, old_time + 10_000_000_000))
        self.assertEqual(self.worker().cycle(start + timedelta(minutes=15))['results'], [])
        with self.store.connect() as db:
            row = db.execute('SELECT status,payload FROM offer_notices').fetchone()
        self.assertEqual(row['status'], 'confirmed')
        self.assertEqual(json.loads(row['payload'])['opening_date'], '2026-11-28')
        self.assertEqual(json.loads(row['payload'])['classification'], newer.name)
        self.assertEqual(self.sender.call_count, 1)

    def test_latest_same_episode_without_confirmed_date_cannot_reuse_old_schedule(self):
        start = self.morning()
        self.add('09991'); self.notices.cycle(start)
        previous = self.root / 'offer-09991.json'
        decision = json.loads(previous.read_text())
        decision.update(decision='needs_classification', prospectus_public_date=None)
        newer = self.root / 'unverified-latest.json'
        newer.write_text(json.dumps(decision))
        stamp = previous.stat().st_mtime_ns + 10_000_000_000
        os.utime(newer, ns=(stamp, stamp))
        result = self.worker().cycle(start + timedelta(minutes=15))
        self.assertIn('offer_reminder_timetable_not_verified', result['attention'])
        self.assertEqual(self.sender.call_count, 1)

    def test_latest_followup_classification_is_not_a_replacement_offer_timetable(self):
        start = self.morning()
        self.add('09991'); self.notices.cycle(start)
        previous = self.root / 'offer-09991.json'
        newer = self.root / 'new-followup.json'
        newer.write_text(json.dumps({'decision': 'confirmed', 'episode_id': 'offer-09991',
            'stock_code': '09991', 'assignments': [{'event_type': 'ipo_allotment'}]}))
        stamp = previous.stat().st_mtime_ns + 10_000_000_000
        os.utime(newer, ns=(stamp, stamp))
        result = self.worker().cycle(start + timedelta(minutes=15))
        self.assertEqual(result['results'][0]['status'], 'confirmed')
        self.assertEqual(self.sender.call_count, 2)

    def test_changed_official_bytes_block_scheduled_send(self):
        start = self.morning()
        self.add('09991'); self.notices.cycle(start)
        (self.root / '09991-prospectus.pdf').write_bytes(b'changed evidence')
        result = self.worker().cycle(start + timedelta(minutes=15))
        self.assertIn('offer_reminder_timetable_not_verified', result['attention'])
        self.assertEqual(self.sender.call_count, 1)

    def test_confirmed_postponement_cancels_both_unsent_slots(self):
        start = self.morning()
        self.add('09991'); self.notices.cycle(start)
        at = self.activation.isoformat()
        event = DocumentEvent('', 'fixture', 'postponement', '09991', '測試公司', 'exception',
            '全球發售－延期', 'https://www1.hkexnews.hk/listedco/postponement.pdf', at, at)
        self.store.ingest([event])
        self.store.confirm_classification(event.event_id, 'common_equity', 'ipo_exception', 'exception', 'offer-09991')
        result = self.worker().cycle(start + timedelta(minutes=15))
        self.assertEqual(result['results'][0]['status'], 'cancelled')
        self.assertIn('offer_reminders_cancelled_for_issue_change', result['attention'])
        self.assertEqual(self.worker().cycle(start + timedelta(minutes=105))['results'], [])
        self.assertEqual(self.sender.call_count, 1)
