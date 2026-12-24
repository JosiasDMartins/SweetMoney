import json
import re
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from django.utils import translation
from django.db.models import Count, Sum, Q
from django.utils import timezone
from babel.numbers import get_group_symbol, get_decimal_symbol, get_currency_symbol as get_currency_symbol_babel
from django.utils.formats import get_format

# Relative imports from the app (.. moves up one level, from /views/ to /finances/)
from ..models import (
    FamilyMember, FlowGroup, Transaction, SystemVersion,
    FLOW_TYPE_INCOME, FLOW_TYPE_EXPENSE
)
from ..utils import (
    get_available_periods,
    get_period_currency
)

#Import global version (only files)
from ..context_processors import VERSION


def get_available_investment_balance(family, currency):
    """Stored Available Investment Balance for one currency silo (v1.8.1).

    The value is a stored, on-screen editable amount per (family, currency);
    deposits decrement it. Families updated from <= 1.8.0 start at 0.00 (no
    backfill). Single source shared by the investments page and the AJAX
    endpoint.
    """
    from ..models import InvestmentAvailableBalance
    record = InvestmentAvailableBalance.objects.filter(
        family=family, currency=currency).first()
    return record.amount if record else Decimal('0.00')


def get_total_invested(family, currency):
    """Sum of the family's investment balances in one currency silo.
    Single totals source shared by the page, the balance endpoint and the
    list endpoint."""
    from ..models import Investment
    agg = Investment.objects.filter(family=family, currency=currency).aggregate(total=Sum('balance'))
    return money_to_decimal(agg['total']).quantize(Decimal('0.01'), rounding=ROUND_DOWN)


def _get_babel_locale():
    """
    Returns the Babel locale string for the current active Django language.
    This is a private helper function used by locale-dependent formatting functions.
    """
    lang = translation.get_language()
    return translation.to_locale(lang)


def get_thousand_separator():
    """
    Returns the thousands separator for the active language.
    Using Django's get_format to ensure consistency with template filters like |intcomma
    """
    return get_format('THOUSAND_SEPARATOR')


def get_decimal_separator():
    """
    Returns the decimal separator for the active language.
    Using Django's get_format to ensure consistency with template filters like |intcomma
    """
    return get_format('DECIMAL_SEPARATOR')


def get_currency_symbol(currency_code):
    """
    Get the correct currency symbol using Django's active locale.
    """
    return get_currency_symbol_babel(currency_code, locale=_get_babel_locale())


def money_to_decimal(value):
    """
    Convert any monetary value to Decimal for precise financial calculations.
    Handles: Money objects, Decimal, string, None, QuerySet aggregates.
    """
    if value is None:
        return Decimal('0.00')
    if hasattr(value, 'amount'):
        return Decimal(str(value.amount))
    return Decimal(str(value))


def normalize_decimal_input(value_str):
    """
    Normalize a decimal input string from the frontend.
    Handles both standard format (e.g., "1234.56" from data-attributes)
    and locale-formatted values (e.g., "1.234,56" PT-BR, "1,234.56" EN).
    Returns a Decimal object.
    """
    if not value_str:
        return Decimal('0.00')
    value_str = str(value_str).strip()
    # Remove currency symbols and whitespace
    value_str = re.sub(r'[^\d.,\-]', '', value_str)
    if not value_str:
        return Decimal('0.00')
    # Try direct Decimal conversion first (handles standard format like "1234.56")
    # This works for values from data-attributes that are always in standard format
    try:
        return Decimal(value_str)
    except InvalidOperation:
        pass
    # Fall back to locale-aware conversion for locale-formatted input values
    decimal_sep = get_format('DECIMAL_SEPARATOR')
    thousand_sep = get_format('THOUSAND_SEPARATOR')
    # Remove thousand separators
    value_str = value_str.replace(thousand_sep, '')
    # Convert decimal separator to dot
    value_str = value_str.replace(decimal_sep, '.')
    return Decimal(value_str)


def get_family_context(user, request=None):
    """Retrieves the Family and Member context for the logged-in user."""
    try:
        cached = getattr(request, '_cached_family_member', None) if request is not None else None
        if cached is not None:
            family_member = cached
        else:
            family_member = FamilyMember.objects.select_related('family', 'family__configuration').get(user=user)
            if request is not None:
                request._cached_family_member = family_member
        family = family_member.family
        all_family_members = FamilyMember.objects.filter(family=family).select_related('user').order_by('user__username')
        return family, family_member, all_family_members
    except FamilyMember.DoesNotExist:
        return None, None, []


