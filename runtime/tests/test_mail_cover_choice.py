"""Synthetic author replies only. The cover is a named choice, never a file."""
from email.message import EmailMessage
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from hkipo.mail_reply import MailReplyStore
from test_mail_images import PNG, related


class CoverChoiceTests(unittest.TestCase):
    author = 'author@example.test'
    root = '<grey@example.test>'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'mail.db'
        self.store = MailReplyStore(self.db, [self.author])
        self.store.register_reminder(self.root, 'grey_analysis:sample')

    def message(self, lines, mid=1):
        msg = EmailMessage()
        msg['From'] = self.author
        msg['In-Reply-To'] = self.root
        msg['Message-ID'] = f'<reply-{mid}@example.test>'
        msg.set_content('标题：收盘点评\n' + lines)
        return msg

    def submit(self, msg):
        return self.store.ingest(msg.as_bytes(), authenticated_sender=self.author)

    def test_named_choice_only_change_is_a_version_of_the_same_draft(self):
        first = self.submit(self.message('封面：惊讶\n作者原文'))
        self.assertEqual(first['cover_choice'], 'surprise')
        self.assertEqual(first['body'], '作者原文')
        self.assertEqual(self.store.reserve(first['raw_hash'])['cover_choice'], 'surprise')
        self.store.complete(first['raw_hash'], 'draft-one')
        same = self.submit(self.message('封面: 惊讶\n正文：\n作者原文\n【正文结束】', 2))
        self.assertEqual((same['status'], same['cover_choice']), ('duplicate', 'surprise'))
        msg = self.message('封面：流泪\n作者原文', 3)
        second = self.submit(msg)
        self.assertEqual((second['version'], second['cover_choice']), (2, 'tears'))
        restarted = MailReplyStore(self.db, [self.author])
        row, = restarted.pending()
        self.assertEqual((row['draft_id'], row['cover_choice']), ('draft-one', 'tears'))
        self.assertEqual(row['raw'], msg.as_bytes())
        third = self.submit(self.message('作者原文', 4))
        self.assertEqual((third['version'], third['cover_choice']), (3, None))

    def test_image_count_and_cover_either_order_keep_the_author_position(self):
        for mid, controls in enumerate(('封面：惊讶\n配图：1', '配图：1张\n封面：流泪')):
            msg = self.message(controls + '\n正文：\n首段\n[image: test.png]\n尾段\n【正文结束】', mid)
            header = ''.join(f'<p>{line}</p>' for line in controls.splitlines())
            msg.add_alternative('<p>标题：收盘点评</p>' + header + '<div>正文：</div>'
                                '<p>首段</p><img src="cid:test"><p>尾段</p>'
                                '<p>【正文结束】</p><div id="original-content">封面：旧版</div>',
                                subtype='html')
            related(msg, 'test', PNG)
            row = self.submit(msg)
            self.assertEqual(row['body'], '首段\n尾段')
            self.assertEqual(row['cover_choice'], ('surprise', 'tears')[mid])
            image, = json.loads(row['attachments_json'])
            self.assertEqual(image['after_paragraph'], 1)
        missing = self.submit(self.message('封面：惊讶\n配图：1\n原文', 4))
        self.assertEqual(missing['reason'], 'image_count_mismatch')

    def test_invalid_duplicate_or_misplaced_control_stops_the_submission(self):
        for mid, text in enumerate(('封面：', '封面：开心', '封面：https://example.test/photo',
                                    '封面：惊讶\n封面：流泪', '封面：惊讶\n配图：0\n封面：惊讶',
                                    '正文：\n封面：惊讶', '已经开始正文\n封面：流泪')):
            with self.subTest(text=text):
                msg = self.message(text + '\n原文', mid)
                row = self.submit(msg)
                self.assertEqual((row['status'], row['reason']),
                                 ('needs_clarification', 'invalid_cover_choice'))
                self.assertEqual(row['raw'], msg.as_bytes())
                self.assertIsNone(row['cover_choice'])
        self.assertFalse(self.store.pending())

    def test_quoted_instruction_is_ignored_and_non_grey_prose_untouched(self):
        row = self.submit(self.message('我选封面：惊讶\n---- 原始邮件 ----\n封面：流泪'))
        self.assertEqual((row['cover_choice'], row['body']), (None, '我选封面：惊讶'))
        self.store.register_reminder('<other@example.test>', 'allotment_notice:sample')
        msg = self.message('正文：\n封面：流泪\n原文\n【正文结束】', 2)
        msg.replace_header('In-Reply-To', '<other@example.test>')
        row = self.submit(msg)
        self.assertEqual((row['cover_choice'], row['body']), (None, '封面：流泪\n原文'))

    def test_reparse_preserves_raw_and_retains_choice(self):
        msg = self.message('封面：流泪\n作者原文')
        with patch('hkipo.mail_reply._parse_reply', side_effect=ValueError('missing_body_marker')):
            pending = self.submit(msg)
        row = self.store.reparse_clarification(pending['raw_hash'], authenticated_sender=self.author)
        self.assertEqual((row['status'], row['cover_choice'], row['raw']),
                         ('pending', 'tears', msg.as_bytes()))
        self.assertTrue(self.submit(self.message('封面：流泪\n作者原文', 2))['duplicate'])

    def test_existing_ledger_and_fingerprints_stay_compatible(self):
        legacy = self.submit(self.message('原文'))
        digest = hashlib.sha256('收盘点评\0原文'.encode()).hexdigest()
        self.assertEqual(legacy['content_hash'], digest)
        with sqlite3.connect(self.db) as db:
            db.execute('ALTER TABLE reply_messages DROP COLUMN cover_choice')
        self.store = MailReplyStore(self.db, [self.author])
        row, = self.store.pending()
        self.assertEqual((row['raw'], row['content_hash'], row['cover_choice']),
                         (legacy['raw'], digest, None))
        self.assertTrue(self.submit(self.message('原文', 2))['duplicate'])
