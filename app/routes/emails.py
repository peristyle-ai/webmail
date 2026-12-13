from flask import (Blueprint, render_template, request, redirect, url_for, session,
                   flash, jsonify, send_file)
from app.api_client import MailServerAPI, AuthenticationError, APIError, require_auth
import bleach
import io
import logging
import re
import base64
from email import policy
from email.parser import BytesParser

emails_bp = Blueprint('emails', __name__)
api = MailServerAPI()
logger = logging.getLogger(__name__)

DEFAULT_MAX_FILE_SIZE = 10 * 1024 * 1024

# Folders whose messages the account SENT. In these the correspondent
# column shows the destination rather than the sender, who is always
# the account itself.
OUTGOING_FOLDERS = ('Sent', 'Drafts')

# Fallback list, used only when the mail server cannot be reached. Keep this
# in sync with ALLOWED_EXTENSIONS in the mail server's
# app/utils/attachment_policy.py.
FALLBACK_ALLOWED_EXTENSIONS = [
    '7z', 'aba', 'bmp', 'bz2', 'cer', 'crt', 'csv', 'doc', 'docx', 'eml',
    'epub', 'gif', 'gz', 'heic', 'heif', 'htm', 'html', 'ics', 'jpeg', 'jpg',
    'json', 'key', 'm4a', 'm4v', 'md', 'mov', 'mp3', 'mp4', 'msg', 'numbers',
    'odp', 'ods', 'odt', 'p12', 'pdf', 'pem', 'pfx', 'png', 'ppt', 'pptx',
    'qbo', 'qif', 'rar', 'rtf', 'tar', 'tgz', 'tif', 'tiff', 'tsv', 'txt',
    'wav', 'webp', 'xls', 'xlsb', 'xlsm', 'xlsx', 'xml', 'xz', 'yaml', 'yml',
    'zip',
]


def _attachment_policy():
    """Template kwargs describing which attachments the mail server accepts.

    Asking the server keeps the compose form's file picker in step with the
    server's policy, instead of carrying a second, drifting copy of it.
    """
    try:
        data = api.get_allowed_attachment_types(session['token']) or {}
        extensions = data.get('allowed_extensions')
        if extensions:
            return {
                'allowed_extensions': sorted(extensions),
                'max_file_size': int(data.get('max_file_size') or DEFAULT_MAX_FILE_SIZE),
            }
    except Exception as e:
        logger.warning('Could not fetch allowed attachment types: %s', e)
    return {
        'allowed_extensions': sorted(FALLBACK_ALLOWED_EXTENSIONS),
        'max_file_size': DEFAULT_MAX_FILE_SIZE,
    }


def handle_csrf_error(error):
    """Recover from a CSRF rejection instead of returning a bare 400.

    CSRFProtect runs as a before_request hook, so the route never runs and
    Flask-WTF's default response is a bare "400 Bad Request -- The CSRF
    tokens do not match." The user loses everything they had typed.

    The usual cause is a session that changed under a page that was left
    open: the session expired and was re-established, so the token
    rendered into the form no longer matches the one in the session.
    Re-render the compose form with the submitted content intact and a
    fresh token, so the message survives and one more click sends it.
    """
    # Only the compose route gets the form back, and only for a signed-in
    # user -- require_auth runs after CSRFProtect, so an anonymous POST
    # must not be handed a compose page.
    if (request.endpoint != 'emails.compose'
            or request.method != 'POST'
            or 'token' not in session):
        return (
            '<!doctype html><title>Session expired</title>'
            '<h1>Session expired</h1>'
            '<p>Your session expired before that could be submitted. '
            'Nothing was sent. Please sign in again and try once more.</p>'
            '<p><a href="/inbox">Back to the inbox</a></p>',
            400,
        )

    form = request.form
    had_files = bool(request.files)

    flash(
        'Your session expired while this message was open, so nothing was sent. '
        'Your message has been put back below'
        + (' -- please choose the attachments again.' if had_files else '.')
        + ' Press Send again.',
        'warning',
    )

    return render_template(
        'compose.html',
        **_attachment_policy(),
        to=form.get('to', ''),
        cc=form.get('cc', ''),
        subject=form.get('subject', ''),
        body=form.get('body', ''),
        forward_email_id=form.get('forward_email_id', '').strip(),
        forwarded_attachments=[],
        in_reply_to=form.get('in_reply_to', '').strip() or None,
        references=form.get('references', '').strip() or None,
        body_is_html=form.get('body_is_html') == '1',
    )


def _upload_attachments(token, email_id, files):
    """Upload each attachment, collecting failures instead of hiding them.

    Returns a list of human-readable errors. An empty list means every file
    was accepted.
    """
    errors = []
    for f in files or []:
        if not f or not f.filename:
            continue
        try:
            api.upload_attachment(token, email_id, f)
        except Exception as exc:
            errors.append(str(exc))
            logger.warning('Attachment upload failed for %s: %s', f.filename, exc)
    return errors

ALLOWED_TAGS = [
    'html', 'body', 'head', 'meta', 'title', 'link', 'style',
    'p', 'br', 'strong', 'em', 'u', 'a', 'ul', 'ol', 'li', 
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 
    'blockquote', 'pre', 'code',
    'table', 'thead', 'tbody', 'tfoot', 'tr', 'td', 'th', 'caption',
    'span', 'div', 'img', 
    'hr', 'sub', 'sup', 'small', 'mark',
    'article', 'section', 'header', 'footer', 'main', 'aside',
    'figure', 'figcaption',
    'font', 'center', 'nobr'
]
ALLOWED_ATTRIBUTES = {
    'body': ['style', 'bgcolor', 'text', 'link', 'vlink', 'alink'],
    'html': ['lang', 'xmlns'],
    'meta': ['charset', 'name', 'content', 'http-equiv'],
    'link': ['href', 'rel', 'type'],
    'style': ['type'],
    'a': ['href', 'title', 'target', 'rel', 'style', 'class'],
    'img': ['src', 'alt', 'width', 'height', 'style', 'class', 'border'],
    'table': ['width', 'cellpadding', 'cellspacing', 'border', 'style', 'class', 'bgcolor', 'align'],
    'td': ['colspan', 'rowspan', 'width', 'style', 'class', 'align', 'valign', 'bgcolor'],
    'th': ['colspan', 'rowspan', 'width', 'style', 'class', 'align', 'valign', 'bgcolor'],
    'tr': ['style', 'class', 'bgcolor', 'align', 'valign'],
    'div': ['style', 'class', 'align'],
    'span': ['style', 'class'],
    'p': ['style', 'class', 'align'],
    'h1': ['style', 'class', 'align'],
    'h2': ['style', 'class', 'align'],
    'h3': ['style', 'class', 'align'],
    'h4': ['style', 'class', 'align'],
    'h5': ['style', 'class', 'align'],
    'h6': ['style', 'class', 'align'],
    'blockquote': ['style', 'class'],
    'figure': ['style', 'class'],
    'figcaption': ['style', 'class'],
    'font': ['face', 'size', 'color', 'style'],
    'ul': ['style', 'class', 'type'],
    'ol': ['style', 'class', 'type', 'start'],
    'li': ['style', 'class'],
}

