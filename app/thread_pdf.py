"""Render a whole mail thread into a single PDF.

The thread view draws every message body inside a sandboxed iframe, so a
printable document has to be rebuilt from the same API response the view
uses. This module takes the `/api/threads/<id>/messages` payload and lays
it out: a cover header, then one block per message (From, To, Cc, date,
folder), the message body as text, and the attachment manifest.

Email bodies are untrusted input and are treated as DATA throughout:
markup is stripped, the result is escaped again before it reaches
reportlab's inline markup, and nothing in a message is ever executed.
"""

import html as html_mod
import io
import os
import re
from collections import namedtuple
from datetime import datetime, timezone as dt_timezone
from email.header import decode_header, make_header
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (HRFlowable, Image, Paragraph, SimpleDocTemplate,
                                Spacer)

PAGE_MARGIN = 16 * mm
CONTENT_WIDTH = A4[0] - 2 * PAGE_MARGIN
MAX_BODY_CHARS = 100000
MAX_INLINE_IMAGE_BYTES = 3 * 1024 * 1024

INK = colors.HexColor('#1e293b')
MUTED = colors.HexColor('#64748b')
RULE = colors.HexColor('#cbd5e1')

DEJAVU_DIR = '/usr/share/fonts/truetype/dejavu'
_FONT_FILES = {
    'body': 'DejaVuSans.ttf',
    'bold': 'DejaVuSans-Bold.ttf',
    'italic': 'DejaVuSans-Oblique.ttf',
}
_FONTS = {'body': 'Helvetica', 'bold': 'Helvetica-Bold', 'italic': 'Helvetica-Oblique'}
_FONTS_READY = False


def _ensure_fonts():
    """Register a Unicode-capable font once, if this host has one.

    The built-in Helvetica covers WinAnsi only, and mail bodies are not
    reliably ASCII, so a WinAnsi font would silently drop characters.
    """
    global _FONTS_READY
    if _FONTS_READY:
        return _FONTS
    _FONTS_READY = True
    for slot, filename in _FONT_FILES.items():
        path = os.path.join(DEJAVU_DIR, filename)
        if not os.path.exists(path):
            continue
        name = 'ThreadSans-' + slot
        try:
            pdfmetrics.registerFont(TTFont(name, path))
            _FONTS[slot] = name
        except Exception:
            pass
    return _FONTS


def _styles():
    fonts = _ensure_fonts()
    return {
        'title': ParagraphStyle('title', fontName=fonts['bold'], fontSize=15, leading=19,
                                textColor=INK, spaceAfter=4),
        'meta': ParagraphStyle('meta', fontName=fonts['body'], fontSize=8.5, leading=12,
                               textColor=MUTED, spaceAfter=2),
        'head': ParagraphStyle('head', fontName=fonts['body'], fontSize=9, leading=13,
                               textColor=INK, spaceAfter=1),
        'body': ParagraphStyle('bodytext', fontName=fonts['body'], fontSize=9.5, leading=13.5,
                               textColor=INK, spaceAfter=6),
        'small': ParagraphStyle('small', fontName=fonts['body'], fontSize=8.5, leading=12,
                                textColor=MUTED, spaceAfter=1),
    }


_SCRIPT_RE = re.compile(r'(?is)<\s*(script|style)\b.*?<\s*/\s*\1\s*>')
_BR_RE = re.compile(r'(?is)<\s*br\s*/?\s*>')
_BLOCK_RE = re.compile(
    r'(?is)<\s*/\s*(p|div|li|tr|h[1-6]|blockquote|table|ul|ol|section|article)\s*>')
_TAG_RE = re.compile(r'(?is)<[^>]*>')


def html_to_text(raw):
    """Flatten an HTML body into plain text, keeping the line structure."""
    if not raw:
        return ''
    text = _SCRIPT_RE.sub(' ', raw)
    text = _BR_RE.sub('\n', text)
    text = _BLOCK_RE.sub('\n', text)
    text = _TAG_RE.sub('', text)
    text = html_mod.unescape(text)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    out = []
    blank = False
    for line in text.split('\n'):
        line = re.sub(r'[ \t\xa0]+', ' ', line).strip()
        if not line:
            if out and not blank:
                out.append('')
                blank = True
            continue
        blank = False
        out.append(line)
    return '\n'.join(out).strip()


