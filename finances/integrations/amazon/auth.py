"""Authentication layer for experimental Amazon integration (v1.9.0).

Supports:
1. Direct JSON cookie import (passwordless, recommended fallback).
2. Credentials + TOTP / interactive OTP via amazon-auth / Playwright browser extra
   (handles AWS WAF JavaScript challenges without storing plaintext passwords).

Security & compliance:
- All cookies, emails, passwords, and TOTP secrets are Fernet-encrypted at rest.
- Visual CAPTCHAs are NEVER solved or bypassed: returns status='CAPTCHA_REQUIRED'
  so the user completes login in their own browser and imports session cookies.
"""

import base64
import binascii
import importlib.util
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
from pathlib import Path

from django.core.cache import cache

from .crypto import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

OTP_CACHE_PREFIX = 'amazon_otp_challenge:'
OTP_CACHE_TTL_SECONDS = 300
LIVE_OTP_TIMEOUT_SECONDS = 180
_PENDING_LOGINS = {}
_PENDING_LOGINS_LOCK = threading.Lock()


def validate_totp_secret(otp_secret):
    """Validate and normalize an optional Base32 TOTP authenticator setup key.

    Rejects 6-8 digit temporary OTP codes with a clear user-friendly message.
    """
    cleaned = (otp_secret or '').strip().replace(' ', '').replace('-', '')
    if not cleaned:
        return ''
    if re.fullmatch(r'\d{6,8}', cleaned):
        raise ValueError(
            "That looks like a 6-digit temporary code, not a 2FA Setup Key. "
            "Leave this field blank so SweetMoney asks for your 6-digit code at the right moment, "
            "or enter the long Base32 Authenticator setup key."
        )
    padded = cleaned.upper()
    pad_len = (-len(padded)) % 8
    if pad_len:
        padded += '=' * pad_len
    try:
        decoded = base64.b32decode(padded, casefold=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(
            "Invalid 2FA Setup Key (must be a Base32 secret from Amazon Authenticator setup, "
            "or leave blank to enter a 6-digit code when prompted)."
        ) from exc
    if len(cleaned) < 16 or not decoded:
        raise ValueError(
            "Invalid 2FA Setup Key (must be a Base32 secret from Amazon Authenticator setup, "
            "or leave blank to enter a 6-digit code when prompted)."
        )
    return cleaned.upper()


class _InteractiveChallengeError(Exception):
    """Raised when amazon-auth attempts an interactive CLI prompt (OTP/CAPTCHA)."""

    def __init__(self, challenge_type, message):
        super().__init__(message)
        self.challenge_type = challenge_type


class _SweetMoneyAmazonIO:
    """Non-blocking or live-paused I/O adapter for amazon-auth inside Django/Celery."""

    def __init__(self, otp_code=None, otp_callback=None):
        self._otp_code = (otp_code or '').strip()
        self._otp_used = False
        self._otp_callback = otp_callback

    def echo(self, msg, **kwargs):
        return None

    def prompt(self, msg, type=None, **kwargs):
        text = str(msg or '')
        lower = text.lower()
        if any(k in lower for k in ('captcha', 'waf', 'puzzle', 'robot', 'characters')):
            raise _InteractiveChallengeError('CAPTCHA_REQUIRED', text)
        if kwargs.get('choices') and type is int:
            logger.info("[AMAZON AUTH] Auto-selecting first 2FA delivery option for prompt: %s", text)
            return 1
        if self._otp_callback is not None:
            return self._otp_callback(text)
        if self._otp_code and not self._otp_used:
            self._otp_used = True
            return self._otp_code
        raise _InteractiveChallengeError('OTP_REQUIRED', text)


class _LiveLoginSession:
    """Keeps an interactive Amazon login paused right at MfaForm (zero DB/ORM calls inside worker thread)."""

    def __init__(self, token, connection_id, amazon_domain, email, password, otp_secret='', save_credentials=False):
        self.token = token
        self.connection_id = connection_id
        self.amazon_domain = amazon_domain
        self.email = email
        self.password = password
        self.otp_secret = otp_secret
        self.save_credentials = bool(save_credentials)

        self.ready_event = threading.Event()
        self.otp_reply_event = threading.Event()
        self.done_event = threading.Event()

        self.waiting_for_otp = False
        self.otp_prompt_message = ''
        self.pending_otp_code = None
        self.outcome = None
        self.cookies = []
        self.error_message = ''

    def request_otp(self, prompt_text):
        self.waiting_for_otp = True
        self.otp_prompt_message = prompt_text
        self.otp_reply_event.clear()
        self.ready_event.set()
        replied = self.otp_reply_event.wait(timeout=LIVE_OTP_TIMEOUT_SECONDS)
        if not replied or not self.pending_otp_code:
            self.waiting_for_otp = False
            raise _InteractiveChallengeError('ERROR', 'OTP verification timed out. Please start login again.')
        code = self.pending_otp_code
        self.pending_otp_code = None
        self.waiting_for_otp = False
        return code

    def submit_otp(self, code):
        self.pending_otp_code = (code or '').strip()
        self.ready_event.clear()
        self.otp_reply_event.set()
        self.ready_event.wait(timeout=60)


def _remove_pending_login(token):
    with _PENDING_LOGINS_LOCK:
        _PENDING_LOGINS.pop(token, None)


ALLOWED_AMAZON_DOMAINS = frozenset({'amazon.ca', 'amazon.com', 'amazon.com.br'})


MAX_CONCURRENT_LOGINS = 2
MAX_OTP_ATTEMPTS = 5


def _validate_amazon_domain(amazon_domain):
    domain = (amazon_domain or '').strip().lower()
    if domain not in ALLOWED_AMAZON_DOMAINS:
        raise ValueError(f"Unsupported Amazon domain: {domain!r}")
    return domain


def _build_session_for_worker(amazon_domain, temp_dir, email, password, otp_secret=None, otp_callback=None):
    """Build an AmazonSession for a worker thread without touching Django ORM."""
    amazon_domain = _validate_amazon_domain(amazon_domain)
    AmazonOrdersConfig, AmazonSession, _ = _try_import_amazonorders()
    if AmazonSession is None:
        raise RuntimeError(
            "amazon-orders is not installed. Rebuild the Docker container to enable Amazon sync."
        )
    out_dir = temp_dir or tempfile.gettempdir()
    config_data = {
        'output_dir': out_dir,
        'cookie_jar_path': str(Path(out_dir) / f'cookies.{amazon_domain}.json'),
        'request_timeout': 30,
    }
    if importlib.util.find_spec('playwright') is not None:
        config_data['browser'] = 'chromium'
        config_data['auth_forms_classes'] = [
            'amazonauth.contrib.browser.playwright.PlaywrightAcicForm',
            'amazonauth.contrib.browser.playwright.PlaywrightJSAuthForm',
        ]
    config = AmazonOrdersConfig(data=config_data)
    session = AmazonSession(
        username=email or None,
        password=password or None,
        otp_secret_key=otp_secret or None,
        domain=amazon_domain,
        persist_cookies=False,
        io=_SweetMoneyAmazonIO(otp_callback=otp_callback),
        config=config,
    )
    return session, config


def _run_live_login_worker(live_session):
    """Run AmazonSession.login() in a background thread, pausing at MfaForm if OTP is requested."""
    temp_dir = None
    try:
        temp_dir = tempfile.mkdtemp(prefix='sweetmoney_amz_')
        os.chmod(temp_dir, 0o700)
        session, _ = _build_session_for_worker(
            amazon_domain=live_session.amazon_domain,
            temp_dir=temp_dir,
            email=live_session.email,
            password=live_session.password,
            otp_secret=live_session.otp_secret or None,
            otp_callback=live_session.request_otp,
        )
        session.login()
        cookies = _extract_session_cookies(session, live_session.amazon_domain)
        if not cookies:
            live_session.outcome = 'ERROR'
            live_session.error_message = 'Login completed without returning session cookies.'
        else:
            live_session.outcome = 'OK'
            live_session.cookies = cookies
    except _InteractiveChallengeError as exc:
        live_session.outcome = exc.challenge_type
        live_session.error_message = str(exc)
    except Exception as exc:
        err_text = str(exc)
        logger.exception("[AMAZON AUTH] Live login worker failed for connection %s", live_session.connection_id)
        live_session.outcome = _detect_challenge_type(err_text)
        live_session.error_message = err_text[:500]
    finally:
        cleanup_temp_dir(temp_dir)
        live_session.waiting_for_otp = False
        live_session.done_event.set()
        live_session.ready_event.set()
        _remove_pending_login(live_session.token)


def _finalize_login_result(connection, live_session):
    """Persist completed _LiveLoginSession outcome onto Django ORM on the request thread."""
    if live_session.outcome == 'OK' and live_session.cookies:
        connection.encrypted_cookies = encrypt_secret(json.dumps(live_session.cookies))
        connection.last_sync_status = 'OK'
        connection.last_error_message = ''
        connection.save(update_fields=['encrypted_cookies', 'last_sync_status', 'last_error_message', 'updated_at'])
        if live_session.save_credentials:
            save_encrypted_credentials(
                connection,
                email=live_session.email,
                password=live_session.password,
                otp_secret=live_session.otp_secret,
            )
        logger.info(
            "[AMAZON AUTH] Live credential login succeeded for connection %s (%d cookies)",
            connection.id,
            len(live_session.cookies),
        )
        return {'status': 'OK', 'cookies_count': len(live_session.cookies)}

    if live_session.outcome == 'CAPTCHA_REQUIRED':
        connection.last_sync_status = 'CAPTCHA_REQUIRED'
        connection.last_error_message = (
            'Amazon requested a visual CAPTCHA/WAF check. Please log in via your browser '
            'and use Cookie Import.'
        )
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': 'CAPTCHA_REQUIRED', 'error': connection.last_error_message}

    err_msg = (live_session.error_message or 'Amazon login failed or timed out.')[:500]
    status = live_session.outcome or 'ERROR'
    connection.last_sync_status = status
    connection.last_error_message = err_msg
    connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
    return {'status': status, 'error': err_msg}


def _try_import_amazonorders():
    try:
        from amazonorders.conf import AmazonOrdersConfig
        from amazonorders.session import AmazonSession
        from amazonorders.transactions import AmazonTransactions
        return AmazonOrdersConfig, AmazonSession, AmazonTransactions
    except ImportError:
        return None, None, None


def _parse_cookie_header_string(header_value, amazon_domain='amazon.ca'):
    """Parse a raw 'name=value; name2=value2' cookie string into normalized dicts."""
    text = (header_value or '').strip()
    if text.lower().startswith('cookie:'):
        text = text.split(':', 1)[1].strip()
    if not text:
        return []
    parsed = []
    for part in text.split(';'):
        chunk = part.strip()
        if '=' not in chunk:
            continue
        name, value = chunk.split('=', 1)
        name = name.strip()
        if not name or not re.match(r'^[A-Za-z0-9_.-]+$', name):
            continue
        parsed.append({
            'name': name,
            'value': value.strip(),
            'domain': f'.{amazon_domain}',
            'path': '/',
            'secure': True,
        })
    return parsed


def _parse_curl_cookies(text, amazon_domain='amazon.ca'):
    """Extract cookies from bash or Windows cmd 'Copy as cURL' commands."""
    normalized_cmd = text.replace('^\r\n', ' ').replace('^\n', ' ').replace('\\\r\n', ' ').replace('\\\n', ' ')
    normalized_cmd = normalized_cmd.replace('^"', '"').replace('^^', '^').replace('^&', '&').replace('^|', '|').replace('^%', '%')
    patterns = [
        r"""(?:^|\s)(?:-b|--cookie)\s+'([^']+)'""",
        r'''(?:^|\s)(?:-b|--cookie)\s+"([^"]+)"''',
        r"""(?:^|\s)(?:-H|--header)\s+'[Cc]ookie:\s*([^']+)'""",
        r'''(?:^|\s)(?:-H|--header)\s+"[Cc]ookie:\s*([^"]+)"''',
    ]
    for pattern in patterns:
        match = re.search(pattern, normalized_cmd)
        if match:
            parsed = _parse_cookie_header_string(match.group(1), amazon_domain=amazon_domain)
            if parsed:
                return parsed
    return []


def _parse_netscape_cookies_txt(text, amazon_domain='amazon.ca'):
    """Parse Netscape/Mozilla cookies.txt format, filtering to target amazon_domain when possible."""
    all_cookies = []
    domain_cookies = []
    target = amazon_domain.lower().lstrip('.')
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#'):
            continue
        parts = raw_line.split('\t')
        if len(parts) < 7:
            continue
        domain = parts[0].strip()
        path = parts[2].strip() or '/'
        secure = parts[3].strip().upper() == 'TRUE'
        name = parts[5].strip()
        value = parts[6].strip()
        if not name:
            continue
        entry = {
            'name': name,
            'value': value,
            'domain': domain or f'.{amazon_domain}',
            'path': path,
            'secure': secure,
        }
        all_cookies.append(entry)
        clean_dom = domain.lower().lstrip('.')
        if clean_dom == target or clean_dom.endswith(f'.{target}'):
            domain_cookies.append(entry)
    return domain_cookies


def normalize_cookies_payload(raw_cookies_json, amazon_domain='amazon.ca'):
    """Validate and normalize browser-exported cookies into a list of dicts.

    Auto-detects:
    - Cookie-Editor / EditThisCookie JSON array: [{"name": ..., "value": ..., ...}]
    - Simple name->value JSON dict or {"cookies": [...]} wrapper
    - Browser DevTools 'Copy as cURL' (bash or Windows cmd)
    - Netscape cookies.txt file contents
    - Raw 'Cookie: name=value; ...' header string
    """
    if isinstance(raw_cookies_json, str):
        text = raw_cookies_json.strip()
        if not text:
            raise ValueError("Cookie payload is empty.")
        if text.startswith('[') or text.startswith('{'):
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON format: {exc}") from exc
        else:
            lower = text.lower()
            if lower.startswith('curl ') or ('curl' in lower[:20] and ('-h' in lower or '-b' in lower or '--cookie' in lower)):
                parsed = _parse_curl_cookies(text, amazon_domain=amazon_domain)
                if parsed:
                    return parsed
                raise ValueError("Could not find a Cookie header or -b flag in the pasted cURL command.")
            if '\t' in text:
                parsed = _parse_netscape_cookies_txt(text, amazon_domain=amazon_domain)
                if parsed:
                    return parsed
            if '=' in text and (';' in text or lower.startswith('cookie:')):
                parsed = _parse_cookie_header_string(text, amazon_domain=amazon_domain)
                if parsed:
                    return parsed
            raise ValueError(
                "Unsupported cookie format. Paste JSON, Copy as cURL, cookies.txt, or a Cookie header."
            )
    else:
        data = raw_cookies_json

    normalized = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict) or not item.get('name') or 'value' not in item:
                continue
            domain = (item.get('domain') or f'.{amazon_domain}').strip()
            normalized.append({
                'name': str(item['name']),
                'value': str(item['value']),
                'domain': domain,
                'path': str(item.get('path') or '/'),
                'secure': bool(item.get('secure', True)),
            })
    elif isinstance(data, dict):
        # Support {"cookies": [...]} wrapper
        if isinstance(data.get('cookies'), list):
            return normalize_cookies_payload(data['cookies'], amazon_domain=amazon_domain)
        for name, value in data.items():
            if isinstance(value, (str, int, float)):
                normalized.append({
                    'name': str(name),
                    'value': str(value),
                    'domain': f'.{amazon_domain}',
                    'path': '/',
                    'secure': True,
                })
    else:
        raise ValueError("Cookies JSON must be an array or object.")

    if not normalized:
        raise ValueError("No valid cookies found in the provided JSON.")

    return normalized


