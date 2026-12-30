"""
Credit card billing-cycle utilities (v1.7.2 Credit Cards feature).

The period's copy IS the bill statement of that period (issue #47): the
recurring engine pre-fills copy M+1 with cycle M's fixed charges (dates
advanced one month) and the user's own entries accumulate on the copy of
the period they are entered in. The bill shown for a period is therefore
the sum of that period's copy plus its linked groups, with NO date filter:
the user's statements follow the copy placement, not the transaction dates.

A closed cycle M's total is the copy of period M+1 (where the engine and
the user placed cycle M's charges). Cycles still carry a due_day (1-31,
clamped to the month's last day) so "closed" can be derived from time:
the cycle of month M closes on M's due day.

Cards without due_day (legacy groups migrated by the OTA script until the
user defines the day) have no cycle semantics: their bill is the copy sum
and the cycle state stays open.
"""

import calendar
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Q, Sum

from finances.models import FlowGroup, Transaction


def get_effective_due_day(due_day, year, month):
    """Due day clamped to the last day of the given month."""
    last_day = calendar.monthrange(year, month)[1]
    return min(due_day, last_day)


def get_billing_period(transaction_date, due_day):
    """First day of the billing month a transaction date belongs to.

    due_day 15: Jan 12 -> Jan 1 (current bill); Jan 17 -> Feb 1 (next bill).
    """
    year, month = transaction_date.year, transaction_date.month
    if due_day is not None and transaction_date.day > get_effective_due_day(due_day, year, month):
        month += 1
        if month > 12:
            month = 1
            year += 1
    return date(year, month, 1)


_UNSET = object()


def preload_family_card_data(family, currency=None, cycle_start=_UNSET):
    """Fetch all cycle-mode card container copies and bill payments in 2 queries.

    Returns ``(copies_map, payments_map)`` where:
    - ``copies_map[(card_name, card_currency)]`` is a list of FlowGroup copies
      sorted descending by ``period_start_date``.
    - ``payments_map[(card_name, card_currency)]`` is a list of
      CreditCardBillPayment rows sorted ascending by ``bill_month``.
    """
    from collections import defaultdict
    from finances.models import CreditCardBillPayment

    resolved_cycle_start = _resolve_cycle_start(family, cycle_start)
    copies_qs = FlowGroup.objects.filter(
        family=family,
        is_credit_card=True,
        linked_card__isnull=True,
    ).select_related('family', 'family__configuration')
    payments_qs = CreditCardBillPayment.objects.filter(family=family)

    if resolved_cycle_start is not None:
        copies_qs = copies_qs.filter(period_start_date__gte=resolved_cycle_start)
    if currency:
        from finances.utils.currency_utils import flowgroup_currency_q
        copies_qs = copies_qs.filter(flowgroup_currency_q(family, currency))
        payments_qs = payments_qs.filter(flowgroup_currency_q(family, currency))

    copies_map = defaultdict(list)
    for copy in copies_qs.order_by('-period_start_date'):
        key = (copy.name, _card_currency_code(copy))
        copies_map[key].append(copy)

    payments_map = defaultdict(list)
    for payment in payments_qs.order_by('bill_month'):
        key = (payment.card_name, payment.currency)
        payments_map[key].append(payment)

    return copies_map, payments_map


def resolve_card_copy(card, period_start_date, copies_map=None):
    """The card identity's copy for the given period, or None.

    The identity is (family, name, currency): the card itself when the
    period matches, otherwise the same-name copy whose period starts on
    that date.
    """
    if card.period_start_date == period_start_date:
        return card
    if copies_map is not None:
        key = (card.name, _card_currency_code(card))
        for copy in copies_map.get(key, ()):
            if copy.period_start_date == period_start_date:
                return copy
        return None
    return FlowGroup.objects.filter(
        family=card.family,
        name=card.name,
        currency=card.currency,
        is_credit_card=True,
        linked_card__isnull=True,
        period_start_date=period_start_date,
    ).first()


def get_card_groups(card):
    """The card itself plus the FlowGroups linked to it (same period)."""
    return [card, *card.linked_groups.all()]


def get_next_period_start_for_card(family, period_start_date):
    """First day of the period immediately following ``period_start_date``."""
    from finances.utils.period_utils import get_current_period_dates
    _start, period_end, _label = get_current_period_dates(
        family, period_start_date.isoformat())
    next_start, _next_end, _next_label = get_current_period_dates(
        family, (period_end + timedelta(days=1)).isoformat())
    return next_start


def has_next_period_card_copy(card, period_start_date, copies_map=None, next_period_start=None):
    """True when the card identity already has a copy for the next period."""
    next_start = (
        next_period_start if next_period_start is not None
        else get_next_period_start_for_card(card.family, period_start_date)
    )
    return resolve_card_copy(card, next_start, copies_map=copies_map) is not None


def move_post_closing_card_transactions(card, next_card=None):
    """Re-parent post-closing direct transactions to ``next_card`` (single DB row)."""
    if (
        not getattr(card, 'is_credit_card', False)
        or card.linked_card_id is not None
        or getattr(card, 'due_day', None) is None
        or not uses_cycle_model(card.family, card.period_start_date)
    ):
        return 0

    if next_card is None:
        next_start = get_next_period_start_for_card(card.family, card.period_start_date)
        next_card = resolve_card_copy(card, next_start)
    if next_card is None or next_card.id == card.id:
        return 0

    closing_date = get_bill_closing_date(card.due_day, card.period_start_date)
    if closing_date is None:
        return 0

    moved = Transaction.objects.filter(
        flow_group=card,
        date__gt=closing_date,
    ).update(flow_group=next_card)

    if moved > 0:
        from finances.models import CreditCardBillPayment
        currency_code = _card_currency_code(card)
        for target in (card, next_card):
            payment = CreditCardBillPayment.objects.filter(
                family=card.family,
                card_name=target.name,
                currency=currency_code,
                bill_month=target.period_start_date,
            ).first()
            if payment is not None:
                new_total = get_card_bill_total(target, target.period_start_date)
                if payment.amount != new_total:
                    payment.amount = new_total
                    payment.save(update_fields=['amount'])

    return moved


