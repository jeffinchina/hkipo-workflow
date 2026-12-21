"""Offline integration checks for prompt IP-whitelist recovery and delivery fencing."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from hkipo.delivery import Deliverer
from hkipo.publisher import Publisher, PublisherSettings


class PublisherIPWatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.research = self.root / 'research'
        self.research.mkdir()
        self.settings = PublisherSettings(
            str(self.root / 'publisher'), str(self.root / 'state.db'),
            str(self.research), '/never/read/private.json',
            enable_deliveries=True, production_accepted=True)
        self.watch = Mock()
        self.watch.probe.return_value = {'status': 'idle', 'recovered_research_ids': []}
        self.watch.recovery_candidates.return_value = []
        self.watch.blocked.return_value = {'status': 'blocked', 'notification': {'status': 'confirmed'}}
        self.sender = Mock()
        self.sender.email.return_value = {'status': 'already_confirmed'}
        self.sender.draft.return_value = {'status': 'confirmed'}
        self.preparer = Mock(side_effect=self.prepare)
        self.publisher = Publisher(self.settings, preparer=self.preparer,
                                   deliverer=self.sender, ip_watch=self.watch)

    def prepare(self, job, **kwargs):
        return {'event_id': 'event-' + job.name, 'request_id': 'request-1'}

    def add_job(self, number):
        rid = f'{number:064x}'
        job = self.research / rid
        job.mkdir()
        (job / 'status.json').write_text(json.dumps({
            'status': 'ready_for_delivery', 'request_id': 'request-1'}))
        payload = {'event': {'event_id': 'event-' + rid,
                             'source_event_ids': ['source-' + rid]},
                   'writer_result': {'request_id': 'request-1'}}
        with self.publisher.store.connect() as db:
            db.execute('INSERT INTO events VALUES(?,?,?,?)',
                       ('source-' + rid, '{}', 0, str(number)))
            db.execute('INSERT INTO jobs(event_id,status,updated_at) VALUES(?,?,?)',
                       ('source-' + rid, 'ready_for_delivery', str(number)))
            db.execute('INSERT INTO research_runs VALUES(?,?,?,?)',
                       (rid, json.dumps(payload), 'ready_for_delivery', f'{number:03}'))
        return rid

    def defer(self, rid, reason, *, error='wechat_ip_whitelist_required', status='deferred'):
        retry = time.time() + 1800
        report = {'reason': reason, 'email': {'status': 'confirmed'},
                  'draft': {'status': 'retryable', 'error': error}}
        self.publisher._record(rid, status, report, retry)
        return retry

    @staticmethod
    def ip_block():
        return {'status': 'retryable', 'error': 'wechat_ip_whitelist_required',
                'errcode': 40164, 'required_ips': ['203.0.113.7']}

    def publication(self, rid):
        with self.publisher.store.connect() as db:
            return dict(db.execute('SELECT * FROM publication_runs WHERE research_id=?',
                                   (rid,)).fetchone())

    def test_five_hour_setting_is_passed_to_both_periodic_probes(self):
        with patch('hkipo.publisher.WeChatIPWatch') as factory:
            publisher = Publisher(self.settings, preparer=self.preparer, deliverer=self.sender)
            publisher._ip_monitor()
        self.assertEqual(factory.call_args.kwargs['probe_interval'], 18000)
        self.assertEqual(factory.call_args.kwargs['idle_probe_interval'], 18000)
        self.assertTrue(factory.call_args.kwargs['monitor_idle'])
        with self.assertRaises(ValueError):
            PublisherSettings(str(self.root), str(self.root / 'bad.db'),
                              str(self.research), '/unused', ip_check_interval_seconds=True)

    def test_ip_and_smtp_outages_never_delay_mail_or_reprobe_a_held_draft(self):
        rid=self.add_job(1)
        self.sender.email.side_effect=[{'status':'retryable'},{'status':'retryable'},
                                       {'status':'confirmed'},{'status':'already_confirmed'}]
        self.sender.draft.side_effect=[self.ip_block(),{'status':'confirmed'}]
        for i,delay in enumerate((60,300,18000)):
            if i:
                self.watch.probe.return_value={'status':'blocked','recovered_research_ids':[]}
                with self.publisher.store.connect() as db:
                    db.execute('UPDATE publication_runs SET retry_at=0 WHERE research_id=?',(rid,))
            result=self.publisher.cycle()['results'][0]
            self.assertEqual(result['reason'],'smtp_preflight_retry' if i<2 else 'wechat_ip_whitelist_required')
            self.assertAlmostEqual(result['retry_at']-time.time(),delay,delta=2)
            self.assertEqual(self.sender.draft.call_count, int(i == 2))
            self.assertEqual(self.watch.blocked.call_count, int(i == 2))
        self.assertEqual(self.sender.email.call_count,3)
        self.watch.probe.return_value={'status':'recovered','recovered_research_ids':[rid]}
        self.assertEqual(self.publisher.cycle()['results'][0]['status'],'delivered')
        self.assertEqual(self.sender.draft.call_count,2)

    def test_legacy_combined_wait_preserves_smtp_timer_until_email_confirmed(self):
        rid = self.add_job(1)
        previous = {'reason': 'smtp_preflight_retry', 'mail_pending_with_ip': True,
                    'recovery_attempt': 1, 'email': {'status': 'retryable'}, 'draft': self.ip_block()}
        self.publisher._record(rid, 'deferred', previous, 0)
        self.watch.probe.return_value = {'status': 'blocked', 'recovered_research_ids': []}
        self.sender.email.side_effect = [{'status': 'retryable'}, {'status': 'confirmed'}]
        for delay, reason in ((300, 'smtp_preflight_retry'), (18000, 'wechat_ip_whitelist_required')):
            with self.publisher.store.connect() as db:
                db.execute('UPDATE publication_runs SET retry_at=0 WHERE research_id=?', (rid,))
            result = self.publisher.cycle()['results'][0]
            self.assertEqual(result['reason'], reason)
            self.assertAlmostEqual(result['retry_at'] - time.time(), delay, delta=2)
        self.assertEqual(self.sender.email.call_count, 2)
        self.sender.draft.assert_not_called()
        self.watch.blocked.assert_not_called()

    def test_ip_recovery_never_retries_uncertain_mail_from_legacy_mixed_failure(self):
        rid = self.add_job(1)
        previous = {'reason': 'wechat_ip_whitelist_required',
                    'email': {'status': 'needs_reconciliation'}, 'draft': self.ip_block()}
        self.publisher._record(rid, 'deferred', previous, time.time() + 18000)
        self.watch.probe.return_value = {'status': 'recovered', 'recovered_research_ids': [rid]}
        result = self.publisher.cycle()['results'][0]
        self.assertEqual(result['status'], 'needs_attention')
        self.assertIsNone(self.publication(rid)['retry_at'])
        self.assertEqual(self.publisher.cycle()['results'], [])
        self.sender.email.assert_not_called()
        self.sender.draft.assert_not_called()

    def test_known_ip_wait_cannot_bypass_five_hours_via_draft_retry(self):
        rid = self.add_job(1)
        self.sender.draft.return_value = self.ip_block()
        before = time.time()
        self.publisher.cycle()
        self.assertGreaterEqual(self.publication(rid)['retry_at'], before + 18000)
        self.assertLess(self.publication(rid)['retry_at'], time.time() + 18001)
        with self.publisher.store.connect() as db:
            db.execute('UPDATE publication_runs SET retry_at=0 WHERE research_id=?', (rid,))
        self.watch.probe.return_value = {'status': 'blocked', 'recovered_research_ids': []}
        second = self.publisher.cycle()
        self.assertEqual(second['results'][0]['reason'], 'wechat_ip_whitelist_required')
        self.sender.draft.assert_called_once()
        self.sender.email.assert_called_once()
        self.assertGreater(self.publication(rid)['retry_at'], time.time() + 17999)

    def test_legacy_ip_wait_also_obeys_periodic_interval_while_blocked(self):
        rid = self.add_job(1)
        self.defer(rid, 'delivery_preflight_retry', error='wechat_token_unavailable')
        with self.publisher.store.connect() as db:
            db.execute('UPDATE publication_runs SET retry_at=0 WHERE research_id=?', (rid,))
        self.watch.probe.return_value = {'status': 'blocked', 'recovered_research_ids': []}
        result = self.publisher.cycle()
        self.assertEqual(result['results'][0]['reason'], 'wechat_ip_whitelist_required')
        self.preparer.assert_not_called()
        self.sender.draft.assert_not_called()
        self.assertGreater(self.publication(rid)['retry_at'], time.time() + 17999)

    def test_structured_40164_registers_corresponding_publication(self):
        rid = self.add_job(1)
        self.sender.draft.return_value = self.ip_block()
        result = self.publisher.cycle()
        self.assertEqual(result['results'][0]['status'], 'deferred')
        self.assertEqual(result['results'][0]['reason'], 'wechat_ip_whitelist_required')
        args, kwargs = self.watch.blocked.call_args
        self.assertEqual(list(args[0]), ['203.0.113.7'])
        self.assertEqual(kwargs['research_id'], rid)
        self.assertEqual(kwargs['event_id'], 'event-' + rid)
        self.assertIn('ip_whitelist', result)

    def test_recovery_bypasses_long_backoff_in_same_cycle_without_duplicate_article_email(self):
        rid = self.add_job(1)
        smtp = Mock(return_value={'smtp_accepted': True, 'message_id': '<article@example.invalid>'})
        config = {'email': {'smtp_host': 'smtp.example.invalid', 'smtp_port': 465,
                            'user': 'sender@example.invalid', 'password': 'offline-fixture',
                            'recipients': ['author@example.invalid']}}
        sender = Deliverer(self.publisher.store, config=config, smtp_sender=smtp)
        sender.draft = Mock(side_effect=[self.ip_block(), {'status': 'confirmed'}])
        self.publisher.deliverer = sender
        frozen = {'event_id': 'event-' + rid, 'article': {'title': 'Offline fixture'},
                  'text': 'Frozen article body', 'html': '<p>Frozen article body</p>',
                  'files': {'article.docx': b'offline Word fixture'}}
        with patch('hkipo.delivery.verify_release', return_value=frozen), \
             patch('hkipo.delivery.personal_qr_source', return_value='unused-qr-fixture'):
            first = self.publisher.cycle()
            self.assertEqual(first['results'][0]['reason'], 'wechat_ip_whitelist_required')
            with self.publisher.store.connect() as db:
                db.execute('UPDATE publication_runs SET retry_at=? WHERE research_id=?',
                           (time.time() + 1800, rid))
            self.watch.probe.return_value = {'status': 'recovered',
                                            'recovered_research_ids': [rid]}
            recovered = self.publisher.cycle()
        self.assertEqual(recovered['results'][0]['status'], 'delivered')
        self.assertEqual(recovered['results'][0]['email']['status'], 'already_confirmed')
        self.assertEqual(sender.draft.call_count, 2)
        self.assertEqual(smtp.call_count, 1)
        with self.publisher.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deliveries WHERE channel='email' "
                                        "AND status='confirmed'").fetchone()[0], 1)

    def test_still_blocked_probe_does_not_retry_draft_before_backoff(self):
        rid = self.add_job(1)
        retry = self.defer(rid, 'wechat_ip_whitelist_required')
        self.watch.probe.return_value = {'status': 'blocked', 'recovered_research_ids': []}
        result = self.publisher.cycle()
        self.assertEqual(result['results'], [])
        self.assertEqual(self.publication(rid)['retry_at'], retry)
        self.watch.probe.assert_called_once()
        self.preparer.assert_not_called()
        self.sender.email.assert_not_called()
        self.sender.draft.assert_not_called()

    def test_recovery_wakes_only_matching_deferred_ip_block_not_other_failures(self):
        recoverable = self.add_job(1)
        renderer = self.add_job(2)
        uncertain = self.add_job(3)
        self.defer(recoverable, 'wechat_ip_whitelist_required')
        renderer_retry = self.defer(renderer, 'word_render_unavailable')
        uncertain_retry = self.defer(uncertain, 'wechat_ip_whitelist_required', status='needs_attention')
        self.watch.probe.return_value = {'status': 'recovered',
                                        'recovered_research_ids': [recoverable, renderer, uncertain]}
        result = self.publisher.cycle()
        self.assertEqual([row['research_id'] for row in result['results']], [recoverable])
        self.assertEqual(self.publication(renderer)['retry_at'], renderer_retry)
        self.assertEqual(self.publication(uncertain)['retry_at'], uncertain_retry)
        self.assertEqual(self.publication(uncertain)['status'], 'needs_attention')
        self.assertEqual(self.sender.draft.call_count, 1)

    def test_legacy_token_preflight_recovers_but_unrelated_generic_retry_stays_deferred(self):
        legacy = self.add_job(1)
        unrelated = self.add_job(2)
        self.defer(legacy, 'delivery_preflight_retry', error='wechat_token_unavailable')
        unrelated_retry = self.defer(unrelated, 'delivery_preflight_retry', error='smtp_delivery_not_started')
        self.watch.probe.return_value = {'status': 'recovered',
                                        'recovered_research_ids': [legacy, unrelated]}
        result = self.publisher.cycle()
        self.assertEqual([row['research_id'] for row in result['results']], [legacy])
        self.assertEqual(self.publication(unrelated)['retry_at'], unrelated_retry)

    def test_persisted_token_recovery_catches_up_after_controller_restart(self):
        rid = self.add_job(1)
        self.defer(rid, 'wechat_ip_whitelist_required')
        self.watch.probe.return_value = {'status': 'idle', 'recovered_research_ids': []}
        self.watch.recovery_candidates.return_value = [rid]
        result = self.publisher.cycle()
        self.assertEqual(result['results'][0]['research_id'], rid)
        self.assertEqual(result['results'][0]['status'], 'delivered')
        self.assertEqual(self.sender.draft.call_count, 1)

    def test_disabled_delivery_prepares_without_probe_or_alert(self):
        self.add_job(1)
        self.settings.enable_deliveries = False
        result = self.publisher.cycle()
        self.assertEqual(result['results'][0]['status'], 'prepared')
        self.watch.probe.assert_not_called()
        self.watch.blocked.assert_not_called()
        self.sender.email.assert_not_called()
        self.sender.draft.assert_not_called()

    def test_unaccepted_delivery_cannot_probe_or_send_ip_alert(self):
        self.add_job(1)
        self.settings.production_accepted = False
        result = self.publisher.cycle()
        self.assertEqual(result['reason'], 'real_delivery_acceptance_required')
        self.watch.probe.assert_not_called()
        self.watch.blocked.assert_not_called()
        self.sender.email.assert_not_called()
        self.sender.draft.assert_not_called()
