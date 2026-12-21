import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from hkipo.delivery import Deliverer, fingerprint, sha
from hkipo.publisher import Publisher, PublisherSettings
from hkipo.quota import QuotaDeferred, QuotaUnavailable
from hkipo.release_worker import RenderUnavailable
from hkipo.service import singleton_lock
from test_draft_covers import rotation


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.research = self.root / 'research'; self.research.mkdir()
        self.preparer = Mock(side_effect=self.prepare)
        self.sender = Mock()
        self.sender.email.return_value = {'status': 'confirmed'}
        self.sender.draft.return_value = {'status': 'confirmed'}
        self.settings = PublisherSettings(str(self.root / 'publisher'), str(self.root / 'state.db'),
            str(self.research), '/never/read/private.json', max_jobs=2)
        self.publisher = Publisher(self.settings, preparer=self.preparer, deliverer=self.sender)

    def prepare(self, job, **kwargs):
        status = json.loads((job / 'status.json').read_text())
        return {'event_id': 'event-' + job.name, 'request_id': status['request_id']}

    def add(self, number, baseline=0, malformed=False, status_request='r1', episode_id=None):
        rid = f'{number:064x}'; job = self.research / rid; job.mkdir()
        (job / 'status.json').write_text(json.dumps({'status': 'ready_for_delivery', 'request_id': status_request}))
        payload = {'event': {'event_id': 'event-' + rid, 'source_event_ids': ['source-' + rid]},
                   'writer_result': {'request_id': 'r1'}}
        if episode_id:
            payload['event']['episode_id']=episode_id
        with self.publisher.store.connect() as c:
            c.execute('INSERT INTO events VALUES(?,?,?,?)', ('source-' + rid, '{}', baseline, str(number)))
            c.execute('INSERT INTO jobs(event_id,status,updated_at) VALUES(?,?,?)', ('source-' + rid, 'ready_for_delivery', str(number)))
            c.execute('INSERT INTO research_runs VALUES(?,?,?,?)', (rid, '{bad' if malformed else json.dumps(payload),
                'ready_for_delivery', f'{number:03}'))
        return rid

    def enable(self):
        self.settings.enable_deliveries = True
        self.settings.production_accepted = True

    def loop(self,limit=10):
        stop=Mock()
        stop.is_set.return_value=False
        result=self.publisher.run_loop(stop,max_cycles=limit)
        health=json.loads((self.publisher.root/'health.json').read_text())
        self.assertTrue(all(c.args==(self.settings.poll_seconds,) for c in stop.wait.call_args_list))
        return result,health

    def test_repeated_lock_errors_report_safe_stage_and_yield_to_supervisor(self):
        error=PermissionError(1,'private diagnostic','private path')
        with patch('hkipo.publisher.singleton_lock',side_effect=error) as lock:
            result,health=self.loop()
        self.assertEqual(lock.call_count,3)
        self.assertEqual(result['status'],'restart_required')
        self.assertTrue(health['restart_requested'])
        self.assertEqual(health['consecutive_failures'],3)
        self.assertEqual(health['last'],{'status':'failed','ok':False,'reason':'publisher_cycle_failed',
                                       'stage':'acquire_lock','error_class':'PermissionError','errno':1})
        self.assertNotIn('private',json.dumps(health))
        self.sender.email.assert_not_called()
        self.sender.draft.assert_not_called()

    def test_sqlite_errors_report_safe_code_and_never_serialize_exception_text(self):
        with self.publisher.store.connect() as db:
            try:
                db.execute('SELECT * FROM private_secret_table')
            except sqlite3.OperationalError as exc:
                error=exc
        with patch.object(self.publisher.store,'connect',side_effect=error):
            result,health=self.loop(1)
        self.assertEqual(result['status'],'stopped')
        self.assertEqual(health['last']['stage'],'read_queue')
        self.assertEqual(health['last']['error_class'],'OperationalError')
        if hasattr(error,'sqlite_errorcode'):
            self.assertEqual(health['last']['sqlite_errorcode'],sqlite3.SQLITE_ERROR)
            self.assertEqual(health['last']['sqlite_errorname'],'SQLITE_ERROR')
        self.assertFalse(health['restart_requested'])
        self.assertNotIn('private_secret_table',json.dumps(health))

    def test_nonfatal_cycles_reset_failure_streak_without_shortening_watch_intervals(self):
        failure=RuntimeError('private diagnostic')
        self.publisher.cycle=Mock(side_effect=[failure,failure,{'status':'recovering'},
                                               failure,failure,{'status':'ok'}])
        result,health=self.loop(6)
        self.assertEqual(result['cycles'],6)
        self.assertEqual(health['consecutive_failures'],0)
        self.assertFalse(health['restart_requested'])
        self.assertEqual(health['effective_config']['ip_check_interval_seconds'],18000)
        self.assertEqual(result['last']['status'],'ok')

    def test_persistent_lock_contention_requests_restart_without_faking_progress(self):
        path=self.publisher.root/'health.json'
        prior='2026-01-01T00:00:00+00:00'
        path.write_text(json.dumps({'at':prior,'last':{'status':'ok'}}))
        with singleton_lock(self.publisher.root/'.publisher.lock') as held:
            self.assertTrue(held)
            result,health=self.loop()
        self.assertEqual((result['status'],result['cycles']),('restart_required',3))
        self.assertEqual(health['last']['status'],'busy')
        self.assertEqual(health['failure_reason'],'publisher_lock_busy')
        self.assertEqual(health['last_success_at'],prior)
        self.assertNotEqual(health['last_success_at'],health['at'])
        self.sender.email.assert_not_called()
        self.sender.draft.assert_not_called()

    def test_monitor_failure_during_idle_queue_preserves_last_success_across_restart(self):
        self.enable()
        watch=Mock()
        watch.probe.side_effect=RuntimeError('private diagnostic')
        self.publisher.ip_watch=watch
        result,health=self.loop()
        self.assertEqual((result['status'],result['cycles']),('restart_required',3))
        self.assertIsNone(health['last_success_at'])
        self.assertEqual(health['failure_reason'],'monitor_failed')
        self.assertNotIn('private diagnostic',json.dumps(health))
        watch.probe.side_effect=None
        watch.probe.return_value={'status':'healthy'}
        _,good=self.loop(1)
        self.assertEqual(good['last_success_at'],good['at'])
        self.assertIsNone(good['failure_reason'])
        self.publisher=Publisher(self.settings,ip_watch=watch)
        watch.probe.side_effect=RuntimeError('private diagnostic')
        _,failed=self.loop()
        self.assertEqual(failed['last_success_at'],good['last_success_at'])
        self.assertEqual(failed['consecutive_failures'],3)

    def test_known_whitelist_wait_or_delivery_attention_is_not_worker_failure(self):
        self.publisher.cycle=Mock(side_effect=[
            {'status':'busy'}, {'status':'recovering','ip_whitelist':{'status':'monitor_failed'}},
            *[{'status':'recovering','ok':False,'ip_whitelist':{
                'status':'blocked','errcode':40164,'blocked':[{'status':'blocked'}],
                'notification':[{'status':'suppressed_unchanged_ip'}]}} for _ in range(4)],
            *[{'status':'needs_attention','ok':False,'ip_whitelist':{'status':'unhealthy'},
               'results':[{'status':'needs_attention','draft':{'status':'unknown'}}]} for _ in range(4)]])
        result,health=self.loop()
        self.assertEqual(result['cycles'],10)
        self.assertEqual(health['consecutive_failures'],0)
        self.assertFalse(health['restart_requested'])
        self.assertEqual(health['last_success_at'],health['at'])
        self.assertFalse(health['last']['ok'])

    def test_failed_monitor_registration_is_counted_even_when_the_queue_completed(self):
        self.publisher.cycle=Mock(return_value={'status':'recovering','ip_whitelist':{
            'status':'healthy','blocked':[{'status':'monitor_failed'}]}})
        result,health=self.loop()
        self.assertEqual((result['status'],result['cycles']),('restart_required',3))
        self.assertEqual(health['failure_reason'],'monitor_failed')
        self.assertIsNone(health['last_success_at'])

    def test_monitor_restart_does_not_bypass_persisted_idle_probe_deadline(self):
        self.enable()
        config={'wechat':{'appid':'offline-fixture'}}
        with patch('hkipo.wechat_ip_watch.load_private_config',return_value=config), \
             patch('hkipo.wechat_ip_watch.WeChatClient') as api:
            api.return_value.token.return_value='offline'
            watch=self.publisher._ip_monitor()
            with patch.object(watch,'recovery_candidates',side_effect=RuntimeError('offline')):
                result,health=self.loop()
            self.assertEqual(result['status'],'restart_required')
            self.assertEqual(health['failure_reason'],'monitor_failed')
            self.publisher=Publisher(self.settings)
            _,healthy=self.loop(4)
            api.return_value.token.assert_called_once()
        probe=healthy['last']['ip_whitelist']
        self.assertEqual(probe['status'],'healthy')
        self.assertEqual(probe['next_probe_at']-probe['last_probe_at'],18000)
        self.assertEqual(healthy['last_success_at'],healthy['at'])

    def test_disabled_delivery_prepares_all_jobs_without_starvation(self):
        for number in range(1, 6): self.add(number)
        results = [self.publisher.cycle() for _ in range(3)]
        self.assertEqual([len(r['results']) for r in results], [2, 2, 1])
        self.assertEqual(self.preparer.call_count, 5)
        self.sender.email.assert_not_called(); self.sender.draft.assert_not_called()
        self.assertEqual(self.publisher.cycle()['results'], [])

    def test_acceptance_allowlist_does_not_expand_to_other_or_baseline_events(self):
        allowed = self.add(1, baseline=1); self.add(2, baseline=0)
        self.settings.acceptance_mode = True
        self.settings.accepted_event_ids = ['event-' + allowed]
        self.settings.enable_deliveries = True
        result = self.publisher.cycle()['results']
        self.assertEqual([r['status'] for r in result], ['delivered', 'blocked'])
        self.assertEqual(self.sender.email.call_count, 1)

    def test_baseline_event_never_delivered_in_production(self):
        self.add(1, baseline=1); self.enable()
        self.assertEqual(self.publisher.cycle()['results'][0]['status'], 'blocked')
        self.preparer.assert_not_called(); self.sender.email.assert_not_called()

    def test_request_change_before_preparation_blocks(self):
        self.add(1, status_request='r2'); self.enable()
        result = self.publisher.cycle()['results'][0]
        self.assertEqual(result['reason'], 'queued_writer_request_changed')
        self.preparer.assert_not_called(); self.sender.email.assert_not_called()

    def test_request_change_during_preparation_blocks_delivery(self):
        self.add(1); self.enable()
        def mutate(job, **kwargs):
            release = self.prepare(job)
            (job / 'status.json').write_text('{"status":"ready_for_delivery","request_id":"r2"}')
            return release
        self.preparer.side_effect = mutate
        self.assertEqual(self.publisher.cycle()['results'][0]['reason'], 'queued_writer_request_changed')
        self.sender.email.assert_not_called()

    def test_malformed_job_does_not_block_other_jobs(self):
        self.add(1, malformed=True); self.add(2)
        self.assertEqual([r['status'] for r in self.publisher.cycle()['results']], ['blocked', 'prepared'])
        self.assertEqual(self.preparer.call_count, 1)

    def test_unknown_draft_requires_attention_without_polling_retry(self):
        self.add(1); self.enable()
        self.sender.draft.return_value = {'status': 'unknown'}
        self.assertEqual(self.publisher.cycle()['results'][0]['status'], 'needs_attention')
        for _ in range(3): self.assertEqual(self.publisher.cycle()['results'], [])
        self.assertEqual(self.sender.email.call_count, 1); self.assertEqual(self.sender.draft.call_count, 1)
        health=self.publisher.cycle()
        self.assertEqual(health['status'],'needs_attention');self.assertFalse(health['ok'])
        self.assertEqual(health['attention'][0]['status'],'needs_attention')

    def test_renderer_outage_retries_same_job_and_does_not_block_other_issue(self):
        first=self.add(1);self.add(2);self.enable()
        self.preparer.side_effect=[RenderUnavailable([('office','RuntimeError')]),
                                   self.prepare(self.research/f'{2:064x}'),self.prepare(self.research/first)]
        cycle=self.publisher.cycle()
        self.assertEqual([r['status'] for r in cycle['results']],['deferred','delivered'])
        self.assertEqual(cycle['recovery'][0]['reason'],'word_render_unavailable')
        self.assertEqual(self.publisher.cycle()['results'],[])
        with self.publisher.store.connect() as c:c.execute('UPDATE publication_runs SET retry_at=0 WHERE research_id=?',(first,))
        self.assertEqual(self.publisher.cycle()['results'][0]['status'],'delivered')
        self.assertEqual(self.sender.email.call_count,2)

    def test_draft_preflight_retries_without_resending_confirmed_email(self):
        rid=self.add(1);self.enable()
        self.sender.email.side_effect=[{'status':'confirmed'},{'status':'already_confirmed'}]
        self.sender.draft.side_effect=[{'status':'retryable'},{'status':'confirmed'}]
        self.assertEqual(self.publisher.cycle()['results'][0]['reason'],'delivery_preflight_retry')
        with self.publisher.store.connect() as c:c.execute('UPDATE publication_runs SET retry_at=0 WHERE research_id=?',(rid,))
        self.assertEqual(self.publisher.cycle()['results'][0]['status'],'delivered')

    def make_due(self,rid):
        with self.publisher.store.connect() as db:
            db.execute('UPDATE publication_runs SET retry_at=0 WHERE research_id=?',(rid,))

    def test_quota_transport_outage_has_capped_backoff_and_does_not_starve_other_jobs(self):
        rid=self.add(1);self.add(2)
        def prepare(job,**kwargs):
            if job.name==rid:raise QuotaUnavailable('Quota transport closed')
            return self.prepare(job)
        self.preparer.side_effect=prepare
        for index,delay in enumerate((60,300,900,1800,1800)):
            start=time.time()
            results=self.publisher.cycle()['results']
            if index==0:self.assertEqual(results[1]['status'],'prepared')
            row=results[0]
            self.assertEqual((row['status'],row['reason']),('deferred','quota_probe_unavailable'))
            self.assertGreaterEqual(row['retry_at'],start+delay)
            self.assertLessEqual(row['retry_at'],time.time()+delay)
            self.assertEqual(self.publisher.cycle()['results'],[])
            self.make_due(rid)
        self.preparer.side_effect=self.prepare
        self.assertEqual(self.publisher.cycle()['results'][0]['status'],'prepared')

    def test_only_recognized_cli_incompletions_defer_and_hard_limit_cannot_invent_a_reset(self):
        rid=self.add(1)
        self.preparer.side_effect=[RuntimeError('Writing stage timed out; saved for bounded retry'),
                                   QuotaUnavailable('Hard limit or reserved account quota reached')]
        result=self.publisher.cycle()['results'][0]
        self.assertEqual((result['status'],result['reason']),('deferred','word_review_cli_unavailable'))
        self.make_due(rid)
        result=self.publisher.cycle()['results'][0]
        self.assertEqual((result['status'],result['reason']),('blocked','quota_unverified_or_hard_limit'))
        self.assertNotIn('retry_at',result)
        self.assertEqual(self.publisher.cycle()['results'],[])

    def test_explicit_email_uses_frozen_receipt_after_quota_retry_and_recipient_change(self):
        rid=self.add(1);self.enable()
        release=self.prepare(self.research/rid)
        frozen={'event_id':release['event_id'],'article':{'title':'原题'},'text':'正文',
                'html':'<p>正文</p>','files':{'article.docx':b'word'}}
        smtp=Mock(return_value={'smtp_accepted':True,'message_id':'<fixture@example.invalid>'})
        config={'email':{'smtp_host':'smtp.example.invalid','smtp_port':465,
                         'user':'fixture@example.invalid','password':'offline-fixture',
                         'recipients':['changed@example.invalid']}}
        sender=Deliverer(self.publisher.store,config=config,smtp_sender=smtp)
        sender.draft=Mock(return_value={'status':'confirmed'})
        self.publisher.deliverer=sender
        with patch('hkipo.delivery.verify_release',return_value=frozen), \
             patch('hkipo.delivery.personal_qr_source',return_value='unused'):
            original=sender.email(release,recipient='original@example.invalid')
            self.publisher._record(rid,'deferred',{'email':original},0)
            self.preparer.side_effect=[QuotaUnavailable('Quota request failed'),release]
            waiting=self.publisher.cycle()['results'][0]
            self.assertEqual(waiting['email']['delivery_key'],original['delivery_key'])
            self.make_due(rid)
            result=self.publisher.cycle()['results'][0]
        self.assertEqual(result['status'],'delivered')
        self.assertEqual(result['email'],{**original,'status':'already_confirmed'})
        smtp.assert_called_once()
        self.assertEqual(smtp.call_args.args[2],'original@example.invalid')
        sender.draft.assert_called_once()

    def test_receipt_reuse_requires_matching_ledger_and_every_frozen_payload_field(self):
        rid=self.add(1);self.enable()
        event='event-'+rid
        frozen={'event_id':event,'article':{'title':'题'},'text':'文',
                'html':'<p>文</p>','files':{'article.docx':b'word'}}
        payload={'title':'题','text':'文','html':'<p>文</p>','docx_sha256':sha(b'word')}
        receipt={'smtp_accepted':True,'payload_sha256':fingerprint(payload)}
        cases=[{'event_id':'another-event'},{'status':'unknown'},{'channel':'wechat_draft'},
               {'receipt':json.dumps({**receipt,'smtp_accepted':False})},
               {'receipt':'malformed'}]
        cases.extend({'receipt':json.dumps({**receipt,'payload_sha256':fingerprint({**payload,k:'changed'})})}
                     for k in payload)
        for index,change in enumerate(cases):
            with self.subTest(change=change),patch('hkipo.delivery.verify_release',return_value=frozen):
                key=f'{index+1:064x}'
                row={'event_id':event,'channel':'email','status':'confirmed',
                     'receipt':json.dumps(receipt),**change}
                with self.publisher.store.connect() as db:
                    db.execute('INSERT INTO deliveries VALUES(?,?,?,?,?,?)',
                               (key,row['event_id'],row['channel'],row['status'],row['receipt'],'now'))
                self.publisher._record(rid,'deferred',{'email':{'delivery_key':key,'receipt':receipt}},0)
                self.sender.email.reset_mock()
                self.publisher.cycle()
                self.sender.email.assert_called_once()

    def test_smtp_preflight_leaves_first_cover_for_other_confirmed_article(self):
        self.enable()
        self.settings.offer_cover_rotation = rotation()
        watch = Mock()
        watch.probe.return_value = {'status': 'healthy'}
        self.publisher = Publisher(self.settings, preparer=self.preparer, deliverer=self.sender, ip_watch=watch)
        first, second = [self.add(i, episode_id=f'ipo-{i:05d}-2026-11-27-0123456789ab') for i in (1, 2)]
        self.sender.email.side_effect = [{'status': 'retryable', 'error': 'smtp_delivery_not_started'},
                                         {'status': 'confirmed'}, {'status': 'confirmed'}]
        batch = self.publisher.cycle()['results']
        self.assertEqual([r['status'] for r in batch], ['deferred', 'delivered'])
        self.assertEqual(batch[0]['reason'], 'smtp_preflight_retry')
        self.assertAlmostEqual(batch[0]['retry_at'] - time.time(), 60, delta=2)
        self.sender.draft.assert_called_once_with(self.prepare(self.research / second),
                                                  update_existing=True, **rotation()[0])
        with self.publisher.store.connect() as db:
            self.assertEqual([row[0] for row in db.execute('SELECT event_id FROM offer_draft_covers')],
                             ['event-' + second])
        self.assertEqual(self.publisher.cycle()['results'], [])
        self.make_due(first)
        self.assertEqual(self.publisher.cycle()['results'][0]['status'], 'delivered')
        self.sender.draft.assert_called_with(self.prepare(self.research / first),
                                              update_existing=True, **rotation()[1])

    def test_partial_smtp_acceptance_requires_reconciliation_without_draft_or_resend(self):
        self.enable()
        rid = self.add(1)
        config = {'email': {'smtp_host': 'smtp.example.invalid', 'smtp_port': 465,
                            'user': 'sender@example.invalid', 'password': 'offline-fixture',
                            'recipients': ['first@example.invalid', 'second@example.invalid']}}
        sender = Deliverer(self.publisher.store, config=config)
        sender.draft = Mock()
        self.publisher.deliverer = sender
        self.publisher.offer_covers = Mock()
        frozen = {'event_id': 'event-' + rid, 'article': {'title': 'Fixture'}, 'text': 'Body',
                  'html': '<p>Body</p>', 'files': {'article.docx': b'fixture'}}
        with patch('hkipo.delivery.verify_release', return_value=frozen), \
             patch('hkipo.delivery.personal_qr_source', return_value='unused-qr-fixture'), \
             patch('hkipo.delivery.smtplib.SMTP_SSL') as connection:
            smtp = connection.return_value.__enter__.return_value
            smtp.sendmail.return_value = {'second@example.invalid': (550, 'refused')}
            result = self.publisher.cycle()['results'][0]
            self.assertEqual(result['email']['status'], 'needs_reconciliation')
            self.assertEqual(result['status'], 'needs_attention')
            self.assertEqual(self.publisher.cycle()['results'], [])
            smtp.sendmail.assert_called_once()
        self.publisher.offer_covers.select.assert_not_called()
        sender.draft.assert_not_called()

    def test_four_cover_wide_and_square_rotation_reaches_draft_through_publisher(self):
        self.enable()
        self.settings.offer_cover_rotation = rotation()
        self.settings.thumb_media_id = 'legacy-default'
        watch = Mock()
        watch.probe.return_value = {'status': 'healthy'}
        self.publisher = Publisher(self.settings, preparer=self.preparer, deliverer=self.sender, ip_watch=watch)
        for number in range(1, 7):
            self.add(number, episode_id=f'ipo-{number:05d}-2026-11-27-0123456789ab')
        for _ in range(3):
            self.assertEqual([r['status'] for r in self.publisher.cycle()['results']], ['delivered'] * 2)
        self.assertEqual(self.sender.email.call_count, 6)
        self.assertEqual([call.kwargs for call in self.sender.draft.call_args_list],
                         [dict(rotation()[i % 4], update_existing=True) for i in range(6)])

    def test_rotation_requires_four_distinct_media_with_both_validated_crops(self):
        profiles = rotation()
        cases = [[], profiles[:3], profiles + profiles[:1], profiles[:3] + profiles[:1], False]
        for bad in ('', 'bad id', None):
            cases.append([dict(profiles[0], thumb_media_id=bad)] + profiles[1:])
        missing = rotation()
        missing[1]['cover_info']['crop_percent_list'].pop()
        cases.append(missing)
        invalid = rotation()
        invalid[2]['cover_info']['crop_percent_list'][1]['x2'] = '1.1'
        cases.append(invalid)
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ValueError):
                PublisherSettings(**{**vars(self.settings), 'offer_cover_rotation': value})
        reversed_crops = rotation()
        reversed_crops[1]['cover_info']['crop_percent_list'].reverse()
        cfg = PublisherSettings(**{**vars(self.settings), 'offer_cover_rotation': reversed_crops})
        self.assertEqual(cfg.offer_cover_rotation, profiles)

    def test_offer_drafts_use_separate_covers_and_email_continues_when_pool_is_exhausted(self):
        self.enable();self.settings.thumb_media_id='primary-cover'
        alternate=self.root/'alternate.jpg';alternate.write_bytes(b'distinct-cover-fixture')
        self.settings.offer_cover_paths=[str(alternate)]
        self.publisher=Publisher(self.settings,preparer=self.preparer,deliverer=self.sender)
        for number in range(1,4):
            self.add(number,episode_id=f'ipo-{number:05d}-2026-11-27-0123456789ab')
        self.assertEqual([r['status'] for r in self.publisher.cycle()['results']],['delivered','delivered'])
        last=self.publisher.cycle()['results'][0]
        self.assertEqual((last['status'],last['reason']),('deferred','offer_cover_pool_exhausted'))
        self.assertEqual(self.sender.email.call_count,3)
        first,second=self.sender.draft.call_args_list
        self.assertNotEqual(first.args[0]['event_id'],second.args[0]['event_id'])
        self.assertEqual(first.kwargs,{'update_existing':True,'thumb_media_id':'primary-cover'})
        self.assertEqual(second.kwargs,{'update_existing':True,'cover_path':str(alternate.resolve()),'cover_authorized':True})

    def test_verified_quota_deferral_persists_retry_and_stops_cycle(self):
        first = self.add(1); self.add(2)
        now = time.time(); reset = now + 300
        observation = {'allowed': False, 'limit_id': 'codex', 'observed_at': now,
            'blocking_resets_at': reset, 'reserve': .2, 'defer_reason': 'quota_reserve',
            'blocking_windows': [{'usedPercent': 85, 'windowDurationMins': 300, 'resetsAt': reset}]}
        self.preparer.side_effect = QuotaDeferred(observation)
        results = self.publisher.cycle()['results']
        self.assertEqual(len(results), 1); self.assertEqual(results[0]['status'], 'deferred')
        self.assertEqual(self.preparer.call_count, 1)
        with self.publisher.store.connect() as c:
            row = c.execute('SELECT retry_at FROM publication_runs WHERE research_id=?', (first,)).fetchone()
        self.assertEqual(row['retry_at'], reset + 120)
        self.preparer.side_effect = self.prepare
        self.assertEqual(self.publisher.cycle()['results'][0]['status'], 'prepared')
        self.assertEqual(self.preparer.call_count, 2)
        stop = threading.Event(); stop.set()
        self.assertEqual(self.publisher.run_loop(stop)['cycles'], 0)
        self.assertEqual(self.preparer.call_count, 2)

    def test_delivery_requires_explicit_acceptance(self):
        self.add(1); self.settings.enable_deliveries = True
        self.assertEqual(self.publisher.cycle()['reason'], 'real_delivery_acceptance_required')
        self.preparer.assert_not_called(); self.sender.email.assert_not_called()

    def test_preparation_failure_does_not_block_other_jobs(self):
        self.add(1); self.add(2)
        def fail_first(job, **kwargs):
            if int(job.name, 16) == 1: raise RuntimeError('private diagnostic')
            return self.prepare(job)
        self.preparer.side_effect = fail_first
        result = self.publisher.cycle()['results']
        self.assertEqual([row['status'] for row in result], ['blocked', 'prepared'])
        self.assertNotIn('private diagnostic', json.dumps(result))

    def test_unverified_quota_deferral_is_blocked_without_unbounded_retry(self):
        self.add(1)
        self.preparer.side_effect = QuotaDeferred({'allowed': False})
        self.assertEqual(self.publisher.cycle()['results'][0]['status'], 'blocked')
        self.assertEqual(self.publisher.cycle()['results'], [])
        self.assertEqual(self.preparer.call_count, 1)
