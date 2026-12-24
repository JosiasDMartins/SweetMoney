"""Business logic for Simulation Mode (strictly isolated sandbox).

All write operations in this module touch ONLY Simulation, SimulationFlowGroup,
and SimulationTransaction. Real FlowGroup, Transaction, Investment,
InvestmentEvent, InvestmentAvailableBalance, and CreditCardBillPayment rows
are NEVER mutated here.
"""

from decimal import Decimal, ROUND_DOWN

from django.db import transaction as db_transaction
from django.db.models import Sum
from django.utils.translation import gettext as _

from ..models import (
    CreditCardBillPayment,
    EXPENSE_MAIN,
    FLOW_TYPE_EXPENSE,
    FLOW_TYPE_INCOME,
    FamilyMember,
    FlowGroup,
    Investment,
    Period,
    Simulation,
    SimulationFlowGroup,
    SimulationTransaction,
    Transaction,
)
from .credit_card_utils import uses_cycle_model
from .currency_utils import (
    flowgroup_currency_q,
    get_default_currency,
    get_family_currencies,
)
from .period_utils import get_available_periods


def _get_currency_symbol(code):
    from ..views.views_utils import get_currency_symbol
    return get_currency_symbol(code)


def _money_to_decimal(value):
    from ..views.views_utils import money_to_decimal
    return money_to_decimal(value)


def _q2(value):
    return Decimal(value).quantize(Decimal('0.01'), rounding=ROUND_DOWN)


def _unique_sim_group_name(simulation, base_name, existing_names=None):
    """Return a group name unique within ``simulation``."""
    base = (base_name or '').strip()[:100] or _('Group')
    if existing_names is None:
        existing_names = set(
            SimulationFlowGroup.objects.filter(simulation=simulation)
            .values_list('name', flat=True)
        )
    if base not in existing_names:
        existing_names.add(base)
        return base
    counter = 2
    while True:
        suffix = f" ({counter})"
        candidate = f"{base[:100 - len(suffix)]}{suffix}"
        if candidate not in existing_names:
            existing_names.add(candidate)
            return candidate
        counter += 1


def get_simulation_clone_options(family):
    """Return available periods with the currencies present in each period.

    Used by the Create Simulation modal to show the period dropdown and
    conditionally show the currency dropdown when more than one currency exists.
    """
    default_currency = get_default_currency(family)
    family_currencies = get_family_currencies(family)
    available_periods = get_available_periods(family)

    # Pre-load Period rows keyed by start_date
    period_rows = {
        p.start_date: p for p in Period.objects.filter(family=family)
    }

    # Single query for all distinct (period_start_date, currency) pairs
    start_dates = [p['start_date'] for p in available_periods]
    fg_currencies_by_period = {}
    if start_dates:
        for p_date, raw_code in (
            FlowGroup.objects.filter(
                family=family,
                period_start_date__in=start_dates,
            )
            .values_list('period_start_date', 'currency')
            .distinct()
        ):
            fg_currencies_by_period.setdefault(p_date, set()).add(raw_code)

    def _order_currencies(codes_set):
        ordered = []
        if default_currency in codes_set:
            ordered.append(default_currency)
        for code in family_currencies:
            if code in codes_set and code not in ordered:
                ordered.append(code)
        for code in sorted(codes_set):
            if code not in ordered:
                ordered.append(code)
        return [
            {'code': code, 'symbol': _get_currency_symbol(code)}
            for code in ordered
        ]

    periods_payload = []
    for p in available_periods:
        start_date = p['start_date']
        fg_currencies = fg_currencies_by_period.get(start_date, set())
        normalized = set(family_currencies)
        for raw_code in fg_currencies:
            code = (raw_code or '').strip()
            normalized.add(code if code else default_currency)

        period_obj = period_rows.get(start_date)
        if period_obj and period_obj.currency:
            normalized.add(period_obj.currency)

        periods_payload.append({
            'value': p['value'],
            'label': p['label'],
            'is_current': bool(p.get('is_current')),
            'currencies': _order_currencies(normalized),
        })

    return {
        'periods': periods_payload,
        'family_currencies': [
            {'code': code, 'symbol': _get_currency_symbol(code)}
            for code in family_currencies
        ],
    }


def get_or_create_sim_income_group(simulation):
    """Return the simulation's canonical INCOME SimulationFlowGroup."""
    group = SimulationFlowGroup.objects.filter(
        simulation=simulation,
        group_type=FLOW_TYPE_INCOME,
    ).order_by('order', 'id').first()
    if group is not None:
        return group
    return SimulationFlowGroup.objects.create(
        simulation=simulation,
        name=_unique_sim_group_name(simulation, 'Income'),
        group_type=FLOW_TYPE_INCOME,
        budgeted_amount=Decimal('0.00'),
        order=0,
    )