def parse_mime_body(body_content, content_type=None):
    """Parse MIME content and extract HTML/text body."""
    if not body_content:
        return '', ''
    
    if isinstance(body_content, str):
        body_bytes = body_content.encode('utf-8')
    else:
        body_bytes = body_content
    
    try:
        parser = BytesParser(policy=policy.default)
        msg = parser.parsebytes(body_bytes)
        
        if msg.is_multipart():
            html_body = ''
            text_body = ''
            
            for part in msg.walk():
                content_type_part = part.get_content_type()
                payload = part.get_payload(decode=True)
                
                if payload:
                    try:
                        decoded = payload.decode('utf-8', errors='replace')
                    except:
                        try:
                            decoded = payload.decode('latin-1', errors='replace')
                        except:
                            decoded = str(payload)
                    
                    if content_type_part == 'text/html' and not html_body:
                        html_body = decoded
                    elif content_type_part == 'text/plain' and not text_body:
                        text_body = decoded
            
            return html_body or text_body, html_body
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                try:
                    return payload.decode('utf-8', errors='replace'), ''
                except:
                    return str(payload), ''
            return '', ''
    except Exception as e:
        print(f"Error parsing MIME: {e}")
        return body_content, ''

def extract_sender_from_headers(headers):
    """Extract sender email from email headers"""
    if not headers:
        return None
    
    headers_normalized = headers.replace('\r\n', '\n').replace('\r', '\n')
    
    # Pattern 1: From: "Name" <email> or From: Name <email>
    from_match = re.search(r'From:\s*"([^"]+)"\s*<([^>]+)>', headers_normalized)
    if from_match:
        return {'email': from_match.group(2).strip(), 'name': from_match.group(1).strip()}
    
    # Pattern 2: From: Name <email> (no quotes)
    from_match = re.search(r'From:\s*([^<\n]+?)\s*<([^>]+)>', headers_normalized)
    if from_match:
        return {'email': from_match.group(2).strip(), 'name': from_match.group(1).strip()}
    
    # Pattern 3: From: <email> or From: email (no name)
    from_match = re.search(r'From:\s*<?([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})>?', headers_normalized, re.IGNORECASE)
    if from_match:
        return {'email': from_match.group(1).strip(), 'name': None}
    
    # Fallback: find first email in headers
    email_match = re.search(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', headers_normalized)
    if email_match:
        return {'email': email_match.group(0), 'name': None}
    
    return None

def extract_recipient_from_headers(headers):
    """Extract the first To: address from email headers.

    The header NAME is matched exactly. A loose 'To:' pattern also
    matches the tail of 'In-Reply-To:', 'Reply-To:' and
    'Delivered-To:', and a reply carries a Message-ID there -- which
    is not an address at all. It was shown to the user as the
    recipient of a mail that had been sent to somebody else.
    """
    if not headers:
        return None

    headers_normalized = headers.replace('\r\n', '\n').replace('\r', '\n')

    # Collect the first 'To:' header, joining folded continuation lines.
    to_value = None
    current = None
    for line in headers_normalized.split('\n'):
        if not line.strip():
            continue
        if line[:1] in (' ', '\t'):
            if current == 'to' and to_value is not None:
                to_value += ' ' + line.strip()
            continue
        name, sep, value = line.partition(':')
        if not sep:
            current = None
            continue
        current = name.strip().lower()
        if current == 'to' and to_value is None:
            to_value = value.strip()

    if not to_value:
        return None

    # Pattern 1: To: "Name" <email>
    to_match = re.search(r'"([^"]+)"\s*<([^>]+)>', to_value)
    if to_match:
        return {'email': to_match.group(2).strip(), 'name': to_match.group(1).strip()}

    # Pattern 2: To: Name <email> (no quotes)
    to_match = re.search(r'([^<,\n]+?)\s*<([^>]+)>', to_value)
    if to_match:
        return {'email': to_match.group(2).strip(), 'name': to_match.group(1).strip() or None}

    # Pattern 3: To: <email> or To: email (no name)
    to_match = re.search(r'<?([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})>?', to_value, re.IGNORECASE)
    if to_match:
        return {'email': to_match.group(1).strip(), 'name': None}

    return None

@emails_bp.route('/')
@require_auth
def index():
    return redirect(url_for('emails.inbox'))

@emails_bp.route('/inbox')
@require_auth
def inbox():
    """Inbox view - Gmail-style thread grouping by default.

    Query params:
      folder: folder name (default Inbox)
      view: 'threads' (default, Gmail-style) | 'emails' (legacy per-email row)
      page: 1-indexed page (default 1)
      limit: page size (default 20)
    """
    try:
        folder = request.args.get('folder') or 'Inbox'
        view = request.args.get('view', 'threads')
        page = request.args.get('page', 1, type=int)
        limit = min(request.args.get('limit', 20, type=int), 100)

        session['current_folder'] = folder

        folders_data = api.get_folders(session['token'])
        if isinstance(folders_data, dict):
            folders_list = folders_data.get('folders', [])
        else:
            folders_list = folders_data

        if view == 'emails':
            return _render_email_row_inbox(folder, page, limit, folders_list)

        return _render_thread_inbox(folder, page, limit, folders_list)

    except AuthenticationError:
        session.clear()
        flash('Session expired. Please log in again.', 'warning')
        return redirect(url_for('auth.login'))
    except APIError as e:
        flash(str(e), 'error')
        return redirect(url_for('emails.inbox'))


def _render_thread_inbox(folder, page, limit, folders_list):
    """Gmail-style: one row per thread, with message count badge."""
    offset = (page - 1) * limit
    # Fetch a generous slice to know total. Limit 200 is the server cap,
    # so for very large inboxes this will undercount total - acceptable
    # for the personal mailbox this client targets.
    threads_resp = api.get_threads(
        session['token'], folder=folder, page=1, limit=200,
    )
    threads = threads_resp.get('threads', [])
    total = threads_resp.get('total', len(threads))
    visible_threads = threads[offset:offset + limit]
    unread_count = sum(t.get('unread_count', 0) for t in visible_threads)

    # Defensive enrichment (server returns last_sender.email etc.)
    for t in visible_threads:
        last_sender = t.get('last_sender') or {}
        if not last_sender.get('email') and t.get('participants'):
            ps = t['participants']
            if ps:
                last_sender = {'email': ps[0]['email'], 'name': ps[0].get('name')}
                t['last_sender'] = last_sender

    # An outgoing folder (Sent, Drafts) lists mail the account SENT, so
    # the correspondent column must show the destination -- the sender
    # is the account itself on every row.
    show_recipients = folder in OUTGOING_FOLDERS

    return render_template(
        'inbox.html',
        threads=visible_threads,
        emails=None,
        folders=folders_list,
        current_folder=folder,
        page=page,
        total=total,
        limit=limit,
        unread_count=unread_count,
        view='threads',
        show_recipients=show_recipients,
    )


def _render_email_row_inbox(folder, page, limit, folders_list):
    """Legacy per-email row view, kept for the search results page."""
    emails_data = api.get_emails(
        session['token'], folder=folder, page=1, limit=1000,
    )
    if isinstance(emails_data, list):
        all_emails = emails_data
    else:
        all_emails = emails_data.get('emails', [])

    total_emails = len(all_emails)
    start_idx = (page - 1) * limit
    end_idx = start_idx + limit
    emails_list = all_emails[start_idx:end_idx]

    for email in emails_list:
        if not email.get('sender') and email.get('headers'):
            sender = extract_sender_from_headers(email['headers'])
            if sender:
                email['sender'] = sender

    unread_count = sum(1 for e in emails_list if not e.get('is_read'))

    return render_template(
        'inbox.html',
        threads=None,
        emails=emails_list,
        folders=folders_list,
        current_folder=folder,
        page=page,
        total=total_emails,
        limit=limit,
        unread_count=unread_count,
        view='emails',
        show_recipients=folder in OUTGOING_FOLDERS,
    )

@emails_bp.route('/emails/<int:email_id>')
@require_auth
def email_detail(email_id):
    try:
        email = api.get_email(session['token'], email_id)
        folders_data = api.get_folders(session['token'])
        
        if isinstance(folders_data, list):
            folders_list = folders_data
        else:
            folders_list = folders_data.get('folders', [])
        
        if email and not email.get('sender') and email.get('headers'):
            sender = extract_sender_from_headers(email['headers'])
            if sender:
                email['sender'] = sender
        
        if email and not email.get('recipient') and email.get('headers'):
            recipient = extract_recipient_from_headers(email['headers'])
            if recipient:
                email['recipient'] = recipient
        
        html_content = email.get('html') if email else None

        if not html_content and email and email.get('body'):
            _, html_body = parse_mime_body(email.get('body', ''))
            html_content = html_body

        if html_content:
            email['body_html'] = html_content
        
        attachments = []
        try:
            attachments_data = api.get_attachments(session['token'], email_id)
            if isinstance(attachments_data, list):
                attachments = attachments_data
        except APIError:
            pass
        
        # Fetch recipients for reply-all functionality
        try:
            recipients_data = api.get_email_recipients(session['token'], email_id)
            if isinstance(recipients_data, dict):
                email['to_recipients'] = recipients_data.get('to', [])
                email['cc_recipients'] = recipients_data.get('cc', [])
                email['bcc_recipients'] = recipients_data.get('bcc', [])
        except APIError:
            pass
        
        # Replace CID references in HTML with attachment URLs
        if email.get('body_html') and attachments:
            import re
            # Build map of filename -> attachment URL
            cid_map = {}
            for att in attachments:
                cid_map[att['file_name']] = url_for('emails.download_attachment', attachment_id=att['id'], inline=True)
            
            # Replace cid: URLs
            def replace_cid(match):
                cid = match.group(1)
                # Try with and without @domain part
                for filename, url in cid_map.items():
                    if cid == filename or cid.startswith(filename + '@'):
                        return f'src="{url}"'
                return match.group(0)
            
            email['body_html'] = re.sub(r'src="cid:([^"]+)"', replace_cid, email['body_html'], flags=re.IGNORECASE)
        
        return render_template('email_detail.html', 
                             email=email or {},
                             folders=folders_list,
                             attachments=attachments)
    except AuthenticationError:
        session.clear()
        flash('Session expired. Please log in again.', 'warning')
        return redirect(url_for('auth.login'))
    except APIError as e:
        flash(str(e), 'error')
        return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/<int:email_id>/read-auto', methods=['POST'])
@require_auth
def mark_read_auto(email_id):
    """Auto-mark email as read when opened (called from template)."""
    try:
        api.mark_read(session['token'], email_id)
        return jsonify({'status': 'ok'}), 200
    except (AuthenticationError, APIError):
        return jsonify({'error': 'failed'}), 500

@emails_bp.route('/threads/<thread_id>')
@require_auth
def thread_detail(thread_id):
    """Show all messages in a thread, in chronological order.

    Backed by GET /api/threads/<id>/messages on the mail server (PR4 in
    py_pg_email). The thread_id is a UUID assigned at email-capture time
    (see PR3's compute_thread_id in py_pg_email/app/utils/emails.py).
    """
    try:
        thread = api.get_thread_messages(session['token'], thread_id)

        messages = thread.get('messages', []) if thread else []
        for msg in messages:
            if not msg.get('sender') and msg.get('headers'):
                sender = extract_sender_from_headers(msg['headers'])
                if sender:
                    msg['sender'] = sender
            if not msg.get('recipient') and msg.get('headers'):
                recipient = extract_recipient_from_headers(msg['headers'])
                if recipient:
                    msg['recipient'] = recipient
            # Fetch attachments per message (best-effort — don't fail the whole thread view)
            try:
                att_data = api.get_attachments(session['token'], msg['id'])
                if isinstance(att_data, list):
                    msg['attachments'] = att_data
                else:
                    msg['attachments'] = []
            except APIError:
                msg['attachments'] = []

        folders_data = api.get_folders(session['token'])
        if isinstance(folders_data, dict):
            folders_list = folders_data.get('folders', [])
        else:
            folders_list = folders_data

        return render_template(
            'thread_detail.html',
            thread_id=thread_id,
            subject=thread.get('subject') if thread else None,
            messages=messages,
            folders=folders_list,
        )
    except AuthenticationError:
        session.clear()
        flash('Session expired. Please log in again.', 'warning')
        return redirect(url_for('auth.login'))
    except APIError as e:
        flash(str(e), 'error')
        return redirect(url_for('emails.inbox'))

@emails_bp.route('/threads/<thread_id>/print.pdf')
@require_auth
def print_thread(thread_id):
    """Download the whole thread as a PDF.

    The thread view draws every message body in a sandboxed iframe, so a
    printable document has to be rebuilt from the same API payload. The
    response carries a Content-Disposition, so the browser downloads the
    file and shows its download popup; `?inline=1` opens it in the PDF
    viewer instead.
    """
    # Imported here, not at module scope: reportlab is an optional extra
    # and a missing wheel must not stop the client from starting.
    from app import thread_pdf

    try:
        thread = api.get_thread_messages(session['token'], thread_id)
        messages = thread.get('messages', []) if thread else []
        subject = thread.get('subject') if thread else None

        attachments = {}
        inline_images = []
        for msg in messages:
            try:
                rows = api.get_attachments(session['token'], msg['id'])
            except (APIError, AuthenticationError):
                rows = []
            if not isinstance(rows, list) or not rows:
                continue
            attachments[msg['id']] = rows
            for row in rows:
                if not thread_pdf.embeddable_image(row):
                    continue
                try:
                    fetched = api.download_attachment(session['token'], row.get('id'))
                except (APIError, AuthenticationError):
                    continue
                payload = fetched.get('content') if isinstance(fetched, dict) else None
                if payload:
                    inline_images.append({
                        'email_id': msg.get('id'),
                        'filename': row.get('file_name'),
                        'data': payload,
                    })

        tz_name = session.get('user', {}).get('timezone') or 'Australia/Brisbane'
        pdf = thread_pdf.build_thread_pdf(
            messages,
            subject=subject,
            thread_id=thread_id,
            account=session.get('user', {}).get('email'),
            generated_at=thread_pdf.local_timestamp(tz_name),
            attachments=attachments,
            inline_images=inline_images,
            tz_name=tz_name,
        )

        filename = thread_pdf.pdf_filename(subject)
        as_attachment = request.args.get('inline', '0') != '1'
        return send_file(
            io.BytesIO(pdf.data),
            mimetype='application/pdf',
            as_attachment=as_attachment,
            download_name=filename,
            max_age=0,
        )
    except AuthenticationError:
        session.clear()
        flash('Session expired. Please log in again.', 'warning')
        return redirect(url_for('auth.login'))
    except APIError as e:
        flash(str(e), 'error')
        return redirect(url_for('emails.thread_detail', thread_id=thread_id))
    except Exception as e:
        logger.exception('Could not build the thread PDF: %s', e)
        flash('Could not build the PDF for this thread.', 'error')
        return redirect(url_for('emails.thread_detail', thread_id=thread_id))


@emails_bp.route('/threads/<thread_id>/read-auto', methods=['POST'])
@require_auth
def mark_thread_read_auto(thread_id):
    """Auto-mark thread as read when opened (called from template)."""
    try:
        api.mark_thread_read(session['token'], thread_id)
        return jsonify({'status': 'ok'}), 200
    except (AuthenticationError, APIError):
        return jsonify({'error': 'failed'}), 500

@emails_bp.route('/threads/<thread_id>/read', methods=['POST'])
@require_auth
def mark_thread_read(thread_id):
    """Mark every message in a thread as read."""
    try:
        api.mark_thread_read(session['token'], thread_id)
        return jsonify({'status': 'ok'}), 200
    except AuthenticationError:
        session.clear()
        return jsonify({'error': 'unauthenticated'}), 401
    except APIError as e:
        return jsonify({'error': str(e)}), 500

@emails_bp.route('/attachments/<int:attachment_id>')
@require_auth
def download_attachment(attachment_id):
    try:
        import requests as req_lib
        from app.api_client import _TLS_VERIFY
        headers = {'Authorization': f'Bearer {session["token"]}'}
        response = req_lib.get(
            f'{api.base_url}/api/attachments/{attachment_id}',
            headers=headers,
            stream=True,
            verify=_TLS_VERIFY
        )
        if response.status_code == 200:
            content_disp = response.headers.get('Content-Disposition', '')
            if 'filename="' in content_disp:
                start = content_disp.index('filename="') + len('filename="')
                end = content_disp.index('"', start)
                filename = content_disp[start:end]
            elif 'filename=' in content_disp:
                start = content_disp.index('filename=') + len('filename=')
                rest = content_disp[start:]
                filename = rest.split(';')[0].strip().strip('"\'')
            content_type = response.headers.get('Content-Type', 'application/octet-stream')
            from flask import Response
            from urllib.parse import quote
            encoded_filename = quote(filename)
            
            # Check if inline display is requested (for images in emails)
            inline = request.args.get('inline', 'false').lower() == 'true'
            disposition = 'inline' if inline else 'attachment'
            
            return Response(
                response.iter_content(chunk_size=8192),
                content_type=content_type,
                headers={
                    'Content-Disposition': f"{disposition}; filename=\"{filename}\"; filename*=UTF-8''{encoded_filename}"
                }
            )
        else:
            flash('Attachment not available for download', 'error')
            return redirect(request.referrer or url_for('emails.inbox'))
    except Exception as e:
        flash(f'Error downloading attachment: {str(e)}', 'error')
        return redirect(request.referrer or url_for('emails.inbox'))

@emails_bp.route('/compose', methods=['GET', 'POST'])
@require_auth
def compose():
    forwarded_attachments = []

    if request.method == 'POST':
        # Check if this is a forward redirect (pre-populated form)
        from_forward = request.form.get('from_forward') == '1'
        
        to = request.form.get('to', '').strip()
        cc = request.form.get('cc', '').strip()
        subject = request.form.get('subject', '').strip()
        body = request.form.get('body', '').strip()
        files = request.files.getlist('attachments')
        forward_email_id = request.form.get('forward_email_id', '').strip()
        in_reply_to = request.form.get('in_reply_to', '').strip() or None
        references = request.form.get('references', '').strip() or None
        body_is_html = request.form.get('body_is_html') == '1'

        # Split comma-separated recipients into lists
        to_list = [addr.strip() for addr in to.split(',') if addr.strip()] if to else []
        cc_list = [addr.strip() for addr in cc.split(',') if addr.strip()] if cc else []
        to = ', '.join(to_list)  # normalized for re-display
        cc = ', '.join(cc_list)

        if forward_email_id:
            try:
                forwarded_attachments = api.get_attachments(session['token'], int(forward_email_id)) or []
            except Exception:
                forwarded_attachments = []

        # Check if this is a draft save (via save_draft button)
        save_as_draft = request.form.get('save_draft') == '1'
        
        # If this is a forward redirect, render the form with pre-populated values
        if from_forward:
            if forward_email_id:
                try:
                    forwarded_attachments = api.get_attachments(session['token'], int(forward_email_id)) or []
                except Exception:
                    forwarded_attachments = []
            return render_template(
                'compose.html',
                **_attachment_policy(),
                to=to,
                cc=cc,
                subject=subject,
                body=body,
                forward_email_id=forward_email_id,
                forwarded_attachments=forwarded_attachments,
                in_reply_to=in_reply_to,
                references=references,
                body_is_html=body_is_html,
            )
        
        if not to or not subject:
            flash('To and Subject are required', 'error')
            return render_template(
                'compose.html',
                **_attachment_policy(),
                to=to,
                cc=cc,
                subject=subject,
                body=body,
                forward_email_id=forward_email_id,
                forwarded_attachments=forwarded_attachments,
                in_reply_to=in_reply_to,
                references=references,
                body_is_html=body_is_html,
            )

        try:
            if save_as_draft:
                # Get Drafts folder ID
                folders_data = api.get_folders(session['token'])
                drafts_folder = None
                if isinstance(folders_data, list):
                    drafts_folder = next((f for f in folders_data if f.get('name') == 'Drafts'), None)
                else:
                    drafts_folder = next((f for f in folders_data.get('folders', []) if f.get('name') == 'Drafts'), None)
                
                if not drafts_folder:
                    flash('Drafts folder not found', 'error')
                    return redirect(url_for('emails.inbox'))
                
                result = api.save_draft(session['token'], to_list, subject, body, cc=cc_list or None,
                                        folder_id=drafts_folder['id'])
                email_id = result.get('id') if result else None
                
                # Upload attachments to draft
                upload_errors = []
                if email_id and files:
                    upload_errors = _upload_attachments(session['token'], email_id, files)

                if upload_errors:
                    flash(
                        'Draft saved, but these attachments were rejected: '
                        + '; '.join(upload_errors),
                        'warning'
                    )
                else:
                    flash('Draft saved', 'success')
                return redirect(url_for('emails.compose'))
            else:
                # Split body into plain text and HTML if forwarding HTML
                send_body = body
                send_body_html = None
                if body_is_html:
                    # Body contains HTML — extract plain text version for the text part
                    import re
                    # Simple HTML to text: strip tags but preserve line breaks
                    text_part = re.sub(r'<br\s*/?>', '\n', body, flags=re.IGNORECASE)
                    text_part = re.sub(r'</p\s*>', '\n\n', text_part, flags=re.IGNORECASE)
                    text_part = re.sub(r'<[^>]+>', '', text_part)
                    text_part = re.sub(r'\n{3,}', '\n\n', text_part).strip()
                    send_body = text_part
                    
                    # For HTML part: convert plain text newlines to <br> before any HTML content
                    # This preserves the user's reply formatting when it precedes an HTML quote
                    html_part = body
                    # Find where HTML content starts (first <blockquote, <div, etc.)
                    html_start = re.search(r'<(blockquote|div|table|p|span|br|html|body|head)[\s>]', html_part, re.IGNORECASE)
                    if html_start:
                        # Convert newlines to <br> in the plain text part before HTML
                        plain_part = html_part[:html_start.start()]
                        html_content = html_part[html_start.start():]
                        plain_part = plain_part.replace('\n', '<br>')
                        html_part = plain_part + html_content
                    
                    send_body_html = html_part
                
                result = api.send_email(session['token'], to_list, subject, send_body, cc=cc_list or None,
                                        in_reply_to=in_reply_to, references=references, body_html=send_body_html)
                email_id = result.get('id') if result else None
            forward_copy_failed = False

            upload_errors = []
            if email_id and files:
                upload_errors = _upload_attachments(session['token'], email_id, files)

            if email_id and forward_email_id:
                for attachment in forwarded_attachments:
                    attachment_id = attachment.get('id')
                    if not attachment_id:
                        continue
                    try:
                        api.copy_attachment(session['token'], attachment_id, email_id)
                    except Exception:
                        forward_copy_failed = True

            if upload_errors:
                flash(
                    'Email sent, but these attachments were rejected: '
                    + '; '.join(upload_errors),
                    'warning'
                )
            elif forward_copy_failed:
                flash('Email sent, but one or more forwarded attachments could not be copied.', 'warning')
            else:
                flash('Email sent successfully!', 'success')
            return redirect(url_for('emails.inbox'))
        except AuthenticationError:
            session.clear()
            flash('Session expired. Please log in again.', 'warning')
            return redirect(url_for('auth.login'))
        except APIError as e:
            flash(str(e), 'error')
            return render_template(
                'compose.html',
                **_attachment_policy(),
                to=to,
                cc=cc,
                subject=subject,
                body=body,
                forward_email_id=forward_email_id,
                forwarded_attachments=forwarded_attachments,
                in_reply_to=in_reply_to,
                references=references,
                body_is_html=body_is_html,
            )

    # GET handler — check for query params (reply, etc.)
    to = request.args.get('to', '')
    cc = request.args.get('cc', '')
    subject = request.args.get('subject', '')
    body = request.args.get('body', '')
    forward_email_id = request.args.get('forward_email_id', '').strip()
    in_reply_to = request.args.get('in_reply_to', '').strip()
    references = request.args.get('references', '').strip()
    body_is_html = request.args.get('body_is_html', '')

    if forward_email_id:
        try:
            forwarded_attachments = api.get_attachments(session['token'], int(forward_email_id)) or []
        except Exception:
            forwarded_attachments = []

    return render_template(
        'compose.html',
        **_attachment_policy(),
        to=to,
        cc=cc,
        subject=subject,
        body=body,
        forward_email_id=forward_email_id,
        forwarded_attachments=forwarded_attachments,
        in_reply_to=in_reply_to,
        references=references,
        body_is_html=body_is_html,
    )

def add_to_blocklist(email_address=None, domain=None):
    """Block sender or domain on mail server"""
    try:
        token = session.get('token')
        if token:
            api.block_sender(token, email=email_address, domain=domain)
    except Exception as e:
        print(f"Error blocking on server: {e}")

def get_sender_email_from_email_id(email_id):
    """Get sender email from an email by ID"""
    try:
        email = api.get_email(session['token'], email_id)
        if email:
            # Try sender object first
            sender = email.get('sender')
            if sender and sender.get('email'):
                return sender['email']
            # Fallback: extract from headers
            if email.get('headers'):
                sender = extract_sender_from_headers(email['headers'])
                if sender and sender.get('email'):
                    return sender['email']
            # Last resort: use raw headers string to find From
            headers = email.get('headers', '')
            if headers and 'From:' in headers:
                import re
                from_match = re.search(r'From:\s*(?:"?[^"<\n]+"?\s*)?<?([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})>?', headers, re.IGNORECASE)
                if from_match:
                    return from_match.group(1).lower()
    except Exception as e:
        print(f"Error getting sender: {e}")
    return None

@emails_bp.route('/emails/<int:email_id>/block-sender', methods=['POST'])
@require_auth
def block_sender(email_id):
    try:
        sender_email = get_sender_email_from_email_id(email_id)
        if sender_email:
            add_to_blocklist(email_address=sender_email)
            api.delete_email(session['token'], email_id)
            flash(f'Blocked sender: {sender_email}', 'success')
        else:
            flash(f'Cannot block: email {email_id} has no sender info (headers may be missing)', 'error')
    except AuthenticationError:
        session.clear()
        flash('Session expired', 'warning')
        return redirect(url_for('auth.login'))
    except Exception as e:
        flash(str(e), 'error')
    return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/<int:email_id>/block-domain', methods=['POST'])
@require_auth
def block_domain(email_id):
    try:
        sender_email = get_sender_email_from_email_id(email_id)
        if sender_email and '@' in sender_email:
            domain = sender_email.split('@')[-1]
            add_to_blocklist(domain=domain)
            api.delete_email(session['token'], email_id)
            flash(f'Blocked domain: {domain}', 'success')
        elif sender_email:
            flash(f'Cannot block domain: sender email has no @ symbol', 'error')
        else:
            flash(f'Cannot block: email {email_id} has no sender info (headers may be missing)', 'error')
    except AuthenticationError:
        session.clear()
        flash('Session expired', 'warning')
        return redirect(url_for('auth.login'))
    except Exception as e:
        flash(str(e), 'error')
    return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/bulk-block-sender', methods=['POST'])
@require_auth
def bulk_block_sender():
    email_ids_str = request.form.get('email_ids', '')
    if not email_ids_str:
        flash('No emails selected', 'error')
        return redirect(url_for('emails.inbox'))
    
    email_ids = [int(id) for id in email_ids_str.split(',') if id.isdigit()]
    if not email_ids:
        flash('Invalid selection', 'error')
        return redirect(url_for('emails.inbox'))
    
    blocked_senders = set()
    deleted_count = 0
    errors = []
    
    for email_id in email_ids:
        try:
            sender_email = get_sender_email_from_email_id(email_id)
            if sender_email:
                add_to_blocklist(email_address=sender_email)
                blocked_senders.add(sender_email)
            api.delete_email(session['token'], email_id)
            deleted_count += 1
        except AuthenticationError:
            session.clear()
            flash('Session expired', 'warning')
            return redirect(url_for('auth.login'))
        except Exception as e:
            errors.append(str(e))
    
    if blocked_senders:
        flash(f'Blocked {len(blocked_senders)} sender(s), deleted {deleted_count} email(s)', 'success')
    if errors:
        flash('Some errors: ' + '; '.join(errors), 'error')
    
    return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/bulk-block-domain', methods=['POST'])
@require_auth
def bulk_block_domain():
    email_ids_str = request.form.get('email_ids', '')
    if not email_ids_str:
        flash('No emails selected', 'error')
        return redirect(url_for('emails.inbox'))
    
    email_ids = [int(id) for id in email_ids_str.split(',') if id.isdigit()]
    if not email_ids:
        flash('Invalid selection', 'error')
        return redirect(url_for('emails.inbox'))
    
    blocked_domains = set()
    deleted_count = 0
    errors = []
    
    for email_id in email_ids:
        try:
            sender_email = get_sender_email_from_email_id(email_id)
            if sender_email and '@' in sender_email:
                domain = sender_email.split('@')[-1]
                add_to_blocklist(domain=domain)
                blocked_domains.add(domain)
            api.delete_email(session['token'], email_id)
            deleted_count += 1
        except AuthenticationError:
            session.clear()
            flash('Session expired', 'warning')
            return redirect(url_for('auth.login'))
        except Exception as e:
            errors.append(str(e))
    
    if blocked_domains:
        flash(f'Blocked {len(blocked_domains)} domain(s), deleted {deleted_count} email(s)', 'success')
    if errors:
        flash('Some errors: ' + '; '.join(errors), 'error')
    
    return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/bulk-move', methods=['POST'])
@require_auth
def bulk_move():
    email_ids_str = request.form.get('email_ids', '')
    folder_id = request.form.get('folder_id', type=int)
    
    if not email_ids_str:
        flash('No emails selected', 'error')
        return redirect(url_for('emails.inbox'))
    
    if not folder_id:
        flash('Please select a folder', 'error')
        return redirect(url_for('emails.inbox'))
    
    email_ids = [int(id) for id in email_ids_str.split(',') if id.isdigit()]
    if not email_ids:
        flash('Invalid selection', 'error')
        return redirect(url_for('emails.inbox'))
    
    moved_count = 0
    errors = []
    
    for email_id in email_ids:
        try:
            api.move_email(session['token'], email_id, folder_id)
            moved_count += 1
        except AuthenticationError:
            session.clear()
            flash('Session expired', 'warning')
            return redirect(url_for('auth.login'))
        except Exception as e:
            errors.append(str(e))
    
    if moved_count > 0:
        flash(f'Moved {moved_count} email(s)', 'success')
    if errors:
        flash('Some emails could not be moved: ' + '; '.join(errors), 'error')
    
    return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/<int:email_id>/reply-all')
@require_auth
def reply_all(email_id):
    try:
        email = api.get_email(session['token'], email_id)
        
        if not email:
            flash('Email not found', 'error')
            return redirect(url_for('emails.inbox'))
        
        # Extract sender from headers if not in response
        if not email.get('sender') and email.get('headers'):
            sender = extract_sender_from_headers(email['headers'])
            if sender:
                email['sender'] = sender
        
        # Build reply-all: To includes original sender + all original To recipients (except self)
        # CC includes all original CC recipients (except self)
        current_user_email = session.get('user', {}).get('email', '')
        
        # Get original recipients from the email
        original_to = []
        original_cc = []
        
        # Fetch recipients from the recipients endpoint
        try:
            recipients_data = api.get_email_recipients(session['token'], email_id)
            if isinstance(recipients_data, dict):
                original_to = [r['email'] for r in recipients_data.get('to', []) if r.get('email')]
                original_cc = [r['email'] for r in recipients_data.get('cc', []) if r.get('email')]
        except APIError:
            pass
        
        # Fallback: use the recipient field if no recipients data
        if not original_to and email.get('recipient'):
            original_to = [email['recipient'].get('email', '')]
        
        # Build To: original sender + all original To recipients (except current user)
        to_list = []
        sender_email = email.get('sender', {}).get('email', '') if email.get('sender') else ''
        if sender_email and sender_email != current_user_email:
            to_list.append(sender_email)
        for r in original_to:
            if r and r != current_user_email and r not in to_list:
                to_list.append(r)
        
        # Build Cc: all original CC recipients (except current user)
        cc_list = []
        for r in original_cc:
            if r and r != current_user_email and r not in cc_list:
                cc_list.append(r)
        
        to = ', '.join(to_list)
        cc = ', '.join(cc_list)
        
        subject = email.get('subject', '')
        if subject and not subject.startswith('Re: '):
            subject = f"Re: {subject}"
        elif not subject:
            subject = "Re: (No subject)"
        
        # Threading headers for reply
        message_id = email.get('message_id', '')
        references = email.get('references_chain', '') or ''
        if message_id:
            if references:
                references = f"{references} {message_id}"
            else:
                references = message_id
        
        # Quote original
        from app import format_datetime
        sender_email = email.get('sender', {}).get('email', 'Unknown') if email.get('sender') else 'Unknown'
        sent_at = format_datetime(email.get('created_at', '')) or email.get('created_at', '')
        
        # Use HTML body if available, otherwise plain text
        original_html = email.get('html') or email.get('body_html', '')
        original_text = email.get('body', '')
        
        if original_html:
            quoted_body = f"\n\nOn {sent_at}, {sender_email} wrote:\n<blockquote>{original_html}</blockquote>"
            body_is_html = True
        else:
            quoted_body = f"\n\nOn {sent_at}, {sender_email} wrote:\n> {original_text.replace(chr(10), chr(10) + '> ')}"
            body_is_html = False
        
        return render_template('forward_redirect.html',
            to=to,
            cc=cc,
            subject=subject,
            body=quoted_body,
            in_reply_to=message_id,
            references=references,
            body_is_html='1' if body_is_html else '',
        )
    except AuthenticationError:
        session.clear()
        flash('Session expired', 'warning')
        return redirect(url_for('auth.login'))
    except APIError as e:
        flash(str(e), 'error')
        return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/<int:email_id>/reply')
@require_auth
def reply(email_id):
    try:
        email = api.get_email(session['token'], email_id)
        
        if not email:
            flash('Email not found', 'error')
            return redirect(url_for('emails.inbox'))
        
        # Extract sender from headers if not in response
        if not email.get('sender') and email.get('headers'):
            sender = extract_sender_from_headers(email['headers'])
            if sender:
                email['sender'] = sender
        
        # Build reply
        to = email.get('sender', {}).get('email', '') if email.get('sender') else ''
        subject = email.get('subject', '')
        if subject and not subject.startswith('Re: '):
            subject = f"Re: {subject}"
        elif not subject:
            subject = "Re: (No subject)"
        
        # Threading headers for reply
        message_id = email.get('message_id', '')
        references = email.get('references_chain', '') or ''
        if message_id:
            # Add original message_id to references chain
            if references:
                references = f"{references} {message_id}"
            else:
                references = message_id
        
        # Quote original
        from app import format_datetime
        sender_email = email.get('sender', {}).get('email', 'Unknown') if email.get('sender') else 'Unknown'
        sent_at = format_datetime(email.get('created_at', '')) or email.get('created_at', '')
        
        # Use HTML body if available, otherwise plain text
        original_html = email.get('html') or email.get('body_html', '')
        original_text = email.get('body', '')
        
        if original_html:
            # Reply with HTML: include original HTML content in blockquote
            # Convert plain text newlines to <br> so they render in HTML context
            quoted_body = f"\n\nOn {sent_at}, {sender_email} wrote:\n<blockquote>{original_html}</blockquote>"
            body_is_html = True
        else:
            # Plain text reply: use > prefixes, keep as plain text
            quoted_body = f"\n\nOn {sent_at}, {sender_email} wrote:\n> {original_text.replace(chr(10), chr(10) + '> ')}"
            body_is_html = False
        
        # Render a form that auto-submits to compose with the reply data
        # This avoids both long URLs (414) and session issues
        return render_template('forward_redirect.html',
            to=to,
            subject=subject,
            body=quoted_body,
            in_reply_to=message_id,
            references=references,
            body_is_html='1' if body_is_html else '',
        )
    except AuthenticationError:
        session.clear()
        flash('Session expired', 'warning')
        return redirect(url_for('auth.login'))
    except APIError as e:
        flash(str(e), 'error')
        return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/<int:email_id>/forward')
@require_auth
def forward(email_id):
    import sys
    print(f"DEBUG: forward route called for email_id={email_id}", file=sys.stderr, flush=True)
    try:
        email = api.get_email(session['token'], email_id)
        
        # Build forward
        subject = email.get('subject', '')
        if not subject.startswith('Fw: '):
            subject = f"Fw: {subject}"
        
        # Quote original
        if not email.get('recipient') and email.get('headers'):
            recipient = extract_recipient_from_headers(email['headers'])
            if recipient:
                email['recipient'] = recipient
        recipient_email = email.get('recipient', {}).get('email', '') if email.get('recipient') else ''
        
        # Use HTML body if available, otherwise plain text
        original_html = email.get('html') or email.get('body_html', '')
        original_text = email.get('body', '')
        
        if original_html:
            # Forward as HTML: include original HTML content
            quoted_body = f"\n\n---------- Forwarded message ----------\nFrom: {email.get('sender', {}).get('email', '')}\nDate: {email.get('created_at', '')}\nSubject: {email.get('subject', '')}\nTo: {recipient_email}\n\n{original_html}"
            # Mark as HTML so compose knows to send as HTML
            body_is_html = True
        else:
            quoted_body = f"\n\n---------- Forwarded message ----------\nFrom: {email.get('sender', {}).get('email', '')}\nDate: {email.get('created_at', '')}\nSubject: {email.get('subject', '')}\nTo: {recipient_email}\n\n{original_text}"
            body_is_html = False
        
        # Render a form that auto-submits to compose with the forward data
        # This avoids both long URLs (414) and session issues
        return render_template('forward_redirect.html',
            subject=subject,
            body=quoted_body,
            forward_email_id=email_id,
            body_is_html='1' if body_is_html else '',
        )
    except (AuthenticationError, APIError) as e:
        flash(str(e), 'error')
        return redirect(url_for('emails.email_detail', email_id=email_id))

@emails_bp.route('/emails/<int:email_id>/read', methods=['POST'])
@require_auth
def mark_read(email_id):
    try:
        api.mark_read(session['token'], email_id)
        flash('Email marked as read', 'success')
    except AuthenticationError:
        session.clear()
        flash('Session expired', 'warning')
    except APIError as e:
        flash(str(e), 'error')
    
    return redirect(request.referrer or url_for('emails.inbox'))

@emails_bp.route('/emails/<int:email_id>/star', methods=['POST'])
@require_auth
def toggle_star(email_id):
    try:
        result = api.toggle_star(session['token'], email_id)
        status = 'starred' if result.get('is_starred') else 'unstarred'
        flash(f'Email {status}', 'success')
    except AuthenticationError:
        session.clear()
        flash('Session expired', 'warning')
    except APIError as e:
        flash(str(e), 'error')
    
    return redirect(request.referrer or url_for('emails.inbox'))

@emails_bp.route('/emails/<int:email_id>/delete', methods=['POST'])
@require_auth
def delete_email(email_id):
    try:
        api.delete_email(session['token'], email_id)
        flash('Email deleted', 'success')
    except AuthenticationError:
        session.clear()
        flash('Session expired', 'warning')
    except APIError as e:
        flash(str(e), 'error')
    
    return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/bulk-delete', methods=['POST'])
@require_auth
def bulk_delete():
    email_ids_str = request.form.get('email_ids', '')
    if not email_ids_str:
        flash('No emails selected', 'error')
        return redirect(url_for('emails.inbox'))
    
    email_ids = [int(id) for id in email_ids_str.split(',') if id.isdigit()]
    if not email_ids:
        flash('Invalid selection', 'error')
        return redirect(url_for('emails.inbox'))
    
    deleted_count = 0
    errors = []
    for email_id in email_ids:
        try:
            api.delete_email(session['token'], email_id)
            deleted_count += 1
        except AuthenticationError:
            session.clear()
            flash('Session expired. Please log in again.', 'warning')
            return redirect(url_for('auth.login'))
        except APIError as e:
            errors.append(str(e))
    
    if deleted_count > 0:
        flash(f'{deleted_count} email(s) deleted', 'success')
    if errors:
        flash('Some emails could not be deleted: ' + '; '.join(errors), 'error')
    
    return redirect(url_for('emails.inbox'))

@emails_bp.route('/emails/<int:email_id>/move', methods=['POST'])
@require_auth
def move_email(email_id):
    folder_id = request.form.get('folder_id', type=int)
    if not folder_id:
        flash('Please select a folder', 'error')
        return redirect(request.referrer or url_for('emails.inbox'))
    
    try:
        api.move_email(session['token'], email_id, folder_id)
        flash('Email moved', 'success')
    except AuthenticationError:
        session.clear()
        flash('Session expired', 'warning')
    except APIError as e:
        flash(str(e), 'error')
    
    return redirect(request.referrer or url_for('emails.inbox'))

@emails_bp.route('/search')
@require_auth
def search():
    query = request.args.get('q', '').strip()
    if not query:
        return redirect(url_for('emails.inbox'))
    
    try:
        folder_id = request.args.get('folder_id', type=int)
        flag = request.args.get('flag')
        page = request.args.get('page', 1, type=int)
        limit = 20
        
        results = api.search_emails(session['token'], query, folder_id=folder_id, flag=flag, page=page, limit=limit)
        folders_data = api.get_folders(session['token'])
        
        # Handle both list and dict responses
        if isinstance(results, list):
            emails_list = results
            total_results = len(results)
        else:
            emails_list = results.get('emails', [])
            total_results = results.get('total', len(emails_list))
        
        # Handle folders response
        if isinstance(folders_data, list):
            folders_list = folders_data
        else:
            folders_list = folders_data.get('folders', [])
        
        # Enrich emails with sender info from headers
        for email in emails_list:
            if not email.get('sender') and email.get('headers'):
                sender = extract_sender_from_headers(email['headers'])
                if sender:
                    email['sender'] = sender
        
        return render_template('inbox.html',
                             threads=None,
                             emails=emails_list,
                             folders=folders_list,
                             current_folder=None,
                             page=page,
                             total=total_results,
                             limit=limit,
                             search_query=query,
                             is_search=True,
                             view='emails',
                             show_recipients=False)
    except AuthenticationError:
        session.clear()
        flash('Session expired. Please log in again.', 'warning')
        return redirect(url_for('auth.login'))
    except APIError as e:
        flash(str(e), 'error')
        return redirect(url_for('emails.inbox'))
