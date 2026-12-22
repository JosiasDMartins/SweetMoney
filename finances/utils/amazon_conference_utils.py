"""Amazon FlowGroup credit-card conference aggregation (v1.9.0).

Builds a read-only view of Amazon-originated credit-card expenses across all
cards of a family in a given period and currency silo. Items returned here are
NEVER summed into the FlowGroup's own debit total or the Dashboard balance
sheet (they affect the balance solely through Credit Card bills).
"""

from decimal import Decimal

from django.urls import reverse

from finances.models import AmazonSyncItem, CreditCardBillPayment, FlowGroup
from finances.utils.credit_card_utils import (
    _bill_label,
    _bill_url,
    _get_cycle_pool_transactions,
    get_card_bill_transactions,
    get_card_cycle_start,
    get_card_next_bill_transactions,
    resolve_card_copy,
)
from finances.utils.currency_utils import flowgroup_currency_q


def _serialize_amazon_credit_item(tx, sync_item, card_copy, bill_label, bucket):
    bill_url = _bill_url(card_copy) if card_copy else reverse('dashboard')
    return {
        'transaction_id': tx.id,
        'order_number': sync_item.order_number if sync_item else '',
        'date': tx.date,
        'description': tx.description,
        'items_summary': sync_item.items_summary if sync_item else '',
        'amount': Decimal(tx.amount.amount).quantize(Decimal('0.01')),
        'card_id': card_copy.id if card_copy else tx.flow_group_id,
        'card_name': card_copy.name if card_copy else tx.flow_group.name,
        'card_url': bill_url,
        'bill_label': bill_label,
        'bucket': bucket,
        'is_fixed': tx.is_fixed,
        'recurrence_current': tx.recurrence_current,
        'recurrence_total': tx.recurrence_total,
    }