def get_default_income_flow_group(family, user, period_start_date, currency=None):
    """Retrieves or creates the default income FlowGroup for the family and period.

    Multi-currency: each currency silo has its own income group. The default
    silo keeps the legacy name 'Income (Default)'; secondary silos are named
    'Income (<CODE>)' to respect the (family, name, period) uniqueness.
    """
    from ..utils import ensure_period_exists, get_current_period_dates
    from moneyed import Money

    if not currency:
        currency = get_period_currency(family, period_start_date)

    default_currency = currency
    from ..utils.currency_utils import get_default_currency as _family_default
    try:
        default_currency = _family_default(family)
    except Exception:
        pass

    name = 'Income (Default)' if currency == default_currency else f'Income ({currency})'

    income_group, created = FlowGroup.objects.get_or_create(
        family=family,
        group_type=FLOW_TYPE_INCOME,
        period_start_date=period_start_date,
        name=name,
        defaults={
            'budgeted_amount': Money(0, currency),
            'owner': user,
            'currency': currency
        }
    )
    # Legacy group created before v1.8.0: stamp its currency silo
    if not created and not income_group.currency:
        income_group.currency = currency
        income_group.save()

    if created:
        config = getattr(family, 'configuration', None)
        if config:
            from ..utils.currency_utils import ensure_period_exists_cached
            _unused1, end_date, _unused2 = get_current_period_dates(family, period_start_date.strftime('%Y-%m-%d'))
            ensure_period_exists_cached(family, period_start_date, end_date, config.period_type)

    return income_group


def can_access_flow_group(flow_group, family_member):
    """Checks if a family member can access a specific FlowGroup."""
    if flow_group.family_id != family_member.family_id:
        return False

    if flow_group.owner_id == family_member.user_id:
        return True
    
    if family_member.role == 'ADMIN':
        return True
    
    if flow_group.group_type == FLOW_TYPE_INCOME:
        return family_member.role in ('ADMIN', 'PARENT')
    
    prefetch_cache = getattr(flow_group, '_prefetched_objects_cache', {})
    if family_member.role == 'PARENT':
        if flow_group.is_shared:
            if 'assigned_members' in prefetch_cache:
                if any(m.id == family_member.id for m in flow_group.assigned_members.all()):
                    return True
            elif flow_group.assigned_members.filter(id=family_member.id).exists():
                return True
        if flow_group.is_kids_group:
            return True
    
    if family_member.role == 'CHILD':
        if flow_group.is_kids_group:
            if 'assigned_children' in prefetch_cache:
                if any(m.id == family_member.id for m in flow_group.assigned_children.all()):
                    return True
            elif family_member in flow_group.assigned_children.all():
                return True
    
    return False


def get_visible_flow_groups_for_dashboard(family, family_member, period_start_date, group_type_filter=None, exclude_cards=False, currency=None):
    """
    Returns FlowGroups visible on the dashboard.
    (accessible_groups, display_only_groups)

    exclude_cards: hide card containers (is_credit_card + no linked_card).
    Cards are rendered in the Credit Cards box instead of the expense table.
    Balance/summary calculations must NOT pass this flag so totals stay
    unchanged (a card is a grouping view, not an extra value).

    currency: restrict to one currency silo (multi-currency v1.8.0).
    """
    base_query = FlowGroup.objects.filter(
        family=family,
        period_start_date=period_start_date
    )

    if currency:
        from ..utils.currency_utils import flowgroup_currency_q
        base_query = base_query.filter(flowgroup_currency_q(family, currency))

    if exclude_cards:
        base_query = base_query.exclude(is_credit_card=True, linked_card__isnull=True)

    if group_type_filter:
        base_query = base_query.filter(group_type__in=group_type_filter)
    
    if family_member.role == 'CHILD':
        accessible_groups = base_query.filter(
            Q(is_kids_group=True, assigned_children=family_member)
        ).distinct()
        display_only_groups = FlowGroup.objects.none()
    else:
        all_groups = base_query.select_related('owner', 'linked_card').prefetch_related(
            'assigned_members', 'assigned_children'
        )
        accessible_ids = []
        display_only_ids = []
        
        for group in all_groups:
            if can_access_flow_group(group, family_member):
                accessible_ids.append(group.id)
            else:
                display_only_ids.append(group.id)
        
        accessible_groups = base_query.filter(id__in=accessible_ids)
        display_only_groups = base_query.filter(id__in=display_only_ids)
    
    return accessible_groups, display_only_groups


def get_visible_flow_groups(family, family_member, period_start_date, group_type_filter=None, currency=None):
    """Returns FlowGroups visible for editing/access."""
    base_query = FlowGroup.objects.filter(
        family=family,
        period_start_date=period_start_date
    )

    if currency:
        from ..utils.currency_utils import flowgroup_currency_q
        base_query = base_query.filter(flowgroup_currency_q(family, currency))

    if group_type_filter:
        base_query = base_query.filter(group_type__in=group_type_filter)
    
    if family_member.role == 'CHILD':
        visible_groups = base_query.filter(
            Q(is_kids_group=True, assigned_children=family_member)
        )
    elif family_member.role == 'ADMIN':
        visible_groups = base_query.all()
    else:
        visible_groups = base_query.filter(
            Q(owner=family_member.user) |
            Q(is_shared=True, assigned_members=family_member) |
            Q(is_kids_group=True)
        )
    
    return visible_groups.distinct()