@db_transaction.atomic
def clone_period_to_simulation(family, user, name, period_start_date, currency, period_label=''):
    """Create a new Simulation, optionally cloning all data from a period + currency.

    If ``period_start_date`` is None, creates a blank simulation with an empty
    Income group. Never mutates any real model.
    """
    currency = (currency or get_default_currency(family)).strip().upper()
    simulation = Simulation.objects.create(
        family=family,
        name=(name or '').strip()[:150],
        currency=currency,
        source_period_start=period_start_date,
        source_period_label=(period_label or '').strip()[:100],
        created_by=user,
    )

    if period_start_date is None:
        get_or_create_sim_income_group(simulation)
        return simulation

    default_currency = get_default_currency(family)
    child_user_ids = set(
        FamilyMember.objects.filter(family=family, role='CHILD')
        .values_list('user_id', flat=True)
    )
    cycle_mode = uses_cycle_model(family, period_start_date)

    # Pre-fetch cycle-mode bill payments for this period to mark cloned cards paid/unpaid
    paid_card_keys = set()
    if cycle_mode:
        for payment in CreditCardBillPayment.objects.filter(
            family=family,
            paid_in_period=period_start_date,
        ):
            pay_curr = (payment.currency or default_currency).strip().upper()
            paid_card_keys.add((payment.card_name, pay_curr))

    from django.db.models import Prefetch
    source_groups = list(
        FlowGroup.objects.filter(
            family=family,
            period_start_date=period_start_date,
        )
        .filter(flowgroup_currency_q(family, currency))
        .select_related('owner', 'linked_card')
        .prefetch_related(
            Prefetch(
                'transactions',
                queryset=Transaction.objects.select_related('member__user').order_by('order', '-date', 'id'),
            )
        )
        .order_by('group_type', 'order', 'name')
    )

    # Skip personal groups owned by CHILD members (not kids allowance groups)
    # to match adult dashboard totals.
    filtered_groups = [
        fg for fg in source_groups
        if not (fg.owner_id in child_user_ids and not fg.is_kids_group)
    ]

    old_to_new = {}
    existing_names = set()

    def _clone_group_and_txs(fg, linked_sim_card=None):
        fg_currency = (fg.currency or default_currency).strip().upper()
        is_card_container = fg.is_credit_card and fg.linked_card_id is None
        bill_paid = False
        if is_card_container:
            if cycle_mode:
                bill_paid = (fg.name, fg_currency) in paid_card_keys
            else:
                bill_paid = bool(fg.closed)

        sim_group = SimulationFlowGroup.objects.create(
            simulation=simulation,
            name=_unique_sim_group_name(simulation, fg.name, existing_names=existing_names),
            group_type=fg.group_type,
            budgeted_amount=_q2(_money_to_decimal(fg.budgeted_amount)),
            is_investment=bool(fg.is_investment),
            is_kids_group=bool(fg.is_kids_group),
            realized=bool(fg.realized),
            is_credit_card=bool(fg.is_credit_card),
            closed=bool(fg.closed),
            bill_paid=bill_paid,
            due_day=fg.due_day,
            linked_card=linked_sim_card,
            order=fg.order,
        )
        old_to_new[fg.id] = sim_group

        txs = fg.transactions.all()
        if fg.group_type == FLOW_TYPE_INCOME:
            txs = [tx for tx in txs if not tx.is_child_manual_income]
        elif not fg.is_kids_group:
            txs = [tx for tx in txs if not tx.is_child_expense]

        tx_to_create = []
        for tx in txs:
            member_name = ''
            if tx.member and tx.member.user:
                member_name = tx.member.user.username
            tx_to_create.append(
                SimulationTransaction(
                    flow_group=sim_group,
                    description=tx.description,
                    amount=_q2(_money_to_decimal(tx.amount)),
                    date=tx.date,
                    realized=bool(tx.realized),
                    member_name=member_name,
                    is_investment_withdrawal=False,
                    source_investment_id=None,
                    order=tx.order,
                )
            )
        if tx_to_create:
            SimulationTransaction.objects.bulk_create(tx_to_create)

    # Pass 1: groups without linked_card (including credit card containers)
    for fg in filtered_groups:
        if fg.linked_card_id is None:
            _clone_group_and_txs(fg, linked_sim_card=None)

    # Pass 2: groups linked to a credit card container
    for fg in filtered_groups:
        if fg.linked_card_id is not None:
            _clone_group_and_txs(fg, linked_sim_card=old_to_new.get(fg.linked_card_id))

    # Ensure canonical Income group always exists
    get_or_create_sim_income_group(simulation)
    return simulation


