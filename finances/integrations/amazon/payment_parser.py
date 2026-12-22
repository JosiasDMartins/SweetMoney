"""Domain-aware payment method parser for amazon.ca, amazon.com, and amazon.com.br."""

import re

from .locales.pt_br import normalize_pt_br_payment_label

_BRAND_PATTERNS = [
    ('MASTERCARD', re.compile(r'\bmaster\s*card\b', re.IGNORECASE)),
    ('VISA', re.compile(r'\bvisa\b', re.IGNORECASE)),
    ('AMEX', re.compile(r'\b(?:american\s*express|amex)\b', re.IGNORECASE)),
    ('DISCOVER', re.compile(r'\bdiscover\b', re.IGNORECASE)),
    ('ELO', re.compile(r'\belo\b', re.IGNORECASE)),
]

_LAST4_RE = re.compile(
    r'(?:ending\s+in|terminando\s+em|final|\*{2,}|••••|xxxx)\s*(\d{4})\b',
    re.IGNORECASE,
)
_FALLBACK_LAST4_RE = re.compile(r'(?<!\d)(\d{4})(?!\d)')

_GIFT_CARD_RE = re.compile(r'\b(?:gift\s*card|gift\s*certificate|vale[- ]presente|saldo\s+amazon)\b', re.IGNORECASE)
_DEBIT_RE = re.compile(r'\b(?:debit|d[ée]bito|interac|checking|pix|boleto)\b', re.IGNORECASE)
_CREDIT_RE = re.compile(r'\b(?:credit|cr[ée]dito)\b', re.IGNORECASE)


def parse_payment_method(raw_label, amazon_domain='amazon.ca'):
    """Parse an Amazon payment method label.

    Returns dict:
      {
        'raw_label': str,
        'brand': str,       # 'VISA'|'MASTERCARD'|'AMEX'|'DISCOVER'|'ELO'|''
        'last4': str,       # 4 digits or ''
        'hint_type': str,   # 'CREDIT'|'DEBIT'|'GIFT_CARD'|'UNKNOWN'
      }
    """
    raw = (raw_label or '').strip()
    if not raw:
        return {'raw_label': '', 'brand': '', 'last4': '', 'hint_type': 'UNKNOWN'}

    text = normalize_pt_br_payment_label(raw) if amazon_domain == 'amazon.com.br' else raw

    if _GIFT_CARD_RE.search(text) and not _LAST4_RE.search(text):
        return {'raw_label': raw, 'brand': '', 'last4': '', 'hint_type': 'GIFT_CARD'}

    brand = ''
    for code, pattern in _BRAND_PATTERNS:
        if pattern.search(text):
            brand = code
            break

    last4 = ''
    match = _LAST4_RE.search(text)
    if match:
        last4 = match.group(1)
    elif brand:
        fb = _FALLBACK_LAST4_RE.search(text)
        if fb:
            last4 = fb.group(1)

    if _DEBIT_RE.search(text):
        hint_type = 'DEBIT'
    elif _CREDIT_RE.search(text):
        hint_type = 'CREDIT'
    elif _GIFT_CARD_RE.search(text):
        hint_type = 'GIFT_CARD'
    else:
        hint_type = 'UNKNOWN'

    return {
        'raw_label': raw,
        'brand': brand,
        'last4': last4,
        'hint_type': hint_type,
    }