def import_cookies_for_connection(connection, raw_cookies_json):
    """Validate, encrypt, and persist session cookies on an AmazonConnection."""
    normalized = normalize_cookies_payload(raw_cookies_json, amazon_domain=connection.amazon_domain)
    connection.encrypted_cookies = encrypt_secret(json.dumps(normalized))
    connection.last_sync_status = 'OK'
    connection.last_error_message = ''
    connection.save(update_fields=['encrypted_cookies', 'last_sync_status', 'last_error_message', 'updated_at'])
    return len(normalized)


def get_decrypted_cookies(connection):
    """Return list of cookie dicts for connection, or [] if none stored."""
    if not connection.encrypted_cookies:
        return []
    raw = decrypt_secret(connection.encrypted_cookies)
    if not raw:
        return []
    data = json.loads(raw)
    return data if isinstance(data, list) else []


def save_encrypted_credentials(connection, email='', password='', otp_secret=''):
    """Optionally store Fernet-encrypted credentials for automated relogin."""
    update_fields = ['updated_at']
    if email:
        connection.encrypted_email = encrypt_secret(email.strip())
        update_fields.append('encrypted_email')
    if password:
        connection.encrypted_password = encrypt_secret(password)
        update_fields.append('encrypted_password')
    if otp_secret:
        connection.encrypted_otp_secret = encrypt_secret(otp_secret.strip().replace(' ', ''))
        update_fields.append('encrypted_otp_secret')
    connection.save(update_fields=update_fields)


