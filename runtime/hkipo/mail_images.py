"""Local-only PNG/JPEG intake for an authenticated grey-market reply.

Resolve images in author HTML order, then append new file attachments in MIME
order. Never fetch a URL. The transport must compare the full Sent MIME
including HTML and all image parts before allowing this extraction.
"""
import base64
import binascii
import hashlib
from html.parser import HTMLParser
from io import BytesIO
import re
from urllib.parse import unquote

from PIL import Image


_LIMIT = 5_000_000
_FORMATS = {'image/png': 'PNG', 'image/jpeg': 'JPEG'}
_FILE = re.compile(r'\.(?:jpe?g|png|heic|heif|gif|webp|bmp|tiff?|avif|svg)$', re.I)
_TAIL = re.compile(
    r'【正文结束】|^[^\S\n]*(?:'
    r'-{2,}\s*(?:原始邮件|原始郵件|原邮件|转发邮件|轉寄郵件|Original Message|Forwarded message)|'
    r'(?:发自我的|發自我的|Sent from my)\s*(?:iPhone|iPad)|'
    r'\S[^\n]*(?:写道|寫道)[ \t]*[:：]|On [^\n]*wrote:|(?:发件人|寄件者|From)[:：]|'
    r'--[ \t\r]*$|>)', re.M | re.I)
_HISTORY = {'qqmailsignature', 'original-content', 'xm_mail_oringinal_describe',
            'gmail_quote', 'gmail_signature', 'gmail_attr', 'mail-footer',
            'divrplyfwdmsg', 'moz-cite-prefix', 'moz-signature', 'applemailsignature'}


def _paragraph_boundaries(visible, author_body):
    """Map whitespace-free HTML character offsets to exact author line ends."""
    lines = [''.join(s.split()) for s in visible.splitlines() if s.strip()]
    body = [''.join(s.split()) for s in author_body.splitlines() if s.strip()]
    # Skip only known reply controls. Never match a substring in a longer
    # message or choose an occurrence of a repeated sentence by searching.
    start = 0
    if lines and re.fullmatch(r'标题[:：].+', lines[0]):
        start = 1
        while start < len(lines) and re.fullmatch(
                r'配图[:：][0-4]张?|封面[:：](?:惊讶|流泪)', lines[start]):
            start += 1
        if start < len(lines) and re.fullmatch(r'正文[:：]', lines[start]):
            start += 1
    if not body or ''.join(lines[start:]) != ''.join(body):
        return {}
    offset = sum(map(len, lines[:start]))
    boundaries = {offset: 0}
    for i, paragraph in enumerate(body, 1):
        offset += len(paragraph)
        boundaries[offset] = i
    return boundaries


