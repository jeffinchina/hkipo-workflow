import concurrent.futures
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from hkipo.models import DocumentEvent
from hkipo.store import StateStore

def event(n=1,kind='offer',source='fixture'):
    return DocumentEvent('',source,str(n),'12','测试公司',kind,'招股章程',f'https://www1.hkexnews.hk/listedco/{n}.pdf','2026-11-19T07:00:00+08:00','2026-11-19T00:00:00+00:00')

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/'state.db';self.store=StateStore(self.path)
    def tearDown(self):self.temp.cleanup()
    def test_scoped_connection_commits_rolls_back_and_closes_even_with_live_references(self):
        with self.store.connect() as committed:
            committed.execute("INSERT INTO metadata VALUES('committed','yes')")
        with self.assertRaisesRegex(RuntimeError,'abort'):
            with self.store.connect() as rolled_back:
                rolled_back.execute("INSERT INTO metadata VALUES('discarded','no')")
                raise RuntimeError('abort')
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store.connect() as failed_commit:
                failed_commit.execute('PRAGMA defer_foreign_keys=ON')
                failed_commit.execute("INSERT INTO jobs(event_id,updated_at) VALUES('absent','now')")
        for db in (committed,rolled_back,failed_commit):
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute('SELECT 1')
        direct=self.store.connect()
        try:
            self.assertIsInstance(direct,sqlite3.Connection)
            self.assertEqual([row['key'] for row in direct.execute('SELECT key FROM metadata')],['committed'])
            self.assertEqual(direct.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],0)
            direct.execute('BEGIN IMMEDIATE')
            direct.rollback()
        finally:
            direct.close()

    def add_offer(self,n,episode,role='prospectus',**kwargs):
        doc=replace(event(n),**kwargs)
        self.store.ingest([doc])
        self.store.confirm_classification(doc.event_id,'common_equity','ipo_offer',role,episode)
        return doc.event_id

    @staticmethod
    def assignment(doc,role):
        return dict(event_id=doc.event_id,issuer_type='common_equity',event_type='ipo_offer',
                    document_role=role,episode_id='live-issue')

    def test_classification_pair_rolls_back_both_confirmation_and_candidate_promotion(self):
        a,p=event(1),event(2)
        self.store.commit_scan('title-search',[],'2026-11-19T00:00:00+00:00')
        self.store.commit_scan('aggregate',[a,p],'2026-11-19T00:01:00+00:00')
        first=self.assignment(a,'announcement')
        second=self.assignment(p,'prospectus')
        for invalid in (dict(second,issuer_type='etf'),dict(second,document_role='invalid'),first):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                self.store.confirm_classifications([first,invalid],promote_candidates=True)
            self.assertEqual(len(self.store.pending_classification()),2)
            self.assertEqual(self.store.jobs(),[])
        self.assertEqual(self.store.confirm_classifications([first,second],promote_candidates=True),2)
        self.assertEqual(self.store.pending_classification(),[])
        self.assertEqual(len(self.store.jobs('pending')),2)

    def test_two_unclassified_claims_finish_after_atomic_confirmation_and_are_requeued_once(self):
        a,p=event(1),event(2)
        self.store.ingest([a,p])
        claims=[self.store.claim_job_group(name,max_attempts=1) for name in ('left','right')]
        self.assertTrue(all(not claim['classifications'] for claim in claims))
        def assignments():
            yield self.assignment(a,'announcement')
            with self.store.connect() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM worker_classifications').fetchone()[0],0)
            yield self.assignment(p,'prospectus')
        self.assertEqual(self.store.confirm_classifications(assignments()),2)
        for claim in claims:
            self.assertIsNone(self.store.claim_job_group('third'))
            count=self.store.finish_claim(claim['token'],'needs_classification',
                                         'issuer_event_and_document_role_unconfirmed')
            self.assertEqual(count,1)
        pending=self.store.jobs('pending')
        self.assertEqual(len(pending),2)
        self.assertTrue(all(row['attempts']==0 and row['reason'] is None for row in pending))
        self.assertIsNone(self.store.claim_job_group('before-notice',max_attempts=1,
            now=datetime.fromisoformat('2026-11-19T09:00:00+08:00'),
            offer_notice_enabled_since='2026-11-18T00:00:00+08:00'))
        ready=self.store.claim_job_group('third',max_attempts=1)
        self.assertEqual(set(ready['event_ids']),{a.event_id,p.event_id})
        self.assertEqual(self.store.finish_claim(claims[0]['token'],'needs_classification',
                                                'issuer_event_and_document_role_unconfirmed'),0)
        self.assertEqual({row['claim_token'] for row in self.store.jobs('running')},{ready['token']})

    def test_new_baseline_partner_wakes_stale_missing_pair_snapshot_without_promoting_it(self):
        a,p=event(1),event(2)
        self.store.ingest([a]);self.store.ingest([p],baseline=True)
        self.store.confirm_classification(**self.assignment(a,'announcement'))
        claim=self.store.claim_job_group('first')
        self.store.confirm_classifications([self.assignment(a,'announcement'),self.assignment(p,'prospectus')])
        self.store.finish_claim(claim['token'],'waiting_sources','formal_announcement_and_prospectus_required')
        self.assertEqual(len(self.store.jobs('pending')),1)
        fresh=self.store.claim_job_group('second')
        self.assertEqual(fresh['event_ids'],[a.event_id])
        self.assertEqual(set(fresh['classifications']),{a.event_id,p.event_id})

    def test_same_article_languages_are_serialized_without_mixing_source_sets(self):
        zh=[event(1),event(2)]
        en=[replace(event(n),event_id='',language='en') for n in (3,4)]
        for pair in (zh,en):
            self.store.ingest(pair)
            self.store.confirm_classifications([self.assignment(pair[0],'announcement'),
                                                self.assignment(pair[1],'prospectus')])
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            owners=[r for r in pool.map(self.store.claim_job_group,['left','right']) if r]
        self.assertEqual(len(owners),1)
        self.assertEqual(len(owners[0]['event_ids']),2)
        self.assertEqual(len({e['language'] for e in owners[0]['events']}),1)
        self.store.finish_claim(owners[0]['token'],'complete')
        next_claim=self.store.claim_job_group('next')
        self.assertEqual(len(next_claim['event_ids']),2)
        self.assertTrue(set(next_claim['event_ids']).isdisjoint(owners[0]['event_ids']))

    def test_first_notice_blocks_whole_group_only_and_never_debits_attempts(self):
        now=datetime.fromisoformat('2026-11-19T00:05:00+00:00')
        enabled='2026-11-19T08:00:00+08:00'
        old=self.add_offer(1,'a','announcement',discovered_at='2026-11-18T23:59:59+00:00')
        live=self.add_offer(2,'a')
        other=self.add_offer(3,'b',discovered_at='2026-11-18T23:59:59+00:00')
        def claim():
            return self.store.claim_job_group('worker',now=now,offer_notice_enabled_since=enabled)
        # Notice service may not yet have created its table at worker startup.
        self.assertEqual(claim()['event_ids'],[other])
        self.assertIsNone(claim())
        with self.store.connect() as db:
            db.execute('CREATE TABLE offer_notices(episode_id TEXT PRIMARY KEY,status TEXT,attempts INTEGER)')
            db.execute("INSERT INTO offer_notices VALUES('a','pending',0)")
        self.assertIsNone(claim())
        waiting=self.store.jobs('pending')
        self.assertEqual({j['event_id'] for j in waiting},{old,live})
        self.assertTrue(all(j['attempts']==0 and j['claim_token'] is None for j in waiting))
        # A failed SMTP attempt already gives the independent writer its turn.
        with self.store.connect() as db:
            db.execute("UPDATE offer_notices SET attempts=1 WHERE episode_id='a'")
        self.assertEqual(set(claim()['event_ids']),{old,live})

    def test_notice_scope_uses_hong_kong_public_day_and_allows_confirmed_without_attempt_count(self):
        now=datetime.fromisoformat('2026-11-25T16:01:00+00:00')
        enabled='2026-11-18T00:00:00+00:00'
        recent=self.add_offer(1,'recent',published_at='2026-11-18T16:00:00+00:00')
        historical=self.add_offer(2,'historical',published_at='2026-11-18T15:59:00+00:00')
        def claim():
            return self.store.claim_job_group('worker',now=now,offer_notice_enabled_since=enabled)
        self.assertEqual(claim()['event_ids'],[historical])
        self.assertIsNone(claim())
        with self.store.connect() as db:
            db.execute('CREATE TABLE offer_notices(episode_id TEXT PRIMARY KEY,status TEXT,attempts INTEGER)')
            db.execute("INSERT INTO offer_notices VALUES('recent','confirmed',0)")
        self.assertEqual(claim()['event_ids'],[recent])

    def test_notice_gate_skips_only_live_classified_offers_when_enabled(self):
        now=datetime.fromisoformat('2026-11-19T00:05:00+00:00')
        enabled='2026-11-18T00:00:00+00:00'
        live=self.add_offer(1,'x')
        followup=event(2,kind='allotment')
        unclassified=event(3)
        self.store.ingest([followup,unclassified])
        self.store.confirm_classification(followup.event_id,'common_equity','ipo_allotment','allotment','x')
        with self.assertRaises(ValueError):
            self.store.claim_job_group('worker',now=now,offer_notice_enabled_since='2026-11-19')
        selected={self.store.claim_job_group('worker',now=now,offer_notice_enabled_since=enabled)['event_ids'][0]
                  for _ in range(2)}
        self.assertEqual(selected,{followup.event_id,unclassified.event_id})
        self.assertEqual(self.store.claim_job_group('worker',now=now)['event_ids'],[live])

    def test_same_day_dedupe_and_restart(self):
        self.assertEqual(len(self.store.ingest([event()])),1)
        self.assertEqual(StateStore(self.path).ingest([event()]),[])
        self.assertEqual(len(self.store.jobs()),1)
        self.assertEqual(event().stock_code,'00012')
    def test_first_baseline_then_new(self):
        _,baseline=self.store.commit_scan('a',[event()], '2026-11-19T00:00:00+00:00')
        self.assertTrue(baseline);self.assertEqual(self.store.jobs(),[])
        _,baseline=self.store.commit_scan('a',[event(),event(2)],'2026-11-19T00:01:00+00:00')
        self.assertFalse(baseline);self.assertEqual(len(self.store.jobs()),1)
    def test_failure_does_not_advance_watermark(self):
        self.store.commit_scan('a',[event()],'2026-11-19T00:00:00+00:00')
        self.store.record_failure('a','bounded recovery exhausted')
        self.assertEqual(self.store.source_state('a')['cutoff'],'2026-11-19T00:00:00+00:00')
        self.assertEqual(len(self.store.alerts()),1)
        self.store.commit_scan('a',[],'2026-11-19T00:02:00+00:00');self.assertEqual(self.store.alerts(),[])
    def test_watermark_never_regresses(self):
        self.store.commit_scan('a',[],'2026-11-19T00:02:00+00:00')
        self.store.commit_scan('a',[],'2026-11-19T00:01:00+00:00')
        self.assertEqual(self.store.source_state('a')['cutoff'],'2026-11-19T00:02:00+00:00')
    def test_concurrent_ingest_exactly_one_job(self):
        def worker(_):return len(StateStore(self.path).ingest([event()]))
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            self.assertEqual(sum(ex.map(worker,range(20))),1)
        self.assertEqual(len(self.store.jobs()),1)
    def test_unknown_delivery_survives_restart_and_blocks_resend(self):
        self.store.ingest([event()])
        self.assertTrue(self.store.begin_delivery('email:key',event().event_id,'email'))
        restored=StateStore(self.path)
        self.assertFalse(restored.begin_delivery('email:key',event().event_id,'email'))
        self.assertEqual(restored.delivery('email:key')['status'],'unknown')
        restored.finish_delivery('email:key','confirmed',{'id':'receipt'})
        self.assertEqual(restored.delivery('email:key')['status'],'confirmed')
    def test_version_and_document_identity(self):
        self.assertNotEqual(event().event_id,event(2).event_id)
        self.assertNotEqual(event().event_id,event(kind='exception').event_id)
        self.assertEqual(event().event_id,event(source='other-official-feed').event_id)
    def test_recovered_aggregate_candidate_promoted_by_established_title(self):
        self.store.commit_scan('title',[],'2026-11-19T00:00:00+00:00')
        self.store.record_failure('aggregate','failure')
        self.store.commit_scan('aggregate',[event(2)],'2026-11-19T00:02:00+00:00')
        self.assertEqual(self.store.jobs(),[])
        self.assertEqual(len(self.store.pending_classification()),1)
        self.store.commit_scan('title',[event(2)],'2026-11-19T00:03:00+00:00')
        self.assertEqual(len(self.store.jobs()),1)
        self.assertEqual(self.store.pending_classification(),[])
        self.store.commit_scan('title',[event(2)],'2026-11-19T00:04:00+00:00')
        self.assertEqual(len(self.store.jobs()),1)
    def test_recovered_source_does_not_queue_prelaunch_history(self):
        self.store.commit_scan('title',[],'2026-11-19T00:00:00+00:00')
        from dataclasses import replace
        old=replace(event(2),published_at='2026-11-18T00:00:00+08:00')
        self.store.commit_scan('aggregate',[old],'2026-11-19T00:02:00+00:00')
        self.store.commit_scan('title',[old],'2026-11-19T00:03:00+00:00')
        self.assertEqual(self.store.jobs(),[]);self.assertEqual(self.store.pending_classification(),[])
