"""One private problem notice per newly authenticated grey-market submission."""
from email import policy
from email.message import EmailMessage
from email.parser import BytesHeaderParser
import json

from .delivery import BeforeArticleDelivery, email_recipients, recipient_header, recipient_target


_INPUT = {
    'invalid_cover_choice': '请在标题下、正文前只写一行“封面：惊讶”或“封面：流泪”，也可省略让系统自动选择。',
    'missing_explicit_title': '没有识别到标题。',
    'missing_body_marker': '没有识别到正文起始位置。',
    'missing_end_marker': '完整模板缺少【正文结束】。',
    'empty_body': '正文为空。',
    'quoted_history_inside_body': '正文里混入了旧邮件，请将引用内容移到正文外。',
    'ambiguous_mobile_reply': '无法区分本次正文和引用的旧邮件。',
    'ambiguous_body_parts': '邮件含多份正文，无法确定采用哪一份。',
    'invalid_image_format': '图片文件损坏或实际格式与声明不符。',
    'needs_image_resize': '有图片过大，请先压缩。',
    'too_many_images': '配图超过了 4 张。',
    'unsupported_image_format': '有图片格式不受支持，请转为 PNG 或 JPEG。',
    'missing_inline_image': '邮件正文中的图片没有随信传来，请改用附件。',
    'ambiguous_inline_image': '邮件正文中的图片无法唯一匹配，请改用附件。',
    'unsupported_inline_source': '无法使用外部图片链接，请把图片作为附件发送。',
    'image_count_mismatch': '收到的配图数量与声明不符，请核对附件是否收齐。',
    'content_limits_exceeded': '标题或正文超出长度限制，请将标题控制在 32 字以内并精简正文。',
}
_LAYOUT = {'needs_template_visual_review', 'render_changed', 'layout_renderer_unavailable',
           'layout_renderer_or_input_unavailable', 'needs_layout_attention', 'needs_layout_acceptance'}
_IP_WATCH = {'wechat_token_unavailable', 'wechat_api_error_40164', 'wechat_ip_whitelist_required'}


def _guidance(status, reason):
    if status == 'needs_clarification' or status == 'content_limits_exceeded':
        detail = _INPUT.get(reason if status == 'needs_clarification' else status, '邮件格式或配图无法识别。')
        return (detail + '本次回复未存入草稿箱。\n\n请回复原来的【暗盘分析】邮件。'
                '首行写“标题：你的标题”，下一行起写完整正文，也可以沿用原完整模板。'
                '如需核对图片数量，可在标题下单写一行“配图：1”，数字按实际张数填写。'
                '请随完整正文重新附上本版需要的全部配图，最多 4 张 PNG 或 JPEG，每张小于 5 MB。')
    if status in {'unknown', 'needs_reconciliation', 'needs_reconciliation_or_superseded'}:
        return '微信草稿的保存结果有待核对。请先检查公众号助手中的草稿箱，暂勿重复提交，避免生成重复草稿。'
    if status == 'needs_configuration' and reason in _IP_WATCH:
        return None
    if status in _LAYOUT:
        detail = '排版检查未通过'
    else:
        detail = {'needs_cover': '封面未就绪', 'needs_configuration': '微信接口暂不可用',
                  'draft_preparation_failed': '本地处理稿件时出现问题'}.get(status)
    if detail:
        return detail + '，本版暂未存入草稿箱。原稿已保留，后台会继续处理，无需重发。'