def can_access_shop_list(shop_list, family_member):
    """Checks if a family member can access a specific ShopList."""
    if shop_list.family_id != family_member.family_id:
        return False

    # Owner always has access
    if shop_list.owner_id is not None and shop_list.owner_id == family_member.user_id:
        return True

    # ADMIN has unrestricted access
    if family_member.role == 'ADMIN':
        return True

    # PARENT: all family lists are visible (shopping lists are shared by nature)
    if family_member.role == 'PARENT':
        return True

    # CHILD: only sees lists explicitly shared with them via assigned_members
    if family_member.role == 'CHILD':
        return shop_list.assigned_members.filter(id=family_member.id).exists()

    return False


def get_visible_shop_lists(family, family_member):
    """Returns ShopLists visible to the given family member."""
    from ..models import ShopList

    qs = ShopList.objects.filter(family=family)

    # ADMIN and PARENT see all family lists
    if family_member.role in ['ADMIN', 'PARENT']:
        return qs

    # CHILD: only lists explicitly shared with them via assigned_members
    return qs.filter(assigned_members=family_member)


def get_base_template_context(family, query_period, start_date, available_periods=None):
    """Retrieves the base context for the template (period selector, version)."""
    if available_periods is None:
        available_periods = get_available_periods(family)
    else:
        available_periods = [dict(p) for p in available_periods]
    
    current_period_label = None
    # Always normalize selected_period to the canonical period start date
    current_period_value = start_date.strftime("%Y-%m-%d")
    
    for period in available_periods:
        if period['value'] == current_period_value:
            period['is_current'] = True
            current_period_label = period['label']
        else:
            period['is_current'] = False
    
    if not current_period_label and available_periods:
        available_periods[0]['is_current'] = True
        current_period_label = available_periods[0]['label']
    
    
    return {
        'available_periods': available_periods,
        'current_period_label': current_period_label,
        'selected_period': current_period_value,
        #'app_version': VERSION,
    }


def get_default_date_for_period(start_date, end_date):
    """Returns the default date for data entry within the period."""
    today = timezone.localdate()
    
    if start_date <= today <= end_date:
        return today
    else:
        return start_date


