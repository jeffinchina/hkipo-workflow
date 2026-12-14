"""Synthetic MIME only. Never access an inbox or load HTML resources."""
import base64
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
import hashlib
from io import BytesIO
import unittest
from unittest.mock import patch

from PIL import Image

from hkipo.mail_images import grey_images


def picture(n, fmt='PNG'):
    stream = BytesIO()
    Image.new('RGB', (5, 3), (n, 100, 200)).save(stream, fmt)
    return stream.getvalue()


PNG = picture(1)
JPEG = picture(255, 'JPEG')


def reply(html=None):
    msg = EmailMessage()
    msg.set_content('标题：示例\n这是我写的正文。')
    if html is not None:
        msg.add_alternative('<div>标题：示例</div><div>这是我写的正文。</div>' + html,
                            subtype='html')
    return msg


def related(msg, cid, data=PNG, subtype='png', disposition=None):
    root = msg.get_payload()[1]
    root.add_related(data, maintype='image', subtype=subtype, cid=f'<{cid}>',
                     disposition=disposition)
    if not disposition:
        del root.get_payload()[-1]['Content-Disposition']


def parse(msg, **kwargs):
    raw = msg.as_bytes(policy=policy.SMTP)
    return grey_images(BytesParser(policy=policy.default).parsebytes(raw), **kwargs)