def get_simulation_dashboard_data(simulation):
    """Compute all groups, cards, income entries, balance totals, and chart data
    for a Simulation.
    """
    income_group = get_or_create_sim_income_group(simulation)
    income_transactions = list(
        SimulationTransaction.objects.filter(flow_group=income_group)
        .order_by('order', '-date', 'id')
    )

    budgeted_income = sum((t.amount for t in income_transactions), Decimal('0.00'))
    realized_income = sum((t.amount for t in income_transactions if t.realized), Decimal('0.00'))

    all_expense_groups = list(
        SimulationFlowGroup.objects.filter(
            simulation=simulation,
            group_type__in=FLOW_TYPE_EXPENSE,
        )
        .select_related('linked_card')
        .prefetch_related('transactions')
        .order_by('order', 'name')
    )

    # Map linked groups per card container id
    linked_by_card = {}
    for g in all_expense_groups:
        if g.linked_card_id is not None:
            linked_by_card.setdefault(g.linked_card_id, []).append(g)

    expense_groups = []
    credit_cards = []

    budgeted_expense = Decimal('0.00')
    realized_expense = Decimal('0.00')
    realized_investment = Decimal('0.00')

    # Expense items for Top Expenses chart & Highest Expense metric
    chart_candidates = []

    for g in all_expense_groups:
        txs = list(g.transactions.all())
        tx_sum = sum((t.amount for t in txs), Decimal('0.00'))
        tx_realized_sum = sum((t.amount for t in txs if t.realized), Decimal('0.00'))
        budgeted_amt = g.budgeted_amount or Decimal('0.00')

        if g.is_card:
            linked_groups = linked_by_card.get(g.id, [])
            linked_tx_sum = Decimal('0.00')
            for lg in linked_groups:
                linked_tx_sum += sum((t.amount for t in lg.transactions.all()), Decimal('0.00'))
            bill_total = _q2(tx_sum + linked_tx_sum)
            paid_total = bill_total if g.bill_paid else Decimal('0.00')
            effective_estimated = bill_total if bill_total > budgeted_amt else budgeted_amt

            g.bill_total = bill_total
            g.paid_total = paid_total
            g.effective_estimated = _q2(effective_estimated)
            g.linked_groups_count = len(linked_groups)
            credit_cards.append(g)

            budgeted_expense += effective_estimated
            realized_expense += paid_total

            if bill_total > Decimal('0.00'):
                chart_candidates.append((g.name, float(bill_total)))
            continue

        # Regular or linked credit-card expense group
        effective_estimated = tx_sum if tx_sum > budgeted_amt else budgeted_amt
        budget_warning = tx_sum > budgeted_amt

        g.raw_tx_sum = _q2(tx_sum)
        g.total_estimated = _q2(effective_estimated)
        g.linked_card_name = g.linked_card.name if g.linked_card_id else None
        g.budget_warning = budget_warning

        if g.is_kids_group:
            g.child_expenses = _q2(tx_sum)
            g.total_spent = _q2(budgeted_amt) if g.realized else Decimal('0.00')
            g.credit_card_pending = Decimal('0.00')
        elif g.is_credit_card and g.linked_card_id is not None:
            # Linked to a card container: shown for visibility, NOT double-counted
            g.total_spent = _q2(tx_realized_sum)
            g.credit_card_pending = _q2(tx_realized_sum)
        elif g.is_credit_card:
            # Unlinked credit-card expense group
            g.total_spent = _q2(tx_realized_sum) if g.closed else Decimal('0.00')
            g.credit_card_pending = _q2(tx_realized_sum) if not g.closed else Decimal('0.00')
        else:
            # Ignore negative internal-allocation entries for investment groups (matches real dashboard)
            g.total_spent = _q2(
                sum(
                    (
                        t.amount for t in txs
                        if t.realized and not (g.is_investment and t.amount < 0)
                    ),
                    Decimal('0.00'),
                )
            )
            g.credit_card_pending = Decimal('0.00')

        expense_groups.append(g)

        # Linked credit card groups are already included via their parent card container
        if g.linked_card_id is not None:
            continue

        budgeted_expense += effective_estimated

        if g.is_kids_group:
            if g.realized:
                if g.is_investment:
                    realized_investment += budgeted_amt
                else:
                    realized_expense += budgeted_amt
        elif g.is_credit_card:
            if g.closed:
                realized_expense += tx_realized_sum
        else:
            for t in txs:
                if not t.realized:
                    continue
                if g.is_investment:
                    if t.amount >= 0:
                        realized_investment += t.amount
                        realized_expense += t.amount
                else:
                    realized_expense += t.amount

        chart_val = g.total_spent if g.total_spent > Decimal('0.00') else g.total_estimated
        if chart_val > Decimal('0.00') and not (g.is_credit_card and g.linked_card_id is not None):
            chart_candidates.append((g.name, float(chart_val)))

    # Sort chart candidates descending; top 5 + Others
    chart_candidates.sort(key=lambda item: item[1], reverse=True)
    if chart_candidates:
        highest_expense_name = chart_candidates[0][0]
        highest_expense_amount = _q2(Decimal(str(chart_candidates[0][1])))
    else:
        highest_expense_name = ''
        highest_expense_amount = Decimal('0.00')

    top_expenses = []
    if len(chart_candidates) > 5:
        for name, val in chart_candidates[:5]:
            top_expenses.append({'name': name, 'amount': round(val, 2)})
        others_sum = sum(val for _name, val in chart_candidates[5:])
        if others_sum > 0:
            top_expenses.append({'name': str(_('Others')), 'amount': round(others_sum, 2)})
    else:
        for name, val in chart_candidates:
            top_expenses.append({'name': name, 'amount': round(val, 2)})

    budgeted_income = _q2(budgeted_income)
    realized_income = _q2(realized_income)
    budgeted_expense = _q2(budgeted_expense)
    realized_expense = _q2(realized_expense)
    realized_investment = _q2(realized_investment)

    expenses_for_commitment = realized_expense - realized_investment
    if realized_income > Decimal('0.00'):
        income_commitment = (
            expenses_for_commitment / realized_income * Decimal('100')
        ).quantize(Decimal('0.1'), rounding=ROUND_DOWN)
    else:
        income_commitment = Decimal('0.0')

    summary_totals = {
        'total_budgeted_income': budgeted_income,
        'total_realized_income': realized_income,
        'total_budgeted_expense': budgeted_expense,
        'total_realized_expense': realized_expense,
        'total_realized_investment': realized_investment,
        'estimated_result': _q2(budgeted_income - budgeted_expense),
        'realized_result': _q2(realized_income - realized_expense),
        'income_commitment': income_commitment,
        'highest_expense_name': highest_expense_name,
        'highest_expense_amount': highest_expense_amount,
    }

    return {
        'income_group': income_group,
        'income_transactions': income_transactions,
        'expense_groups': expense_groups,
        'credit_cards': credit_cards,
        'summary_totals': summary_totals,
        'top_expenses': top_expenses,
    }


