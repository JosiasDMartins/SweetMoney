"""Investment business logic (v1.8.0): deposits, withdrawals, interest and
manual balance adjustment.

All operations are transactional, backend-first, and record an
InvestmentEvent for every balance change. Withdrawals land as realized
income on the dashboard of the investment's OWN currency silo. Deposits
consume the stored Available Investment Balance of the investment's
currency (v1.8.1: a one-way, on-screen editable value) and create NO
FlowGroup/Transaction.
"""

from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils.translation import gettext as _
from moneyed import Money

from ..models import Investment, InvestmentEvent, Transaction


def _broadcaster():
    # Deferred import: websocket_utils pulls the views package (money_to_decimal),
    # which must not be resolved while views modules are still initializing.
    from ..websocket_utils import WebSocketBroadcaster
    return WebSocketBroadcaster


class InsufficientBalanceError(ValueError):
    """Raised when a withdrawal exceeds the investment balance or a deposit
    exceeds the stored Available Investment Balance."""


def _available_balance_record(family, currency):
    """The stored Available Investment Balance row for one silo,
    created on demand at 0.00."""
    from ..models import InvestmentAvailableBalance
    balance, _created = InvestmentAvailableBalance.objects.get_or_create(
        family=family, currency=currency,
        defaults={'amount': Decimal('0.00')})
    return balance


def resolve_flowgroup_currency(family, flow_group):
    """Return the uppercase 3-letter currency silo for a FlowGroup."""
    from ..utils.currency_utils import get_period_currency
    currency = flow_group.currency or get_period_currency(family, flow_group.period_start_date)
    return str(currency or '').strip().upper()


def flowgroup_realized_investment_total(flow_group):
    """Sum positive realized transactions in a FlowGroup (ignores legacy negative entries)."""
    from ..views.views_utils import money_to_decimal
    total = Transaction.objects.filter(
        flow_group=flow_group,
        realized=True,
        amount__gt=0,
    ).aggregate(total=Sum('amount'))['total']
    return money_to_decimal(total).quantize(Decimal('0.01'))


@transaction.atomic
def adjust_available_balance(family, currency, delta, user=None):
    """Apply a signed delta to the stored Available Investment Balance, floored at 0.00."""
    currency = str(currency or '').strip().upper()
    if not currency:
        return None
    delta = Decimal(delta).quantize(Decimal('0.01'))
    if delta == Decimal('0.00'):
        return None

    stored = _available_balance_record(family, currency)
    stored = type(stored).objects.select_for_update().get(pk=stored.pk)
    new_amount = max(Decimal('0.00'), (stored.amount + delta).quantize(Decimal('0.01')))
    if new_amount == stored.amount:
        return stored.amount

    stored.amount = new_amount
    if user is not None:
        stored.updated_by = user
    stored.save(update_fields=['amount', 'updated_by', 'updated_at'])

    def _broadcast_balance():
        try:
            _broadcaster().broadcast_investment_balance_updated(
                family, currency, stored.amount, actor_user=user)
        except Exception as e:
            print(f"[WebSocket] Broadcast error on available balance adjustment: {e}")

    transaction.on_commit(_broadcast_balance)
    return stored.amount


def _income_group_for(family, user, period_start_date, currency):
    """The income FlowGroup of one currency silo.

    Reuses the canonical single income group per family/period/currency
    (``get_default_income_flow_group``). Creating a differently-named
    second income group would break the dashboard's one-income-group
    assumption, so the investment intent is expressed in the transaction
    description instead.
    """
    from ..views.views_utils import get_default_income_flow_group
    return get_default_income_flow_group(family, user, period_start_date, currency=currency)


def _record_event(investment, event_type, amount, user, note=''):
    return InvestmentEvent.objects.create(
        investment=investment,
        event_type=event_type,
        amount=amount.quantize(Decimal('0.01')),
        balance_after=investment.balance.amount.quantize(Decimal('0.01')),
        note=note,
        created_by=user,
    )


def _member_for(user, family):
    from ..models import FamilyMember
    return FamilyMember.objects.filter(user=user, family=family).first()