class _BodyImages(HTMLParser):
    """Track image offsets in visible text so split HTML end markers still work."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.length = 0
        self.images = []
        self.hidden = []

    def handle_data(self, text):
        if not self.hidden:
            self.text.append(text)
            self.length += len(text)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        names = ((values.get('id') or '') + ' ' + (values.get('class') or '')).lower()
        if tag in ('style', 'script', 'template', 'head', 'blockquote'):
            self.hidden.append(tag)
        if _HISTORY.intersection(names.split()):
            self.handle_data('\n【正文结束】\n')
        if tag in ('br', 'div', 'p', 'li', 'tr'):
            self.handle_data('\n')
        if tag == 'img':
            sources = [v or '' for k, v in attrs if k == 'src']
            src = sources[0].strip() if len(sources) == 1 else ''
            self.images.append((self.length, bool(self.hidden), src))

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        if tag in ('div', 'p', 'li', 'tr'):
            self.handle_data('\n')

    def split(self, author_body):
        visible = ''.join(self.text)
        tail = _TAIL.search(visible)
        boundaries = {}
        if author_body and self.images:
            boundaries = _paragraph_boundaries(visible[:tail.start()] if tail else visible, author_body)
        current, excluded = [], set()
        consumed = last = 0
        for offset, hidden, src in self.images:
            if hidden or (tail and offset > tail.start()):
                if src[:4].lower() == 'cid:' and _cid(src):
                    excluded.add(_cid(src))
            else:
                if boundaries:
                    consumed += len(''.join(visible[last:offset].split()))
                    last = offset
                current.append((src, boundaries.get(consumed)))
        return current, excluded


def _cid(src):
    return unquote(src[4:]).strip().strip('<>')


def _leaves(part):
    if part.get_content_maintype() == 'message':
        return
    if part.is_multipart():
        if part.get_content_disposition() != 'attachment' and not part.get_filename():
            for child in part.iter_parts():
                yield from _leaves(child)
    else:
        yield part


def _data_image(src):
    header, comma, encoded = src.partition(',')
    if not comma or not re.fullmatch('data:image/(png|jpeg);base64', header, re.I):
        raise ValueError('unsupported_image_format')
    encoded = re.sub(r'[ \t\r\n]', '', encoded)
    if len(encoded) > ((_LIMIT + 2) // 3) * 4:
        raise ValueError('needs_image_resize')
    try:
        return header[5:-7].lower(), base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError('invalid_image_format') from None


def _checked(mime, data):
    if mime not in _FORMATS:
        raise ValueError('unsupported_image_format')
    if len(data) >= _LIMIT:
        raise ValueError('needs_image_resize')
    try:
        # Validate exactly the declared type. Decode locally once to catch a
        # truncated stream, without rewriting or recompressing the attachment.
        with Image.open(BytesIO(data), formats=[_FORMATS[mime]]) as image:
            large = image.width * image.height > 40_000_000
            if not large:
                image.verify()
        if not large:
            with Image.open(BytesIO(data), formats=[_FORMATS[mime]]) as image:
                image.load()
    except Image.DecompressionBombError:
        raise ValueError('needs_image_resize') from None
    except Exception:
        raise ValueError('invalid_image_format') from None
    if large:
        raise ValueError('needs_image_resize')


def _record(mime, data):
    return {'sha256': hashlib.sha256(data).hexdigest(), 'mime': mime, 'data': data}


def _image_type(part):
    # Some clients send ordinary files as octet-stream. Require a matching
    # filename and a full decode in the exact image format before accepting.
    mime = part.get_content_type()
    if mime == 'application/octet-stream':
        name = (part.get_filename() or '').lower()
        if name.endswith(('.jpg', '.jpeg')):
            return 'image/jpeg'
        if name.endswith('.png'):
            return 'image/png'
    return mime


def grey_images(msg, *, validate=True, author_body=None):
    """Return the author's new images. Only validated output can enter a draft.

    An inline image gets after_paragraph only at an exact boundary of the
    supplied author body. Unplaced images keep the default end-of-body layout.
    In evidence mode, keep the full HTML and potential image bytes, including
    bad and unreferenced parts. Do not use this as a substitute for checking the
    complete MIME and sender/thread identity.
    """
    html, parts = [], []
    for part in _leaves(msg):
        mime = part.get_content_type()
        if (mime == 'text/html' and not part.get_filename()
                and part.get_content_disposition() != 'attachment'):
            html.append(part)
        elif part.get_content_maintype() == 'image' or _FILE.search(part.get_filename() or ''):
            parts.append(part)
    if not validate:
        return [_record(p.get_content_type(), p.get_payload(decode=True) or b'')
                for p in html + parts]
    if len(html) > 1:
        raise ValueError('ambiguous_body_parts')
    parser = _BodyImages()
    if html:
        try:
            parser.feed(html[0].get_content())
            parser.close()
        except (AssertionError, ValueError, LookupError, UnicodeError):
            raise ValueError('ambiguous_body_parts') from None
    sources, excluded = parser.split(author_body)
    by_id = {}
    for part in parts:
        cid = str(part.get('Content-ID', '')).strip().strip('<>')
        if cid:
            if cid in by_id or len(part.get_all('Content-ID')) != 1:
                raise ValueError('ambiguous_inline_image')
            by_id[cid] = part

    images, used, seen = [], set(), set()

    def append(mime, data, after_paragraph):
        entry = _record(mime, data)
        key = (mime, entry['sha256'])
        if key in seen:
            return
        if len(images) == 4:
            raise ValueError('too_many_images')
        _checked(mime, data)
        if after_paragraph is not None:
            entry['after_paragraph'] = after_paragraph
        seen.add(key)
        images.append(entry)

    def add_part(part, after_paragraph=None):
        if part in used:
            return
        used.add(part)
        data = part.get_payload(decode=True) or b''
        if part.defects:
            raise ValueError('invalid_image_format')
        append(_image_type(part), data, after_paragraph)

    for src, after_paragraph in sources:
        if src[:4].lower() == 'cid:':
            cid = _cid(src)
            if cid in excluded:
                raise ValueError('ambiguous_inline_image')
            if cid not in by_id:
                raise ValueError('missing_inline_image')
            add_part(by_id[cid], after_paragraph)
        elif src[:5].lower() == 'data:':
            append(*_data_image(src), after_paragraph)
        else:
            raise ValueError('unsupported_inline_source')
    for part in parts:
        if part in used or str(part.get('Content-ID', '')).strip().strip('<>') in excluded:
            continue
        if part.get_content_disposition() != 'attachment':
            raise ValueError('ambiguous_inline_image')
        add_part(part)
    return images