def _resolve_cycle_start(family, cycle_start=_UNSET):
    if cycle_start is _UNSET:
        return get_card_cycle_start(family)
    return cycle_start


def _get_cycle_pool_transactions(card, cycle_start=_UNSET, copies_map=None):
    """Fetch every transaction across cycle-mode copies of ``card`` in one query."""
    cycle_start = _resolve_cycle_start(card.family, cycle_start)
    if copies_map is not None:
        key = (card.name, _card_currency_code(card))
        pool_copy_ids = [
            c.id for c in copies_map.get(key, ())
            if cycle_start is None or c.period_start_date >= cycle_start
        ]
    else:
        copies = get_card_identity_copies(card)
        if cycle_start is not None:
            copies = copies.filter(period_start_date__gte=cycle_start)
        pool_copy_ids = list(copies.values_list('id', flat=True))
    if not pool_copy_ids:
        return []
    return list(
        Transaction.objects.filter(
            Q(flow_group_id__in=pool_copy_ids)
            | Q(flow_group__linked_card_id__in=pool_copy_ids)
        )
        .select_related('member__user', 'flow_group')
        .order_by('flow_group__period_start_date', 'order', '-date', 'id')
    )


def get_card_bill_transactions(card, period_start_date, pool_txs=None, cycle_start=_UNSET):
    """Transactions feeding the card's bill closing in ``period_start_date``.

    In cycle mode when ``due_day`` is set, scans every cycle-mode copy of the
    card identity (period >= card_cycle_start) and collects transactions whose
    billing cycle matches the month in which ``period_start_date`` closes.
    """
    copy = resolve_card_copy(card, period_start_date)
    if copy is None:
        return []
    resolved_cycle_start = _resolve_cycle_start(card.family, cycle_start)
    in_cycle = resolved_cycle_start is None or period_start_date >= resolved_cycle_start
    due_day = getattr(copy, 'due_day', None)

    result = []
    seen_transactions = set()
    if not in_cycle or due_day is None:
        for group in get_card_groups(copy):
            for transaction in group.transactions.all():
                if transaction.pk in seen_transactions:
                    continue
                seen_transactions.add(transaction.pk)
                result.append(transaction)
        return result

    target_bill_month = get_cycle_bill_month(due_day, period_start_date)
    if target_bill_month is None:
        return []

    txs = (
        pool_txs if pool_txs is not None
        else _get_cycle_pool_transactions(copy, cycle_start=resolved_cycle_start)
    )
    for transaction in txs:
        if transaction.pk in seen_transactions:
            continue
        if get_billing_period(transaction.date, due_day) != target_bill_month:
            continue
        seen_transactions.add(transaction.pk)
        result.append(transaction)

    return result


def get_card_bill_total(card, period_start_date, pool_txs=None, cycle_start=_UNSET):
    """Sum of the transactions in the card's bill for the given period."""
    total = Decimal('0.00')
    for transaction in get_card_bill_transactions(
        card, period_start_date, pool_txs=pool_txs, cycle_start=cycle_start
    ):
        total += transaction.amount.amount
    return total.quantize(Decimal('0.01'))


def get_next_bill_start(period_start_date):
    """First day of the month following the period's billing month."""
    year, month = period_start_date.year, period_start_date.month
    if month == 12:
        return date(year + 1, 1, 1)
    return date(year, month + 1, 1)


def get_card_next_bill_transactions(
    card, period_start_date, pool_txs=None, cycle_start=_UNSET,
    next_copy_exists=None, copies_map=None, next_period_start=None,
):
    """Post-closing transactions staged for the next bill before next period opens."""
    copy = resolve_card_copy(card, period_start_date, copies_map=copies_map)
    if copy is None:
        return []
    resolved_cycle_start = _resolve_cycle_start(card.family, cycle_start)
    if not (resolved_cycle_start is None or period_start_date >= resolved_cycle_start):
        return []
    due_day = getattr(copy, 'due_day', None)
    if due_day is None:
        return []
    if next_copy_exists is None:
        next_copy_exists = has_next_period_card_copy(
            copy, period_start_date,
            copies_map=copies_map, next_period_start=next_period_start,
        )
    if next_copy_exists:
        return []

    target_bill_month = get_cycle_bill_month(due_day, period_start_date)
    if target_bill_month is None:
        return []

    result = []
    seen_transactions = set()
    txs = (
        pool_txs if pool_txs is not None
        else _get_cycle_pool_transactions(copy, cycle_start=resolved_cycle_start, copies_map=copies_map)
    )
    for transaction in txs:
        if transaction.pk in seen_transactions:
            continue
        if get_billing_period(transaction.date, due_day) <= target_bill_month:
            continue
        seen_transactions.add(transaction.pk)
        result.append(transaction)
    return result


def get_card_next_bill_total(
    card, period_start_date, pool_txs=None, cycle_start=_UNSET,
    copies_map=None, next_period_start=None,
):
    """Sum committed to the NEXT bill before the next period opens, or None."""
    if not getattr(card, 'due_day', None):
        return None
    resolved_cycle_start = _resolve_cycle_start(card.family, cycle_start)
    if not (resolved_cycle_start is None or period_start_date >= resolved_cycle_start):
        return None
    copy = resolve_card_copy(card, period_start_date, copies_map=copies_map) or card
    if has_next_period_card_copy(
        copy, period_start_date,
        copies_map=copies_map, next_period_start=next_period_start,
    ):
        return None
    total = Decimal('0.00')
    for transaction in get_card_next_bill_transactions(
        copy,
        period_start_date,
        pool_txs=pool_txs,
        cycle_start=resolved_cycle_start,
        next_copy_exists=False,
        copies_map=copies_map,
        next_period_start=next_period_start,
    ):
        total += transaction.amount.amount
    return total.quantize(Decimal('0.01'))


