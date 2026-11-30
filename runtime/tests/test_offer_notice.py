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
from hkipo.offer_notice import OfferNotices, opening_dates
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

    def test_separate_registration_date_is_excluded_and_conflicting_documents_do_not_send(self):
        dates=opening_dates('香港公開發售開始 . . .\n2026年11月27日\n香港公開發售開始辦理認購申請登記. . . 2026年12月2日')
        self.assertEqual([day.isoformat() for day in dates],['2026-11-27'])
        self.add('09991',other_day='2026年11月28日')
        self.assertIn('offer_timetable_not_verified',self.notices.cycle(self.now)['attention'])
        self.sender.assert_not_called()

    def test_new_day_schedule_and_preflight_retry(self):
        self.add('09991',opening='2026年11月28日')
        self.notices.cycle(self.now);self.sender.assert_not_called()
        next_day=self.now+timedelta(days=1)
        self.sender.side_effect=BeforeArticleDelivery('temporary')
        self.assertEqual(self.notices.cycle(next_day)['results'][0]['status'],'retryable')
        self.assertEqual(self.worker().cycle(next_day+timedelta(seconds=30))['results'],[])
        self.sender.side_effect=lambda cfg,msg,recipient: {'smtp_accepted':True,'message_id':msg['Message-ID']}
        self.assertEqual(self.worker().cycle(next_day+timedelta(seconds=61))['results'][0]['status'],'confirmed')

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