def get_periods_history(family, current_period_start, currency=None, available_periods=None, card_pool_cache=None, cycle_start=None):
    """Returns the historical data for the last 12 periods, which can be used for the chart."""
    from django.core.cache import cache
    from ..models import CreditCardBillPayment
    from ..utils.credit_card_utils import (
        _UNSET, _get_cycle_pool_transactions, get_card_cycle_start, get_payment_amount,
    )
    from ..utils.currency_utils import flowgroup_currency_q
    from ..utils.metrics_cache import (
        METRICS_CACHE_TTL, get_family_cache_version, is_metrics_cache_enabled,
    )

    cache_key = None
    if is_metrics_cache_enabled():
        ver = get_family_cache_version(family.id)
        if ver is not None:
            cache_key = f'sm:hist:{family.id}:v{ver}:{currency or "default"}:{current_period_start}'
            cached = cache.get(cache_key)
            if cached is not None:
                return cached

    fcq_group = flowgroup_currency_q(family, currency) if currency else None
    fcq_trans = flowgroup_currency_q(family, currency, prefix='flow_group__') if currency else None

    if available_periods is None:
        available_periods = get_available_periods(family)
    candidate_periods = available_periods[:24]
    if not candidate_periods:
        empty_res = {
            'labels': [],
            'values': [],
            'expenses_only': [],
            'investments': [],
            'colors': [],
            'is_current': [],
            'avg_savings': 0.0,
            'trend': 'stable',
        }
        if cache_key:
            cache.set(cache_key, empty_res, METRICS_CACHE_TTL)
        return empty_res

    period_starts = [p['start_date'] for p in candidate_periods]
    if cycle_start is None:
        cycle_start = get_card_cycle_start(family)
    cycle_period_starts = [
        ps for ps in period_starts
        if cycle_start is None or ps >= cycle_start
    ]

    # Issue #44 (comment 230): movements internal to the Investments
    # screen — allocating from the Available Investment Balance into an
    # investment block — write a NEGATIVE realized expense inside the
    # investment pass-through group. That bookkeeping entry is not a
    # dashboard flow, so the chart ignores it entirely; only real
    # realized expenses feeding the Available Balance count.
    internal_allocation = Q(flow_group__is_investment=True) & Q(amount__lt=0)

    # Bulk query 1: Transaction aggregates grouped by period
    tx_qs = Transaction.objects.filter(
        flow_group__family=family,
        flow_group__period_start_date__in=period_starts,
    )
    if fcq_trans:
        tx_qs = tx_qs.filter(fcq_trans)

    tx_by_period = {
        row['flow_group__period_start_date']: row
        for row in tx_qs.values('flow_group__period_start_date').annotate(
            tx_count=Count('id'),
            exp_non_cc=Sum(
                'amount',
                filter=Q(
                    flow_group__group_type__in=FLOW_TYPE_EXPENSE,
                    flow_group__is_credit_card=False,
                    realized=True,
                ) & ~internal_allocation,
            ),
            exp_legacy_cc=Sum(
                'amount',
                filter=Q(
                    flow_group__group_type__in=FLOW_TYPE_EXPENSE,
                    flow_group__is_credit_card=True,
                    flow_group__closed=True,
                    realized=True,
                ) & ~internal_allocation,
            ),
            inv_exp=Sum(
                'amount',
                filter=Q(
                    flow_group__group_type__in=FLOW_TYPE_EXPENSE,
                    flow_group__is_investment=True,
                    realized=True,
                    amount__gte=0,
                ),
            ),
            inc_total=Sum(
                'amount',
                filter=Q(
                    flow_group__group_type=FLOW_TYPE_INCOME,
                    realized=True,
                    is_child_manual_income=False,
                ),
            ),
        )
    }

    # Bulk query 2: Realized Kids group budgets grouped by period
    kids_qs = FlowGroup.objects.filter(
        family=family,
        period_start_date__in=period_starts,
        is_kids_group=True,
        realized=True,
    )
    if fcq_group:
        kids_qs = kids_qs.filter(fcq_group)

    kids_by_period = {
        row['period_start_date']: row
        for row in kids_qs.values('period_start_date').annotate(
            kids_non_inv=Sum('budgeted_amount', filter=Q(is_investment=False)),
            kids_inv=Sum('budgeted_amount', filter=Q(is_investment=True)),
        )
    }

    # Bulk query 3: Cycle-mode credit card bill payments grouped by paid_in_period
    cc_payments_by_period = {}
    if cycle_period_starts:
        cc_qs = CreditCardBillPayment.objects.filter(
            family=family,
            paid_in_period__in=cycle_period_starts,
        )
        if fcq_group:
            cc_qs = cc_qs.filter(fcq_group)
        for payment in cc_qs:
            cc_payments_by_period.setdefault(payment.paid_in_period, []).append(payment)

    pool_cache = card_pool_cache if card_pool_cache is not None else {}

    def _pool_for_payment(payment):
        key = (payment.card_name, payment.currency)
        if key not in pool_cache:
            card_obj = FlowGroup.objects.filter(
                family=family,
                name=payment.card_name,
                currency=payment.currency,
                is_credit_card=True,
                linked_card__isnull=True,
            ).first()
            pool_cache[key] = (
                _get_cycle_pool_transactions(card_obj, cycle_start=cycle_start)
                if card_obj is not None else []
            )
        return pool_cache[key]

    periods_to_show = []
    savings_values = []

    for period in candidate_periods:
        period_start = period['start_date']
        cycle_mode = cycle_start is None or period_start >= cycle_start

        tx_row = tx_by_period.get(period_start)
        cc_payments = cc_payments_by_period.get(period_start, [])
        has_data = bool((tx_row and tx_row['tx_count'] > 0) or (cycle_mode and cc_payments))

        if not has_data:
            continue

        total_expenses_dec = money_to_decimal(tx_row['exp_non_cc'] if tx_row else None)
        if cycle_mode:
            for payment in cc_payments:
                total_expenses_dec += get_payment_amount(
                    family, payment, pool_txs=_pool_for_payment(payment), cycle_start=cycle_start
                )
        else:
            total_expenses_dec += money_to_decimal(tx_row['exp_legacy_cc'] if tx_row else None)

        investment_dec = money_to_decimal(tx_row['inv_exp'] if tx_row else None)
        total_income_dec = money_to_decimal(tx_row['inc_total'] if tx_row else None)

        kids_row = kids_by_period.get(period_start)
        kids_realized = money_to_decimal(kids_row['kids_non_inv'] if kids_row else None)
        kids_realized_investments = money_to_decimal(kids_row['kids_inv'] if kids_row else None)

        total_expenses_dec += kids_realized + kids_realized_investments
        investment_dec += kids_realized_investments
        expenses_only_dec = total_expenses_dec - investment_dec

        commitment_pct = 0
        if total_income_dec > 0:
            commitment_pct = float(expenses_only_dec / total_income_dec * 100)

        if commitment_pct >= 98:
            bar_color = 'rgb(239, 68, 68)'
        elif commitment_pct >= 90:
            bar_color = 'rgb(249, 115, 22)'
        else:
            bar_color = 'rgb(134, 239, 172)'

        is_current = (period_start == current_period_start)

        savings = total_income_dec - total_expenses_dec
        savings_values.append(savings)

        # Convert Decimal to float only at final step for Chart.js compatibility
        periods_to_show.append({
            'label': period['label'],
            'value': float(total_expenses_dec.quantize(Decimal('0.01'))),
            'expenses_only': float(expenses_only_dec.quantize(Decimal('0.01'))),
            'investments': float(investment_dec.quantize(Decimal('0.01'))),
            'color': bar_color,
            'savings': float(savings.quantize(Decimal('0.01'))),
            'is_current': is_current
        })

        if len(periods_to_show) >= 12:
            break

    periods_to_show.reverse()
    savings_values.reverse()

    avg_savings = sum(savings_values) / len(savings_values) if savings_values else Decimal('0.00')

    trend = 'stable'
    if len(periods_to_show) >= 6:
        half_point = len(periods_to_show) // 2
        first_half_avg = sum(p['value'] for p in periods_to_show[:half_point]) / half_point
        second_half_avg = sum(p['value'] for p in periods_to_show[half_point:]) / (len(periods_to_show) - half_point)

        if second_half_avg > first_half_avg * 1.05:
            trend = 'up'
        elif second_half_avg < first_half_avg * 0.95:
            trend = 'down'

    result = {
        'labels': [p['label'] for p in periods_to_show],
        'values': [p['value'] for p in periods_to_show],
        'expenses_only': [p['expenses_only'] for p in periods_to_show],
        'investments': [p['investments'] for p in periods_to_show],
        'colors': [p['color'] for p in periods_to_show],
        'is_current': [p['is_current'] for p in periods_to_show],
        'avg_savings': float(avg_savings.quantize(Decimal('0.01'))),
        'trend': trend
    }
    if cache_key:
        cache.set(cache_key, result, METRICS_CACHE_TTL)
    return result