def get_group_next_bill_total(group, period_start_date):
    """Sum of THIS group's transactions committed to the next bill.

    Issue #44 (comment 322): the dashboard expense table shows the current
    bill pending for open credit-card groups; this projection completes the
    current/next split at group scope (the card-level split lives in the
    Credit Cards box and the card detail page).

    Uses the same billing-cycle predicate as the card-level split, so a
    post-due-day expense lands in the next bill exactly like on the card's
    own view. Returns ``None`` when no due day applies (no split exists)
    or for non credit-card groups.
    """
    if not getattr(group, 'is_credit_card', False):
        return None
    if group.linked_card_id is not None:
        due_day = getattr(group.linked_card, 'due_day', None)
    else:
        due_day = getattr(group, 'due_day', None)
    if not due_day:
        return None
    if not uses_cycle_model(group.family, period_start_date):
        return None
    next_start = get_next_bill_start(period_start_date)
    total = Decimal('0.00')
    for transaction in group.transactions.all():
        if get_billing_period(transaction.date, due_day) == next_start:
            total += transaction.amount.amount
    return total.quantize(Decimal('0.01'))




# ---------------------------------------------------------------------------
# Billing model boundary (v1.8.2)
#
# Only the periods starting on/after FamilyConfiguration.card_cycle_start use
# the per-cycle model; earlier periods keep the legacy v1.7.x behaviour (the
# CLOSED button realizes the card items and the closed card total counts in
# that same period's expenses).
#
# Per-cycle model: every period copy of a card IS that cycle's bill and only
# shows its own items. Bills are settled with the Paid toggle, which records
# one CreditCardBillPayment per bill (bill_month = the bill copy's period
# start). A paid bill counts in the expenses of the period in which it was
# paid (paid_in_period), never in its own period.
# ---------------------------------------------------------------------------

def get_card_cycle_start(family):
    """First period of the per-cycle model, or None (all periods cycle)."""
    from django.core.exceptions import ObjectDoesNotExist
    try:
        config = family.configuration
        if config is not None:
            return config.card_cycle_start
    except ObjectDoesNotExist:
        return None
    from finances.models import FamilyConfiguration
    return FamilyConfiguration.objects.filter(family=family).values_list(
        'card_cycle_start', flat=True).first()


def uses_cycle_model(family, period_start_date, cycle_start=None):
    """True when the period's cards use the per-cycle (Paid) model."""
    if cycle_start is None:
        cycle_start = get_card_cycle_start(family)
    return cycle_start is None or period_start_date >= cycle_start


def get_card_mode(family, period_start_date):
    """'cycle' (Paid toggle model) or 'legacy' (v1.7.x CLOSED model)."""
    return 'cycle' if uses_cycle_model(family, period_start_date) else 'legacy'


def _card_currency_code(card):
    """Currency code of the card's bill (cards store a currency field)."""
    currency = getattr(card, 'currency', None)
    code = getattr(currency, 'code', None)
    if code:
        return code
    return currency or ''


def get_card_identity_due_day(card):
    """The billing due day of the card identity, as currently configured.

    Historical copies may carry legacy values (None or a placeholder):
    the authoritative value is the most recent copy that has one.
    """
    newest = FlowGroup.objects.filter(
        family=card.family,
        name=card.name,
        currency=card.currency,
        is_credit_card=True,
        linked_card__isnull=True,
        due_day__isnull=False,
    ).order_by('-period_start_date').first()
    return newest.due_day if newest else card.due_day


def get_card_identity_copies(card):
    """Every period copy of the card identity (family, name, currency)."""
    return FlowGroup.objects.filter(
        family=card.family,
        name=card.name,
        currency=card.currency,
        is_credit_card=True,
        linked_card__isnull=True,
    )


def _get_cycle_card_pool_copies(card):
    """Cycle-mode copies of ``card`` (period >= card_cycle_start)."""
    cycle_start = get_card_cycle_start(card.family)
    copies = get_card_identity_copies(card)
    if cycle_start is not None:
        copies = copies.filter(period_start_date__gte=cycle_start)
    return copies.order_by('period_start_date')


def get_cycle_bill_month(due_day, period_start_date):
    """First day of the calendar month in which ``period_start_date`` closes."""
    closing = get_bill_closing_date(due_day, period_start_date)
    if closing is None:
        return None
    return date(closing.year, closing.month, 1)


def find_cycle_copy_for_bill_month(card, bill_month):
    """Cycle-mode copy whose bill closes in ``bill_month``, or None."""
    if bill_month is None:
        return None
    for pool_copy in _get_cycle_card_pool_copies(card):
        if pool_copy.due_day is None:
            continue
        if get_cycle_bill_month(pool_copy.due_day, pool_copy.period_start_date) == bill_month:
            return pool_copy
    return None


def get_card_legacy_migration_sections(card, period_start_date, pool_txs=None, cycle_start=_UNSET):
    """Pre-cycle billing months sitting in the first cycle period (legacy migration)."""
    copy = resolve_card_copy(card, period_start_date)
    if copy is None:
        return []
    resolved_cycle_start = _resolve_cycle_start(card.family, cycle_start)
    if not (resolved_cycle_start is None or period_start_date >= resolved_cycle_start):
        return []
    due_day = getattr(copy, 'due_day', None)
    if due_day is None:
        return []
    if resolved_cycle_start is None or period_start_date != resolved_cycle_start:
        return []
    first_bill_month = get_cycle_bill_month(due_day, period_start_date)
    if first_bill_month is None:
        return []

    buckets = {}
    seen_transactions = set()
    txs = (
        pool_txs if pool_txs is not None
        else _get_cycle_pool_transactions(copy, cycle_start=resolved_cycle_start)
    )
    for transaction in txs:
        if transaction.pk in seen_transactions:
            continue
        seen_transactions.add(transaction.pk)
        tx_month = get_billing_period(transaction.date, due_day)
        if tx_month < first_bill_month:
            buckets.setdefault(tx_month, []).append(transaction)

    sections = []
    for bill_month in sorted(buckets.keys()):
        all_txs = buckets[bill_month]
        direct_txs = sorted(
            [t for t in all_txs if t.flow_group.linked_card_id is None],
            key=lambda t: (t.order, -t.date.toordinal(), t.id),
        )
        linked_txs = sorted(
            [t for t in all_txs if t.flow_group.linked_card_id is not None],
            key=lambda t: (t.date, t.id),
        )
        total = sum(
            (t.amount.amount for t in all_txs), Decimal('0.00')
        ).quantize(Decimal('0.01'))
        sections.append({
            'bill_month': bill_month,
            'bill_label': _bill_label(card.family, bill_month),
            'transactions': direct_txs,
            'linked_transactions': linked_txs,
            'total': total,
        })
    return sections


