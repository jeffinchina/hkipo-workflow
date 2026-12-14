"""Grey author intake, including the transition from the old fenced template."""
from email.message import EmailMessage
from email import policy
import json
from pathlib import Path
import tempfile
import unittest

from hkipo.delivery import DEFAULT_RECIPIENT
from hkipo.mail_reply import MailReplyStore
from hkipo.mail_transport import poll_replies
from hkipo.mobile import MobileWorkflow
from hkipo.notices import NoticeBridge
from test_mail_images import PNG, JPEG
from test_mail_transport import FakeIMAP
from test_mobile import FakeWeChat


class GreyReplies(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = MailReplyStore(self.root/'state.db', [DEFAULT_RECIPIENT])
        self.sent = []
        self.wechat = FakeWeChat()
        self.config = {'email': dict(user=DEFAULT_RECIPIENT, smtp_host='smtp.example.test',
                                     smtp_port=465, password='fake'),
                       'wechat': dict(appid='fake', appsecret='fake')}
        def smtp(cfg, msg, to):
            self.sent.append(msg)
            return dict(smtp_accepted=True, message_id=str(msg['Message-ID']))
        self.flow = MobileWorkflow(self.store, self.config, smtp_sender=smtp, wechat_client=self.wechat)
        self.event = dict(event_id='grey_analysis:sample', notification_kind='grey_analysis',
                          issuer='样例公司', stock_code='00123', episode='example',
                          source_url='https://example.test/', first_seen='2026-01-01',
                          source_time='2026-01-01', brief='资料', images=[])
        self.mid = NoticeBridge(self.flow).send_notice(self.event,'one','暗盘','资料')['message_id']

    def mail(self, body, n=1, root=None, html=None):
        msg = EmailMessage(policy=policy.SMTP)
        msg['From'] = DEFAULT_RECIPIENT
        msg['Message-ID'] = f'<reply-{n}@example.test>'
        msg['In-Reply-To'] = root or self.mid
        if body is not None:
            msg.set_content(body)
        if html is not None:
            if body is None:
                msg.set_content(html,subtype='html')
            else:
                msg.add_alternative(html, subtype='html')
        return msg

    def ingest(self, msg):
        return self.store.ingest(msg.as_bytes(), authenticated_sender=DEFAULT_RECIPIENT)

    def poll(self, msg, mirror):
        imap = FakeIMAP({b'1':msg.as_bytes()}, {b'1':mirror.as_bytes()})
        return poll_replies(self.store, self.config['email'], client_factory=lambda:imap)['results']

    def test_qq_plain_first_with_signature_and_quoted_old_end(self):
        text = ('标题：收盘随笔\n第一段\n第二段\n最后一段\n\n\n发自我的iPhone\n\n'
                '------------------ 原始邮件 ------------------\n发件人: 作者\n'
                '标题：填写标题\n正文：\n填写完整正文\n【正文结束】')
        msg = self.mail(text, html='<div>标题：收盘随笔</div><div>第一段</div>'
                       '<div>第二段</div><div>最后一段</div><div id="QQMailSignature">签名</div>'
                       '<div id="original-content">旧信</div>')
        self.assertEqual(self.poll(msg, msg)[0]['status'], 'pending')
        row, = self.store.pending()
        self.assertEqual(row['title'],'收盘随笔')
        self.assertEqual(row['body'],'第一段\n第二段\n最后一段')
        self.assertEqual(row['raw'],msg.as_bytes())
        self.assertEqual(self.poll(msg,msg),[])
        self.assertIn('配图：1', self.sent[0].get_content())

    def test_html_only_only_new_author_text(self):
        m = self.mail(None, html='<div>标题：短评</div><div>作者原话</div>'
                      '<div id="QQMailSignature">签名</div><div id="original-content">旧信</div>')
        self.assertEqual(self.ingest(m)['body'],'作者原话')

    def test_other_workflows_still_require_full_template(self):
        self.store.register_reminder('<other@example.test>', 'allotment_notice:test')
        self.assertEqual(self.ingest(self.mail('标题：短评\n原文', root='<other@example.test>'))['reason'],
                         'missing_body_marker')
        full = self.mail('标题：短评\n正文：\n原文\n【正文结束】\n旧信',2)
        self.assertEqual(self.ingest(full)['body'],'原文')
        combined = self.mail('标题：短评 正文：\n原文【正文结束】\n旧信',3)
        self.assertEqual(self.ingest(combined)['status'],'duplicate')

    def test_ambiguous_text_and_quote_only_cannot_create_draft(self):
        for n, body in enumerate(['普通标题\n原文', '标题：标题\n发自我的iPhone',
                '标题：例子\n个人观点\n> 以下为转发', '标题：例子\n正文\n发件人：样例\n历史',
                '标题：例子\n第一段\n某人 于 昨天 写道：\n引用', '标题：例子\n作者\n---- 转发邮件 ----\n历史',
                '标题：例子\n正文\n标题：其他\n第二篇', '标题：填写标题\n正文：\n填写完整正文\n【正文结束】']):
            with self.subTest(n=n):
                self.assertEqual(self.ingest(self.mail(body,n))['status'],'needs_clarification')
        self.assertFalse(self.store.pending())

    def test_automated_mail_and_older_mirror_never_overwrite_newer_draft(self):
        auto = self.mail('标题：测试\n旧稿',1)
        auto['Auto-Submitted']='auto-replied'
        self.assertEqual(self.ingest(auto)['status'],'rejected')
        new = self.mail('标题：测试\n新稿',2)
        new['Date']='Mon, 02 Nov 2026 20:02:00 +0800'
        self.assertEqual(self.ingest(new)['status'],'pending')
        late = self.mail('标题：测试\n迟到的旧稿',3)
        late['Date']='Mon, 02 Nov 2026 20:01:00 +0800'
        self.assertEqual(self.ingest(late)['status'],'superseded')
        self.assertEqual([r['body'] for r in self.store.pending()],['新稿'])

    def test_contact_sender_images_and_html_must_match_sent(self):
        def inline(ref, image):
            m = self.mail('标题：短评\n原话',html='<p>标题：短评</p><p>原话</p><img src="cid:'+ref+'">')
            m.get_payload()[1].add_related(image,maintype='image',subtype='png',cid='<photo>')
            return m
        msg = inline('photo', PNG)
        for mirror in [inline('other',PNG),inline('photo',JPEG)]:
            self.assertEqual(self.poll(msg,mirror)[0]['reason'],'sent_copy_not_verified')
        self.assertFalse(self.store.pending())

    def test_counts_and_unresolved_placeholders(self):
        for n, body in enumerate(['配图：1\n原话','配图：6张\n原话','原话\n[image: phone.jpg]']):
            self.assertEqual(self.ingest(self.mail('标题：测试\n'+body,n))['status'],'needs_clarification')
        self.assertFalse(self.store.pending())

    def test_one_line_per_paragraph_and_moving_only_the_image_is_an_edit(self):
        raw_body='第一只\n第二只\n\n第三只'
        for number,after in enumerate((1,2),1):
            html=['<p>标题：随笔</p>','<p>第一只</p>','<p>第二只</p>','<p>第三只</p>']
            html.insert(1+after,'<img src="cid:diagram">')
            msg=self.mail('标题：随笔\n'+raw_body,number,html=''.join(html))
            msg.get_payload()[1].add_related(PNG,maintype='image',subtype='png',cid='<diagram>')
            row=self.ingest(msg)
            self.assertEqual((row['version'],row['status']),(number,'pending'))
            self.assertEqual(json.loads(row['attachments_json'])[0]['after_paragraph'],after)
            dest=self.root/str(number)
            self.flow.preview(row,dest)
            self.assertEqual((dest/'author.txt').read_text(),raw_body)
            rendered=(dest/'article.html').read_text()
            self.assertEqual(rendered.count('hkipo-image:0'),1)
            self.assertNotIn('<br/>',rendered)
            seq=['第一只','第二只','第三只','data-branding="article-cta"']
            seq.insert(after,'hkipo-image:0')
            indices=[rendered.index(word) for word in seq]
            self.assertEqual(indices,sorted(indices))

    def test_unpositioned_attachment_follows_all_text(self):
        msg=self.mail('标题：短评\n第一段\n第二段')
        msg.add_attachment(JPEG, maintype='image',subtype='jpeg',filename='photo.jpg')
        row=self.ingest(msg)
        self.flow.preview(row,self.root/'preview')
        rendered=(self.root/'preview'/'article.html').read_text()
        self.assertLess(rendered.index('第二段'),rendered.index('hkipo-image:0'))
        self.assertLess(rendered.index('hkipo-image:0'),rendered.index('data-branding="article-cta"'))

    def test_cid_to_preview_to_draft_and_same_thread_update(self):
        msg = self.mail('标题：日记\n配图：1\n我的原话\n[image: a.png]',
                        html='<p>标题：日记</p><p>配图：1</p><p>我的原话</p><img src="cid:new">'
                             '<div id="original-content"><img src="cid:old"></div>')
        alt = msg.get_payload()[1]
        alt.add_related(PNG,maintype='image',subtype='png',cid='<new>')
        alt.add_related(JPEG,maintype='image',subtype='jpeg',cid='<old>')
        self.assertEqual(self.poll(msg,msg)[0]['status'],'pending')
        row, = self.store.pending()
        self.assertEqual(row['body'],'我的原话')
        image, = json.loads(row['attachments_json'])
        self.assertEqual(Path(image['path']).read_bytes(), PNG)
        for index in (1,2):
            if index==2:
                newer=self.mail('标题：日记\n更新全文',2,str(self.sent[-1]['Message-ID']))
                newer['Subject']='Re: '+str(self.sent[-1]['Subject'])
                row=self.ingest(newer)
            dest=self.root/str(index)
            manifest=self.flow.preview(row,dest)
            self.assertEqual(len(manifest['source_images']),2-index)
            self.assertEqual((dest/'preview.html').read_text().count('<img '),3-index)
            result=self.flow.process(row['raw_hash'],dest,layout_approval=dict(manifest,confirmed=True),
                                     thumb_media_id='cover')
            self.assertEqual(result['receipt']['operation'],'add' if index==1 else 'update')
            self.assertEqual(result['receipt']['draft_id'],'draft-fixed')
            self.flow.send_receipt(row['raw_hash'],authorized=True)
            self.assertIn(f'{2-index} 张作者配图', self.sent[-1].get_content())
        self.assertEqual(len(self.wechat.mutations()),2)
        self.assertFalse(any('publish' in call[0] for call in self.wechat.calls))
