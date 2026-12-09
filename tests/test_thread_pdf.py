"""Regression test: the thread view had no way to print a thread.

`GET /threads/<id>` draws every message body inside a sandboxed iframe, so
the printable document is rebuilt server-side from the same API payload and
returned as a PDF with a Content-Disposition, which is what makes the
browser download it and show its download popup.

These tests use no network and no mail server: the API client is stubbed.
They assert on the RENDERED output -- the thread page's HTML and the text
inside the generated PDF -- because a route that builds a value and hands
it to a template has two places to be wrong and the second one raises
nothing.
"""

import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from app import create_app
from app.routes import emails as emails_route


THREAD_ID = '3f1c9a7e-2b44-4e19-9d21-8c0a5f6b7c21'
ME = 'me@example.test'
SENDER = 'sender@ext.test'
OTHER = 'other@ext.test'
CC = 'cc@ext.test'

MESSAGES = [
    {
        'id': 11,
        'message_id': '<one@example.test>',
        'sender': {'email': SENDER, 'name': 'Sender Person'},
        'to_recipients': [{'email': ME}],
        'cc_recipients': [{'email': CC}],
        'bcc_recipients': [],
        'recipient': {'email': ME},
        'folder': 'Inbox',
        'subject': 'A thread about the schedule',
        'body': 'First message body, with a line break.',
        'html': None,
        'is_read': False,
        'is_starred': False,
        'created_at': '2026-12-01T09:15:00+10:00',
    },
    {
        'id': 12,
        'message_id': '<two@example.test>',
        'sender': {'email': OTHER, 'name': None},
        'to_recipients': [{'email': ME}, {'email': SENDER}],
        'cc_recipients': [],
        'bcc_recipients': [],
        'recipient': {'email': ME},
        'folder': 'Inbox',
        'subject': 'Re: Icing sugar SOP',
        'body': '',
        'html': '<html><body><p>Second message body.</p></body></html>',
        'is_read': True,
        'is_starred': False,
        'created_at': '2026-12-02T14:00:00+10:00',
    },
]


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    return app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def stub_api(monkeypatch):
    class StubAPI:
        def get_thread_messages(self, token, thread_id):
            return {'thread_id': thread_id, 'subject': 'A thread about the schedule',
                    'messages': MESSAGES}

        def get_attachments(self, token, email_id):
            return [{'id': 501, 'email_id': email_id, 'file_name': 'notes.pdf',
                     'content_type': 'application/pdf', 'file_size': 4096}]

        def download_attachment(self, token, attachment_id):
            return {'filename': 'notes.pdf', 'content_type': 'application/pdf',
                    'content': b'%PDF-1.4 fake bytes'}

        def get_folders(self, token):
            return {'folders': []}

    stub = StubAPI()
    monkeypatch.setattr(emails_route, 'api', stub)
    return stub


def _login(client):
    with client.session_transaction() as sess:
        sess['token'] = 'stub-token'
        sess['user'] = {'id': 1, 'email': ME, 'timezone': 'Australia/Brisbane'}


def _pdf_text(data):
    """The text inside a PDF, via pdftotext, or None if it is not installed."""
    if not shutil.which('pdftotext'):
        return None
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '_thread_pdf_out.txt')
    with open(path, 'wb') as handle:
        handle.write(data)
    try:
        out = subprocess.run(['pdftotext', '-layout', path, '-'],
                             capture_output=True, text=True, timeout=30)
        return out.stdout
    finally:
        if os.path.exists(path):
            os.remove(path)


def test_thread_view_offers_a_print_button(client, stub_api):
    """The thread page must carry a link to the PDF, in the rendered HTML."""
    _login(client)
    resp = client.get(f'/threads/{THREAD_ID}')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'print-thread-btn' in html, 'the thread page has no print button'
    assert f'/threads/{THREAD_ID}/print.pdf' in html, \
        'the print button does not point at the PDF route'


def test_print_route_returns_a_pdf_download(client, stub_api):
    """The route must hand back a PDF as a download."""
    _login(client)
    resp = client.get(f'/threads/{THREAD_ID}/print.pdf')
    assert resp.status_code == 200, f'expected a PDF, got {resp.status_code}'
    assert resp.headers['Content-Type'] == 'application/pdf'
    disposition = resp.headers.get('Content-Disposition', '')
    assert 'attachment' in disposition, \
        f'the PDF is not offered as a download: {disposition!r}'
    assert '.pdf' in disposition, \
        f'the download filename does not end in .pdf: {disposition!r}'
    data = resp.get_data()
    assert data.startswith(b'%PDF-'), 'the response body is not a PDF'
    assert data.rstrip().endswith(b'%%EOF'), 'the PDF is truncated'


def test_print_route_can_open_inline(client, stub_api):
    """`?inline=1` opens the PDF in the viewer instead of downloading it."""
    _login(client)
    resp = client.get(f'/threads/{THREAD_ID}/print.pdf?inline=1')
    assert resp.status_code == 200
    assert 'attachment' not in resp.headers.get('Content-Disposition', '')


def test_print_route_needs_a_session(client, stub_api):
    """No session, no PDF."""
    resp = client.get(f'/threads/{THREAD_ID}/print.pdf')
    assert resp.status_code in (302, 401, 403)
    assert '/login' in resp.headers.get('Location', '')


def test_pdf_carries_every_message_of_the_thread(client, stub_api):
    """Every message in the thread must be in the PDF, not just the first."""
    _login(client)
    data = client.get(f'/threads/{THREAD_ID}/print.pdf').get_data()
    text = _pdf_text(data)
    if text is None:
        pytest.skip('pdftotext is not installed')
    assert 'A thread about the schedule' in text, 'the subject is missing from the PDF'
    assert 'First message body' in text, 'the first message body is missing'
    assert 'Second message body' in text, 'the second message body is missing'
    assert 'Message 1 of 2' in text and 'Message 2 of 2' in text, \
        'the PDF does not show that the whole thread was printed'
    assert SENDER in text, 'the sender is missing from the PDF'
    assert CC in text, 'the Cc recipient is missing from the PDF'
    assert 'notes.pdf' in text, 'the attachment manifest is missing'


def test_pdf_does_not_render_markup_from_a_message(client, monkeypatch):
    """A body is data: its markup must not become markup in the PDF."""
    nasty = dict(MESSAGES[1])
    nasty['id'] = 12
    nasty['body'] = ''
    nasty['html'] = ('<html><body><p>Visible text</p>'
                     '<script>alert("xss")</script>'
                     '<b>bold claim</b></body></html>')
    monkeypatch.setattr(emails_route, 'api', type('S', (), {
        'get_thread_messages': lambda self, token, thread_id: {
            'thread_id': thread_id, 'subject': 'Markup', 'messages': [nasty]},
        'get_attachments': lambda self, token, email_id: [],
        'get_folders': lambda self, token: {'folders': []},
    })())
    _login(client)
    data = client.get(f'/threads/{THREAD_ID}/print.pdf').get_data()
    text = _pdf_text(data)
    if text is None:
        pytest.skip('pdftotext is not installed')
    assert 'Visible text' in text, 'the message text is missing from the PDF'
    assert 'alert' not in text, 'a script from a message body was rendered'


def test_download_filename_cannot_escape_its_directory(client, stub_api):
    """The filename comes from the subject, which is untrusted."""
    from app import thread_pdf
    name = thread_pdf.pdf_filename('../../etc/passwd')
    assert '/' not in name and '..' not in name, \
        f'the download filename can escape the download directory: {name!r}'
    assert name.endswith('.pdf')