def strip_leading_headers(text):
    """Drop a leading RFC-822 header block from a stored body.

    The thread view does the same thing in the browser, so the PDF shows
    the message the reader sees rather than the transport headers above it.
    """
    if not text:
        return ''
    head, sep, rest = text.partition('\n\n')
    if sep and len(head) < 500 and head.lstrip().lower().startswith('from:'):
        return rest
    return text


def message_body_text(msg):
    """The body of one message as plain text."""
    body = (msg.get('body') or '').strip()
    if body:
        text = strip_leading_headers(body)
    else:
        text = html_to_text(msg.get('html') or '')
    if len(text) > MAX_BODY_CHARS:
        text = text[:MAX_BODY_CHARS] + '\n\n[... message body truncated ...]'
    return text


def _para(text, style):
    """A Paragraph built from untrusted text, escaped for reportlab's markup."""
    safe = escape(text or '').replace('\n', '<br/>')
    return Paragraph(safe, style)


def _addresses(entries):
    """'Name <addr>, other@addr' from the recipient rows."""
    out = []
    for entry in entries or []:
        if isinstance(entry, dict):
            email = entry.get('email')
            name = entry.get('name')
        else:
            email, name = entry, None
        if not email:
            continue
        out.append(f'{name} <{email}>' if name else str(email))
    return ', '.join(out)


def _sender_label(msg):
    sender = msg.get('sender') or {}
    if isinstance(sender, dict):
        email = sender.get('email')
        name = sender.get('name')
    else:
        email, name = sender, None
    if email and name:
        return f'{name} <{email}>'
    return str(email or 'Unknown sender')