class GreyImageTests(unittest.TestCase):
    def test_placement_before_between_after_and_file_fallback(self):
        body = '第一段\n\n 第二段 \n'
        msg = EmailMessage()
        msg.set_content('标题：示例\n配图：4\n正文：\n' + body + '【正文结束】')
        msg.add_alternative(
            '<div>标题：示例</div><div>配图：4 张</div><div>正文：</div>'
            '<img src="cid:a"><div>第&nbsp;一<span>段</span></div>'
            '<div><img src="cid:b"></div><br>第二段<img src="cid:c">'
            '<p>【正文结束】</p><img src="cid:old">', subtype='html')
        for cid in ('old', 'c', 'a', 'b'):
            related(msg, cid, picture(ord(cid[0])))
        msg.add_attachment(JPEG, maintype='image', subtype='jpeg', filename='file.jpg')
        images = parse(msg, author_body=body)
        self.assertEqual([im.get('after_paragraph') for im in images], [0, 1, 2, None])
        self.assertEqual([im['data'] for im in images], [picture(ord(c)) for c in 'abc'] + [JPEG])
        self.assertNotIn('after_paragraph', images[-1])
        self.assertTrue(all('after_paragraph' not in im for im in parse(msg)))

    def test_no_placement_on_text_mismatch_or_inside_a_line(self):
        msg = reply('<img src="cid:one"><div>第二段</div>')
        related(msg, 'one')
        for body in ('这是我写的正文。第二段', '这是我写的正文。\n修改', '第二段', ''):
            with self.subTest(body=body):
                self.assertNotIn('after_paragraph', parse(msg, author_body=body)[0])
        self.assertEqual(parse(msg, author_body='这是我写的正文。\n第二段')[0]['after_paragraph'], 1)

    def test_position_with_repeated_lines_duplicate_data_and_discarded_history(self):
        msg = EmailMessage()
        uri = 'data:image/png;base64,' + base64.b64encode(PNG).decode()
        msg.set_content(
            f'<p>标题：示例</p>重复<br>重复<img src="{uri}"><br>重复<img src="{uri}">'
            f'<div id="QQMailSignature">签名</div><div id="original-content">旧信</div>',
            subtype='html')
        images = parse(msg, author_body='重复\n重复\n重复')
        self.assertEqual([im['after_paragraph'] for im in images], [2])

    def test_inline_author_order_and_deduplication(self):
        msg = reply('<img src="CID:b%40example.test"><img src="cid:a"><img src="cid:a">')
        related(msg, 'a')
        related(msg, 'b@example.test', JPEG, 'jpeg', 'inline')
        msg.add_attachment(PNG, maintype='image', subtype='png', filename='copy.png')
        msg.add_attachment(picture(20), maintype='image', subtype='png', filename='new.png')
        images = parse(msg)
        self.assertEqual([p['data'] for p in images], [JPEG, PNG, picture(20)])
        self.assertEqual(images[0], dict(data=JPEG, mime='image/jpeg',
                                         sha256=hashlib.sha256(JPEG).hexdigest()))

    def test_ordinary_attachment_with_plain_text(self):
        msg = reply()
        self.assertEqual(parse(msg), [])
        msg.add_attachment(JPEG, maintype='image', subtype='jpeg', filename='photo.jpg')
        self.assertEqual(parse(msg)[0]['data'], JPEG)

    def test_generic_mime_filename_requires_matching_image_bytes(self):
        msg = reply('<div id="QQMailSignature"><img src="cid:"></div>')
        msg.add_attachment(PNG, maintype='application', subtype='octet-stream', filename='photo.PNG')
        self.assertEqual(parse(msg)[0]['mime'], 'image/png')
        msg.add_attachment(PNG, maintype='application', subtype='octet-stream', filename='bad.jpg')
        with self.assertRaisesRegex(ValueError, '^invalid_image_format$'):
            parse(msg)

    def test_data_uri_and_html_only(self):
        msg = EmailMessage()
        uri = 'data:image/png;base64,' + base64.b64encode(PNG).decode()
        msg.set_content(f'<div>标题：示例</div><img src="{uri}">', subtype='html')
        msg.add_attachment(PNG, maintype='image', subtype='png', filename='copy.png')
        self.assertEqual([im['data'] for im in parse(msg)], [PNG])

    def test_exclude_html_signature_old_mail_and_explicit_end(self):
        for start, end in [
            ('<div id="QQMailSignature" class="mail-footer">', '</div>'),
            ('<div id="original-content">', '</div>'),
            ('<blockquote type="cite">', '</blockquote>'),
            ('<div class="gmail_quote">', '</div>'),
            ('<p>【正文<span>结束</span>】</p>', ''),
            ('<div>发自我的iPhone</div>', ''),
            ('<div>發自我的 iPad</div>', ''),
            ('<div>------------------ 原始邮件 ------------------</div>', ''),
            ('<br>------ Original Message ------<br>', ''),
            ('<br>---------- 转发邮件 ----------<br>', ''),
            ('<p>某人 于 周一 写道：</p>', ''),
            ('<p>On Monday, someone wrote:</p>', ''),
        ]:
            with self.subTest(start=start):
                msg = reply(f'<img src="cid:new">{start}<img src="cid:old">'
                            f'<img src="https://example.test/pixel.png">{end}')
                related(msg, 'old', JPEG, 'jpeg', 'attachment')
                related(msg, 'new', disposition='inline')
                self.assertEqual([im['data'] for im in parse(msg)], [PNG])

    def test_forwarded_and_attached_containers_are_excluded(self):
        msg = reply()
        original = reply('<img src="cid:original">')
        related(original, 'original')
        msg.add_attachment(original, filename='old.eml')
        original.add_header('Content-Disposition', 'attachment')
        msg.attach(original)
        self.assertEqual(parse(msg), [])

    def test_missing_ambiguous_and_remote_never_silently_drop(self):
        with patch('urllib.request.urlopen') as fetch:
            for src, reason in [
                ('https://example.test/pixel.png', 'unsupported_inline_source'),
                ('file:///example.png', 'unsupported_inline_source'),
                ('', 'unsupported_inline_source'),
                ('cid:missing', 'missing_inline_image'),
                ('data:image/heic;base64,AAAA', 'unsupported_image_format'),
                ('data:image/jpeg;base64,!!', 'invalid_image_format'),
            ]:
                with self.subTest(src=src), self.assertRaisesRegex(ValueError, '^'+reason+'$'):
                    parse(reply(f'<img src="{src}">'))
            fetch.assert_not_called()
        for html, n in [('', 1), ('<img src="cid:one">', 2),
                        ('<img src="cid:one"><blockquote><img src="cid:one"></blockquote>', 1)]:
            msg = reply(html)
            for i in range(n):
                related(msg, 'one', picture(i))
            with self.assertRaisesRegex(ValueError, '^ambiguous_inline_image$'):
                parse(msg)
        msg = reply('<div>第一版</div>')
        msg.add_alternative('<div>第二版</div>', subtype='html')
        with self.assertRaisesRegex(ValueError, '^ambiguous_body_parts$'):
            parse(msg)

    def test_invalid_images_and_size_cap(self):
        for payload, kind, reason in [
            (b'', 'jpeg', 'invalid_image_format'),
            (PNG, 'jpeg', 'invalid_image_format'),
            (JPEG[:-10], 'jpeg', 'invalid_image_format'),
            (PNG[:20], 'png', 'invalid_image_format'),
            (b'not supported', 'heic', 'unsupported_image_format'),
            (b'x' * 5_000_000, 'png', 'needs_image_resize'),
        ]:
            with self.subTest(kind=kind, size=len(payload)):
                msg = reply()
                msg.add_attachment(payload, maintype='image', subtype=kind, filename='phone.' + kind)
                self.assertEqual(grey_images(msg, validate=False)[0]['data'], payload)
                with self.assertRaisesRegex(ValueError, '^'+reason+'$'):
                    grey_images(msg)
        msg = reply()
        msg.add_attachment(b'bad', maintype='application', subtype='octet-stream', filename='phone.HEIC')
        with self.assertRaisesRegex(ValueError, '^unsupported_image_format$'):
            parse(msg)

    def test_four_distinct_images_total_across_mime_and_html(self):
        msg = reply('<img src="cid:one">')
        related(msg, 'one', PNG)
        for i in (1, 2, 3, 4):
            msg.add_attachment(picture(i), maintype='image', subtype='png', filename='phone.png')
        self.assertEqual(len(parse(msg)), 4)
        msg.add_attachment(picture(5), maintype='image', subtype='png', filename='phone.png')
        with self.assertRaisesRegex(ValueError, '^too_many_images$'):
            parse(msg)