def _payments_for_card(family, card):
    from finances.models import CreditCardBillPayment
    return CreditCardBillPayment.objects.filter(
        family=family,
        card_name=card.name,
        currency=_card_currency_code(card),
    )


def get_card_bill_payment(family, card, bill_period):
    """The payment record of the bill of ``bill_period``, or None."""
    return _payments_for_card(family, card).filter(
        bill_month=bill_period).first()


def get_payment_amount(family, payment, pool_txs=None, cycle_start=_UNSET, copies_map=None):
    """Current total of the bill a payment settles.

    The bill copy is resolved by identity; for pre-cycle legacy-migration
    months, computes total from the first cycle copy's migration section.
    The stored snapshot is only used when no matching copy/section exists.
    """
    cycle_start = _resolve_cycle_start(family, cycle_start)

    def _find_copy(target_date):
        if copies_map is not None:
            for c in copies_map.get((payment.card_name, payment.currency), ()):
                if c.period_start_date == target_date:
                    return c
            return None
        return FlowGroup.objects.filter(
            family=family,
            name=payment.card_name,
            currency=payment.currency,
            is_credit_card=True,
            linked_card__isnull=True,
            period_start_date=target_date,
        ).first()

    if cycle_start is not None and payment.bill_month < cycle_start:
        first_cycle_copy = _find_copy(cycle_start)
        if first_cycle_copy is not None:
            for sec in get_card_legacy_migration_sections(
                first_cycle_copy, cycle_start, pool_txs=pool_txs, cycle_start=cycle_start
            ):
                if sec['bill_month'] == payment.bill_month:
                    return sec['total']
        return Decimal(payment.amount).quantize(Decimal('0.01'))

    copy = _find_copy(payment.bill_month)
    if copy is None:
        return Decimal(payment.amount).quantize(Decimal('0.01'))
    return get_card_bill_total(copy, payment.bill_month, pool_txs=pool_txs, cycle_start=cycle_start)


def _bill_label(family, period_start_date):
    """Short human label of a bill (its period)."""
    from django.core.exceptions import ObjectDoesNotExist
    period_type = None
    try:
        config = family.configuration
        if config is not None:
            period_type = config.period_type
    except ObjectDoesNotExist:
        period_type = 'M'
    if period_type is None:
        from finances.models import FamilyConfiguration
        period_type = FamilyConfiguration.objects.filter(family=family).values_list(
            'period_type', flat=True).first() or 'M'
    if period_type == 'M':
        return period_start_date.strftime('%m/%Y')
    return period_start_date.strftime('%d/%m/%Y')


def _bill_url(copy):
    from django.urls import reverse
    return (reverse('edit_flow_group', args=[copy.id]) +
            f'?period={copy.period_start_date.isoformat()}')


def _period_url(period_start_date):
    from django.urls import reverse
    return reverse('dashboard') + f'?period={period_start_date.isoformat()}'


def serialize_card_bill_payment(payment, family=None, pool_txs=None, cycle_start=_UNSET, copies_map=None):
    """JSON-safe dict for AJAX payloads and WebSocket broadcasts."""
    family = family or payment.family
    return {
        'bill_period': payment.bill_month.isoformat(),
        'bill_month': payment.bill_month.isoformat(),
        'bill_label': _bill_label(family, payment.bill_month),
        'amount': str(get_payment_amount(family, payment, pool_txs=pool_txs, cycle_start=cycle_start, copies_map=copies_map)),
        'currency': payment.currency,
        'paid_in_period': payment.paid_in_period.isoformat(),
        'paid_in_label': _bill_label(family, payment.paid_in_period),
        'paid_in_url': _period_url(payment.paid_in_period),
    }


def _serialize_payment_with_bill(family, card, payment, pool_txs=None, cycle_start=_UNSET, copies_map=None):
    resolved_cycle_start = _resolve_cycle_start(family, cycle_start)
    data = serialize_card_bill_payment(
        payment, family, pool_txs=pool_txs, cycle_start=resolved_cycle_start, copies_map=copies_map
    )
    if resolved_cycle_start is not None and payment.bill_month < resolved_cycle_start:
        copy = resolve_card_copy(card, resolved_cycle_start, copies_map=copies_map)
    else:
        copy = resolve_card_copy(card, payment.bill_month, copies_map=copies_map)
    data['bill_url'] = _bill_url(copy) if copy else _period_url(payment.bill_month)
    return data


