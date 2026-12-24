"""Thin wrapper over alexdlaird/amazon-orders for fetching transactions and order details."""

from datetime import date
from decimal import Decimal

from django.utils import timezone

from .auth import (
    _InteractiveChallengeError,
    _detect_challenge_type,
    _write_temp_cookie_dir,
    build_amazon_session,
    cleanup_temp_dir,
    get_decrypted_cookies,
    refresh_connection_cookies,
)
from .locales.pt_br import extract_installments, parse_brl_amount, parse_pt_br_date
from .payment_parser import parse_payment_method


class AmazonAuthExpiredError(Exception):
    """Raised when stored Amazon session cookies are missing or expired."""


class AmazonCaptchaRequiredError(Exception):
    """Raised when Amazon demands a visual CAPTCHA/WAF check."""


def _coerce_amount(raw_amount, amazon_domain):
    if raw_amount is None:
        return Decimal('0.00')
    if isinstance(raw_amount, Decimal):
        return raw_amount.quantize(Decimal('0.01'))
    if isinstance(raw_amount, (int, float)):
        return Decimal(str(raw_amount)).quantize(Decimal('0.01'))
    if amazon_domain == 'amazon.com.br':
        parsed = parse_brl_amount(raw_amount)
        if parsed is not None:
            return parsed
    text = str(raw_amount).replace(',', '').replace('$', '').strip()
    return Decimal(text).quantize(Decimal('0.01'))


def _coerce_date(raw_date, amazon_domain):
    if isinstance(raw_date, date):
        return raw_date
    if amazon_domain == 'amazon.com.br':
        parsed = parse_pt_br_date(raw_date)
        if parsed is not None:
            return parsed
    return date.fromisoformat(str(raw_date)[:10])


def _summarize_order_items(order):
    items = getattr(order, 'items', None) or []
    titles = [getattr(item, 'title', '').strip() for item in items if getattr(item, 'title', '').strip()]
    if not titles:
        return ''
    if len(titles) == 1:
        return titles[0]
    return f"{titles[0]} (+{len(titles) - 1} more)"


def fetch_amazon_transactions(connection, days=None):
    """Fetch and normalize recent Amazon transactions enriched with order metadata.

    Returns a list of normalized dicts:
      {
        'order_number': str,
        'transaction_date': date,
        'amount': Decimal (positive),
        'currency': str,
        'is_refund': bool,
        'raw_payment_method': str,
        'parsed_brand': str,
        'parsed_last4': str,
        'hint_type': str,
        'items_summary': str,
        'installments_total': int,
        'installment_amount': Decimal | None,
      }
    """
    try:
        from amazonorders.orders import AmazonOrders
        from amazonorders.transactions import AmazonTransactions
    except ImportError as exc:
        raise RuntimeError(
            "amazon-orders is not installed. Rebuild the container to enable Amazon sync."
        ) from exc

    cookies = get_decrypted_cookies(connection)
    if not cookies:
        raise AmazonAuthExpiredError("No stored session cookies for this Amazon connection.")

    lookback = int(days or connection.lookback_days or 30)
    temp_dir = None
    try:
        temp_dir, _ = _write_temp_cookie_dir(connection, cookies)
        session, config = build_amazon_session(connection, temp_dir=temp_dir)

        tx_client = AmazonTransactions(session, config=config)
        orders_client = AmazonOrders(session, config=config)

        raw_transactions = tx_client.get_transactions(days=lookback)
        order_cache = {}
        results = []

        for tx in raw_transactions:
            order_number = (getattr(tx, 'order_number', '') or '').strip()
            raw_payment = (getattr(tx, 'payment_method', '') or '').strip()
            raw_last4 = (getattr(tx, 'payment_method_last_4', '') or '').strip()
            if raw_last4 and raw_last4 not in raw_payment:
                raw_payment = f"{raw_payment} ending in {raw_last4}".strip()

            raw_amount = getattr(tx, 'grand_total', None)
            if raw_amount is None:
                raw_amount = getattr(tx, 'amount', 0)
            amount_val = _coerce_amount(raw_amount, connection.amazon_domain)
            # In amazon-orders 6.x, Transaction.grand_total is negative for charges and positive for refunds.
            is_refund_attr = getattr(tx, 'is_refund', None)
            is_refund = bool(is_refund_attr) if is_refund_attr is not None else (amount_val > 0)
            amount_abs = abs(amount_val)

            tx_date = _coerce_date(
                getattr(tx, 'completed_date', None) or getattr(tx, 'date', timezone.localdate()),
                connection.amazon_domain,
            )

            items_summary = ''
            installments_total = 0
            installment_amount = None

            if order_number:
                if order_number not in order_cache:
                    try:
                        order_cache[order_number] = orders_client.get_order(order_number)
                    except Exception:
                        order_cache[order_number] = None
                order_obj = order_cache.get(order_number)
                if order_obj is not None:
                    items_summary = _summarize_order_items(order_obj)
                    if not raw_payment:
                        order_pm = getattr(order_obj, 'payment_method', '') or ''
                        order_l4 = getattr(order_obj, 'payment_method_last_4', '') or ''
                        raw_payment = f"{order_pm} ending in {order_l4}".strip() if order_l4 else order_pm
                    if connection.amazon_domain == 'amazon.com.br':
                        raw_text = str(getattr(order_obj, 'parsed', '') or '')
                        installments_total, installment_amount = extract_installments(
                            raw_text,
                            total_amount=amount_abs,
                        )

            parsed_pm = parse_payment_method(raw_payment, amazon_domain=connection.amazon_domain)
            results.append({
                'order_number': order_number or 'UNKNOWN',
                'transaction_date': tx_date,
                'amount': amount_abs,
                'currency': connection.currency,
                'is_refund': is_refund,
                'raw_payment_method': raw_payment,
                'parsed_brand': parsed_pm['brand'],
                'parsed_last4': parsed_pm['last4'] or raw_last4,
                'hint_type': parsed_pm['hint_type'],
                'items_summary': items_summary,
                'installments_total': installments_total,
                'installment_amount': installment_amount,
            })

        try:
            refresh_connection_cookies(connection, session)
        except Exception:
            pass

        return results

    except _InteractiveChallengeError as exc:
        if exc.challenge_type == 'CAPTCHA_REQUIRED':
            raise AmazonCaptchaRequiredError(
                'Amazon requested a visual CAPTCHA/WAF check. Please import fresh browser cookies.'
            ) from exc
        raise AmazonAuthExpiredError(
            'Stored Amazon session expired or requires re-authentication.'
        ) from exc
    except Exception as exc:
        err_text = str(exc)
        challenge = _detect_challenge_type(err_text)
        if challenge == 'CAPTCHA_REQUIRED':
            raise AmazonCaptchaRequiredError(
                'Amazon requested a visual CAPTCHA/WAF check. Please import fresh browser cookies.'
            ) from exc
        if (
            type(exc).__name__ == 'AmazonAuthRedirectError'
            or any(
                k in err_text.lower()
                for k in ('auth', 'unauthenticated', 'login required', 'session expired', 'redirected to login')
            )
        ):
            raise AmazonAuthExpiredError(err_text) from exc
        raise
    finally:
        cleanup_temp_dir(temp_dir)