def get_year_to_date_metrics(family, current_period_end, current_member=None, currency=None, card_pool_cache=None, cycle_start=None):
    """
    Returns year-to-date metrics from January 1 to the current selected period.
    Returns realized values for: total savings, total investments, total income.

    For CHILD users: calculates only their personal metrics (their groups and manual income)
    For ADMIN/PARENT users: calculates family-wide metrics

    Multi-currency: ``currency`` restricts all aggregates to one silo.
    """
    from datetime import date
    from django.core.cache import cache

    from ..utils.currency_utils import flowgroup_currency_q
    from ..utils.metrics_cache import (
        METRICS_CACHE_TTL, get_family_cache_version, is_metrics_cache_enabled,
    )

    # Check if user is a Child
    is_child = current_member and current_member.role == 'CHILD'

    cache_key = None
    if is_metrics_cache_enabled():
        ver = get_family_cache_version(family.id)
        if ver is not None:
            scope = f'child:{current_member.id}' if is_child else 'family'
            cache_key = f'sm:ytd:{family.id}:v{ver}:{currency or "default"}:{current_period_end}:{scope}'
            cached = cache.get(cache_key)
            if cached is not None:
                return cached

    # Get the year from the current period
    current_year = current_period_end.year
    year_start = date(current_year, 1, 1)

    # Silo filters (None-safe: only applied when a currency is given)
    fcq_group = flowgroup_currency_q(family, currency) if currency else None
    fcq_trans = flowgroup_currency_q(family, currency, prefix='flow_group__') if currency else None

    if is_child:
        # CHILD: Calculate only personal metrics in 1 FlowGroup query + 1 Transaction query
        kids_qs = FlowGroup.objects.filter(
            family=family,
            period_start_date__range=(year_start, current_period_end),
            is_kids_group=True,
            realized=True,
            assigned_children=current_member,
        )
        if fcq_group:
            kids_qs = kids_qs.filter(fcq_group)
        kids_agg = kids_qs.aggregate(
            kids_income=Sum('budgeted_amount', filter=Q(is_investment=False)),
            kids_investment_income=Sum('budgeted_amount', filter=Q(is_investment=True)),
        )

        tx_qs = Transaction.objects.filter(
            flow_group__family=family,
            flow_group__period_start_date__range=(year_start, current_period_end),
            realized=True,
            member=current_member,
        )
        if fcq_trans:
            tx_qs = tx_qs.filter(fcq_trans)
        tx_agg = tx_qs.aggregate(
            manual_income=Sum(
                'amount',
                filter=Q(flow_group__group_type=FLOW_TYPE_INCOME, is_child_manual_income=True),
            ),
            total_expenses=Sum(
                'amount',
                filter=Q(
                    flow_group__group_type__in=FLOW_TYPE_EXPENSE,
                    flow_group__is_investment=False,
                    is_child_expense=True,
                ),
            ),
            total_investments=Sum(
                'amount',
                filter=Q(
                    flow_group__group_type__in=FLOW_TYPE_EXPENSE,
                    flow_group__is_investment=True,
                ),
            ),
        )

        total_income_dec = (
            money_to_decimal(kids_agg['kids_income'])
            + money_to_decimal(tx_agg['manual_income'])
        )
        total_expenses_dec = money_to_decimal(tx_agg['total_expenses'])
        total_investments_dec = (
            money_to_decimal(tx_agg['total_investments'])
            + money_to_decimal(kids_agg['kids_investment_income'])
        )
    else:
        # ADMIN/PARENT: Calculate family-wide metrics in 1 Transaction query + 1 FlowGroup query + CC payments
        from ..models import CreditCardBillPayment
        from ..utils.credit_card_utils import (
            _get_cycle_pool_transactions, get_card_cycle_start, get_payment_amount,
        )

        if cycle_start is None:
            cycle_start = get_card_cycle_start(family)

        tx_qs = Transaction.objects.filter(
            flow_group__family=family,
            flow_group__period_start_date__range=(year_start, current_period_end),
            realized=True,
        )
        if fcq_trans:
            tx_qs = tx_qs.filter(fcq_trans)

        tx_aggs = {
            'total_income': Sum(
                'amount',
                filter=Q(flow_group__group_type=FLOW_TYPE_INCOME, is_child_manual_income=False),
            ),
            'total_expenses': Sum(
                'amount',
                filter=Q(
                    flow_group__group_type__in=FLOW_TYPE_EXPENSE,
                    flow_group__is_investment=False,
                    flow_group__is_credit_card=False,
                ),
            ),
            'total_investments': Sum(
                'amount',
                filter=Q(
                    flow_group__group_type__in=FLOW_TYPE_EXPENSE,
                    flow_group__is_investment=True,
                ),
            ),
        }
        if cycle_start is not None:
            tx_aggs['legacy_cc'] = Sum(
                'amount',
                filter=Q(
                    flow_group__group_type__in=FLOW_TYPE_EXPENSE,
                    flow_group__is_investment=False,
                    flow_group__is_credit_card=True,
                    flow_group__closed=True,
                    flow_group__period_start_date__lt=cycle_start,
                ),
            )
        tx_result = tx_qs.aggregate(**tx_aggs)

        total_income_dec = money_to_decimal(tx_result['total_income'])
        total_expenses_dec = money_to_decimal(tx_result['total_expenses'])
        if cycle_start is not None:
            total_expenses_dec += money_to_decimal(tx_result['legacy_cc'])

        cc_payments_q = CreditCardBillPayment.objects.filter(
            family=family,
            paid_in_period__range=(year_start, current_period_end),
        )
        if cycle_start is not None:
            cc_payments_q = cc_payments_q.filter(paid_in_period__gte=cycle_start)
        if fcq_group:
            cc_payments_q = cc_payments_q.filter(fcq_group)
        pool_cache = card_pool_cache if card_pool_cache is not None else {}
        for payment in cc_payments_q:
            key = (payment.card_name, payment.currency)
            if key not in pool_cache:
                card_obj = FlowGroup.objects.filter(
                    family=family,
                    name=payment.card_name,
                    currency=payment.currency,
                    is_credit_card=True,
                    linked_card__isnull=True,
                ).first()
                pool_cache[key] = (
                    _get_cycle_pool_transactions(card_obj, cycle_start=cycle_start)
                    if card_obj is not None else []
                )
            total_expenses_dec += get_payment_amount(
                family, payment, pool_txs=pool_cache[key], cycle_start=cycle_start
            )

        kids_qs = FlowGroup.objects.filter(
            family=family,
            period_start_date__range=(year_start, current_period_end),
            is_kids_group=True,
            realized=True,
        )
        if fcq_group:
            kids_qs = kids_qs.filter(fcq_group)
        kids_result = kids_qs.aggregate(
            kids_realized=Sum('budgeted_amount', filter=Q(is_investment=False)),
            kids_investment_realized=Sum('budgeted_amount', filter=Q(is_investment=True)),
        )

        total_expenses_dec += money_to_decimal(kids_result['kids_realized'])
        total_investments_dec = (
            money_to_decimal(tx_result['total_investments'])
            + money_to_decimal(kids_result['kids_investment_realized'])
        )

    # Total Savings = Income - Expenses (investments are considered savings, not expenses)
    total_savings = total_income_dec - total_expenses_dec

    result = {
        'ytd_savings': str(total_savings.quantize(Decimal('0.01'))),
        'ytd_investments': str(total_investments_dec.quantize(Decimal('0.01'))),
        'ytd_income': str(total_income_dec.quantize(Decimal('0.01'))),
    }
    if cache_key:
        cache.set(cache_key, result, METRICS_CACHE_TTL)
    return result