def get_payable_bills(card, family, paid_in_period, pool_txs=None, cycle_start=_UNSET, payments_list=None, copies_map=None):
    """Bills selectable in the Paid modal of ``paid_in_period``.

    Newest first: every per-cycle bill copy of the identity up to the
    payment period that is either still unpaid or was paid IN this period
    (so the modal can also revert it). Bills settled in another period are
    left out. Empty unpaid bills are skipped except the payment period's own.
    """
    cycle_start = _resolve_cycle_start(family, cycle_start)
    if copies_map is not None:
        key = (card.name, _card_currency_code(card))
        copies_list = [
            c for c in copies_map.get(key, ())
            if c.period_start_date <= paid_in_period
            and (cycle_start is None or c.period_start_date >= cycle_start)
        ]
    else:
        copies = get_card_identity_copies(card).filter(
            period_start_date__lte=paid_in_period)
        if cycle_start is not None:
            copies = copies.filter(period_start_date__gte=cycle_start)
        copies_list = list(copies.order_by('-period_start_date'))
    payments_iter = payments_list if payments_list is not None else _payments_for_card(family, card)
    payments = {p.bill_month: p for p in payments_iter}

    # Fetch the entire cycle transaction pool once to avoid O(P^2) queries
    if pool_txs is None:
        pool_txs = _get_cycle_pool_transactions(card, cycle_start=cycle_start, copies_map=copies_map)
    totals_by_due_day = {}

    def _cycle_total_for(copy):
        due_day = getattr(copy, 'due_day', None)
        if due_day is None:
            total = sum(
                (tx.amount.amount for tx in pool_txs
                 if tx.flow_group_id == copy.id or tx.flow_group.linked_card_id == copy.id),
                Decimal('0.00'),
            )
            return total.quantize(Decimal('0.01'))
        target_bill_month = get_cycle_bill_month(due_day, copy.period_start_date)
        if target_bill_month is None:
            return Decimal('0.00')
        bucket_totals = totals_by_due_day.get(due_day)
        if bucket_totals is None:
            bucket_totals = {}
            for tx in pool_txs:
                bm = get_billing_period(tx.date, due_day)
                bucket_totals[bm] = bucket_totals.get(bm, Decimal('0.00')) + tx.amount.amount
            totals_by_due_day[due_day] = bucket_totals
        return bucket_totals.get(target_bill_month, Decimal('0.00')).quantize(Decimal('0.01'))

    bills = []
    for copy in copies_list:
        payment = payments.get(copy.period_start_date)
        if payment is not None and payment.paid_in_period != paid_in_period:
            continue
        total = _cycle_total_for(copy)
        if (payment is None and total == 0 and
                copy.period_start_date != paid_in_period):
            continue
        bills.append({
            'bill_period': copy.period_start_date,
            'copy': copy,
            'total': total,
            'paid': payment is not None,
        })
    if cycle_start is not None and cycle_start <= paid_in_period:
        first_cycle_copy = resolve_card_copy(card, cycle_start)
        if first_cycle_copy is not None:
            for sec in reversed(get_card_legacy_migration_sections(
                first_cycle_copy, cycle_start, pool_txs=pool_txs, cycle_start=cycle_start
            )):
                sec_month = sec['bill_month']
                payment = payments.get(sec_month)
                if payment is not None and payment.paid_in_period != paid_in_period:
                    continue
                if payment is None and sec['total'] == 0:
                    continue
                bills.append({
                    'bill_period': sec_month,
                    'copy': first_cycle_copy,
                    'total': sec['total'],
                    'paid': payment is not None,
                    'is_legacy_migration': True,
                })
    return bills


def serialize_bill(family, bill):
    return {
        'bill_period': bill['bill_period'].isoformat(),
        'bill_label': _bill_label(family, bill['bill_period']),
        'bill_url': _bill_url(bill['copy']),
        'total': str(bill['total']),
        'currency': _card_currency_code(bill['copy']),
        'paid': bill['paid'],
        'is_legacy_migration': bool(bill.get('is_legacy_migration', False)),
    }


def set_bill_payments(card, family, paid_in_period, bill_periods, user=None):
    """Make the payments recorded in ``paid_in_period`` match the selection.

    Creates a payment for every selected unpaid bill and deletes the
    payments of this period whose bill was unselected (Paid toggle
    reversal). Raises ValueError for bills that are not payable here.
    Returns (created, removed) lists of bill periods.
    """
    from finances.models import CreditCardBillPayment
    payable = {b['bill_period']: b for b in get_payable_bills(card, family, paid_in_period)}
    selected = set(bill_periods)
    invalid = [d for d in selected if d not in payable]
    if invalid:
        raise ValueError(', '.join(d.isoformat() for d in sorted(invalid)))

    created, removed = [], []
    for bill_period, bill in payable.items():
        if bill_period in selected and not bill['paid']:
            CreditCardBillPayment.objects.create(
                family=family,
                card_name=card.name,
                currency=_card_currency_code(card),
                bill_month=bill_period,
                amount=bill['total'],
                paid_in_period=paid_in_period,
                paid_by=user,
            )
            created.append(bill_period)
        elif bill_period not in selected and bill['paid']:
            _payments_for_card(family, card).filter(
                bill_month=bill_period, paid_in_period=paid_in_period).delete()
            removed.append(bill_period)
    return created, removed


def get_bill_closing_date(due_day, period_start_date):
    """Calendar date on which a cycle-mode bill closes for a given period."""
    if due_day is None:
        return None
    candidate = date(
        period_start_date.year,
        period_start_date.month,
        get_effective_due_day(due_day, period_start_date.year, period_start_date.month),
    )
    if candidate < period_start_date:
        next_start = get_next_bill_start(period_start_date)
        return date(
            next_start.year,
            next_start.month,
            get_effective_due_day(due_day, next_start.year, next_start.month),
        )
    return candidate


def is_cycle_bill_closed(card, period_start_date, today=None):
    """True when a cycle-mode card's closing date for ``period_start_date`` has passed."""
    due_day = getattr(card, 'due_day', None)
    if due_day is None:
        return False
    if today is None:
        from django.utils import timezone
        today = timezone.localdate()
    closing_date = get_bill_closing_date(due_day, period_start_date)
    return bool(closing_date is not None and today > closing_date)


def is_card_bill_locked(group, family, period_start_date, card_cycle=None, today=None):
    """Whether a credit card bill is closed/paid and requires Edit Bill to modify."""
    if not getattr(group, 'is_credit_card', False):
        return False
    if get_card_mode(family, period_start_date) == 'legacy':
        return bool(group.closed)
    if group.linked_card_id is not None:
        return False
    copy = resolve_card_copy(group, period_start_date) or group
    if card_cycle is not None:
        if card_cycle.get('bill_paid'):
            return True
    elif get_card_bill_payment(family, copy, period_start_date) is not None:
        return True
    return is_cycle_bill_closed(copy, period_start_date, today=today)