def serialize_simulation_summary(summary_totals):
    """JSON-serializable representation of summary_totals."""
    return {
        'total_budgeted_income': str(summary_totals['total_budgeted_income']),
        'total_realized_income': str(summary_totals['total_realized_income']),
        'total_budgeted_expense': str(summary_totals['total_budgeted_expense']),
        'total_realized_expense': str(summary_totals['total_realized_expense']),
        'total_realized_investment': str(summary_totals['total_realized_investment']),
        'estimated_result': str(summary_totals['estimated_result']),
        'realized_result': str(summary_totals['realized_result']),
        'income_commitment': str(summary_totals['income_commitment']),
        'highest_expense_name': summary_totals['highest_expense_name'],
        'highest_expense_amount': str(summary_totals['highest_expense_amount']),
    }


def get_readonly_investments_for_simulation(family, simulation):
    """Strictly read-only listing of real family investments matching simulation.currency.

    Computes ``already_withdrawn`` and ``simulated_remaining`` solely from
    SimulationTransaction entries belonging to ``simulation``.
    """
    withdrawn_map = {}
    agg_rows = (
        SimulationTransaction.objects.filter(
            flow_group__simulation=simulation,
            is_investment_withdrawal=True,
            source_investment_id__isnull=False,
        )
        .values('source_investment_id')
        .annotate(total=Sum('amount'))
    )
    for row in agg_rows:
        withdrawn_map[row['source_investment_id']] = _q2(row['total'] or Decimal('0.00'))

    investments = Investment.objects.filter(
        family=family,
        currency=simulation.currency,
    ).order_by('name')

    result = []
    symbol = _get_currency_symbol(simulation.currency)
    for inv in investments:
        real_balance = _q2(_money_to_decimal(inv.balance))
        already_withdrawn = withdrawn_map.get(inv.id, Decimal('0.00'))
        remaining = real_balance - already_withdrawn
        if remaining < Decimal('0.00'):
            remaining = Decimal('0.00')
        result.append({
            'id': inv.id,
            'name': inv.name,
            'plugin_label': str(inv.plugin.name) if inv.plugin else inv.plugin_code,
            'currency': inv.currency,
            'currency_symbol': symbol,
            'real_balance': str(real_balance),
            'already_withdrawn': str(already_withdrawn),
            'simulated_remaining': str(_q2(remaining)),
        })
    return result
