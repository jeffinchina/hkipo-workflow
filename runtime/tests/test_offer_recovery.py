"""Network-free regressions for alternate cover typography and worker recovery."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

import fitz
from hkipo.classification import inspect_cover
from hkipo.downloads import PDFDownloader
from hkipo.offer_notice import opening_dates, _CLOSING_DATE
from hkipo.service import LocalService, ServiceSettings
from hkipo.worker import Worker
from hkipo.store import StateStore
from hkipo.quota import QuotaUnavailable
from hkipo.peer_sources import PeerSourceError
from test_downloads import pdf_bytes
from test_worker import event


class OfferRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = StateStore(self.root/'test.db')
        self.fetch = Mock(side_effect=lambda u:(pdf_bytes(u), u))
        self.downloader = PDFDownloader(self.root/'pdf', self.store, fetcher=self.fetch)
        self.writer = Mock(return_value={'status':'ready_for_delivery'})
        self.worker = Worker(self.store,self.downloader,self.root/'jobs',{'offer':'test'},writer=self.writer)

    def cover(self, heading, day, reg='342C'):
        path=self.root/'cover.pdf'
        with fitz.open() as doc:
            page=doc.new_page()
            page.insert_text((35,40),'Example Limited\n(incorporated in Hong Kong)\nStock Code: 9876\n'
                             'GLOBAL OFFERING\nNumber of Offer Shares\npayable in full on application\n'+reg)
            page.insert_text((35,200),heading+'\n'+day,fontname='china-t')
            doc.save(path)
        return inspect_cover(path,'09876')

    def test_notice_heading_and_standalone_weekday(self):
        for heading in ('重要通知','重要提示'):
            result=self.cover(heading,'2026年12月18日（星期五）')
            self.assertEqual(result['document_role'],'prospectus')
            self.assertEqual(result['publication_dates'],['2026-12-18'])
            self.assertIn(heading,result['evidence'][-2]['observed_markers'])
        for day in ('2026年12月18日（星期一）','2026年12月32日','預期2026年12月18日','2026年12月18日上午'):
            self.assertEqual(self.cover('重要通知',day)['publication_dates'],[])
        self.assertEqual(self.cover('重要通知','2026年12月18日',reg='')['document_role'],'unconfirmed')
        self.assertEqual(self.cover('重要通知','2026年12月18日',reg='This announcement is not a prospectus 342C')['document_role'],'announcement')

    def test_start_time_and_registration_footnotes(self):
        rows='香港公開發售開始時間 . . 2026年12月18日（星期五）\n開始辦理香港公開發售申請登記（附註3） . 2026年12月23日\n截止辦理香港公開發售申請登記（附註3） . 2026年12月23日'
        self.assertEqual([str(d) for d in opening_dates(rows)],['2026-12-18'])
        self.assertEqual([str(d) for d in opening_dates(rows,_CLOSING_DATE)],['2026-12-23'])

    def test_two_workers_start_once_and_recover_independently(self):
        factory=Mock(side_effect=lambda **kwargs: Mock())
        s=LocalService(ServiceSettings(str(self.root),writer_processes=2,enable_writer=True),
                       sources=[],process_factory=factory)
        self.assertEqual(s.dispatch_pipeline(),{'status':'started','writer':'started','writer_1':'started'})
        self.assertTrue(all(r=='already_running' for r in s.dispatch_pipeline().values()))
        s._writer_process_1.is_alive.return_value=False
        self.assertEqual(s.dispatch_pipeline(),{'status':'already_running','writer':'already_running','writer_1':'started'})
        self.assertEqual(factory.call_count,4)
        for invalid in (0,4,True):
            with self.assertRaises(ValueError):ServiceSettings(str(self.root), writer_processes=invalid)

    def pair(self):
        a,p=event(1),event(2)
        self.store.ingest([a,p])
        for e,role in [(a,'announcement'),(p,'prospectus')]:
            self.store.confirm_classification(e.event_id,'common_equity','ipo_offer',role,'test')
        return a,p

    def test_rotating_snapshot_does_not_cancel_confirmed_waiting_jobs(self):
        self.pair()
        service=LocalService(ServiceSettings(str(self.root)),sources=[])
        service.store=self.store
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET reason='quota_window_exhausted',retry_after='2099-01-01T00:00:00+00:00'")
        service.classify_cycle()
        self.assertEqual(len(self.store.jobs()),2)
        for row in self.store.jobs():
            self.assertEqual(row['status'],'pending')
            self.assertEqual(row['reason'],'quota_window_exhausted')
            self.assertTrue(row['retry_after'].startswith('2099'))

    def test_scan_verifies_successful_publisher_heartbeat_without_network_calls(self):
        path=self.root/'publisher.json'
        s=LocalService(ServiceSettings(str(self.root),publisher_health_path=str(path)),sources=[])
        self.assertFalse(s._health({})['ok'])
        for age,failures,ok in [(60,0,True),(601,0,False),(60,3,False),(0,0,True)]:
            stamp=(datetime.now(timezone.utc)-timedelta(seconds=age)).isoformat()
            path.write_text(json.dumps(dict(last_success_at=stamp,consecutive_failures=failures,
                                             private_field='do_not_copy')))
            health=s._health({})
            self.assertIs(health['ok'],ok)
            self.assertNotIn('do_not_copy',str(health))
        path.write_text('corrupt')
        self.assertFalse(s._health({})['ok'])

    def test_recent_pdf_requires_url_hash_expiry_and_untampered_bytes(self):
        a,p=self.pair()
        d=self.downloader.download(a.url)
        recent=self.downloader.recent_verified
        self.assertEqual(recent(a.url,d.sha256).sha256,d.sha256)
        self.assertIsNone(recent(p.url,d.sha256))
        self.assertIsNone(recent(a.url,'0'*64))
        self.assertIsNone(recent(a.url,d.sha256,now=datetime.now(timezone.utc)+timedelta(minutes=6)))
        Path(d.path).write_bytes(pdf_bytes('replaced'))
        self.assertIsNone(recent(a.url,d.sha256))

    def test_two_confirmed_editions_reused_on_first_write_only(self):
        pair=self.pair()
        originals={e.url:pdf_bytes(e.url) for e in pair}
        self.fetch.side_effect=lambda url:(originals[url],url)
        for e in pair:
            doc=self.downloader.download(e.url)
            self.store.record_stage([e.event_id],'classified_pdf',
                                    {'episode_id':'test','url':e.url,'sha256':doc.sha256})
        self.writer.return_value={'status':'needs_source'}
        self.assertEqual(self.worker.run_one()['status'],'awaiting_source')
        self.assertEqual(self.fetch.call_count,2)
        with self.store.connect() as c:c.execute('UPDATE jobs SET retry_after=NULL')
        self.assertEqual(self.worker.run_one()['status'],'awaiting_source')
        self.assertEqual(self.fetch.call_count,4)

    def test_unknown_documents_do_not_consume_writer_attempts(self):
        self.store.ingest([event(1)])
        self.assertEqual(self.worker.run_one()['status'],'needs_classification')
        self.assertEqual(self.store.jobs()[0]['attempts'],0)

    @patch('hkipo.peer_sources.collect_peer_sources')
    def test_auto_peer_freezes_evidence_for_same_prospectus(self,collect):
        a,p=self.pair()
        peer=self.root/'peer.pdf'
        peer.write_bytes(pdf_bytes('leader'))
        collect.return_value=[str(peer)]
        result=self.worker.run_one(auto_peer_sources=True,model='test')
        self.assertEqual(result['status'],'ready_for_delivery')
        self.assertEqual(collect.call_args.args[1], self.downloader.history(p.url)[-1]['path'])
        self.assertEqual(collect.call_args.args[2],p.published_at)
        self.assertEqual(collect.call_args.kwargs['model'],'test')
        self.assertEqual(len(self.writer.call_args.kwargs['pdf_paths']),3)
        self.assertNotIn('auto_peer_sources',self.writer.call_args.kwargs)

    @patch('hkipo.peer_sources.collect_peer_sources')
    def test_failed_peer_and_quota_probe_recover_without_forever_blocking(self,collect):
        self.pair()
        collect.side_effect=PeerSourceError('peer_capital_missing')
        self.assertEqual(self.worker.run_one(auto_peer_sources=True)['reason'],'peer_sources_unavailable')
        self.writer.assert_not_called()
        with self.store.connect() as c:c.execute('UPDATE jobs SET retry_after=NULL')
        collect.side_effect=QuotaUnavailable('Quota transport closed')
        self.assertEqual(self.worker.run_one(auto_peer_sources=True)['reason'],'quota_check_unavailable')
        self.writer.assert_not_called()
        with self.store.connect() as c:c.execute('UPDATE jobs SET retry_after=NULL')
        peer=self.root/'peer.pdf'
        peer.write_bytes(pdf_bytes('explicit'))
        outcome=self.worker.run_one(auto_peer_sources=True,supplemental_pdf_paths={'00123':[str(peer)]})
        self.assertEqual(outcome['status'],'ready_for_delivery')
        self.assertEqual(collect.call_count,2)
        self.writer.assert_called_once()