def build_card_cycle_context(
    card, family, period_start_date, pool_txs=None, cycle_start=_UNSET,
    copies_map=None, payments_map=None,
):
    """Billing fields shared by the dashboard widget and the card page.

    - card_mode: 'cycle' or 'legacy'.
    - payments_here: bills paid IN this period (Paid toggle is green when
      non-empty); each entry links to the paid bill.
    - paid_here_total: formatted total of bills paid in this period.
    - bill_paid: payment settling THIS period's bill (possibly recorded in
      a later period), linking to the payment period.
    - has_payable_bills: whether the Paid modal has anything to offer.
    - is_bill_locked: whether the bill is closed or paid and locked for edits.
    """
    resolved_cycle_start = _resolve_cycle_start(family, cycle_start)
    in_cycle = resolved_cycle_start is None or period_start_date >= resolved_cycle_start
    mode = 'cycle' if in_cycle else 'legacy'
    if mode != 'cycle':
        return {
            'card_mode': mode,
            'payments_here': [],
            'paid_here_total': '0.00',
            'paid_toggle_on': False,
            'bill_paid': None,
            'has_payable_bills': False,
            'pending_bills': [],
            'pending_bills_total': '0.00',
            'is_bill_locked': bool(card.is_credit_card and card.closed),
        }
    if pool_txs is None:
        pool_txs = _get_cycle_pool_transactions(card, cycle_start=resolved_cycle_start, copies_map=copies_map)
    if payments_map is not None:
        card_key = (card.name, _card_currency_code(card))
        all_payments = list(payments_map.get(card_key, ()))
    else:
        all_payments = list(_payments_for_card(family, card).order_by('bill_month'))
    payments_here = [
        _serialize_payment_with_bill(
            family, card, p, pool_txs=pool_txs, cycle_start=resolved_cycle_start, copies_map=copies_map
        )
        for p in all_payments if p.paid_in_period == period_start_date
    ]
    paid_here_total = sum(
        (Decimal(p['amount']) for p in payments_here), Decimal('0.00')
    ).quantize(Decimal('0.01'))
    own = next((p for p in all_payments if p.bill_month == period_start_date), None)
    own_bill_paid = (
        serialize_card_bill_payment(
            own, family, pool_txs=pool_txs, cycle_start=resolved_cycle_start, copies_map=copies_map
        )
        if own else None
    )
    payable_bills = get_payable_bills(
        card, family, period_start_date,
        pool_txs=pool_txs, cycle_start=resolved_cycle_start,
        payments_list=all_payments, copies_map=copies_map,
    )
    pending_bills = []
    for b in payable_bills:
        if b['paid'] or b['total'] <= Decimal('0.00'):
            continue
        item = serialize_bill(family, b)
        item['is_closed'] = (
            True if b.get('is_legacy_migration')
            else is_cycle_bill_closed(b['copy'], b['bill_period'])
        )
        item['is_current_period'] = (b['bill_period'] == period_start_date)
        pending_bills.append(item)
    pending_bills_total = sum(
        (Decimal(p['total']) for p in pending_bills), Decimal('0.00')
    ).quantize(Decimal('0.01'))
    return {
        'card_mode': mode,
        'payments_here': payments_here,
        'paid_here_total': str(paid_here_total),
        'paid_toggle_on': bool(payments_here),
        'bill_paid': own_bill_paid,
        'has_payable_bills': bool(payable_bills),
        'pending_bills': pending_bills,
        'pending_bills_total': str(pending_bills_total),
        'is_bill_locked': is_card_bill_locked(
            card, family, period_start_date, card_cycle={'bill_paid': own_bill_paid},
        ),
    }


def get_card_expense_totals_cache_key(
    family_id, ver, period_start_date, period_end_date=None, currency=None
):
    end_key = period_end_date.isoformat() if period_end_date else ''
    return f'sm:cc_exp_totals:{family_id}:v{ver}:{period_start_date.isoformat()}:{end_key}:{currency or ""}'