def clear_stored_credentials(connection):
    """Remove stored credentials while keeping cookies or resetting session."""
    connection.encrypted_email = ''
    connection.encrypted_password = ''
    connection.encrypted_otp_secret = ''
    connection.save(update_fields=['encrypted_email', 'encrypted_password', 'encrypted_otp_secret', 'updated_at'])


def _detect_challenge_type(message):
    msg = (message or '').lower()
    if any(k in msg for k in ('captcha', 'waf', 'puzzle', 'robot', 'cvf', 'javascript challenge')):
        return 'CAPTCHA_REQUIRED'
    if any(k in msg for k in ('otp', 'two-step', '2fa', 'verification code', 'mfa')):
        return 'OTP_REQUIRED'
    return 'ERROR'


def _write_temp_cookie_dir(connection, cookies_list):
    """Create a restricted temp directory containing the connection's cookie jar."""
    safe_domain = _validate_amazon_domain(connection.amazon_domain)
    temp_dir = tempfile.mkdtemp(prefix='sweetmoney_amz_')
    os.chmod(temp_dir, 0o700)
    cookie_path = Path(temp_dir) / f'cookies.{safe_domain}.json'
    # Store as name->value dict compatible with requests/amazon-auth fallback loaders
    cookie_map = {c['name']: c['value'] for c in cookies_list if c.get('name')}
    cookie_path.write_text(json.dumps(cookie_map), encoding='utf-8')
    os.chmod(cookie_path, 0o600)
    return temp_dir, cookie_path


