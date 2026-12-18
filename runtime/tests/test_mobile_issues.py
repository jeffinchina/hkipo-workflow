"""Synthetic mail, local temporary ledgers and fake WeChat only."""
from email.message import EmailMessage
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from hkipo.delivery import DEFAULT_RECIPIENT, DeliveryError, WeChatIPWhitelistError
from hkipo.mail_reply import MailReplyStore
from hkipo.mail_transport import IntakeError
from hkipo.mobile import MobileWorkflow
from hkipo.mobile_service import MobileService, MobileSettings
from test_mobile import FakeWeChat
from test_grey_covers import covers


class GreyIssueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = self.root / 'config.json'
        config = {'email': {'user': DEFAULT_RECIPIENT, 'password': 'fake', 'smtp_host': 'smtp.example.test',
                            'smtp_port': 465, 'recipients': ['reader@example.test']},
                  'wechat': {'appid': 'fake', 'appsecret': 'fake'}}
        self.cfg.write_text(json.dumps(config))
        self.profile = self.root / 'profile.json'
        self.profile.write_text(json.dumps({'production_accepted': True}))
        self.store = MailReplyStore(self.root / 'intake.sqlite3', [DEFAULT_RECIPIENT])
        self.wechat = FakeWeChat()
        self.sent = []
        self.transport_error = False
        self.factory = lambda db, cfg: MobileWorkflow(db, cfg, smtp_sender=self.smtp, wechat_client=self.wechat)
        self.flow = self.factory(self.store, config)
        self.event = dict(event_id='grey_analysis:test', notification_kind='grey_analysis', issuer='样例公司',
                          stock_code='00123', episode='one', source_url='https://example.test/', images=[],
                          source_time='2026-01-01', first_seen='2026-01-01', brief='test')
        self.flow.register_event(self.event)
        self.store.register_reminder('<grey@example.test>', self.event['event_id'])

    def smtp(self, config, msg, to):
        self.sent.append((msg, to))
        if self.transport_error:
            raise TimeoutError('sensitive error')
        return {'smtp_accepted': True, 'message_id': str(msg['Message-ID'])}

    def reply(self, mid='reply', text='私密内容', thread='grey', sender=DEFAULT_RECIPIENT):
        msg = EmailMessage()
        msg['From'] = sender
        msg['Message-ID'] = f'<{mid}@example.test>'
        msg['In-Reply-To'] = f'<{thread}@example.test>'
        msg.set_content(text)
        return msg

    def cycle(self, *mail, layout='approved_local_layout', poll_failure=False, **settings):
        def poll(db, cfg):
            results = []
            for msg in mail:
                row = db.ingest(msg.as_bytes(), authenticated_sender=DEFAULT_RECIPIENT)
                results.append({k: row.get(k) for k in ('raw_hash', 'status', 'event_id', 'reason')})
            if poll_failure:
                raise IntakeError('imap_fetch_failed')
            return {'status': 'ok', 'results': results}

        def check(path, profile):
            if isinstance(layout, Exception):
                raise layout
            manifest = json.loads((path / 'manifest.json').read_text())
            return {'status': layout, 'approval': dict(manifest, confirmed=True)}

        cfg = MobileSettings(str(self.root), str(self.cfg), str(self.profile),
                             **{'enable_deliveries': True, 'thumb_media_id': 'cover', 'grey_covers': covers(), **settings})
        return MobileService(cfg, poller=poll, flow_factory=self.factory, layout_checker=check).cycle()

    def test_input_problem_only_once_to_author_no_root_or_loop(self):
        mail = self.reply()
        result = self.cycle(mail)
        self.assertEqual(result['grey_issue_mail'][0]['status'], 'confirmed')
        msg, target = self.sent[0]
        self.assertEqual(target, DEFAULT_RECIPIENT)
        self.assertEqual(str(msg['To']), DEFAULT_RECIPIENT)
        self.assertEqual(str(msg['Auto-Submitted']), 'auto-generated')
        self.assertNotIn('In-Reply-To', msg)
        self.assertNotIn('References', msg)
        self.assertNotIn('私密内容', msg.get_content())
        self.assertIn('没有识别到标题', msg.get_content())
        self.assertIn('配图：1', msg.get_content())
        with self.store.connect() as db:
            self.assertFalse(db.execute('SELECT 1 FROM mobile_status_mail').fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM reply_reminders WHERE message_id=?', (str(msg['Message-ID']),)).fetchone())
        msg.replace_header('Message-ID', '<rewritten@example.test>')
        self.cycle(mail, msg)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.wechat.calls)

    def test_configured_issue_recipients_share_alert_only_without_reply_privileges(self):
        data = json.loads(self.cfg.read_text())
        addresses = [DEFAULT_RECIPIENT, 'reader@example.test']
        data['email']['recipients'] = addresses + [addresses[1].upper()]
        self.cfg.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            self.cycle(grey_issues_use_recipients='true')
        mail = self.reply()
        self.cycle(mail, grey_issues_use_recipients=True)
        self.cycle(mail, self.reply('other', sender=addresses[1]), grey_issues_use_recipients=True)
        self.assertEqual(len(self.sent), 1)
        msg, target = self.sent[0]
        self.assertEqual(target, addresses)
        self.assertEqual([a.addr_spec for a in msg['To'].addresses], addresses)
        self.assertEqual(str(msg['From']), DEFAULT_RECIPIENT)
        self.assertNotIn('私密内容', msg.get_content())
        self.assertNotIn('In-Reply-To', msg)
        self.assertNotIn(addresses[1], self.store.allowed)
        self.assertFalse(self.wechat.calls)

    def test_image_mismatch_explains_complete_resubmission(self):
        self.cycle(self.reply(text='标题：样例\n配图：1\n作者正文'))
        body = self.sent[0][0].get_content()
        self.assertIn('配图数量', body)
        self.assertIn('完整正文', body)
        self.assertIn('全部配图', body)
        self.assertEqual(self.wechat.calls, [])

    def test_bad_image_and_overlong_title_give_specific_instructions(self):
        mail = self.reply(text='标题：样例\n作者正文')
        mail.add_attachment(b'invalid image', maintype='image', subtype='png', filename='private.png')
        self.cycle(mail)
        self.assertIn('图片文件', self.sent[0][0].get_content())
        self.assertNotIn('private.png', self.sent[0][0].get_content())
        self.cycle(self.reply('long', '标题：' + '标题' * 17 + '\n作者正文'))
        self.assertIn('32 字', self.sent[1][0].get_content())
        self.assertEqual(self.wechat.calls, [])

    def test_previous_pending_layout_errors_are_not_backfilled(self):
        self.store.ingest(self.reply(text='标题：旧稿\n旧正文').as_bytes(), authenticated_sender=DEFAULT_RECIPIENT)
        result = self.cycle(layout='needs_layout_attention')
        self.assertEqual(result['drafts'][0]['status'], 'needs_layout_attention')
        self.assertFalse(self.sent)

    def test_partial_poll_failure_keeps_only_fresh_authenticated_replies(self):
        self.store.ingest(self.reply('old').as_bytes(), authenticated_sender=DEFAULT_RECIPIENT)
        with self.assertRaises(IntakeError):
            self.cycle(self.reply('fresh'), self.reply('spoof', sender='reader@example.test'), poll_failure=True)
        self.assertFalse(self.sent)
        with self.store.connect() as db:
            enrolled = db.execute('''SELECT message_id FROM reply_messages
                WHERE raw_hash IN (SELECT raw_hash FROM mobile_grey_issues)''').fetchall()
        self.assertEqual([r[0] for r in enrolled], ['<fresh@example.test>'])
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.sent), 1)
        self.assertIn('没有识别到标题', self.sent[0][0].get_content())

    def test_partial_poll_failure_does_not_lose_pending_draft_or_backfill_disabled_poll(self):
        with self.assertRaises(IntakeError):
            self.cycle(self.reply('disabled'), notify_grey_failures=False, poll_failure=True)
        self.cycle()
        self.assertFalse(self.sent)
        with self.assertRaises(IntakeError):
            self.cycle(self.reply('fresh', '标题：样例\n新正文'), poll_failure=True)
        self.cycle(layout='needs_layout_attention')
        self.cycle(layout='needs_layout_attention')
        self.assertEqual(len(self.sent), 1)
        self.assertIn('排版检查', self.sent[0][0].get_content())

    def test_no_history_replay_or_unrelated_mail(self):
        old = self.reply()
        self.store.ingest(old.as_bytes(), authenticated_sender=DEFAULT_RECIPIENT)
        for kind in ('exception_notice', 'grey_analysis'):
            self.flow.register_event(dict(self.event, event_id=kind, notification_kind=kind,
                                          replay=kind == 'grey_analysis'))
            self.store.register_reminder(f'<{kind}@example.test>', kind)
        self.cycle(old, self.reply('fake', sender='reader@example.test'),
                   self.reply('other', thread='exception_notice'), self.reply('replay', thread='grey_analysis'))
        self.assertFalse(self.sent)

    def test_disabled_and_acceptance_mode_cannot_create_later_alerts(self):
        with self.assertRaises(ValueError):
            self.cycle(notify_grey_failures='true')
        self.cycle(self.reply('off'), enable_deliveries=False)
        self.cycle(self.reply('accept'), acceptance_mode=True, accepted_event_ids=[self.event['event_id']])
        self.cycle(self.reply('silent'), notify_grey_failures=False)
        self.cycle()
        self.assertFalse(self.sent)

    def test_pending_work_beyond_cycle_limit_retains_eligibility_across_restart(self):
        self.flow.register_event(dict(self.event, event_id='grey_analysis:two'))
        self.store.register_reminder('<second@example.test>', 'grey_analysis:two')
        one = self.reply('one', '标题：第一篇\n作者正文')
        two = self.reply('two', '标题：第二篇\n作者正文', thread='second')
        self.cycle(one, two, max_drafts=1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn('公众号草稿已更新', str(self.sent[0][0]['Subject']))
        self.cycle(grey_covers={})
        self.assertEqual(len(self.sent), 2)
        self.assertIn('封面', self.sent[1][0].get_content())

    def test_auto_submitted_and_success_receipt_not_treated_as_failures(self):
        auto = self.reply('auto')
        auto['Auto-Submitted'] = 'auto-replied'
        receipt = self.reply('receipt')
        receipt['Subject'] = '【公众号草稿已更新】示例'
        self.cycle(auto, receipt)
        self.assertFalse(self.sent)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM mobile_grey_issues').fetchone()[0], 0)

    def test_failure_superseded_in_same_poll_does_not_conflict_with_receipt(self):
        self.cycle(self.reply(), self.reply('new', '标题：样例\n作者正文'))
        self.cycle()
        self.assertEqual(len(self.sent), 1)
        self.assertIn('公众号草稿已更新', str(self.sent[0][0]['Subject']))

    def test_layout_failure_then_success_separate_receipts(self):
        self.cycle(self.reply(text='标题：样例\n作者正文'), layout='needs_layout_attention')
        self.cycle(layout='needs_template_visual_review')
        self.assertEqual(len(self.sent), 1)
        self.assertIn('排版检查', self.sent[0][0].get_content())
        self.assertFalse(self.wechat.calls)
        self.cycle()
        self.cycle()
        self.assertEqual(len(self.wechat.mutations()), 1)
        self.assertEqual(len(self.sent), 2)
        self.assertIn('公众号草稿已更新', str(self.sent[1][0]['Subject']))

    def test_layout_exception_and_unknown_smtp_not_retried_or_leaked(self):
        self.transport_error = True
        result = self.cycle(self.reply(text='标题：样例\n作者正文'), layout=ValueError('private filename'))
        self.assertEqual(result['grey_issue_mail'][0]['status'], 'needs_reconciliation')
        self.assertNotIn('private filename', str(result) + self.sent[0][0].get_content())
        self.assertNotIn('sensitive error', str(result))
        self.cycle(layout='needs_layout_attention')
        self.assertEqual(len(self.sent), 1)

    def test_unknown_draft_does_not_claim_failure_or_resend(self):
        self.wechat.fail_add = True
        self.cycle(self.reply(text='标题：样例\n作者正文'))
        self.cycle()
        self.assertEqual(len(self.sent), 1)
        self.assertIn('保存结果有待核对', self.sent[0][0].get_content())
        self.assertNotIn('未存入', self.sent[0][0].get_content())
        self.assertEqual(len(self.wechat.mutations()), 1)

    def test_token_and_ip_watch_have_no_secondary_failure_email(self):
        for index, exc in enumerate((WeChatIPWhitelistError(), DeliveryError('wechat_api_error_40164'),
                                    TimeoutError('temporary'))):
            self.wechat.token = Mock(side_effect=exc)
            self.cycle(self.reply(str(index), '标题：样例\n作者正文' + str(index)))
        self.assertFalse(self.sent)
        self.assertFalse(self.wechat.mutations())
