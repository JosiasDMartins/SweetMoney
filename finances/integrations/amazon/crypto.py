"""Fernet symmetric encryption helpers for Amazon session cookies and credentials."""

import base64
import hashlib
import os

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

try:
    from cryptography.fernet import Fernet, InvalidToken
    CRYPTO_AVAILABLE = True
except ImportError:  # pragma: no cover - optional until container rebuild
    Fernet = None
    InvalidToken = Exception
    CRYPTO_AVAILABLE = False


def _get_fernet():
    if not CRYPTO_AVAILABLE:
        raise RuntimeError(
            "cryptography package is not installed. Rebuild the container to enable Amazon encryption."
        )
    configured_key = (
        getattr(settings, 'SWEETMONEY_ENCRYPTION_KEY', None)
        or os.environ.get('SWEETMONEY_ENCRYPTION_KEY')
    )
    if configured_key:
        raw_key = configured_key.encode('utf-8') if isinstance(configured_key, str) else configured_key
        try:
            return Fernet(raw_key)
        except Exception:
            digest = hashlib.sha256(raw_key).digest()
            return Fernet(base64.urlsafe_b64encode(digest))

    secret_str = str(settings.SECRET_KEY)
    if secret_str.startswith('django-insecure-') and not getattr(settings, 'DEBUG', False):
        raise ImproperlyConfigured(
            "Refusing to derive Amazon encryption key from insecure default SECRET_KEY in production. "
            "Set SWEETMONEY_ENCRYPTION_KEY or a non-default SECRET_KEY."
        )
    secret = secret_str.encode('utf-8')
    digest = hashlib.sha256(b'sweetmoney-amazon-v1:' + secret).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plaintext):
    """Encrypt a UTF-8 string into a Fernet token string."""
    if not plaintext:
        return ''
    token = _get_fernet().encrypt(str(plaintext).encode('utf-8'))
    return token.decode('utf-8')


def decrypt_secret(ciphertext):
    """Decrypt a Fernet token string back to UTF-8. Returns '' on empty input."""
    if not ciphertext:
        return ''
    try:
        plaintext = _get_fernet().decrypt(str(ciphertext).encode('utf-8'))
        return plaintext.decode('utf-8')
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt stored Amazon secret (key changed or corrupted).") from exc