def cleanup_temp_dir(temp_dir):
    if temp_dir and os.path.isdir(temp_dir):
        shutil.rmtree(temp_dir, ignore_errors=True)


def build_amazon_session(
    connection,
    temp_dir=None,
    email=None,
    password=None,
    otp_secret=None,
    otp_code=None,
    otp_callback=None,
    load_existing_cookies=True,
):
    """Build an AmazonSession configured for amazon-orders 6.x / amazon-auth 1.x."""
    AmazonOrdersConfig, AmazonSession, _ = _try_import_amazonorders()
    if AmazonSession is None:
        raise RuntimeError(
            "amazon-orders is not installed. Rebuild the Docker container to enable Amazon sync."
        )

    safe_domain = _validate_amazon_domain(connection.amazon_domain)
    out_dir = temp_dir or tempfile.gettempdir()
    config_data = {
        'output_dir': out_dir,
        'cookie_jar_path': str(Path(out_dir) / f'cookies.{safe_domain}.json'),
        'request_timeout': 30,
    }
    if importlib.util.find_spec('playwright') is not None:
        config_data['browser'] = 'chromium'
        config_data['auth_forms_classes'] = [
            'amazonauth.contrib.browser.playwright.PlaywrightAcicForm',
            'amazonauth.contrib.browser.playwright.PlaywrightJSAuthForm',
        ]
    config = AmazonOrdersConfig(data=config_data)

    session = AmazonSession(
        username=email or None,
        password=password or None,
        otp_secret_key=otp_secret or None,
        domain=safe_domain,
        persist_cookies=False,
        io=_SweetMoneyAmazonIO(otp_code=otp_code, otp_callback=otp_callback),
        config=config,
    )

    cookies_list = get_decrypted_cookies(connection) if load_existing_cookies else []
    if cookies_list:
        if hasattr(session, 'import_cookies'):
            session.import_cookies(cookies_list, verify=False)
        else:
            req_session = getattr(session, 'session', None)
            if req_session is not None and hasattr(req_session, 'cookies'):
                for c in cookies_list:
                    req_session.cookies.set(
                        c['name'],
                        c['value'],
                        domain=c.get('domain') or f'.{connection.amazon_domain}',
                        path=c.get('path') or '/',
                    )
        # import_cookies(..., verify=False) leaves is_authenticated=False in amazon-auth 1.x;
        # mark authenticated when auth cookies are present so get_transactions() doesn't trigger a spurious re-login.
        if hasattr(session, 'auth_cookies_stored'):
            if session.auth_cookies_stored():
                session.is_authenticated = True
        else:
            session.is_authenticated = True

    return session, config