def get_card_expense_totals(
    family, period_start_date, currency=None, period_end_date=None,
    pool_cache=None, cycle_start=_UNSET, copies_map=None, payments_map=None,
):
    """Card amounts of a per-cycle period: (paid_total, expected_total).

    paid_total: current totals of every bill paid in this period.
    expected_total: per card,
    - if one or more bills for the card were already paid in this period,
      use their paid sum (paid_for_card);
    - otherwise, if the card's bill closes inside [period_start_date,
      period_end_date] (or due_day is unset), use the unpaid previous bill
      when positive, else the period's own open bill total (realized +
      unrealized) if not already settled in another period;
    plus any payments for cards without a copy in this period.
    Legacy periods return zeros: their cards are counted through the CLOSED flag.
    """
    from collections import defaultdict
    from django.core.cache import cache
    from finances.models import CreditCardBillPayment
    from finances.utils.metrics_cache import (
        METRICS_CACHE_TTL,
        get_family_cache_version,
        is_metrics_cache_enabled,
    )
    zero = Decimal('0.00')
    resolved_cycle_start = _resolve_cycle_start(family, cycle_start)
    if resolved_cycle_start is not None and period_start_date < resolved_cycle_start:
        return zero, zero

    if period_end_date is None:
        from finances.utils.period_utils import get_current_period_dates
        _unused_start, period_end_date, _unused_label = get_current_period_dates(
            family, period_start_date.isoformat()
        )

    cache_key = None
    if is_metrics_cache_enabled():
        ver = get_family_cache_version(family.id)
        if ver is not None:
            cache_key = get_card_expense_totals_cache_key(
                family.id, ver, period_start_date, period_end_date, currency
            )
            try:
                cached = cache.get(cache_key)
                if cached is not None:
                    return Decimal(cached[0]), Decimal(cached[1])
            except Exception:
                pass

    all_payments_map = {}
    period_payments = []
    if payments_map is not None:
        for plist in payments_map.values():
            for p in plist:
                all_payments_map[(p.card_name, p.currency, p.bill_month)] = p
                if p.paid_in_period == period_start_date:
                    period_payments.append(p)
    else:
        all_payments_qs = CreditCardBillPayment.objects.filter(family=family)
        if currency:
            from finances.utils.currency_utils import flowgroup_currency_q
            all_payments_qs = all_payments_qs.filter(flowgroup_currency_q(family, currency))
        for p in all_payments_qs:
            all_payments_map[(p.card_name, p.currency, p.bill_month)] = p
            if p.paid_in_period == period_start_date:
                period_payments.append(p)

    if copies_map is not None:
        cards = [
            c
            for clist in copies_map.values()
            for c in clist
            if c.period_start_date == period_start_date
        ]
    else:
        cards_qs = FlowGroup.objects.filter(
            family=family, period_start_date=period_start_date,
            is_credit_card=True, linked_card__isnull=True,
        ).select_related('family', 'family__configuration')
        if currency:
            from finances.utils.currency_utils import flowgroup_currency_q
            cards_qs = cards_qs.filter(flowgroup_currency_q(family, currency))
        cards = list(cards_qs)

    shared_pool_cache = pool_cache if pool_cache is not None else {}

    def _pool_for_key(card_name, card_currency, card_obj=None):
        key = (card_name, card_currency)
        if key not in shared_pool_cache:
            if card_obj is not None:
                target = card_obj
            elif copies_map is not None:
                clist = copies_map.get(key, ())
                target = clist[0] if clist else None
            else:
                target = FlowGroup.objects.filter(
                    family=family,
                    name=card_name,
                    currency=card_currency,
                    is_credit_card=True,
                    linked_card__isnull=True,
                ).select_related('family', 'family__configuration').first()
            shared_pool_cache[key] = (
                _get_cycle_pool_transactions(target, cycle_start=resolved_cycle_start, copies_map=copies_map)
                if target is not None else []
            )
        return shared_pool_cache[key]

    paid_total = zero
    paid_by_card = defaultdict(lambda: zero)
    paid_card_keys = set()
    for payment in period_payments:
        key = (payment.card_name, payment.currency)
        amt = get_payment_amount(
            family, payment,
            pool_txs=_pool_for_key(payment.card_name, payment.currency),
            cycle_start=resolved_cycle_start,
            copies_map=copies_map,
        )
        paid_total += amt
        paid_by_card[key] += amt
        paid_card_keys.add(key)

    expected_total = zero
    for card in cards:
        card_currency = _card_currency_code(card)
        card_key = (card.name, card_currency)
        has_paid = card_key in paid_card_keys
        paid_for_card = paid_by_card.pop(card_key, zero)

        if has_paid:
            expected_total += paid_for_card
            continue

        if card.due_day is None:
            closes_in_period = True
        else:
            closing_date = get_bill_closing_date(card.due_day, period_start_date)
            closes_in_period = bool(
                closing_date is not None
                and period_start_date <= closing_date <= period_end_date
            )

        if not closes_in_period:
            continue

        card_pool_txs = _pool_for_key(card.name, card_currency, card_obj=card)
        if copies_map is not None:
            previous = next(
                (
                    c for c in copies_map.get(card_key, ())
                    if c.period_start_date < period_start_date
                    and (resolved_cycle_start is None or c.period_start_date >= resolved_cycle_start)
                ),
                None,
            )
        else:
            previous = get_card_identity_copies(card).filter(
                period_start_date__lt=period_start_date)
            if resolved_cycle_start is not None:
                previous = previous.filter(period_start_date__gte=resolved_cycle_start)
            previous = previous.order_by('-period_start_date').first()

        unpaid_prev = zero
        if previous is not None and (card.name, card_currency, previous.period_start_date) not in all_payments_map:
            unpaid_prev = get_card_bill_total(
                previous, previous.period_start_date,
                pool_txs=card_pool_txs, cycle_start=resolved_cycle_start,
            )
        elif previous is None and resolved_cycle_start is not None and period_start_date == resolved_cycle_start:
            for sec in get_card_legacy_migration_sections(
                card, period_start_date, pool_txs=card_pool_txs, cycle_start=resolved_cycle_start
            ):
                if (card.name, card_currency, sec['bill_month']) not in all_payments_map:
                    unpaid_prev += sec['total']

        if unpaid_prev > zero:
            expected_total += unpaid_prev
        elif (card.name, card_currency, period_start_date) not in all_payments_map:
            expected_total += get_card_bill_total(
                card, period_start_date, pool_txs=card_pool_txs, cycle_start=resolved_cycle_start
            )

    for leftover in paid_by_card.values():
        expected_total += leftover

    result = (
        paid_total.quantize(Decimal('0.01')),
        expected_total.quantize(Decimal('0.01')),
    )
    if cache_key is not None:
        try:
            cache.set(cache_key, (str(result[0]), str(result[1])), METRICS_CACHE_TTL)
        except Exception:
            pass
    return result


