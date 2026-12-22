"""Matching and routing engine for Amazon sync items (v1.9.0)."""

from datetime import timedelta
from decimal import Decimal
import hashlib

from django.db import transaction as db_transaction
from djmoney.money import Money

from finances.models import (
    AmazonPaymentMethodMapping,
    AmazonSyncItem,
    CreditCardBillPayment,
    FlowGroup,
    Transaction,
)
from finances.utils.credit_card_utils import (
    find_cycle_copy_for_bill_month,
    get_billing_period,
    get_card_bill_total,
    get_card_cycle_start,
    get_card_identity_copies,
    get_cycle_bill_month,
    get_next_period_start_for_card,
    is_card_bill_locked,
    resolve_card_copy,
)
from finances.utils.currency_utils import flowgroup_currency_q
from finances.utils.period_utils import get_current_period_dates
from finances.websocket_utils import WebSocketBroadcaster


def build_external_key(connection_id, order_number, tx_date, amount, is_refund, raw_payment_method, ordinal=0):
    """Deterministic SHA-256 deduplication key for an Amazon transaction."""
    payload = '|'.join([
        str(connection_id),
        (order_number or '').strip(),
        tx_date.isoformat(),
        f"{Decimal(str(amount)):.2f}",
        'R' if is_refund else 'P',
        (raw_payment_method or '').strip().lower(),
        str(ordinal),
    ])
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def build_concise_description(order_number, items_summary, max_len=35):
    """Format a description <= 35 chars compatible with FlowGroup inline edit."""
    summary = (items_summary or '').strip()
    if summary:
        candidate = f"Amazon: {summary}"
    else:
        candidate = f"Amazon #{order_number}" if order_number else "Amazon"
    if len(candidate) <= max_len:
        return candidate
    return candidate[: max_len - 1].rstrip() + '…'


def find_matching_card(family, currency, brand='', last4='', card_name=''):
    """Match an Amazon payment method to a current-period card container."""
    current_start, _, _ = get_current_period_dates(family)
    qs = FlowGroup.objects.filter(
        family=family,
        is_credit_card=True,
        linked_card__isnull=True,
    ).filter(flowgroup_currency_q(family, currency))

    if card_name:
        exact = qs.filter(name=card_name, period_start_date=current_start).first()
        if exact:
            return exact
        return qs.filter(name=card_name).order_by('-period_start_date').first()

    if not last4:
        return None

    candidates = list(qs.filter(card_last4=last4, period_start_date=current_start))
    if not candidates:
        candidates = list(qs.filter(card_last4=last4).order_by('-period_start_date'))
        # Deduplicate by identity (name, currency) keeping newest
        seen = set()
        unique = []
        for c in candidates:
            key = (c.name, c.currency)
            if key not in seen:
                seen.add(key)
                unique.append(c)
        candidates = unique

    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1 and brand:
        brand_matches = [c for c in candidates if c.card_brand == brand]
        if len(brand_matches) == 1:
            return brand_matches[0]
    return None


def find_amazon_debit_group(family, currency, period_start):
    """Find the family's Amazon debit FlowGroup for the period and currency silo."""
    return (
        FlowGroup.objects.filter(
            family=family,
            is_amazon=True,
            period_start_date=period_start,
        )
        .filter(flowgroup_currency_q(family, currency))
        .first()
    )


def find_possible_manual_duplicate(flow_group, tx_date, amount, is_card=False):
    """Find an unlinked manual transaction within ±3 days with identical amount."""
    window_start = tx_date - timedelta(days=3)
    window_end = tx_date + timedelta(days=3)
    qs = Transaction.objects.filter(
        date__gte=window_start,
        date__lte=window_end,
        amazon_sync_item__isnull=True,
    )
    if is_card:
        copies = get_card_identity_copies(flow_group)
        qs = qs.filter(flow_group__in=copies)
    else:
        qs = qs.filter(flow_group=flow_group)

    target_abs = abs(Decimal(str(amount)).quantize(Decimal('0.01')))
    for tx in qs.order_by('-date', 'id'):
        if abs(Decimal(tx.amount.amount).quantize(Decimal('0.01'))) == target_abs:
            return tx
    return None


def resolve_payment_target(connection, tx_data):
    """Determine routing target for a parsed Amazon transaction.

    Returns tuple: (target_type, target_obj, mapping_or_none)
      target_type in ('CREDIT_CARD', 'DEBIT', 'IGNORE', 'UNMATCHED', 'CURRENCY_MISMATCH')
    """
    family = connection.family
    raw_label = tx_data['raw_payment_method']
    brand = tx_data['parsed_brand']
    last4 = tx_data['parsed_last4']
    hint_type = tx_data['hint_type']
    tx_currency = tx_data['currency']

    # Currency mismatch guard
    if tx_currency and tx_currency != connection.currency:
        return 'CURRENCY_MISMATCH', None, None

    # 1. Explicit saved mapping takes priority
    mapping = AmazonPaymentMethodMapping.objects.filter(
        connection=connection,
        raw_label=raw_label,
    ).first()
    if mapping:
        if mapping.target_type == 'IGNORE':
            return 'IGNORE', None, mapping
        if mapping.target_type == 'DEBIT':
            if mapping.card_currency and mapping.card_currency != tx_currency:
                return 'CURRENCY_MISMATCH', None, mapping
            current_start, _, _ = get_current_period_dates(family)
            debit_group = find_amazon_debit_group(family, tx_currency, current_start)
            if debit_group:
                return 'DEBIT', debit_group, mapping
            return 'UNMATCHED', None, mapping
        if mapping.target_type == 'CREDIT_CARD':
            if mapping.card_currency and mapping.card_currency != tx_currency:
                return 'CURRENCY_MISMATCH', None, mapping
            card = find_matching_card(
                family,
                mapping.card_currency or tx_currency,
                card_name=mapping.card_name,
            )
            if card:
                return 'CREDIT_CARD', card, mapping
            return 'UNMATCHED', None, mapping

    # 2. Pure gift cards are ignored by default
    if hint_type == 'GIFT_CARD':
        return 'IGNORE', None, None

    # 3. Direct card identifier match (last4 + brand + currency)
    if last4:
        card = find_matching_card(family, tx_currency, brand=brand, last4=last4)
        if card:
            return 'CREDIT_CARD', card, None

    # 4. Debit hint routes to the Amazon debit FlowGroup
    if hint_type == 'DEBIT':
        current_start, _, _ = get_current_period_dates(family)
        debit_group = find_amazon_debit_group(family, tx_currency, current_start)
        if debit_group:
            return 'DEBIT', debit_group, None

    return 'UNMATCHED', None, None