def _extract_session_cookies(session, amazon_domain):
    req_session = getattr(session, 'session', None) or getattr(session, 'http_session', None)
    if req_session is None or not hasattr(req_session, 'cookies'):
        return []
    extracted = []
    for c in req_session.cookies:
        item = {
            'name': c.name,
            'value': c.value,
            'domain': getattr(c, 'domain', f'.{amazon_domain}') or f'.{amazon_domain}',
            'path': getattr(c, 'path', '/') or '/',
            'secure': bool(getattr(c, 'secure', True)),
        }
        expires = getattr(c, 'expires', None)
        if expires is not None:
            item['expires'] = expires
        extracted.append(item)
    return extracted


def refresh_connection_cookies(connection, session):
    """Persist refreshed rolling session cookies back to the DB."""
    cookies = _extract_session_cookies(session, connection.amazon_domain)
    if cookies:
        connection.encrypted_cookies = encrypt_secret(json.dumps(cookies))
        connection.save(update_fields=['encrypted_cookies', 'updated_at'])
    return len(cookies)


def reauthenticate_from_stored_credentials(connection):
    """Re-authenticate unattended using Fernet-encrypted email, password, and optional TOTP secret."""
    if not (connection.encrypted_email and connection.encrypted_password):
        return {
            'status': 'NO_CREDENTIALS',
            'error': 'No stored credentials configured for automatic re-login.',
        }
    email = decrypt_secret(connection.encrypted_email)
    password = decrypt_secret(connection.encrypted_password)
    otp_secret = decrypt_secret(connection.encrypted_otp_secret) if connection.encrypted_otp_secret else ''
    return authenticate_with_credentials(
        connection,
        email=email,
        password=password,
        otp_secret=otp_secret,
        save_credentials=False,
    )