def _format_timestamp(value, tz_name='Australia/Brisbane'):
    """An ISO timestamp in the reader's timezone, or the raw value."""
    if not value:
        return ''
    raw = str(value).strip()
    if '.' in raw:
        head, _, tail = raw.partition('.')
        cut = 0
        while cut < len(tail) and tail[cut].isdigit():
            cut += 1
        raw = head + tail[cut:]
    parsed = None
    for fmt in ('%Y-%m-%dT%H:%M:%S%z', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S'):
        try:
            parsed = datetime.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    try:
        parsed = parsed.astimezone(ZoneInfo(tz_name))
    except Exception:
        pass
    return parsed.strftime('%d %b %Y, %H:%M')


def decode_mime_words(value):
    """Decode RFC 2047 encoded-words ('=?utf-8?Q?...?=') into plain text.

    Roughly one mailbox in thirty stores its subject in the encoded form
    the sender wrote, and a document title should read as text.
    """
    if not value:
        return ''
    raw = str(value)
    if '=?' not in raw:
        return raw
    try:
        return str(make_header(decode_header(raw)))
    except Exception:
        return raw


def pdf_filename(subject):
    """A safe download filename for a thread."""
    slug = re.sub(r'[^A-Za-z0-9._-]+', '-', decode_mime_words(subject)).strip('-.')
    slug = re.sub(r'-{2,}', '-', slug)[:60].strip('-.')
    return f'{slug or "thread"}.pdf'


def _image_flowable(data, max_width=CONTENT_WIDTH, max_height=150 * mm):
    """An inline image scaled to fit the page, or None if it cannot be read."""
    try:
        image = Image(io.BytesIO(data))
        width, height = image.drawWidth, image.drawHeight
        if width <= 0 or height <= 0:
            return None
        scale = min(max_width / width, max_height / height, 1.0)
        image.drawWidth = width * scale
        image.drawHeight = height * scale
        return image
    except Exception:
        return None


ThreadPdf = namedtuple('ThreadPdf', 'data story')


def build_thread_pdf(messages, subject=None, thread_id=None, account=None,
                     generated_at=None, attachments=None, inline_images=None,
                     tz_name='Australia/Brisbane'):
    """Lay a thread out as a PDF.

    `messages` is the `/api/threads/<id>/messages` payload.
    `attachments` maps an email id to that message's attachment rows.
    `inline_images` is a list of {'email_id', 'filename', 'data'} for
    attachments small enough to embed.

    Returns a ThreadPdf: `.data` holds the PDF bytes and `.story` the list
    of flowables that were laid out, so a test can assert on what was
    rendered and not only on the bytes.
    """
    styles = _styles()
    subject = decode_mime_words(subject)
    messages = list(messages or [])
    attachments = attachments or {}
    inline_images = inline_images or []

    images_by_email = {}
    for item in inline_images:
        images_by_email.setdefault(item.get('email_id'), []).append(item)

    story = []
    story.append(_para(subject or '(No subject)', styles['title']))

    meta = []
    if account:
        meta.append(f'Account: {account}')
    meta.append(f'Messages: {len(messages)}')
    if thread_id:
        meta.append(f'Thread: {thread_id}')
    if generated_at:
        meta.append(f'Exported: {generated_at}')
    story.append(_para('   |   '.join(meta), styles['meta']))
    story.append(Spacer(1, 4 * mm))

    for index, msg in enumerate(messages, start=1):
        story.append(_para(f'Message {index} of {len(messages)}', styles['head']))
        story.append(_para(f'From: {_sender_label(msg)}', styles['head']))
        for label, key in (('To', 'to_recipients'), ('Cc', 'cc_recipients'),
                           ('Bcc', 'bcc_recipients')):
            line = _addresses(msg.get(key))
            if line:
                story.append(_para(f'{label}: {line}', styles['head']))
        stamps = []
        created = _format_timestamp(msg.get('created_at'), tz_name)
        if created:
            stamps.append(f'Date: {created}')
        if msg.get('folder'):
            stamps.append(f'Folder: {msg["folder"]}')
        if stamps:
            story.append(_para('   |   '.join(stamps), styles['small']))
        story.append(Spacer(1, 2 * mm))

        body = message_body_text(msg)
        story.append(_para(body or '(No message body)', styles['body']))

        rows = attachments.get(msg.get('id')) or []
        if rows:
            story.append(_para('Attachments:', styles['small']))
            for row in rows:
                name = row.get('file_name') or row.get('filename') or 'attachment'
                size = row.get('file_size') or 0
                label = f'- {name}'
                if size:
                    label += f'  ({int(size):,} bytes)'
                story.append(_para(label, styles['small']))

        for item in images_by_email.get(msg.get('id'), []):
            flowable = _image_flowable(item.get('data') or b'')
            if flowable is not None:
                story.append(Spacer(1, 2 * mm))
                story.append(flowable)

        if index < len(messages):
            story.append(Spacer(1, 3 * mm))
            story.append(HRFlowable(width='100%', thickness=0.5, color=RULE,
                                    spaceBefore=2 * mm, spaceAfter=4 * mm))

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4,
                            leftMargin=PAGE_MARGIN, rightMargin=PAGE_MARGIN,
                            topMargin=PAGE_MARGIN, bottomMargin=PAGE_MARGIN,
                            title=str(subject or 'Mail thread'),
                            author=str(account or ''),
                            subject='Mail thread export',
                            creator='Perisyle Mail')

    footer_subject = str(subject or 'Mail thread')[:110]

    def _footer(canv, _doc):
        canv.saveState()
        canv.setFont(_ensure_fonts()['body'], 7.5)
        canv.setFillColor(MUTED)
        canv.drawString(PAGE_MARGIN, 9 * mm, footer_subject)
        canv.drawRightString(A4[0] - PAGE_MARGIN, 9 * mm, f'Page {canv.getPageNumber()}')
        canv.restoreState()

    # The document template consumes the story as it lays it out, so build
    # from a copy and keep the original for the caller to inspect.
    doc.build(list(story), onFirstPage=_footer, onLaterPages=_footer)
    return ThreadPdf(buffer.getvalue(), story)


EMBEDDABLE_IMAGE_TYPES = {'image/png', 'image/jpeg', 'image/gif'}
EMBEDDABLE_IMAGE_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif')


def embeddable_image(row):
    """True when an attachment row is an image small enough to inline.

    Only the formats reportlab can decode are inlined; everything else is
    listed in the attachment manifest by name and size.
    """
    if not isinstance(row, dict):
        return False
    content_type = (row.get('content_type') or '').split(';')[0].strip().lower()
    name = (row.get('file_name') or row.get('filename') or '').lower()
    if content_type:
        if content_type not in EMBEDDABLE_IMAGE_TYPES:
            return False
    elif not name.endswith(EMBEDDABLE_IMAGE_EXTENSIONS):
        return False
    try:
        size = int(row.get('file_size') or 0)
    except (TypeError, ValueError):
        size = 0
    return size <= MAX_INLINE_IMAGE_BYTES


def local_timestamp(tz_name='Australia/Brisbane'):
    """Now, in the reader's timezone, as a short label."""
    try:
        now = datetime.now(ZoneInfo(tz_name))
    except Exception:
        now = datetime.now(dt_timezone.utc)
    return now.strftime('%d %b %Y, %H:%M')