def build_amazon_flowgroup_credit_summary(family, period_start_date, currency):
    """Aggregate Amazon credit-card expenses split into Paid / Current / Next Bill.

    Returns a dict with:
      - paid_in_period_items, paid_in_period_total
      - current_bill_items, current_bill_total
      - this_period_credit_total (= paid_in_period_total + current_bill_total)
      - next_period_items, next_period_total
      - credit_payable_total (= current_bill_total + next_period_total)
      - has_any_items
    """
    zero = Decimal('0.00')
    empty_result = {
        'paid_in_period_items': [],
        'paid_in_period_total': zero,
        'current_bill_items': [],
        'current_bill_total': zero,
        'this_period_credit_total': zero,
        'next_period_items': [],
        'next_period_total': zero,
        'credit_payable_total': zero,
        'has_any_items': False,
    }

    sync_qs = (
        AmazonSyncItem.objects.filter(
            family=family,
            status='IMPORTED',
            linked_transaction__isnull=False,
            linked_transaction__flow_group__is_credit_card=True,
        )
        .select_related('linked_transaction', 'linked_transaction__flow_group')
    )
    if currency:
        sync_qs = sync_qs.filter(
            flowgroup_currency_q(family, currency, prefix='linked_transaction__flow_group__')
        )
    # Build lookup by transaction id and installment signature strictly scoped to currency silo
    sync_by_tx_id = {}
    installment_sigs = {}
    for item in sync_qs:
        tx = item.linked_transaction
        if tx is None:
            continue
        tx_curr = tx.flow_group.currency or item.currency
        if currency and tx_curr and tx_curr != currency:
            continue
        sync_by_tx_id[tx.id] = item
        if tx.recurrence_total and tx.recurrence_total > 1:
            sig = (tx.flow_group.name, tx_curr, tx.description, tx.recurrence_total)
            installment_sigs[sig] = item

    # Also match replicated installment copies (2/N .. N/N) from imported Amazon installments
    if not sync_by_tx_id and not installment_sigs:
        return empty_result

    def _match_sync_item(tx):
        direct = sync_by_tx_id.get(tx.id)
        if direct is not None:
            return direct
        if tx.recurrence_total and tx.recurrence_total > 1 and installment_sigs:
            sig = (tx.flow_group.name, tx.flow_group.currency or currency, tx.description, tx.recurrence_total)
            return installment_sigs.get(sig)
        return None

    cycle_start = get_card_cycle_start(family)
    paid_in_period_items = []
    current_bill_items = []
    next_period_items = []
    seen_tx_ids = set()

    # 1. Bills paid IN this period (may settle previous or current bill months)
    payments_here = CreditCardBillPayment.objects.filter(
        family=family,
        paid_in_period=period_start_date,
    )
    if currency:
        payments_here = payments_here.filter(flowgroup_currency_q(family, currency))

    paid_bill_keys = set()
    pool_cache = {}

    def _get_pool(card_obj):
        key = (card_obj.name, card_obj.currency)
        if key not in pool_cache:
            pool_cache[key] = _get_cycle_pool_transactions(card_obj, cycle_start=cycle_start)
        return pool_cache[key]

    for payment in payments_here:
        paid_bill_keys.add((payment.card_name, payment.currency, payment.bill_month))
        card_copy = FlowGroup.objects.filter(
            family=family,
            name=payment.card_name,
            currency=payment.currency,
            is_credit_card=True,
            linked_card__isnull=True,
            period_start_date=payment.bill_month,
        ).first()
        if card_copy is None:
            continue
        pool_txs = _get_pool(card_copy)
        bill_label = _bill_label(family, payment.bill_month)
        for tx in get_card_bill_transactions(
            card_copy, payment.bill_month, pool_txs=pool_txs, cycle_start=cycle_start
        ):
            sync_item = _match_sync_item(tx)
            if not sync_item or tx.id in seen_tx_ids:
                continue
            seen_tx_ids.add(tx.id)
            paid_in_period_items.append(
                _serialize_amazon_credit_item(tx, sync_item, card_copy, bill_label, 'paid')
            )

    # 2. Current period card copies (open / awaiting payment) & Next Bill
    cards_qs = FlowGroup.objects.filter(
        family=family,
        period_start_date=period_start_date,
        is_credit_card=True,
        linked_card__isnull=True,
    ).order_by('order', 'name')
    if currency:
        cards_qs = cards_qs.filter(flowgroup_currency_q(family, currency))

    # Also track bills already settled in another period so we don't list them as open
    settled_other_keys = set(
        CreditCardBillPayment.objects.filter(
            family=family,
            bill_month=period_start_date,
        )
        .exclude(paid_in_period=period_start_date)
        .values_list('card_name', 'currency', 'bill_month')
    )

    for card in cards_qs:
        copy = resolve_card_copy(card, period_start_date) or card
        pool_txs = _get_pool(copy)
        current_bill_label = _bill_label(family, period_start_date)
        card_bill_key = (copy.name, copy.currency, period_start_date)

        # Current bill items (skip if bill was already paid in this or another period)
        if card_bill_key not in paid_bill_keys and card_bill_key not in settled_other_keys:
            for tx in get_card_bill_transactions(
                copy, period_start_date, pool_txs=pool_txs, cycle_start=cycle_start
            ):
                sync_item = _match_sync_item(tx)
                if not sync_item or tx.id in seen_tx_ids:
                    continue
                seen_tx_ids.add(tx.id)
                current_bill_items.append(
                    _serialize_amazon_credit_item(tx, sync_item, copy, current_bill_label, 'current')
                )

        # Next period items (post-closing transactions staged before next period opens)
        for tx in get_card_next_bill_transactions(
            copy, period_start_date, pool_txs=pool_txs, cycle_start=cycle_start
        ):
            sync_item = _match_sync_item(tx)
            if not sync_item or tx.id in seen_tx_ids:
                continue
            seen_tx_ids.add(tx.id)
            next_period_items.append(
                _serialize_amazon_credit_item(tx, sync_item, copy, '', 'next')
            )

    paid_in_period_items.sort(key=lambda x: (x['date'], x['transaction_id']), reverse=True)
    current_bill_items.sort(key=lambda x: (x['date'], x['transaction_id']), reverse=True)
    next_period_items.sort(key=lambda x: (x['date'], x['transaction_id']), reverse=True)

    paid_total = sum((i['amount'] for i in paid_in_period_items), zero).quantize(Decimal('0.01'))
    current_total = sum((i['amount'] for i in current_bill_items), zero).quantize(Decimal('0.01'))
    next_total = sum((i['amount'] for i in next_period_items), zero).quantize(Decimal('0.01'))
    this_period_total = (paid_total + current_total).quantize(Decimal('0.01'))
    credit_payable_total = (current_total + next_total).quantize(Decimal('0.01'))

    return {
        'paid_in_period_items': paid_in_period_items,
        'paid_in_period_total': paid_total,
        'current_bill_items': current_bill_items,
        'current_bill_total': current_total,
        'this_period_credit_total': this_period_total,
        'next_period_items': next_period_items,
        'next_period_total': next_total,
        'credit_payable_total': credit_payable_total,
        'has_any_items': bool(paid_in_period_items or current_bill_items or next_period_items),
    }