class GreyReplyIssues:
    """Enroll only fresh poll results. Existing replies are never backfilled."""

    def __init__(self, flow, *, use_recipients=False):
        self.flow = flow
        self.use_recipients = use_recipients is True
        with flow.replies.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS mobile_grey_issues(
                raw_hash TEXT PRIMARY KEY, status TEXT NOT NULL, message_id TEXT UNIQUE)''')
            self.before = db.execute('SELECT COALESCE(MAX(rowid),0) FROM reply_messages').fetchone()[0]

    def track_fresh(self):
        """IMAP may fail after individual messages have already committed.

        Only authenticated, thread-matched messages can enter either status.
        Read this poll's inserts, never a prior reply or a reparsed old row.
        """
        with self.flow.replies.connect() as db:
            rows = db.execute("""SELECT m.raw_hash, e.payload, substr(m.raw,1,65536) AS head
                FROM reply_messages m JOIN mobile_events e USING(event_id)
                WHERE m.rowid>? AND m.status IN ('pending','needs_clarification')
                AND NOT EXISTS(SELECT 1 FROM reply_reminders WHERE message_id=m.message_id)""",
                (self.before,)).fetchall()
            for row in rows:
                event = json.loads(row['payload'])
                if event.get('notification_kind') != 'grey_analysis' or event.get('replay'):
                    continue
                head = BytesHeaderParser(policy=policy.default).parsebytes(row['head'])
                if (str(head.get('Auto-Submitted', 'no')).strip().lower() != 'no'
                        or str(head.get('Subject', '')).startswith(('【公众号草稿已更新】', '【暗盘草稿待处理】'))):
                    continue
                db.execute("INSERT OR IGNORE INTO mobile_grey_issues VALUES(?,'eligible',NULL)", (row['raw_hash'],))

    def dispatch(self, attempts):
        """Recheck current state and reserve before SMTP, separate from success receipts."""
        results = []
        with self.flow.replies.connect() as db:
            rows = db.execute("""SELECT i.raw_hash FROM mobile_grey_issues i JOIN reply_messages m USING(raw_hash)
                WHERE i.status='eligible' AND m.status IN ('needs_clarification','pending','unknown')""").fetchall()
        for row in rows:
            raw = row['raw_hash']
            result = self._send(raw, attempts.get(raw, {}))
            if result:
                results.append({'raw_hash': raw, 'status': result})
        return results

    def _send(self, raw, attempt):
        cfg = self.flow.config.get('email', {})
        author = cfg.get('user', '')
        if author.casefold() not in self.flow.replies.allowed:
            return None
        author = email_recipients(cfg, author)[0]
        recipients = email_recipients(cfg) if self.use_recipients else [author]
        with self.flow.replies.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("""SELECT m.status,m.reason,e.payload FROM mobile_grey_issues i
                JOIN reply_messages m USING(raw_hash) JOIN mobile_events e USING(event_id)
                WHERE i.raw_hash=? AND i.status='eligible' AND m.status IN ('needs_clarification','pending','unknown')
                AND NOT EXISTS(SELECT 1 FROM mobile_draft_receipts WHERE raw_hash=m.raw_hash)
                AND NOT EXISTS(SELECT 1 FROM reply_messages n WHERE n.event_id=m.event_id
                    AND n.rowid>m.rowid AND n.status IN ('pending','unknown','complete','needs_clarification'))""",
                (raw,)).fetchone()
            if not row:
                return None
            status, reason = row['status'], row['reason']
            if status == 'pending':
                status, reason = attempt.get('status'), attempt.get('reason')
            guidance = _guidance(status, reason)
            if not guidance:
                return None
            event = json.loads(row['payload'])
            # No reply headers or thread registration. Even a rewritten ID
            # cannot make our own alert a new submission in the same mailbox.
            msg = EmailMessage(policy=policy.SMTP)
            msg['From'] = author
            msg['To'] = recipient_header(recipients)
            msg['Auto-Submitted'] = 'auto-generated'
            msg['Message-ID'] = f'<hkipo-grey-issue-{raw}@local.invalid>'
            msg['Subject'] = '【暗盘草稿待处理】' + event['stock_code']
            msg.set_content(f"{event['issuer']}（{event['stock_code']}）\n\n{guidance}\n\n请勿直接回复这封系统通知。")
            db.execute("UPDATE mobile_grey_issues SET status='unknown',message_id=? WHERE raw_hash=?",
                       (str(msg['Message-ID']), raw))
        try:
            receipt = self.flow.smtp_sender(cfg, msg, recipient_target(recipients))
            if receipt.get('smtp_accepted') is not True or receipt.get('message_id') != msg['Message-ID']:
                return 'needs_reconciliation'
            outcome = 'confirmed'
        except BeforeArticleDelivery:
            outcome = 'not_sent'
        except Exception:
            return 'needs_reconciliation'
        with self.flow.replies.connect() as db:
            db.execute('UPDATE mobile_grey_issues SET status=? WHERE raw_hash=?', (outcome, raw))
        return outcome
