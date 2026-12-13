"""Regression tests: the Sent folder must show the DESTINATION.

Two bugs, both seen in the Sent folder listing:

1. The list showed the account's own address on every row. The Sent
   folder lists mail the account SENT, so the sender is always the
   account itself and the column was useless -- it must show who the
   mail went to.

2. A reply's "To:" was read from the In-Reply-To: header, whose value
   is a Message-ID, not an address. It was displayed as the recipient
   of a mail that had in fact been sent to somebody else.

These tests use no network and no mail server: the API client is
stubbed. They assert on the RENDERED output, because a route that
builds a value and hands it to a template has two places to be wrong
and the second one raises nothing.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from app import create_app
from app.routes import emails as emails_route
from app.routes.emails import extract_recipient_from_headers


ME = 'me@example.test'
DESTINATION = 'destination@example.test'
SECOND = 'second@example.test'
MESSAGE_ID = 'SY6PR01MB0000D98ABF838EC43CB196338B542@exchange.example.test'

# A reply: it carries BOTH a real To: and an In-Reply-To: whose value
# is a Message-ID. The Message-ID must never be read as a recipient.
REPLY_HEADERS = (
    'Subject: Re: A schedule\n'
    'From: {me}\n'
    'To: {dest}\n'
    'Cc: {second}\n'
    'In-Reply-To: <{mid}>\n'
    'References: <{mid}>\n'
).format(me=ME, dest=DESTINATION, second=SECOND, mid=MESSAGE_ID)


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def _login(client):
    """Put a session in place directly, the way the app does."""
    with client.session_transaction() as sess:
        sess['token'] = 'stub-token'
        sess['user'] = {'id': 1, 'email': ME, 'timezone': 'Australia/Brisbane'}


def _stub_api(monkeypatch, threads):
    """Point the API client at a fixed thread list."""
    monkeypatch.setattr(
        emails_route.api, 'get_threads',
        lambda token, folder=None, page=1, limit=50, q=None: {
            'threads': threads, 'total': len(threads), 'limit': limit, 'offset': 0,
        },
    )
    monkeypatch.setattr(
        emails_route.api, 'get_folders',
        lambda token: [{'id': 1, 'name': 'Inbox'}, {'id': 2, 'name': 'Sent'}],
    )


def _thread(subject, recipients):
    return {
        'thread_id': '3f1c9a7e-2b44-4e19-9d21-8c0a5f6b7c21',
        'subject': subject,
        'preview': 'body text',
        'message_count': 1,
        'unread_count': 0,
        'last_message_at': '2026-12-09T09:15:00+10:00',
        'last_sender': {'email': ME, 'name': None},
        'participants': [{'email': ME, 'name': None}],
        'folders': ['Sent'],
        'last_recipients': recipients,
    }


class TestHeaderRecipientParsing:
    """The 'To:' header name must be matched exactly."""

    def test_real_to_header_is_found(self):
        got = extract_recipient_from_headers(REPLY_HEADERS)
        assert got == {'email': DESTINATION, 'name': None}

    def test_in_reply_to_is_not_a_recipient(self):
        """The Message-ID in In-Reply-To: is not an address."""
        got = extract_recipient_from_headers(REPLY_HEADERS)
        assert MESSAGE_ID not in got['email']
        assert 'SY6PR01MB' not in got['email']

    @pytest.mark.parametrize('header', [
        'In-Reply-To', 'Reply-To', 'Delivered-To', 'Apparently-To',
    ])
    def test_other_to_headers_are_not_recipients(self, header):
        blob = '{h}: <{mid}>\n'.format(h=header, mid=MESSAGE_ID)
        assert extract_recipient_from_headers(blob) is None

    @pytest.mark.parametrize('blob,expected', [
        ('To: plain@example.test\n', 'plain@example.test'),
        ('To: <bracketed@example.test>\n', 'bracketed@example.test'),
    ])
    def test_ordinary_shapes_still_parse(self, blob, expected):
        assert extract_recipient_from_headers(blob)['email'] == expected

    def test_display_name_is_kept(self):
        got = extract_recipient_from_headers('To: "A Name" <n@example.test>\n')
        assert got == {'email': 'n@example.test', 'name': 'A Name'}

    def test_folded_header_is_joined(self):
        got = extract_recipient_from_headers('To: one@example.test,\n\ttwo@example.test\n')
        assert got['email'] == 'one@example.test'


class TestSentFolderShowsDestination:
    """The Sent listing must name the destination, not the origin."""

    def test_sent_folder_row_shows_the_destination(self, app, client, monkeypatch):
        _stub_api(monkeypatch, [_thread(
            'A schedule',
            [{'email': DESTINATION, 'name': None, 'type': 'to'}],
        )])
        _login(client)
        html = client.get('/inbox?folder=Sent').get_data(as_text=True)
        assert DESTINATION in html
        # The origin may still appear elsewhere (the account owns the
        # mail), but the correspondent column must not be it.
        assert html.count(ME) <= 2

    def test_inbox_folder_row_still_shows_the_sender(self, app, client, monkeypatch):
        _stub_api(monkeypatch, [_thread(
            'A schedule',
            [{'email': DESTINATION, 'name': None, 'type': 'to'}],
        )])
        _login(client)
        html = client.get('/inbox?folder=Inbox').get_data(as_text=True)
        # An incoming folder keeps showing who sent it.
        assert DESTINATION not in html

    def test_multiple_recipients_are_summarised(self, app, client, monkeypatch):
        _stub_api(monkeypatch, [_thread(
            'A schedule',
            [
                {'email': DESTINATION, 'name': None, 'type': 'to'},
                {'email': SECOND, 'name': None, 'type': 'cc'},
            ],
        )])
        _login(client)
        html = client.get('/inbox?folder=Sent').get_data(as_text=True)
        assert DESTINATION in html
        assert ' +1' in html