def authenticate_with_credentials(connection, email, password, otp_secret='', save_credentials=False):
    """Attempt login with credentials (+ optional TOTP) using amazon-auth/amazon-orders.

    Returns dict with status: 'OK' | 'OTP_REQUIRED' | 'CAPTCHA_REQUIRED' | 'ERROR'.
    """
    AmazonOrdersConfig, AmazonSession, _ = _try_import_amazonorders()
    if AmazonSession is None:
        return {
            'status': 'ERROR',
            'error': 'amazon-orders is not installed in this environment. Use Cookie Import or rebuild the container.',
        }

    email = (email or '').strip()
    if not email or not password:
        return {'status': 'ERROR', 'error': 'Email and password are required.'}

    try:
        clean_otp_secret = validate_totp_secret(otp_secret)
    except ValueError as exc:
        connection.last_sync_status = 'ERROR'
        connection.last_error_message = str(exc)[:500]
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': 'ERROR', 'error': str(exc)}

    # When no Base32 TOTP secret is provided, use a live-paused worker thread so
    # the user enters the 6-digit OTP at the exact moment Amazon asks (no re-login delay).
    if not clean_otp_secret:
        logger.info(
            "[AMAZON AUTH] Starting live interactive credential login for connection %s (%s)",
            connection.id,
            connection.amazon_domain,
        )
        token = secrets.token_urlsafe(24)
        live_session = _LiveLoginSession(
            token=token,
            connection_id=connection.id,
            amazon_domain=connection.amazon_domain,
            email=email,
            password=password,
            otp_secret='',
            save_credentials=save_credentials,
        )
        with _PENDING_LOGINS_LOCK:
            stale_tokens = [tok for tok, sess in _PENDING_LOGINS.items() if sess.done_event.is_set()]
            for tok in stale_tokens:
                _PENDING_LOGINS.pop(tok, None)
            already_running = any(s.connection_id == connection.id for s in _PENDING_LOGINS.values())
            if already_running or len(_PENDING_LOGINS) >= MAX_CONCURRENT_LOGINS:
                return {
                    'status': 'ERROR',
                    'error': 'Another Amazon login is already in progress. Please wait and try again.',
                }
            _PENDING_LOGINS[token] = live_session
        worker = threading.Thread(
            target=_run_live_login_worker,
            args=(live_session,),
            daemon=True,
            name=f'amz-login-{connection.id}',
        )
        worker.start()
        ready = live_session.ready_event.wait(timeout=90)
        if not ready:
            live_session.otp_reply_event.set()
            _remove_pending_login(token)
            msg = 'Timed out waiting for Amazon sign-in page. Please try again.'
            connection.last_sync_status = 'ERROR'
            connection.last_error_message = msg
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {'status': 'ERROR', 'error': msg}

        if live_session.waiting_for_otp and not live_session.done_event.is_set():
            connection.last_sync_status = 'OTP_REQUIRED'
            connection.last_error_message = 'Amazon requested a 6-digit verification code (OTP).'
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {
                'status': 'OTP_REQUIRED',
                'challenge_token': token,
                'error': connection.last_error_message,
            }

        _remove_pending_login(token)
        return _finalize_login_result(connection, live_session)

    temp_dir = None
    try:
        logger.info(
            "[AMAZON AUTH] Starting credential login for connection %s (%s)",
            connection.id,
            connection.amazon_domain,
        )
        temp_dir, _ = _write_temp_cookie_dir(connection, [])
        session, _ = build_amazon_session(
            connection,
            temp_dir=temp_dir,
            email=email,
            password=password,
            otp_secret=clean_otp_secret,
            load_existing_cookies=False,
        )

        # Non-interactive login using validated Base32 TOTP secret
        session.login()

        cookies = _extract_session_cookies(session, connection.amazon_domain)
        if not cookies:
            logger.warning("[AMAZON AUTH] Login returned no session cookies for connection %s", connection.id)
            return {
                'status': 'ERROR',
                'error': 'Login completed without returning session cookies.',
            }

        connection.encrypted_cookies = encrypt_secret(json.dumps(cookies))
        connection.last_sync_status = 'OK'
        connection.last_error_message = ''
        connection.save(update_fields=['encrypted_cookies', 'last_sync_status', 'last_error_message', 'updated_at'])

        if save_credentials:
            save_encrypted_credentials(connection, email=email, password=password, otp_secret=clean_otp_secret)

        logger.info(
            "[AMAZON AUTH] Credential login succeeded for connection %s (%d cookies)",
            connection.id,
            len(cookies),
        )
        return {'status': 'OK', 'cookies_count': len(cookies)}

    except _InteractiveChallengeError as exc:
        if exc.challenge_type == 'CAPTCHA_REQUIRED':
            connection.last_sync_status = 'CAPTCHA_REQUIRED'
            connection.last_error_message = (
                'Amazon requested a visual CAPTCHA/WAF check. Please log in via your browser '
                'and use Cookie Import.'
            )
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {'status': 'CAPTCHA_REQUIRED', 'error': connection.last_error_message}
        token = secrets.token_urlsafe(24)
        cache.set(
            f'{OTP_CACHE_PREFIX}{token}',
            {
                'connection_id': connection.id,
                'email_enc': encrypt_secret(email),
                'password_enc': encrypt_secret(password),
                'save_credentials': bool(save_credentials),
            },
            timeout=OTP_CACHE_TTL_SECONDS,
        )
        connection.last_sync_status = 'OTP_REQUIRED'
        connection.last_error_message = 'Amazon requested a one-time verification code (OTP).'
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {
            'status': 'OTP_REQUIRED',
            'challenge_token': token,
            'error': connection.last_error_message,
        }
    except Exception as exc:
        err_text = str(exc)
        challenge = _detect_challenge_type(err_text)
        if challenge == 'CAPTCHA_REQUIRED':
            connection.last_sync_status = 'CAPTCHA_REQUIRED'
            connection.last_error_message = (
                'Amazon requested a visual CAPTCHA/WAF check. Please log in via your browser '
                'and use Cookie Import.'
            )
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {
                'status': 'CAPTCHA_REQUIRED',
                'error': connection.last_error_message,
            }
        if challenge == 'OTP_REQUIRED':
            token = secrets.token_urlsafe(24)
            cache.set(
                f'{OTP_CACHE_PREFIX}{token}',
                {
                    'connection_id': connection.id,
                    'email_enc': encrypt_secret(email),
                    'password_enc': encrypt_secret(password),
                    'save_credentials': bool(save_credentials),
                },
                timeout=OTP_CACHE_TTL_SECONDS,
            )
            connection.last_sync_status = 'OTP_REQUIRED'
            connection.last_error_message = 'Amazon requested a one-time verification code (OTP).'
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {
                'status': 'OTP_REQUIRED',
                'challenge_token': token,
                'error': connection.last_error_message,
            }

        logger.exception("[AMAZON AUTH] Login failed for connection %s", connection.id)
        connection.last_sync_status = 'ERROR'
        connection.last_error_message = err_text[:500]
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': 'ERROR', 'error': err_text[:500]}
    finally:
        cleanup_temp_dir(temp_dir)


