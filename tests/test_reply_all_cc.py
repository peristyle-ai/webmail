"""Regression test: Reply All dropped every Cc recipient.

`GET /emails/<id>/reply-all` works out the Cc list from the mail
server's `/api/emails/<id>/recipients` endpoint and hands it to the
`forward_redirect.html` template. That template auto-submits a POST to
`/compose`, and the compose route reads `cc` back out of the form. The
template had hidden inputs for `to`, `subject`, `body`, `in_reply_to`
and `references` -- but no `cc` input at all, so the value was computed
correctly and then silently thrown away. The user reached a compose
screen with an empty Cc field every single time.

The defect was present from the commit that introduced Reply All
(`05430f1`, 2026-10-07) and is still present upstream on `main`.

These tests use no network and no mail server: the API client is stubbed.
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from app import create_app
from app.routes import emails as emails_route


ME = 'me@example.test'
SENDER = 'sender@ext.test'
TO_OTHER = 'other@ext.test'
CC_ONE = 'cc1@ext.test'
CC_TWO = 'cc2@ext.test'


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
        def get_allowed_attachment_types(self, token):
            return {'allowed_extensions': ['pdf'], 'max_file_size': 10485760}

        def get_email(self, token, email_id):
            return {
                'id': email_id,
                'subject': 'Icing Sugar Mill SOP',
                'sender': {'email': SENDER},
                'body': 'the original body',
                'message_id': '<original@example.test>',
            }

        def get_email_recipients(self, token, email_id):
            return {
                'to': [{'email': ME}, {'email': TO_OTHER}],
                'cc': [{'email': CC_ONE}, {'email': CC_TWO}],
                'bcc': [{'email': 'hidden@ext.test'}],
            }

    stub = StubAPI()
    monkeypatch.setattr(emails_route, 'api', stub)
    return stub


def _login(client):
    with client.session_transaction() as sess:
        sess['token'] = 'stub-token'
        sess['user'] = {'id': 1, 'email': ME, 'timezone': 'Australia/Brisbane'}


def _hidden_inputs(html):
    """Return {name: value} for every hidden input in the rendered form."""
    out = {}
    for tag in re.findall(r'<input[^>]*>', html):
        name = re.search(r'name="([^"]+)"', tag)
        value = re.search(r'value="([^"]*)"', tag)
        if name:
            out[name.group(1)] = value.group(1) if value else ''
    return out


def test_reply_all_form_carries_the_cc_recipients(client, stub_api):
    """The redirect form must carry the original Cc list."""
    _login(client)
    resp = client.get('/emails/42/reply-all')
    assert resp.status_code == 200

    inputs = _hidden_inputs(resp.get_data(as_text=True))
    assert 'cc' in inputs, (
        'the reply-all redirect form has no cc input, so every Cc '
        'recipient is discarded on the way to compose'
    )
    assert CC_ONE in inputs['cc'] and CC_TWO in inputs['cc'], \
        f"cc input carries {inputs['cc']!r}, expected both original Cc addresses"


def test_reply_all_excludes_the_signed_in_user_from_cc(client, stub_api):
    """Replying to your own mail must not put you in your own Cc."""
    _login(client)
    resp = client.get('/emails/42/reply-all')
    inputs = _hidden_inputs(resp.get_data(as_text=True))
    assert ME not in inputs.get('cc', ''), \
        'the signed-in user was not excluded from the Cc list'


def test_cc_survives_the_post_to_compose(client, stub_api):
    """End to end: reply-all -> compose must show the Cc recipients."""
    _login(client)
    resp = client.get('/emails/42/reply-all')
    form = _hidden_inputs(resp.get_data(as_text=True))
    form['from_forward'] = '1'

    posted = client.post('/compose', data=form)
    assert posted.status_code == 200

    html = posted.get_data(as_text=True)
    cc_field = re.search(r'<input[^>]*id="cc"[^>]*>', html)
    assert cc_field, 'the compose page has no Cc field'
    value = re.search(r'value="([^"]*)"', cc_field.group(0))
    assert value, 'the compose Cc field renders no value'
    assert CC_ONE in value.group(1) and CC_TWO in value.group(1), \
        f'the compose Cc field shows {value.group(1)!r}, expected both addresses'


def test_a_plain_reply_emits_no_cc_input(client, stub_api):
    """The reply and forward flows pass no cc -- no stray empty field."""
    _login(client)
    resp = client.get('/emails/42/reply')
    assert resp.status_code == 200
    inputs = _hidden_inputs(resp.get_data(as_text=True))
    assert 'cc' not in inputs, \
        'the plain reply form grew a cc input it has no value for'
