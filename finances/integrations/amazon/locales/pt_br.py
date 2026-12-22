"""PT-BR parsing helpers for amazon.com.br (BRL currency, dates, payments, installments)."""

from datetime import date
from decimal import Decimal, InvalidOperation
import re

PT_BR_MONTHS = {
    'janeiro': 1, 'jan': 1,
    'fevereiro': 2, 'fev': 2,
    'março': 3, 'marco': 3, 'mar': 3,
    'abril': 4, 'abr': 4,
    'maio': 5, 'mai': 5,
    'junho': 6, 'jun': 6,
    'julho': 7, 'jul': 7,
    'agosto': 8, 'ago': 8,
    'setembro': 9, 'set': 9,
    'outubro': 10, 'out': 10,
    'novembro': 11, 'nov': 11,
    'dezembro': 12, 'dez': 12,
}

_CURRENCY_RE = re.compile(r'[-+]?\s*R?\$?\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})|\d+(?:[.,]\d{1,2})?)')
_DATE_PT_RE = re.compile(
    r'(\d{1,2})\s+de\s+([a-zç]+)\.?\s+de\s+(\d{4})',
    re.IGNORECASE,
)
_INSTALLMENT_WITH_AMOUNT_RE = re.compile(
    r'(?:em\s+|parcelado\s+em\s+)?(\d{1,2})\s*x\s*(?:de\s*)?R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})|\d+(?:,\d{2})?)',
    re.IGNORECASE,
)
_INSTALLMENT_COUNT_ONLY_RE = re.compile(
    r'(?:parcelado\s+em|em)\s+(\d{1,2})\s*(?:x|vezes|parcelas)\b',
    re.IGNORECASE,
)


def parse_brl_amount(text):
    """Parse a Brazilian currency string (e.g. 'R$ 1.234,56') into Decimal."""
    if text is None:
        return None
    if isinstance(text, Decimal):
        return text.quantize(Decimal('0.01'))
    raw = str(text).strip()
    if not raw:
        return None
    is_negative = '-' in raw
    match = _CURRENCY_RE.search(raw)
    if not match:
        return None
    num = match.group(1)
    if ',' in num and '.' in num:
        num = num.replace('.', '').replace(',', '.')
    elif ',' in num:
        num = num.replace(',', '.')
    try:
        value = Decimal(num).quantize(Decimal('0.01'))
        return -value if is_negative else value
    except InvalidOperation:
        return None


def parse_pt_br_date(text):
    """Parse a Portuguese date (e.g. '20 de dezembro de 2026') into datetime.date."""
    if not text:
        return None
    if isinstance(text, date):
        return text
    raw = str(text).strip()
    match = _DATE_PT_RE.search(raw)
    if not match:
        return None
    day = int(match.group(1))
    month_name = match.group(2).lower().rstrip('.')
    month = PT_BR_MONTHS.get(month_name)
    year = int(match.group(3))
    if not month:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def extract_installments(text, total_amount=None):
    """Extract (installments_total, installment_amount) from PT-BR order text.

    Returns (0, None) when no installment plan (> 1x) is found.
    """
    if not text:
        return 0, None
    raw = str(text)
    match = _INSTALLMENT_WITH_AMOUNT_RE.search(raw)
    if match:
        count = int(match.group(1))
        part_amount = parse_brl_amount(match.group(2))
        if count > 1 and part_amount and part_amount > 0:
            return count, part_amount

    count_match = _INSTALLMENT_COUNT_ONLY_RE.search(raw)
    if count_match:
        count = int(count_match.group(1))
        if count > 1:
            part_amount = None
            if total_amount is not None:
                part_amount = (Decimal(str(total_amount)) / Decimal(count)).quantize(Decimal('0.01'))
            return count, part_amount
    return 0, None


def normalize_pt_br_payment_label(text):
    """Normalize Portuguese payment phrasing to simplify card brand/last4 parsing."""
    if not text:
        return ''
    normalized = str(text).strip()
    replacements = [
        (r'terminando\s+em', 'ending in'),
        (r'final\s+(\d{4})', r'ending in \1'),
        (r'cart[ãa]o\s+de\s+d[ée]bito', 'debit card'),
        (r'cart[ãa]o\s+de\s+cr[ée]dito', 'credit card'),
        (r'vale[- ]presente', 'gift card'),
    ]
    for pattern, repl in replacements:
        normalized = re.sub(pattern, repl, normalized, flags=re.IGNORECASE)
    return normalized