def submit_otp_challenge(connection, challenge_token, otp_code):
    """Complete a pending live-session OTP challenge (or fall back to cached re-login)."""
    from finances.utils.rate_limit import consume_rate_limit

    otp_code = (otp_code or '').strip()
    if not otp_code:
        return {'status': 'ERROR', 'error': 'OTP code is required.'}

    allowed, _retry_after = consume_rate_limit(
        'amz_otp', f'{connection.id}:{challenge_token}', max_attempts=MAX_OTP_ATTEMPTS, window_seconds=300
    )
    if not allowed:
        with _PENDING_LOGINS_LOCK:
            stale = _PENDING_LOGINS.pop(challenge_token, None)
        if stale is not None:
            stale.otp_reply_event.set()
        cache.delete(f'{OTP_CACHE_PREFIX}{challenge_token}')
        return {
            'status': 'ERROR',
            'error': 'Too many invalid OTP attempts. Please start login again.',
        }

    with _PENDING_LOGINS_LOCK:
        pending = _PENDING_LOGINS.get(challenge_token)

    if pending is not None and pending.connection_id == connection.id:
        logger.info("[AMAZON AUTH] Submitting OTP to live session for connection %s", connection.id)
        pending.submit_otp(otp_code)
        if pending.waiting_for_otp and not pending.done_event.is_set():
            connection.last_sync_status = 'OTP_REQUIRED'
            connection.last_error_message = (
                'Invalid or additional verification code required. Please enter a new 6-digit code.'
            )
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {
                'status': 'OTP_REQUIRED',
                'challenge_token': challenge_token,
                'error': connection.last_error_message,
            }
        _remove_pending_login(challenge_token)
        if not pending.done_event.is_set():
            msg = 'Timed out verifying OTP code with Amazon. Please start login again.'
            connection.last_sync_status = 'ERROR'
            connection.last_error_message = msg
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {'status': 'ERROR', 'error': msg}
        return _finalize_login_result(connection, pending)

    cache_key = f'{OTP_CACHE_PREFIX}{challenge_token}'
    payload = cache.get(cache_key)
    if not payload or payload.get('connection_id') != connection.id:
        return {
            'status': 'ERROR',
            'error': 'OTP challenge expired or invalid. Please start login again.',
        }

    email = decrypt_secret(payload['email_enc'])
    password = decrypt_secret(payload['password_enc'])
    save_creds = bool(payload.get('save_credentials'))

    temp_dir = None
    try:
        logger.info("[AMAZON AUTH] Submitting OTP challenge for connection %s", connection.id)
        temp_dir, _ = _write_temp_cookie_dir(connection, [])
        session, _ = build_amazon_session(
            connection,
            temp_dir=temp_dir,
            email=email,
            password=password,
            otp_code=otp_code,
            load_existing_cookies=False,
        )
        session.login()

        cookies = _extract_session_cookies(session, connection.amazon_domain)
        if not cookies:
            return {'status': 'ERROR', 'error': 'OTP verification did not return session cookies.'}

        cache.delete(cache_key)
        connection.encrypted_cookies = encrypt_secret(json.dumps(cookies))
        connection.last_sync_status = 'OK'
        connection.last_error_message = ''
        connection.save(update_fields=['encrypted_cookies', 'last_sync_status', 'last_error_message', 'updated_at'])

        if save_creds:
            save_encrypted_credentials(connection, email=email, password=password)

        logger.info("[AMAZON AUTH] OTP verification succeeded for connection %s", connection.id)
        return {'status': 'OK', 'cookies_count': len(cookies)}
    except _InteractiveChallengeError as exc:
        if exc.challenge_type == 'CAPTCHA_REQUIRED':
            cache.delete(cache_key)
            connection.last_sync_status = 'CAPTCHA_REQUIRED'
            connection.last_error_message = (
                'Amazon requested a visual CAPTCHA/WAF check. Please log in via your browser '
                'and use Cookie Import.'
            )
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {'status': 'CAPTCHA_REQUIRED', 'error': connection.last_error_message}
        connection.last_sync_status = 'OTP_REQUIRED'
        connection.last_error_message = 'Invalid or additional OTP code required. Please try again.'
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {
            'status': 'OTP_REQUIRED',
            'challenge_token': challenge_token,
            'error': connection.last_error_message,
        }
    except Exception as exc:
        logger.exception("[AMAZON AUTH] OTP challenge failed for connection %s", connection.id)
        err_text = str(exc)
        challenge = _detect_challenge_type(err_text)
        connection.last_sync_status = challenge if challenge != 'ERROR' else 'ERROR'
        connection.last_error_message = err_text[:500]
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': challenge, 'error': err_text[:500]}
    finally:
        cleanup_temp_dir(temp_dir)