@transaction.atomic
def deposit(investment, amount, user):
    """Deposit ``amount`` into ``investment``, consuming the stored
    Available Investment Balance of the investment's currency (one-way:
    withdrawals never credit it back). Creates NO FlowGroup/Transaction.
    Returns the updated investment.
    """
    amount = Decimal(amount)
    if amount <= 0:
        raise ValueError(_('Amount must be positive.'))

    currency = investment.currency or str(investment.balance.currency)
    # Lock both rows to prevent TOCTOU negative-balance races on concurrent deposits
    investment = Investment.objects.select_for_update().get(pk=investment.pk)
    stored = _available_balance_record(investment.family, currency)
    stored = type(stored).objects.select_for_update().get(pk=stored.pk)
    if amount > stored.amount:
        raise InsufficientBalanceError(_(
            'Insufficient available investment balance: edit the Available '
            'Investment Balance first.'))

    investment.balance += Money(amount, str(investment.balance.currency))
    investment.save(update_fields=['balance'])

    stored.amount -= amount
    stored.updated_by = user
    stored.save(update_fields=['amount', 'updated_by', 'updated_at'])

    _record_event(investment, InvestmentEvent.EVENT_DEPOSIT, amount, user)
    # v1.8.1 (T21): broadcast only after the atomic block commits — firing
    # inside it could push pre-commit state (or fire after a rollback).
    def _broadcast_deposit():
        try:
            _broadcaster().broadcast_investment_updated(investment, actor_user=user)
        except Exception as e:
            print(f"[WebSocket] Broadcast error on investment deposit: {e}")
        try:
            _broadcaster().broadcast_investment_balance_updated(
                investment.family, currency, stored.amount, actor_user=user)
        except Exception as e:
            print(f"[WebSocket] Broadcast error on investment balance deposit: {e}")

    transaction.on_commit(_broadcast_deposit)
    return investment


@transaction.atomic
def withdraw(investment, amount, user, period):
    """Withdraw ``amount`` from ``investment`` into the dashboard of the
    investment's own currency as realized income. Returns the investment.
    """
    amount = Decimal(amount)
    if amount <= 0:
        raise ValueError(_('Amount must be positive.'))
    # Lock investment row to prevent TOCTOU double-withdrawal races
    investment = Investment.objects.select_for_update().get(pk=investment.pk)
    balance = investment.balance.amount
    if amount > balance:
        raise InsufficientBalanceError(
            _('Insufficient balance: the withdrawal exceeds the investment total.'))

    investment.balance -= Money(amount, str(investment.balance.currency))
    investment.save(update_fields=['balance'])

    member = _member_for(user, investment.family)
    group = _income_group_for(
        investment.family, user, period.start_date,
        investment.currency or str(investment.balance.currency))
    Transaction.objects.create(
        flow_group=group,
        description=f"{investment.name} — withdraw",
        amount=Money(amount, str(investment.balance.currency)),
        member=member,
        realized=True,
    )

    _record_event(investment, InvestmentEvent.EVENT_WITHDRAWAL, amount, user)
    # v1.8.1 (T21): broadcast only after the atomic block commits.
    def _broadcast_withdraw():
        try:
            _broadcaster().broadcast_investment_updated(investment, actor_user=user)
        except Exception as e:
            print(f"[WebSocket] Broadcast error on investment withdraw: {e}")

    transaction.on_commit(_broadcast_withdraw)
    return investment


@transaction.atomic
def adjust_balance(investment, new_balance, user, note=''):
    """Overwrite the balance (manual correction); logs the delta."""
    new_balance = Decimal(new_balance)
    delta = new_balance - investment.balance.amount
    investment.balance = Money(new_balance, str(investment.balance.currency))
    investment.save(update_fields=['balance'])

    delta_note = (f"{note}; " if note else "") + f"delta {delta:+.2f}"
    _record_event(investment, InvestmentEvent.EVENT_ADJUSTMENT, delta, user, note=delta_note)
    # v1.8.1 (T21): broadcast only after the atomic block commits.
    def _broadcast_adjust():
        try:
            _broadcaster().broadcast_investment_updated(investment, actor_user=user)
        except Exception as e:
            print(f"[WebSocket] Broadcast error on investment adjust: {e}")

    transaction.on_commit(_broadcast_adjust)
    return investment


def calculate_interest_on_period_close(family, period, actor_user=None):
    """Credit one month of interest for every interest-bearing investment.

    Called by the period rollover (consolidation). Idempotent per (period,
    investment): the closing period's start date is stamped in the event
    note, and already-credited periods are skipped. Legacy records without
    an annual_rate are skipped. Returns the number of investments credited.
    """
    period_tag = f"period:{period.start_date.isoformat()}"
    credited = 0
    for investment in family.investments.all():
        if InvestmentEvent.objects.filter(
            investment=investment, event_type=InvestmentEvent.EVENT_INTEREST,
            note__contains=period_tag,
        ).exists():
            continue
        plugin = investment.plugin
        if not plugin.supports_interest or investment.annual_rate is None:
            continue
        interest = plugin.calculate_monthly_interest(
            investment.balance.amount, investment.annual_rate, period=period, investment=investment)
        if interest == 0:
            continue
        investment.balance += Money(interest, str(investment.balance.currency))
        investment.save(update_fields=['balance'])
        _record_event(investment, InvestmentEvent.EVENT_INTEREST, interest, actor_user, note=period_tag)
        _broadcaster().broadcast_investment_updated(investment, actor_user=actor_user)
        credited += 1
    return credited