def get_family_card_migration_options(family, today=None):
    """Build selectable period options and recommended boundary for post-update.

    For v1.8.0 families that already have a previous period using due_day,
    the recommended last legacy period is the period strictly before the
    earliest due_day period (preserving last month's open/closed cycle bill
    to be paid this month). For v1.7.X families, it is the latest period
    before the current period.
    """
    from finances.models import Period
    from finances.utils.period_utils import get_current_period_dates

    query_period = today.isoformat() if today else None
    current_start, _current_end, _unused = get_current_period_dates(
        family, query_period=query_period)

    periods_map = {
        p.start_date: p
        for p in Period.objects.filter(family=family)
    }
    fg_dates = set(
        FlowGroup.objects.filter(family=family)
        .values_list('period_start_date', flat=True)
        .distinct()
    )
    all_dates = sorted(set(periods_map.keys()) | fg_dates | {current_start}, reverse=True)

    periods = []
    due_day_older_dates = []
    older_dates = []
    for p_date in all_dates:
        period_obj = periods_map.get(p_date)
        if period_obj:
            label = (
                f"{period_obj.start_date.strftime('%b %d')} - "
                f"{period_obj.end_date.strftime('%b %d, %Y')}"
            )
        else:
            label = _bill_label(family, p_date)

        cc_qs = FlowGroup.objects.filter(
            family=family, period_start_date=p_date, is_credit_card=True
        )
        card_count = cc_qs.filter(linked_card__isnull=True).count()
        has_due_day = cc_qs.filter(due_day__isnull=False).exists()

        if p_date < current_start:
            older_dates.append(p_date)
            if has_due_day:
                due_day_older_dates.append(p_date)

        periods.append({
            'value': p_date.isoformat(),
            'label': label,
            'is_current': p_date == current_start,
            'card_count': card_count,
            'has_due_day': has_due_day,
        })

    if due_day_older_dates:
        earliest_new = min(due_day_older_dates)
        candidates = [d for d in all_dates if d < earliest_new]
        recommended = max(candidates).isoformat() if candidates else 'none'
    elif older_dates:
        recommended = max(older_dates).isoformat()
    else:
        recommended = 'none'

    return {
        'family_id': family.id,
        'family_name': family.name,
        'current_period': current_start.isoformat(),
        'periods': periods,
        'recommended_last_legacy': recommended,
    }


def apply_credit_card_cycle_boundary(family, last_legacy_period, today=None):
    """Apply the credit card billing model boundary for ``family``.

    Configuration-only: sets ``card_cycle_start`` and ``card_cycle_migrated``
    without altering, copying, or deleting any existing credit card groups,
    transactions, recurrence flags, or bill payments.

    - ``last_legacy_period is None``: all periods use the new per-cycle model
      (``card_cycle_start = None``).
    - ``last_legacy_period`` is a ``date``: periods <= ``last_legacy_period``
      keep legacy v1.7.X CLOSED behavior; ``card_cycle_start`` is set to the
      period immediately following ``last_legacy_period``.
    """
    from datetime import timedelta
    from django.db import transaction as db_transaction
    from finances.models import FamilyConfiguration, Period
    from finances.utils.period_utils import get_current_period_dates

    summary = {
        'families_migrated': 0,
        'fixed_disabled': 0,
        'items_copied': 0,
        'cards_migrated': 0,
        'card_cycle_start': None,
    }

    with db_transaction.atomic():
        config = FamilyConfiguration.objects.filter(family=family).first()
        if config is None:
            return summary

        if last_legacy_period is None:
            config.card_cycle_start = None
            config.card_cycle_migrated = True
            config.save(update_fields=['card_cycle_start', 'card_cycle_migrated'])
            summary['families_migrated'] = 1
            return summary

        # Determine first_cycle_start: earliest known period strictly > last_legacy_period
        next_period_db = (
            Period.objects.filter(family=family, start_date__gt=last_legacy_period)
            .order_by('start_date')
            .values_list('start_date', flat=True)
            .first()
        )
        next_fg_db = (
            FlowGroup.objects.filter(
                family=family, period_start_date__gt=last_legacy_period
            )
            .order_by('period_start_date')
            .values_list('period_start_date', flat=True)
            .first()
        )
        candidates = [d for d in (next_period_db, next_fg_db) if d is not None]
        if candidates:
            first_cycle_start = min(candidates)
        else:
            _ls, last_end, _u = get_current_period_dates(
                family, query_period=last_legacy_period.isoformat())
            first_cycle_start, _fe, _u2 = get_current_period_dates(
                family, query_period=(last_end + timedelta(days=1)).isoformat())

        config.card_cycle_start = first_cycle_start
        config.card_cycle_migrated = True
        config.save(update_fields=['card_cycle_start', 'card_cycle_migrated'])
        summary['families_migrated'] = 1
        summary['card_cycle_start'] = first_cycle_start.isoformat()

    return summary


def migrate_credit_cards_to_cycle_model(today=None, family_qs=None):
    """Migrate unmigrated families to the per-cycle model using current period start."""
    from finances.models import Family, FamilyConfiguration
    from finances.utils.period_utils import get_current_period_dates

    summary = {
        'families_migrated': 0,
        'fixed_disabled': 0,
        'items_copied': 0,
        'cards_migrated': 0,
    }
    families = family_qs if family_qs is not None else Family.objects.all()
    query_period = today.isoformat() if today else None

    for family in families.order_by('id'):
        config = FamilyConfiguration.objects.filter(family=family).first()
        if config is None or config.card_cycle_migrated:
            continue
        current_start, _ce, _u = get_current_period_dates(
            family, query_period=query_period)
        prev_start = (
            FlowGroup.objects.filter(
                family=family, period_start_date__lt=current_start,
            )
            .order_by('-period_start_date')
            .values_list('period_start_date', flat=True)
            .first()
        )
        res = apply_credit_card_cycle_boundary(family, prev_start, today=today)
        for key in ('families_migrated', 'fixed_disabled', 'items_copied', 'cards_migrated'):
            summary[key] += res[key]

    return summary


def is_card_bill_overdue(card, period_start_date, today=None):
    """Legacy-only warning: closing date passed and the bill is still open.

    Per-cycle bills are never "closed" manually (they are paid through the
    Paid toggle), so the warning only applies to legacy periods.
    """
    if card.due_day is None or card.closed:
        return False
    if uses_cycle_model(card.family, period_start_date):
        return False
    if today is None:
        from django.utils import timezone
        today = timezone.localdate()
    effective = get_effective_due_day(
        card.due_day, period_start_date.year, period_start_date.month)
    return today > date(period_start_date.year, period_start_date.month, effective)