def get_card_bill_status(card, family, tx_date):
    """Classify a card transaction date as 'open' | 'last_closed' | 'older_closed'.

    Returns tuple: (bucket, target_copy, target_bill_period)
    """
    current_start, current_end, _ = get_current_period_dates(family)
    due_day = card.due_day
    if due_day is None:
        return 'open', resolve_card_copy(card, current_start) or card, current_start

    target_bill_month = get_billing_period(tx_date, due_day)
    target_copy = find_cycle_copy_for_bill_month(card, target_bill_month)
    if target_copy is None:
        # Check if this belongs to Next Bill (after current period's closing)
        current_copy = resolve_card_copy(card, current_start) or card
        current_bill_month = get_cycle_bill_month(due_day, current_start)
        if current_bill_month and target_bill_month >= current_bill_month:
            return 'open', current_copy, current_start
        return 'older_closed', None, target_bill_month

    bill_period = target_copy.period_start_date
    if not is_card_bill_locked(target_copy, family, bill_period):
        return 'open', target_copy, bill_period

    # Determine the immediately previous period start relative to current_start
    prev_start, _, _ = get_current_period_dates(family, (current_start - timedelta(days=1)).isoformat())
    if bill_period >= prev_start:
        return 'last_closed', target_copy, bill_period
    return 'older_closed', target_copy, bill_period


def disable_installment_replication_for_order(family, order_number):
    """Stop future period replication for any installment transactions tied to an order."""
    if not order_number:
        return 0
    orig_items = AmazonSyncItem.objects.filter(
        family=family,
        order_number=order_number,
        is_refund=False,
        linked_transaction__isnull=False,
    ).select_related('linked_transaction')
    stopped = 0
    for item in orig_items:
        tx = item.linked_transaction
        if not tx:
            continue
        if tx.is_fixed:
            tx.is_fixed = False
            tx.save(update_fields=['is_fixed'])
            stopped += 1
        # Also disable any replicated installment rows for the same card/description/total
        if tx.recurrence_total and tx.recurrence_total > 1:
            copies = get_card_identity_copies(tx.flow_group) if tx.flow_group.is_credit_card else [tx.flow_group]
            stopped += Transaction.objects.filter(
                flow_group__in=copies,
                description=tx.description,
                recurrence_total=tx.recurrence_total,
                is_fixed=True,
            ).update(is_fixed=False)
    return stopped


def _sync_paid_bill_amount(family, card_copy, bill_period):
    payment = CreditCardBillPayment.objects.filter(
        family=family,
        card_name=card_copy.name,
        currency=card_copy.currency,
        bill_month=bill_period,
    ).first()
    if payment is not None:
        new_total = get_card_bill_total(card_copy, bill_period)
        if payment.amount != new_total:
            payment.amount = new_total
            payment.save(update_fields=['amount'])


def create_imported_transaction(flow_group, member, description, tx_date, amount, currency,
                                installments_total=0, installment_amount=None, actor_user=None):
    """Create a Transaction for an imported Amazon item and return it."""
    is_installment = bool(installments_total and installments_total > 1)
    tx_amount = (
        Decimal(str(installment_amount)).quantize(Decimal('0.01'))
        if (is_installment and installment_amount)
        else Decimal(str(amount)).quantize(Decimal('0.01'))
    )
    tx_currency = flow_group.currency or currency
    tx = Transaction.objects.create(
        flow_group=flow_group,
        member=member,
        description=description[:255],
        amount=Money(abs(tx_amount), tx_currency),
        date=tx_date,
        realized=True,
        is_fixed=is_installment,
        recurrence_total=installments_total if is_installment else 0,
        recurrence_current=1 if is_installment else 0,
    )
    # Auto-mark FlowGroup recurring if we added an installment purchase
    if is_installment and not flow_group.is_recurring:
        flow_group.is_recurring = True
        flow_group.save(update_fields=['is_recurring'])

    if actor_user is not None:
        try:
            db_transaction.on_commit(
                lambda: WebSocketBroadcaster.broadcast_transaction_created(tx, actor_user)
            )
            db_transaction.on_commit(
                lambda: WebSocketBroadcaster.broadcast_flowgroup_updated(flow_group, actor_user)
            )
        except Exception:
            pass
    return tx
