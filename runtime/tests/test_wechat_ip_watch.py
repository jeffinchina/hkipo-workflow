from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from hkipo.delivery import BeforeArticleDelivery, DeliveryError, fingerprint, sha
from hkipo.store import StateStore
from hkipo.wechat_ip_watch import WeChatIPWatch


class WhitelistError(DeliveryError):
    errcode = 40164
    required_ips = ('203.0.113.9',)


class IPWatchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = StateStore(self.root / 'state.sqlite3')
        self.config = self.root / 'private.json'
        self.value = {'email': {'smtp_host': 'mail.example.test', 'smtp_port': 465,
                                'user': 'sender@example.test', 'password': 'fixture-secret',
                                'recipients': ['reader@example.test', 'reviewer@example.test']},
                      'wechat': {'appid': 'fixture-account', 'appsecret': 'fixture-secret'}}
        self.save_config()
        self.sender = Mock(side_effect=lambda cfg, msg, to:
                           {'smtp_accepted': True, 'message_id': str(msg['Message-ID'])})
        self.now = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc)
        self.client = Mock()
        self.client.token.return_value = 'TOKEN_VALUE_NEVER_PERSISTED'
        self.watch = self.worker()

    def save_config(self):
        self.config.write_text(json.dumps(self.value))

    def worker(self, authorized=True, **kwargs):
        # Short custom intervals isolate delivery/recovery safety checks below.
        # Separate boundary tests exercise the production five-hour defaults.
        kwargs.setdefault('probe_interval', 60)
        kwargs.setdefault('idle_probe_interval', 300)
        kwargs.setdefault('baseline_ips', ['203.0.113.1'])
        return WeChatIPWatch(self.store, self.config, sender=self.sender,
                             authorized=authorized, **kwargs)

    def test_import_constructor_and_idle_probe_do_not_read_private_config_or_call_api(self):
        with patch('hkipo.wechat_ip_watch.load_private_config', side_effect=AssertionError('must remain lazy')):
            watch = WeChatIPWatch(self.store, '/never/read/private.json', authorized=True)
            self.assertEqual(watch.probe(self.client, now=self.now)['status'], 'idle')
        self.sender.assert_not_called(); self.client.token.assert_not_called()

    def test_immediate_configured_recipients_and_dedup_survive_restart(self):
        first = self.watch.blocked(['2001:db8::1', '203.0.113.8'], 'a' * 64, 'event-1', self.now)
        self.assertEqual(first['notification']['status'], 'confirmed')
        cfg, message, target = self.sender.call_args.args
        self.assertEqual(target, ['reader@example.test', 'reviewer@example.test'])
        self.assertIn('40164', message.get_content())
        self.assertIn('203.0.113.8', message.get_content())
        self.assertIn('2001:db8::1', message.get_content())
        self.assertNotIn('fixture-account', message.get_content())
        self.assertEqual(str(message['To']), 'reader@example.test, reviewer@example.test')
        again = self.worker().blocked(['203.0.113.8', '2001:0db8:0:0:0:0:0:1'],
                                      'b' * 64, 'event-2', self.now + timedelta(seconds=1))
        self.assertEqual(again['episode_id'], first['episode_id'])
        self.sender.assert_called_once()
        self.assertEqual(len(self.watch.state()), 1)

    def test_unauthorized_block_persists_without_external_actions(self):
        watch = self.worker(authorized=False)
        result = watch.blocked(['203.0.113.8'], 'a' * 64, now=self.now)
        self.assertEqual(result['notification']['status'], 'disabled')
        with patch('hkipo.wechat_ip_watch.load_private_config', side_effect=AssertionError('no network setup')):
            self.assertEqual(watch.probe(self.client, self.now + timedelta(minutes=1))['status'], 'disabled')
        self.assertEqual(watch.state()[0]['status'], 'blocked')
        self.sender.assert_not_called(); self.client.token.assert_not_called()
        # Later explicit authorization sends the pending alert once.
        self.worker().probe(self.client, now=self.now + timedelta(seconds=5))
        self.sender.assert_called_once(); self.client.token.assert_not_called()

    def test_probe_waits_sixty_seconds_then_recovers_all_associated_jobs(self):
        self.watch.blocked(['203.0.113.8'], 'b' * 64, 'event-1', self.now)
        self.watch.blocked(['203.0.113.8'], 'a' * 64, 'event-2', self.now)
        self.assertEqual(self.watch.probe(self.client, self.now + timedelta(seconds=59))['status'], 'blocked')
        self.client.token.assert_not_called()
        result = self.worker().probe(self.client, self.now + timedelta(seconds=60))
        self.assertEqual(result['status'], 'recovered')
        self.assertEqual(result['verification'], 'verified_access_restored')
        self.assertEqual(result['recovered_research_ids'], ['a' * 64, 'b' * 64])
        self.client.token.assert_called_once_with(self.value['wechat'])
        self.client.call.assert_not_called()
        self.assertEqual(self.watch.state()[0]['error'], 'token_probe_succeeded')
        self.assertEqual(self.worker().probe(self.client, self.now + timedelta(seconds=120))['status'], 'idle')
        self.client.token.assert_called_once(); self.sender.assert_called_once()
        self.assertNotIn('TOKEN_VALUE_NEVER_PERSISTED', json.dumps(self.watch.state()))
        self.assertNotIn('fixture-secret', json.dumps(result))

    def test_explicitly_unsent_mail_retries_after_interval_without_stranding_reservation(self):
        self.sender.side_effect = BeforeArticleDelivery('fixture connection unavailable')
        first = self.watch.blocked(['203.0.113.8'], now=self.now)
        self.assertEqual(first['notification']['status'], 'retryable')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM deliveries').fetchone()[0], 0)
        self.worker().blocked(['203.0.113.8'], now=self.now + timedelta(seconds=59))
        self.sender.assert_called_once()
        self.sender.side_effect = lambda cfg, msg, to: {'smtp_accepted': True, 'message_id': str(msg['Message-ID'])}
        result = self.worker().blocked(['203.0.113.8'], now=self.now + timedelta(seconds=60))
        self.assertEqual(result['notification']['status'], 'confirmed')
        self.assertEqual(self.sender.call_count, 2)

    def test_unknown_mail_outcome_never_resends_even_after_recipient_change(self):
        self.sender.side_effect = RuntimeError('PRIVATE_TRANSPORT_DETAIL')
        result = self.watch.blocked(['203.0.113.8'], 'a' * 64, now=self.now)
        self.assertEqual(result['notification']['status'], 'needs_reconciliation')
        self.value['email']['recipients'] = ['changed@example.test']; self.save_config()
        result = self.worker().blocked(['203.0.113.8'], now=self.now + timedelta(minutes=3))
        self.assertEqual(result['notification']['status'], 'needs_reconciliation')
        self.sender.assert_called_once()
        result = self.watch.probe(self.client, self.now + timedelta(minutes=3))
        self.assertEqual(result['status'], 'recovered')
        self.assertEqual(result['notification'][0]['status'], 'needs_reconciliation')
        self.assertNotIn('PRIVATE_TRANSPORT_DETAIL', json.dumps(result))

    def test_config_failure_is_retryable_and_does_not_reserve_mail(self):
        self.value['email'].pop('password'); self.save_config()
        result = self.watch.blocked(['203.0.113.8'], now=self.now)
        self.assertEqual(result['notification']['status'], 'retryable')
        self.sender.assert_not_called()
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM deliveries').fetchone()[0], 0)

    def test_non_whitelist_token_error_cannot_become_recovery_or_expose_secrets(self):
        self.watch.blocked(['203.0.113.8'], 'a' * 64, now=self.now)
        self.client.token.side_effect = DeliveryError('wechat_api_error_40013')
        result = self.watch.probe(self.client, self.now + timedelta(seconds=60))
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['errcode'], 40013)
        self.assertEqual(result['recovered_research_ids'], [])
        self.assertEqual(self.watch.state()[0]['status'], 'blocked')
        self.client.token.side_effect = RuntimeError('url?appsecret=PRIVATE_SECRET&access_token=PRIVATE_TOKEN')
        result = self.watch.probe(self.client, self.now + timedelta(seconds=120))
        self.assertEqual(result['error'], 'wechat_token_probe_failed')
        self.assertNotIn('PRIVATE_', json.dumps(result) + json.dumps(self.watch.state()))

    def test_changed_ip_alerts_immediately_and_success_recovers_all_account_episodes(self):
        self.watch.blocked(['203.0.113.8'], 'a' * 64, now=self.now)
        self.client.token.side_effect = WhitelistError('wechat_api_error_40164')
        result = self.watch.probe(self.client, self.now + timedelta(seconds=60))
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(len(self.watch.state()), 2)
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual({tuple(r['required_ips']) for r in self.watch.state()},
                         {('203.0.113.8',), ('203.0.113.9',)})
        self.client.token.side_effect = None
        result = self.watch.probe(self.client, self.now + timedelta(seconds=120))
        self.assertEqual(result['recovered_research_ids'], ['a' * 64])
        self.assertEqual({r['status'] for r in self.watch.state()}, {'recovered'})

    def test_same_ip_after_verified_recovery_is_not_a_new_ip_alert(self):
        first = self.watch.blocked(['203.0.113.8'], now=self.now)
        self.watch.probe(self.client, self.now + timedelta(seconds=60))
        second = self.worker().blocked(['203.0.113.8'], now=self.now + timedelta(seconds=120))
        self.assertNotEqual(first['episode_id'], second['episode_id'])
        self.sender.assert_called_once()
        self.assertTrue(second['notification']['status'].startswith('suppressed'))
        self.assertEqual(len(self.watch.state()), 2)

    def test_user_confirmation_only_requests_real_probe(self):
        self.watch.blocked(['203.0.113.8'], 'a' * 64, now=self.now)
        result = self.watch.confirm_updated(['203.0.113.8'], self.now + timedelta(seconds=5))
        self.assertEqual(result['status'], 'verification_pending')
        self.assertEqual(self.watch.state()[0]['status'], 'blocked')
        self.client.token.side_effect = WhitelistError('wechat_api_error_40164')
        result = self.watch.probe(self.client, self.now + timedelta(seconds=5))
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['recovered_research_ids'], [])
        self.assertIsNotNone(self.watch.state()[0]['user_confirmed_at'])

    def test_account_switch_does_not_recover_other_accounts(self):
        self.watch.blocked(['203.0.113.8'], 'a' * 64, now=self.now)
        original = sha(self.value['wechat']['appid'].encode())
        self.value['wechat']['appid'] = 'another-fixture-account'; self.save_config()
        self.assertEqual(self.watch.probe(self.client, self.now + timedelta(seconds=60))['status'], 'idle')
        self.client.token.assert_not_called()
        self.watch.blocked(['203.0.113.9'], 'b' * 64, now=self.now + timedelta(seconds=60))
        result = self.watch.probe(self.client, self.now + timedelta(seconds=120))
        self.assertEqual(result['recovered_research_ids'], ['b' * 64])
        self.assertEqual(next(r for r in self.watch.state() if r['account_sha256'] == original)['status'], 'blocked')
        with self.assertRaises(ValueError):
            self.watch.token_restored(account=original, now=self.now)

    def test_late_confirmation_records_latest_recovery_without_reprobe_or_resend(self):
        first = self.watch.blocked(['203.0.113.8'], now=self.now)
        self.watch.probe(self.client, self.now + timedelta(seconds=60))
        latest = self.watch.blocked(['203.0.113.8'], now=self.now + timedelta(seconds=120))
        self.watch.probe(self.client, self.now + timedelta(seconds=180))
        before = {row['episode_id']: row for row in self.watch.state()}
        token_calls, mail_calls = self.client.token.call_count, self.sender.call_count
        confirmed_at = self.now + timedelta(seconds=200)
        result = self.worker().confirm_updated(['203.0.113.8'], confirmed_at)
        self.assertEqual(result['status'], 'access_already_verified')
        self.assertEqual(result['episodes'], 1)
        self.assertEqual(result['recovered_research_ids'], [])
        after = {row['episode_id']: row for row in self.watch.state()}
        expected = {key: dict(value) for key, value in before.items()}
        expected[latest['episode_id']]['user_confirmed_at'] = confirmed_at.timestamp()
        self.assertEqual(after, expected)
        self.assertIsNone(after[first['episode_id']]['user_confirmed_at'])
        self.assertEqual(self.client.token.call_count, token_calls)
        self.assertEqual(self.sender.call_count, mail_calls)

    def test_new_block_confirmation_leaves_history_and_wrong_ip_untouched(self):
        first = self.watch.blocked(['203.0.113.8'], now=self.now)
        self.watch.probe(self.client, self.now + timedelta(seconds=60))
        latest = self.watch.blocked(['203.0.113.8'], now=self.now + timedelta(seconds=120))
        before = {row['episode_id']: row for row in self.watch.state()}
        token_calls, mail_calls = self.client.token.call_count, self.sender.call_count
        missing = self.watch.confirm_updated(['203.0.113.99'], self.now + timedelta(seconds=125))
        self.assertEqual(missing['status'], 'no_matching_episode')
        self.assertEqual(missing['episodes'], 0)
        self.assertEqual({row['episode_id']: row for row in self.watch.state()}, before)
        confirmed_at = self.now + timedelta(seconds=130)
        result = self.watch.confirm_updated(['203.0.113.8'], confirmed_at)
        self.assertEqual(result['status'], 'verification_pending')
        self.assertEqual(result['episodes'], 1)
        after = {row['episode_id']: row for row in self.watch.state()}
        expected = {key: dict(value) for key, value in before.items()}
        expected[latest['episode_id']].update(user_confirmed_at=confirmed_at.timestamp(),
                                            next_probe_at=confirmed_at.timestamp())
        self.assertEqual(after, expected)
        self.assertEqual(after[first['episode_id']]['status'], 'recovered')
        self.assertEqual(after[latest['episode_id']]['status'], 'blocked')
        self.assertEqual(self.client.token.call_count, token_calls)
        self.assertEqual(self.sender.call_count, mail_calls)

    def test_validation_rejects_raw_error_text_and_unsafe_ids(self):
        for value in [['203.0.113.8?secret=unsafe'], ['invalid IP text'], ['fe80::1%en0'], {'ip': '203.0.113.8'}]:
            with self.assertRaises(ValueError): self.watch.blocked(value, now=self.now)
        with self.assertRaises(ValueError): self.watch.blocked(['203.0.113.8'], research_id='private/title\nbody', now=self.now)
        with self.assertRaises(ValueError): self.worker(probe_interval=18001)
        with self.assertRaises(ValueError): self.worker(probe_interval=False)
        self.sender.assert_not_called()

    def test_idle_monitor_detects_new_ip_without_articles_and_then_recovers(self):
        watch = self.worker(monitor_idle=True)
        self.client.token.side_effect = WhitelistError('wechat_api_error_40164')
        result = watch.probe(self.client, self.now)
        self.assertEqual(result['status'], 'blocked')
        self.assertTrue(result['idle_probe'])
        self.assertEqual(result['required_ips'], ['203.0.113.9'])
        self.assertEqual(result['notification']['status'], 'confirmed')
        self.sender.assert_called_once(); self.client.token.assert_called_once()
        # A block uses the shorter recovery interval, even with no linked jobs.
        watch.probe(self.client, self.now + timedelta(seconds=59))
        self.client.token.assert_called_once()
        self.client.token.side_effect = None
        result = self.worker(monitor_idle=True).probe(self.client, self.now + timedelta(seconds=60))
        self.assertEqual(result['status'], 'recovered')
        self.assertEqual(result['recovered_research_ids'], [])
        self.assertEqual(watch.state()[0]['error'], 'token_probe_succeeded')
        self.sender.assert_called_once()

    def test_idle_monitor_interval_persists_through_restart(self):
        watch = self.worker(monitor_idle=True)
        self.assertEqual(watch.probe(self.client, self.now)['status'], 'healthy')
        result = self.worker(monitor_idle=True).probe(self.client, self.now + timedelta(seconds=299))
        self.assertEqual(result['status'], 'healthy')
        self.client.token.assert_called_once()
        self.worker(monitor_idle=True).probe(self.client, self.now + timedelta(seconds=300))
        self.assertEqual(self.client.token.call_count, 2)
        self.sender.assert_not_called()
        with self.store.connect() as db:
            saved = [dict(row) for row in db.execute('SELECT * FROM wechat_ip_watch_health')]
        self.assertNotIn('TOKEN_VALUE_NEVER_PERSISTED', json.dumps(saved))
        self.assertNotIn('fixture-account', json.dumps(saved))

    def test_idle_monitor_unauthorized_is_lazy_and_non_40164_is_not_whitelist_recovery(self):
        with patch('hkipo.wechat_ip_watch.load_private_config', side_effect=AssertionError('must not read')):
            result = self.worker(authorized=False, monitor_idle=True).probe(self.client, self.now)
        self.assertEqual(result['status'], 'disabled')
        self.client.token.assert_not_called()
        self.client.token.side_effect = DeliveryError('wechat_api_error_40013')
        result = self.worker(monitor_idle=True).probe(self.client, self.now)
        self.assertEqual(result['status'], 'unhealthy')
        self.assertEqual(result['errcode'], 40013)
        self.assertEqual(self.watch.state(), [])
        self.sender.assert_not_called()

    def test_recovery_candidates_survive_restart_but_new_block_prevents_stale_wakeup(self):
        self.assertEqual(self.watch.recovery_candidates(), [])
        self.watch.blocked(['203.0.113.8'], 'a' * 64, now=self.now)
        self.watch.probe(self.client, self.now + timedelta(seconds=60))
        self.assertEqual(self.worker().recovery_candidates(), ['a' * 64])
        # Simulates a crash after recovery commit but before publication wake-up.
        self.assertEqual(self.worker().recovery_candidates(), ['a' * 64])
        with patch('hkipo.wechat_ip_watch.load_private_config', side_effect=AssertionError('disabled is lazy')):
            self.assertEqual(self.worker(authorized=False).recovery_candidates(), [])
        self.watch.blocked(['203.0.113.9'], 'b' * 64, now=self.now + timedelta(seconds=120))
        self.assertEqual(self.worker().recovery_candidates(), [])
        self.watch.probe(self.client, self.now + timedelta(seconds=180))
        self.assertEqual(self.worker().recovery_candidates(), ['a' * 64, 'b' * 64])


    def test_five_hour_idle_default_survives_restart_and_sends_no_heartbeat(self):
        watch = WeChatIPWatch(self.store, self.config, sender=self.sender,
                              authorized=True, monitor_idle=True,
                              baseline_ips=['203.0.113.1'])
        self.assertEqual(watch.probe_interval, 18000)
        self.assertEqual(watch.idle_probe_interval, 18000)
        self.assertEqual(watch.probe(self.client, self.now)['status'], 'healthy')
        restarted = WeChatIPWatch(self.store, self.config, sender=self.sender,
                                  authorized=True, monitor_idle=True)
        restarted.probe(self.client, self.now + timedelta(seconds=17999))
        self.client.token.assert_called_once()
        result = restarted.probe(self.client, self.now + timedelta(seconds=18000))
        self.assertEqual(result['status'], 'healthy')
        self.assertEqual(self.client.token.call_count, 2)
        self.sender.assert_not_called()
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM wechat_ip_watch_health').fetchone()
        self.assertEqual(row['next_probe_at'] - row['last_probe_at'], 18000)

    def test_five_hour_blocked_default_does_not_reprobe_early(self):
        watch = WeChatIPWatch(self.store, self.config, sender=self.sender,
                              authorized=True, baseline_ips=['203.0.113.1'])
        watch.blocked(['203.0.113.8'], 'a' * 64, now=self.now)
        restarted = WeChatIPWatch(self.store, self.config, sender=self.sender,
                                  authorized=True)
        restarted.probe(self.client, self.now + timedelta(seconds=17999))
        self.client.token.assert_not_called()
        result = restarted.probe(self.client, self.now + timedelta(seconds=18000))
        self.assertEqual(result['status'], 'recovered')
        self.client.token.assert_called_once()
        self.sender.assert_called_once()

    def test_confirmation_requests_immediate_real_probe_before_five_hours(self):
        watch = WeChatIPWatch(self.store, self.config, sender=self.sender,
                              authorized=True, baseline_ips=['203.0.113.1'])
        watch.blocked(['203.0.113.8'], now=self.now)
        self.client.token.side_effect = WhitelistError('wechat_api_error_40164')
        confirmed_at = self.now + timedelta(seconds=10)
        watch.confirm_updated(['203.0.113.8'], confirmed_at)
        self.assertEqual(watch.state()[0]['status'], 'blocked')
        result = watch.probe(self.client, confirmed_at)
        self.client.token.assert_called_once()
        self.assertEqual(result['status'], 'blocked')
        self.assertIsNone(watch.state()[0]['recovered_at'])

    def test_same_or_unknown_ip_is_silent_even_when_polled_again(self):
        same = self.watch.blocked(['203.0.113.1'], now=self.now)
        unknown = self.watch.blocked([], now=self.now)
        self.assertTrue(same['notification']['status'].startswith('suppressed'))
        self.assertTrue(unknown['notification']['status'].startswith('suppressed'))
        self.client.token.side_effect = WhitelistError('wechat_api_error_40164')
        self.client.token.side_effect.required_ips = ('203.0.113.1',)
        self.worker().probe(self.client, self.now + timedelta(seconds=60))
        self.sender.assert_not_called()

    def test_cold_start_without_baseline_only_records_first_observation(self):
        watch = self.worker(baseline_ips=None)
        first = watch.blocked(['203.0.113.8'], now=self.now)
        self.assertTrue(first['notification']['status'].startswith('suppressed'))
        self.worker(baseline_ips=None).blocked(['203.0.113.8'], now=self.now + timedelta(seconds=1))
        self.sender.assert_not_called()
        changed = self.worker(baseline_ips=None).blocked(['203.0.113.9'], now=self.now + timedelta(seconds=2))
        self.assertEqual(changed['notification']['status'], 'confirmed')
        self.sender.assert_called_once()
        # The original baseline was never notified. A later observed return to
        # it is a real change and may receive its first pending-IP alert.
        returned = self.worker(baseline_ips=None).blocked(['203.0.113.8'], now=self.now + timedelta(seconds=3))
        self.assertEqual(returned['notification']['status'], 'confirmed')
        self.assertEqual(self.sender.call_count, 2)

    def test_new_ip_only_once_across_restart_and_overlapping_groups(self):
        self.watch.blocked(['203.0.113.8'], now=self.now)
        second = self.worker().blocked(['203.0.113.8', '203.0.113.9'], now=self.now + timedelta(seconds=1))
        self.assertEqual(second['notification']['status'], 'confirmed')
        message = self.sender.call_args.args[1].get_content()
        self.assertIn('203.0.113.9', message)
        self.assertNotIn('203.0.113.8', message)
        self.worker().blocked(['203.0.113.9', '203.0.113.8'], now=self.now + timedelta(seconds=2))
        self.assertEqual(self.sender.call_count, 2)

    def test_existing_user_confirmed_recovery_supplies_migration_baseline(self):
        store = StateStore(self.root / 'legacy.sqlite3')
        account = sha(self.value['wechat']['appid'].encode())
        with store.connect() as db:
            db.execute("""CREATE TABLE wechat_ip_watch (
                episode_id TEXT PRIMARY KEY, account_sha256 TEXT NOT NULL,
                ip_key TEXT NOT NULL, required_ips TEXT NOT NULL,
                status TEXT NOT NULL, opened_at REAL NOT NULL,
                last_seen_at REAL NOT NULL, last_probe_at REAL,
                next_probe_at REAL NOT NULL, recovered_at REAL,
                user_confirmed_at REAL, last_error TEXT NOT NULL,
                notification_status TEXT NOT NULL, notification_retry_at REAL)""")
            db.execute('INSERT INTO wechat_ip_watch VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       ('legacy', account, fingerprint(['203.0.113.8']), json.dumps(['203.0.113.8']),
                        'recovered', self.now.timestamp() - 300, self.now.timestamp() - 200,
                        self.now.timestamp() - 100, self.now.timestamp() - 40,
                        self.now.timestamp() - 100, self.now.timestamp() - 50,
                        'token_probe_succeeded', 'confirmed', None))
        watch = WeChatIPWatch(store, self.config, sender=self.sender, authorized=True)
        same = watch.blocked(['203.0.113.8'], now=self.now)
        self.assertTrue(same['notification']['status'].startswith('suppressed'))
        self.sender.assert_not_called()
        changed = watch.blocked(['203.0.113.9'], now=self.now + timedelta(seconds=1))
        self.assertEqual(changed['notification']['status'], 'confirmed')
        self.sender.assert_called_once()


if __name__ == '__main__':
    unittest.main()