def get_balance_summary(
    family, current_member, family_members, start_date, end_date,
    currency=None, precomputed_expense_groups=None, member_role_for_period=None,
    card_pool_cache=None, cycle_start=None, copies_map=None, payments_map=None,
):
    """
    Calculate balance summary (income, expense, result) for a given period.
    This function centralizes the logic used in the dashboard.

    Multi-currency: when ``currency`` is given, every query is restricted to
    that currency silo so totals never mix currencies.

    precomputed_expense_groups: optional tuple (accessible_list, display_only_list)
    where each FlowGroup has ``_raw_total_estimated`` populated, avoiding a
    duplicate FlowGroup listing and SUM annotation when called from dashboard_view.

    Returns a dictionary containing:
    - 'summary_totals': Dict with final calculated totals.
    - 'recent_income_transactions': QuerySet/list of income transactions for the period.
    - 'income_flow_group_id': ID of the default income group.
    - 'kids_income_entries': For CHILD view, list of their income from kids groups.
    - 'children_manual_income': For PARENT/ADMIN view, dict of manual income per child.
    - 'budgeted_expense': Total budgeted expense for the period.
    - 'realized_expense': Total realized expense for the period.
    """
    from decimal import Decimal, ROUND_DOWN
    from django.db.models import Sum, Q
    from ..models import FlowGroup, Transaction, FLOW_TYPE_INCOME, FLOW_TYPE_EXPENSE
    from ..utils import get_member_role_for_period
    from ..utils.credit_card_utils import _UNSET, get_card_expense_totals, uses_cycle_model

    if member_role_for_period is None:
        member_role_for_period = get_member_role_for_period(current_member, start_date)
    cycle_mode = uses_cycle_model(family, start_date, cycle_start=cycle_start)
    paid_cards_total = Decimal('0.00')
    expected_cards_total = Decimal('0.00')
    if cycle_mode and member_role_for_period != 'CHILD':
        paid_cards_total, expected_cards_total = get_card_expense_totals(
            family, start_date, currency=currency, period_end_date=end_date,
            pool_cache=card_pool_cache,
            cycle_start=cycle_start if cycle_start is not None else _UNSET,
            copies_map=copies_map,
            payments_map=payments_map,
        )

    members_by_user_id = {m.user_id: m for m in family_members}

    if precomputed_expense_groups is not None:
        accessible_expense_groups_annotated, display_only_expense_groups_annotated = precomputed_expense_groups
        accessible_expense_groups = accessible_expense_groups_annotated
        display_only_expense_groups = display_only_expense_groups_annotated
    else:
        # Get expense groups and calculate budgeted_expense
        accessible_expense_groups, display_only_expense_groups = get_visible_flow_groups_for_dashboard(
            family, current_member, start_date, group_type_filter=FLOW_TYPE_EXPENSE, currency=currency
        )

        # Sum ALL transactions for FlowGroups, regardless of transaction date
        # The FlowGroup's period_start_date determines which period the transaction belongs to
        accessible_expense_groups_annotated = list(
            accessible_expense_groups.annotate(total_estimated=Sum('transactions__amount'))
        )
        display_only_expense_groups_annotated = list(
            display_only_expense_groups.annotate(total_estimated=Sum('transactions__amount'))
        )
        accessible_expense_groups = accessible_expense_groups_annotated
        display_only_expense_groups = display_only_expense_groups_annotated

    budgeted_expense = Decimal('0.00')

    for group in accessible_expense_groups_annotated:
        if cycle_mode and group.is_credit_card and member_role_for_period != 'CHILD':
            continue
        raw_total = getattr(group, '_raw_total_estimated', group.total_estimated)
        total_estimated = money_to_decimal(raw_total) or Decimal('0.00')
        budgeted_amt = money_to_decimal(group.budgeted_amount)
        effective_budget = total_estimated if total_estimated > budgeted_amt else budgeted_amt

        is_child_own_group = False
        if group.owner_id:
            owner_member = members_by_user_id.get(group.owner_id)
            if owner_member and owner_member.role == 'CHILD':
                is_child_own_group = True

        if member_role_for_period == 'CHILD':
            budgeted_expense += effective_budget
        elif not is_child_own_group:
            budgeted_expense += effective_budget

    for group in display_only_expense_groups_annotated:
        if cycle_mode and group.is_credit_card and member_role_for_period != 'CHILD':
            continue
        raw_total = getattr(group, '_raw_total_estimated', group.total_estimated)
        total_estimated = money_to_decimal(raw_total) or Decimal('0.00')
        budgeted_amt = money_to_decimal(group.budgeted_amount)
        effective_budget = total_estimated if total_estimated > budgeted_amt else budgeted_amt

        if member_role_for_period != 'CHILD':
            budgeted_expense += effective_budget

    if cycle_mode and member_role_for_period != 'CHILD':
        budgeted_expense += expected_cards_total

    # Initialize return values
    recent_income_transactions = []
    income_flow_group_id = None
    kids_income_entries = []
    children_manual_income = {}
    budgeted_income = Decimal('0.00')
    realized_income = Decimal('0.00')
    realized_expense = Decimal('0.00')
    realized_investment = Decimal('0.00')

    # Calculate income and realized expenses
    if member_role_for_period == 'CHILD':
        kids_groups = FlowGroup.objects.filter(
            family=family, period_start_date=start_date,
            is_kids_group=True, assigned_children=current_member
        )
        if currency:
            from ..utils.currency_utils import flowgroup_currency_q
            kids_groups = kids_groups.filter(flowgroup_currency_q(family, currency))
        for kids_group in kids_groups:
            budg_amt = money_to_decimal(kids_group.budgeted_amount)
            kids_income_entries.append({
                'id': f'kids_{kids_group.id}', 'description': kids_group.name,
                'amount': budg_amt.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
                'date': start_date, 'realized': kids_group.realized, 'is_kids_income': True,
                'kids_group_id': kids_group.id, 'member': current_member,
            })
            budgeted_income += budg_amt
            if kids_group.realized:
                realized_income += budg_amt

        income_group = get_default_income_flow_group(family, current_member.user, start_date, currency=currency)
        manual_income_transactions = Transaction.objects.filter(
            flow_group=income_group,
            member=current_member, is_child_manual_income=True
        ).select_related('member__user').order_by('-date', 'order')

        for trans in manual_income_transactions:
            amt = money_to_decimal(trans.amount)
            budgeted_income += amt
            if trans.realized:
                realized_income += amt
        
        recent_income_transactions = list(manual_income_transactions)
        income_flow_group_id = income_group.id

        realized_exp_q = Transaction.objects.filter(
            flow_group__in=accessible_expense_groups,
            realized=True, is_child_expense=True
        ).filter(
            Q(flow_group__is_credit_card=False) | Q(flow_group__is_credit_card=True, flow_group__closed=True)
        ).aggregate(
            # Issue #44 (comment 230): ignore the Investments screen internal
            # allocation entries (negative expenses in the pass-through group)
            total=Sum('amount', filter=~(Q(flow_group__is_investment=True) & Q(amount__lt=0))),
            total_investment=Sum('amount', filter=Q(flow_group__is_investment=True) & Q(amount__gte=0))
        )
        realized_expense = realized_exp_q['total'] or Decimal('0.00')
        realized_expense = money_to_decimal(realized_expense)
        realized_investment = realized_exp_q['total_investment'] or Decimal('0.00')
        realized_investment = money_to_decimal(realized_investment)

    else: # PARENT/ADMIN
        income_group = get_default_income_flow_group(family, current_member.user, start_date, currency=currency)
        recent_income_transactions = list(
            Transaction.objects.filter(
                flow_group=income_group, is_child_manual_income=False
            ).select_related('member__user').order_by('-date', 'order')
        )
        income_flow_group_id = income_group.id

        for trans in recent_income_transactions:
            amt = money_to_decimal(trans.amount)
            budgeted_income += amt
            if trans.realized:
                realized_income += amt

        kids_realized_sum = FlowGroup.objects.filter(
            family=family, period_start_date=start_date, is_kids_group=True, realized=True
        )
        if currency:
            from ..utils.currency_utils import flowgroup_currency_q as _fcq
            kids_realized_sum = kids_realized_sum.filter(_fcq(family, currency))
        kids_realized_sum = kids_realized_sum.aggregate(total=Sum('budgeted_amount'))['total'] or Decimal('0.00')
        kids_groups_realized_budget = money_to_decimal(kids_realized_sum)

        # Load all child manual income rows in 1 query and group in Python
        children_by_id = {m.id: m for m in family_members if m.role == 'CHILD'}
        if children_by_id:
            child_tx_rows = Transaction.objects.filter(
                flow_group=income_group,
                member_id__in=children_by_id.keys(),
                is_child_manual_income=True,
            ).values('member_id', 'description', 'amount', 'date', 'realized')
            for row in child_tx_rows:
                cid = row['member_id']
                amt = money_to_decimal(row['amount'])
                entry = children_manual_income.setdefault(cid, {
                    'member': children_by_id[cid],
                    'total': Decimal('0.00'),
                    'realized_total': Decimal('0.00'),
                    'transactions': [],
                })
                entry['total'] += amt
                if row['realized']:
                    entry['realized_total'] += amt
                entry['transactions'].append({
                    'description': row['description'],
                    'amount': amt,
                    'date': row['date'],
                    'realized': row['realized'],
                })

        # Calculate realized expense from both accessible and display-only groups
        # Users should see realized expenses from all groups, even those they cannot edit
        all_expense_groups = list(accessible_expense_groups) + list(display_only_expense_groups)

        realized_exp_q = Transaction.objects.filter(
            flow_group__in=all_expense_groups,
            realized=True, is_child_expense=False
        )
        if cycle_mode:
            realized_exp_q = realized_exp_q.filter(flow_group__is_credit_card=False)
        else:
            realized_exp_q = realized_exp_q.filter(
                Q(flow_group__is_credit_card=False) | Q(flow_group__is_credit_card=True, flow_group__closed=True)
            )
        realized_exp_calc = realized_exp_q.aggregate(
            # Issue #44 (comment 230): ignore the Investments screen internal
            # allocation entries (negative expenses in the pass-through group)
            total=Sum('amount', filter=~(Q(flow_group__is_investment=True) & Q(amount__lt=0))),
            total_investment=Sum('amount', filter=Q(flow_group__is_investment=True) & Q(amount__gte=0))
        )
        realized_expense = realized_exp_calc['total'] or Decimal('0.00')
        realized_expense = money_to_decimal(realized_expense)
        realized_expense += kids_groups_realized_budget
        if cycle_mode:
            realized_expense += paid_cards_total
        realized_investment = realized_exp_calc['total_investment'] or Decimal('0.00')
        realized_investment = money_to_decimal(realized_investment)
    
    # Income commitment: expenses (excluding investments) / income
    expenses_for_commitment = realized_expense - realized_investment
    if realized_income > 0:
        income_commitment = (expenses_for_commitment / realized_income * 100).quantize(Decimal('0.1'), rounding=ROUND_DOWN)
    else:
        income_commitment = Decimal('0.0')

    summary_totals = {
        'total_budgeted_income': budgeted_income.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
        'total_realized_income': realized_income.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
        'total_budgeted_expense': budgeted_expense.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
        'total_realized_expense': realized_expense.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
        'total_realized_investment': realized_investment.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
        'income_commitment': income_commitment,
        'estimated_result': (budgeted_income - budgeted_expense).quantize(Decimal('0.01'), rounding=ROUND_DOWN),
        'realized_result': (realized_income - realized_expense).quantize(Decimal('0.01'), rounding=ROUND_DOWN),
    }

    return {
        'summary_totals': summary_totals,
        'recent_income_transactions': recent_income_transactions,
        'income_flow_group_id': income_flow_group_id,
        'kids_income_entries': kids_income_entries,
        'children_manual_income': children_manual_income,
        'budgeted_expense': budgeted_expense,
        'realized_expense': realized_expense,
    }