def test_connection(connection):
    """Verify stored session cookies against Amazon without syncing transactions."""
    if not connection.encrypted_cookies:
        return {'status': 'AUTH_EXPIRED', 'error': 'No session cookies configured.'}

    _, _, AmazonTransactions = _try_import_amazonorders()
    if AmazonTransactions is None:
        return {
            'status': 'ERROR',
            'error': 'amazon-orders is not installed in this environment.',
        }

    temp_dir = None
    try:
        logger.info("[AMAZON AUTH] Testing stored session for connection %s", connection.id)
        cookies = get_decrypted_cookies(connection)
        temp_dir, _ = _write_temp_cookie_dir(connection, cookies)
        session, config = build_amazon_session(connection, temp_dir=temp_dir)
        if hasattr(session, 'check_session') and not session.check_session(verify=True):
            connection.last_sync_status = 'AUTH_EXPIRED'
            connection.last_error_message = 'Stored session is no longer authenticated.'
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {'status': 'AUTH_EXPIRED', 'error': connection.last_error_message}

        session.is_authenticated = True
        tx_client = AmazonTransactions(session, config=config)
        tx_client.get_transactions(days=1)
        connection.last_sync_status = 'OK'
        connection.last_error_message = ''
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        logger.info("[AMAZON AUTH] Session test passed for connection %s", connection.id)
        return {'status': 'OK'}
    except _InteractiveChallengeError as exc:
        if exc.challenge_type == 'CAPTCHA_REQUIRED':
            connection.last_sync_status = 'CAPTCHA_REQUIRED'
            connection.last_error_message = (
                'Amazon requested a visual CAPTCHA/WAF check. Please log in via your browser '
                'and use Cookie Import.'
            )
            connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
            return {'status': 'CAPTCHA_REQUIRED', 'error': connection.last_error_message}
        connection.last_sync_status = 'AUTH_EXPIRED'
        connection.last_error_message = 'Stored session expired or requires verification. Please re-authenticate.'
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': 'AUTH_EXPIRED', 'error': connection.last_error_message}
    except Exception as exc:
        logger.exception("[AMAZON AUTH] Connection test failed for connection %s", connection.id)
        err_text = str(exc)
        challenge = _detect_challenge_type(err_text)
        status = 'AUTH_EXPIRED' if 'auth' in err_text.lower() or 'login' in err_text.lower() else challenge
        connection.last_sync_status = status
        connection.last_error_message = err_text[:500]
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': status, 'error': err_text[:500]}
    finally:
        cleanup_temp_dir(temp_dir)
