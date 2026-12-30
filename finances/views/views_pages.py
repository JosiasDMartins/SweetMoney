import json
from datetime import timedelta
from decimal import Decimal, ROUND_DOWN
from django.shortcuts import render, get_object_or_404, redirect
from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Sum, Q
from django.db import transaction as db_transaction
from django.contrib.auth import get_user_model
from django.contrib import messages
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from moneyed import Money
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.contrib.auth.password_validation import validate_password

# Relative imports from the app (.. moves up one level, from /views/ to /finances/)
from ..models import (
    CreditCardBillPayment, FamilyMember, FlowGroup, Transaction, Investment, BankBalance,
    ShopList, ShopListItem,
    FLOW_TYPE_INCOME, FLOW_TYPE_EXPENSE, EXPENSE_MAIN, EXPENSE_SECONDARY
)
from ..utils import (
    get_current_period_dates, 
    get_available_periods,
    check_period_change_impact, 
    close_current_period,
    ensure_period_exists,
    get_period_currency,
    get_member_role_for_period
)
from ..utils.credit_card_utils import get_group_next_bill_total
from ..forms import (
    FamilyConfigurationForm, FlowGroupForm, InvestmentForm,
    ShopListForm, NewUserAndMemberForm
)

# Importing local utilities (same package /views/)
from .views_utils import (
    get_family_context,
    get_default_income_flow_group,
    get_visible_flow_groups_for_dashboard,
    get_visible_shop_lists,
    can_access_flow_group,
    can_access_shop_list,
    get_base_template_context,
    get_default_date_for_period,
    get_periods_history,
    get_year_to_date_metrics,
    get_currency_symbol,
    get_available_investment_balance,
    get_balance_summary,
    money_to_decimal,
    VERSION,
)


def build_credit_cards_context(
    family, start_date, member_role, currency=None,
    pool_cache=None, cycle_start=None,
    copies_map=None, payments_map=None, next_period_start=None,
):
    """Builds the Credit Cards box data for the dashboard (cards + bill totals)."""
    from django.core.cache import cache
    from ..models import FlowGroup
    from ..utils.credit_card_utils import (
        _card_currency_code, _get_cycle_pool_transactions,
        build_card_cycle_context, get_card_bill_total, get_card_cycle_start,
        get_card_next_bill_total, get_next_period_start_for_card,
        is_card_bill_overdue,
    )
    from ..utils.metrics_cache import (
        METRICS_CACHE_TTL,
        get_family_cache_version,
        is_metrics_cache_enabled,
    )

    if cycle_start is None:
        cycle_start = get_card_cycle_start(family)
    card_mode = 'cycle' if (cycle_start is None or start_date >= cycle_start) else 'legacy'
    if card_mode != 'cycle':
        return {
            'cards': [],
            'can_manage': False,
            'card_mode': 'legacy',
        }

    cache_key = None
    if is_metrics_cache_enabled():
        ver = get_family_cache_version(family.id)
        if ver is not None:
            today_iso = timezone.localdate().isoformat()
            cache_key = (
                f'sm:cc_ctx:{family.id}:v{ver}:{start_date.isoformat()}:'
                f'{member_role}:{currency or ""}:{today_iso}'
            )
            try:
                cached = cache.get(cache_key)
                if cached is not None:
                    return cached
            except Exception:
                pass

    cards_qs = FlowGroup.objects.filter(
        family=family,
        period_start_date=start_date,
        is_credit_card=True,
        linked_card__isnull=True
    ).select_related('linked_card', 'family', 'family__configuration').annotate(
        linked_count=Count('linked_groups')
    ).order_by('order', 'name')

    if currency:
        from ..utils.currency_utils import flowgroup_currency_q
        cards_qs = cards_qs.filter(flowgroup_currency_q(family, currency))

    cards_list = list(cards_qs)
    can_manage = member_role in ['ADMIN', 'PARENT']
    cards_data = []
    amazon_pending_map = {}
    if cards_list:
        # Count pending Amazon queue items per card identity in one query (v1.9.0)
        from ..models import AmazonSyncItem
        queue_statuses = ('PENDING_LAST_CLOSED', 'CONFLICT_DUPLICATE', 'CONFLICT_CURRENCY', 'CONFLICT_REFUND')
        for row in (
            AmazonSyncItem.objects.filter(family=family, status__in=queue_statuses)
            .values('target_card_name', 'target_card_currency')
            .annotate(cnt=Count('id'))
        ):
            amazon_pending_map[(row['target_card_name'], row['target_card_currency'])] = row['cnt']

        if next_period_start is None:
            next_period_start = get_next_period_start_for_card(family, start_date)

    shared_pool_cache = pool_cache if pool_cache is not None else {}

    for card in cards_list:
        card_key = (card.name, _card_currency_code(card))
        if card_key not in shared_pool_cache:
            shared_pool_cache[card_key] = _get_cycle_pool_transactions(
                card, cycle_start=cycle_start, copies_map=copies_map
            )
        pool_txs = shared_pool_cache[card_key]
        bill_total = get_card_bill_total(
            card, start_date, pool_txs=pool_txs, cycle_start=cycle_start
        )
        card_entry = {
            'id': card.id,
            'name': card.name,
            'due_day': card.due_day,
            'card_last4': getattr(card, 'card_last4', '') or '',
            'card_brand': getattr(card, 'card_brand', '') or '',
            'card_brand_label': card.get_card_brand_display() if getattr(card, 'card_brand', '') else '',
            'amazon_pending_count': amazon_pending_map.get((card.name, card.currency), 0),
            'is_shared': card.is_shared,
            'closed': card.closed,
            'order': card.order,
            'bill_total': bill_total,
            'next_bill_total': get_card_next_bill_total(
                card, start_date, pool_txs=pool_txs, cycle_start=cycle_start,
                copies_map=copies_map, next_period_start=next_period_start,
            ),
            'bill_overdue': is_card_bill_overdue(card, start_date),
            'over_budget': False,
            'budgeted_amount': Decimal('0.00'),
            'linked_count': card.linked_count,
            'can_access': can_manage or card.is_shared,
        }
        card_entry.update(
            build_card_cycle_context(
                card, family, start_date, pool_txs=pool_txs, cycle_start=cycle_start,
                copies_map=copies_map, payments_map=payments_map,
            )
        )
        cards_data.append(card_entry)

    result = {
        'cards': [c for c in cards_data if c['can_access']] if not can_manage else cards_data,
        'can_manage': can_manage,
        'card_mode': card_mode,
    }
    if cache_key is not None:
        try:
            cache.set(cache_key, result, METRICS_CACHE_TTL)
        except Exception:
            pass
    return result


@login_required
def dashboard_view(request):
    family, current_member, family_members = get_family_context(request.user, request=request)
    if not family:
        # If there's no family, it could be a newly logged-in user after a restore
        # or an error. Redirecting to setup can be dangerous if a family already exists
        # Login should fail, but if it gets here...
        # Improvement: perhaps redirect to an "error" or "join" page
        return render(request, 'finances/setup.html') 

    query_period = request.GET.get('period')
    available_periods = get_available_periods(family)
    start_date, end_date, current_period_label = get_current_period_dates(
        family, query_period, periods_list=available_periods
    )

    from ..utils.currency_utils import ensure_period_exists_cached, resolve_view_currency
    active_currency = resolve_view_currency(request, family, query_period)
    request._resolved_view_currency = ((query_period, family.id), active_currency)
    config = getattr(family, 'configuration', None)
    if config:
        ensure_period_exists_cached(family, start_date, end_date, config.period_type)
        if not any(p['start_date'] == start_date for p in available_periods):
            available_periods = get_available_periods(family)

    # Ensure recurring FlowGroups and fixed transactions are created for this period
    from ..recurring_utils import ensure_recurring_data_for_period
    ensure_recurring_data_for_period(family, start_date)

    member_role_for_period = get_member_role_for_period(current_member, start_date)
    from ..utils.credit_card_utils import get_card_mode
    card_mode = get_card_mode(family, start_date)

    accessible_expense_groups, display_only_expense_groups = get_visible_flow_groups_for_dashboard(
        family,
        current_member,
        start_date,
        group_type_filter=FLOW_TYPE_EXPENSE,
        exclude_cards=(card_mode == 'cycle'),
        currency=active_currency
    )
    
    # Annotate accessible groups
    # For credit card groups: only count realized if closed=True
    # IMPORTANT: Sum ALL transactions regardless of date - they belong to FlowGroup's period via flow_group relationship
    accessible_expense_groups = accessible_expense_groups.select_related('linked_card', 'owner').annotate(
        total_estimated=Sum(
            'transactions__amount'
        ),
        total_spent=Sum(
            'transactions__amount',
            filter=Q(
                transactions__realized=True
            ) & (
                Q(is_credit_card=False) | Q(is_credit_card=True, closed=True)
            )
        ),
        # For open credit card groups: show realized amount separately (not in balance)
        credit_card_pending=Sum(
            'transactions__amount',
            filter=Q(
                transactions__realized=True,
                is_credit_card=True,
                closed=False
            )
        )
    ).order_by('order', 'name')

    # Annotate display-only groups
    # IMPORTANT: Sum ALL transactions regardless of date - they belong to FlowGroup's period via flow_group relationship
    display_only_expense_groups = display_only_expense_groups.select_related('linked_card', 'owner').annotate(
        total_estimated=Sum(
            'transactions__amount'
        ),
        total_spent=Sum(
            'transactions__amount',
            filter=Q(
                transactions__realized=True
            ) & (
                Q(is_credit_card=False) | Q(is_credit_card=True, closed=True)
            )
        ),
        # For open credit card groups: show realized amount separately (not in balance)
        credit_card_pending=Sum(
            'transactions__amount',
            filter=Q(
                transactions__realized=True,
                is_credit_card=True,
                closed=False
            )
        )
    ).order_by('order', 'name')
    
    members_by_user_id = {m.user_id: m for m in family_members}
    accessible_expense_list = list(accessible_expense_groups)
    display_only_expense_list = list(display_only_expense_groups)

    # Process accessible groups
    for group in accessible_expense_list:
        group._raw_total_estimated = group.total_estimated
        group.total_estimated = money_to_decimal(group.total_estimated)
        group.total_spent = money_to_decimal(group.total_spent)
        group.credit_card_pending = money_to_decimal(group.credit_card_pending)

        group.total_estimated = group.total_estimated.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
        group.total_spent = group.total_spent.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
        group.credit_card_pending = group.credit_card_pending.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
        group.is_accessible = True

        # Cycle isolation: no cross-cycle next-bill projection
        group.credit_card_next = None

        # Card link indicator for groups attached to a credit card
        group.linked_card_name = group.linked_card.name if group.linked_card_id else None

        if group.is_kids_group and member_role_for_period in ['ADMIN', 'PARENT']:
            # Reuse the already-annotated total_estimated instead of running a query per kids group
            group.child_expenses = money_to_decimal(group._raw_total_estimated)

            group.is_child_group = False
            if group.owner_id:
                owner_member = members_by_user_id.get(group.owner_id)
                if owner_member and owner_member.role == 'CHILD':
                    group.is_child_group = True

        budgeted_amt = money_to_decimal(group.budgeted_amount)

        group.budget_warning = group.total_estimated > budgeted_amt
        group.total_estimated = group.total_estimated if group.total_estimated > budgeted_amt else budgeted_amt

    # Process display-only groups (only for ADMIN/PARENT, not for CHILD)
    for group in display_only_expense_list:
        group._raw_total_estimated = group.total_estimated
        group.total_estimated = money_to_decimal(group.total_estimated)
        group.total_spent = money_to_decimal(group.total_spent)
        group.credit_card_pending = money_to_decimal(group.credit_card_pending)

        group.total_estimated = group.total_estimated.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
        group.total_spent = group.total_spent.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
        group.credit_card_pending = group.credit_card_pending.quantize(Decimal('0.01'), rounding=ROUND_DOWN)
        group.is_accessible = False

        # Cycle isolation: no cross-cycle next-bill projection
        group.credit_card_next = None

        # Card link indicator for groups attached to a credit card
        group.linked_card_name = group.linked_card.name if group.linked_card_id else None

        budgeted_amt = money_to_decimal(group.budgeted_amount)

        group.budget_warning = group.total_estimated > budgeted_amt
        group.total_estimated = group.total_estimated if group.total_estimated > budgeted_amt else budgeted_amt

    expense_groups = accessible_expense_list + display_only_expense_list

    # Share a single cycle_start, preloaded card copies/payments, and credit card pool cache
    # across every dashboard calculation (eliminates redundant historical scans per page load).
    from django.core.cache import cache as _django_cache
    from ..utils.credit_card_utils import (
        get_card_cycle_start,
        get_card_expense_totals_cache_key,
        preload_family_card_data,
    )
    from ..utils.metrics_cache import get_family_cache_version, is_metrics_cache_enabled
    from datetime import timedelta as _td
    cycle_start = get_card_cycle_start(family)
    card_pool_cache = {}

    need_card_preload = True
    if is_metrics_cache_enabled():
        _ver = get_family_cache_version(family.id)
        if _ver is not None:
            _exp_key = get_card_expense_totals_cache_key(
                family.id, _ver, start_date, end_date, active_currency
            )
            _ctx_key = (
                f'sm:cc_ctx:{family.id}:v{_ver}:{start_date.isoformat()}:'
                f'{member_role_for_period}:{active_currency or ""}:{timezone.localdate().isoformat()}'
            )
            try:
                if _django_cache.get(_exp_key) is not None and _django_cache.get(_ctx_key) is not None:
                    need_card_preload = False
            except Exception:
                pass

    if need_card_preload:
        copies_map, payments_map = preload_family_card_data(
            family, currency=active_currency, cycle_start=cycle_start
        )
    else:
        copies_map, payments_map = None, None

    # Always reuse already-fetched expense groups: in Cycle Mode, get_balance_summary
    # ignores is_credit_card groups anyway and adds expected/paid card totals separately.
    precomputed = (accessible_expense_list, display_only_expense_list)
    balance_data = get_balance_summary(
        family, current_member, family_members, start_date, end_date,
        currency=active_currency,
        precomputed_expense_groups=precomputed,
        member_role_for_period=member_role_for_period,
        card_pool_cache=card_pool_cache,
        cycle_start=cycle_start,
        copies_map=copies_map,
        payments_map=payments_map,
    )

    summary_totals = balance_data['summary_totals']
    recent_income_transactions = balance_data['recent_income_transactions']
    income_flow_group_id = balance_data['income_flow_group_id']
    context_kids_income = balance_data['kids_income_entries']
    children_manual_income = balance_data['children_manual_income']
    
    default_date = get_default_date_for_period(start_date, end_date)
    
    child_can_create_groups = False
    if member_role_for_period == 'CHILD':
        child_manual_sum_q = Transaction.objects.filter(
            flow_group__group_type=FLOW_TYPE_INCOME,
            flow_group__period_start_date=start_date,
            member=current_member,
            is_child_manual_income=True
        )
        from ..utils.currency_utils import flowgroup_currency_q
        child_manual_sum_q = child_manual_sum_q.filter(flowgroup_currency_q(family, active_currency, prefix='flow_group__'))
        child_manual_sum = child_manual_sum_q.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        
        child_manual_income_total = money_to_decimal(child_manual_sum)
        child_can_create_groups = child_manual_income_total > Decimal('0.00')

    # Trend chart should always be based on actual current period (today), not selected period
    actual_current_start, _, _ = get_current_period_dates(family, None, periods_list=available_periods)
    next_period_start, _, _ = get_current_period_dates(
        family, (end_date + _td(days=1)).isoformat(), periods_list=available_periods
    )
    if member_role_for_period == 'CHILD':
        # Never expose family-wide historical income/expenses/savings to CHILD users
        periods_history = {
            'labels': [],
            'values': [],
            'expenses_only': [],
            'investments': [],
            'colors': [],
            'is_current': [],
            'avg_savings': 0.0,
            'trend': 'stable',
        }
    else:
        periods_history = get_periods_history(
            family, actual_current_start, currency=active_currency,
            available_periods=available_periods,
            card_pool_cache=card_pool_cache, cycle_start=cycle_start,
        )
    ytd_metrics = get_year_to_date_metrics(
        family, end_date, current_member, currency=active_currency,
        card_pool_cache=card_pool_cache, cycle_start=cycle_start,
    )

    # Credit Cards box (v1.7.2): cards + current bill totals
    credit_cards_data = build_credit_cards_context(
        family, start_date, member_role_for_period, currency=active_currency,
        pool_cache=card_pool_cache, cycle_start=cycle_start,
        copies_map=copies_map, payments_map=payments_map,
        next_period_start=next_period_start,
    )

    # Server-render highest expense for instant initial Dashboard paint (no $ 0.00 flash)
    highest_expense_amount = max(
        (g.total_spent for g in expense_groups),
        default=Decimal('0.00')
    )

    context = {
        'start_date': start_date,
        'end_date': end_date,
        'current_period_label': current_period_label,
        'expense_groups': expense_groups,
        'recent_income_transactions': recent_income_transactions,
        'income_flow_group_id': income_flow_group_id,
        'family_members': family_members,
        'current_member': current_member,
        'member_role_for_period': member_role_for_period,
        'today_date': default_date.strftime('%Y-%m-%d'),
        'summary_totals': summary_totals,
        'highest_expense_amount': highest_expense_amount,
        'child_can_create_groups': child_can_create_groups,
        'kids_income_entries': context_kids_income if member_role_for_period == 'CHILD' else [],
        'children_manual_income': children_manual_income if member_role_for_period in ['ADMIN', 'PARENT'] else {},
        'periods_history_json': json.dumps(periods_history),
        'ytd_metrics': ytd_metrics,
        'credit_cards': credit_cards_data['cards'],
        'can_manage_credit_cards': credit_cards_data['can_manage'],
        'card_mode': card_mode,
    }
        
    context['currency_symbol'] = get_currency_symbol(active_currency)
    context['active_currency'] = active_currency
    context.update(get_base_template_context(family, query_period, start_date, available_periods=available_periods))
    
    return render(request, 'finances/dashboard.html', context)


@login_required
def configuration_view(request):
    """View for family settings."""
    family, current_member, family_members = get_family_context(request.user, request=request)

    try:
        member = FamilyMember.objects.select_related('family', 'family__configuration').get(user=request.user)
    except FamilyMember.DoesNotExist:
        messages.error(request, _("You are not associated with any family."))
        return redirect('dashboard')

    # Block Child users from accessing settings
    if member.role == 'CHILD':
        messages.error(request, _("Child users cannot access system settings."))
        return redirect('dashboard')

    if member.role not in ['ADMIN', 'PARENT']:
        messages.error(request, _("Only Admins and Parents can access configuration."))
        return redirect('dashboard')
    
    family = member.family
    config = family.configuration

    old_config = {
        'period_type': config.period_type,
        'starting_day': config.starting_day,
        'base_date': config.base_date,
        'base_currency': config.base_currency
    }
    
    selected_period = request.GET.get('period')
    start_date, end_date, period_label = get_current_period_dates(family, selected_period)
    available_periods = get_available_periods(family)
    current_period_label = period_label
    
    config_obj = getattr(family, 'configuration', None)
    if config_obj:
        from ..utils.currency_utils import ensure_period_exists_cached
        ensure_period_exists_cached(family, start_date, end_date, config_obj.period_type)
    
    current_start, _unused1, _unused2 = get_current_period_dates(family, None)
    is_current_period = (start_date == current_start)
    
    if request.method == 'POST':
        # Debug logging
        import logging
        from django.conf import settings
        logger = logging.getLogger(__name__)
        debug_enabled = getattr(settings, 'DEBUG', False)
        

        if debug_enabled:
            print(f"[DEBUG PERIOD] [configuration_view] POST request received")
            print(f"[DEBUG PERIOD]  User: {request.user.username}")
            print(f"[DEBUG PERIOD]  Member role: {member.role}")
            print(f"[DEBUG PERIOD]  Is AJAX: {request.headers.get('x-requested-with') == 'XMLHttpRequest'}")

        form = FamilyConfigurationForm(request.POST, instance=config)
        form_valid = form.is_valid()
        if debug_enabled:
            print(f"[DEBUG PERIOD] [configuration_view] Form is_valid: {form_valid}")
            if not form_valid:
                print(f"[DEBUG PERIOD] [configuration_view] Form errors: {form.errors}")

        if form_valid:
            new_config = form.cleaned_data

            # Only admin can change period configuration (restore BOTH cleaned_data and form.instance)
            if member.role != 'ADMIN':
                new_config['period_type'] = old_config['period_type']
                new_config['starting_day'] = old_config['starting_day']
                new_config['base_date'] = old_config['base_date']
                form.instance.period_type = old_config['period_type']
                form.instance.starting_day = old_config['starting_day']
                form.instance.base_date = old_config['base_date']

            config_changed = (
                old_config['period_type'] != new_config['period_type'] or
                old_config['starting_day'] != new_config['starting_day'] or
                old_config['base_date'] != new_config['base_date']
            )
            currency_changed = old_config['base_currency'] != new_config['base_currency']

            # Check if bank_reconciliation_tolerance changed
            tolerance_changed = config.bank_reconciliation_tolerance != new_config.get('bank_reconciliation_tolerance')

            # Flag to track if we manually saved the config (to avoid double save)
            config_manually_saved = False
            impact = None

            # Check if this is a confirmed period change (from modal)
            period_change_confirmed = request.POST.get('confirm_period_change') == 'true'

            if debug_enabled:
                print(f"[DEBUG PERIOD] [configuration_view] Form valid, checking changes:")
                print(f"[DEBUG PERIOD]   old_config period_type: {old_config['period_type']}")
                print(f"[DEBUG PERIOD]   new_config period_type: {new_config['period_type']}")
                print(f"[DEBUG PERIOD]   config_changed: {config_changed}")
                print(f"[DEBUG PERIOD]   period_change_confirmed: {period_change_confirmed}")

            if config_changed:
                if debug_enabled:
                    print(f"[DEBUG PERIOD] [configuration_view] Config changed, calling check_period_change_impact")

                # Call check_period_change_impact with correct parameters
                # CRITICAL: Pass old values from old_config captured at view start
                # This prevents issues if database was modified in previous failed attempts
                impact = check_period_change_impact(
                    family,
                    new_config['period_type'],
                    new_starting_day=new_config['starting_day'],
                    new_base_date=new_config['base_date'],
                    old_period_type=old_config['period_type'],      # Use captured old values, not DB
                    old_starting_day=old_config['starting_day'],
                    old_base_date=old_config['base_date']
                )

                if debug_enabled:
                    print(f"[DEBUG PERIOD] [configuration_view] Impact result: requires_close={impact['requires_close']}")

                if impact['requires_close']:
                    # STEP 1: If NOT confirmed yet, return modal data as JSON
                    if not period_change_confirmed:
                        # Prepare impact data for modal
                        from django.http import JsonResponse

                        # Calculate period days
                        current_period_days = (impact['current_period'][1] - impact['current_period'][0]).days + 1
                        new_period_days = (impact['new_current_period'][1] - impact['new_current_period'][0]).days + 1

                        # Period type labels
                        period_types_dict = dict(config.PERIOD_TYPES)
                        old_period_type_label = period_types_dict.get(old_config['period_type'], old_config['period_type'])
                        new_period_type_label = period_types_dict.get(new_config['period_type'], new_config['period_type'])

                        modal_data = {
                            'requires_confirmation': True,
                            'old_period_type_label': old_period_type_label,
                            'new_period_type_label': new_period_type_label,
                            'current_period_label': impact['current_period'][2],
                            'current_period_days': current_period_days,
                            'new_period_label': impact['new_current_period'][2],
                            'new_period_days': new_period_days,
                            'message': str(impact['message']),  # Force lazy translation to string
                        }

                        # Adjustment period data (if exists)
                        if impact['adjustment_period']:
                            adj_start, adj_end = impact['adjustment_period']
                            adj_days = (adj_end - adj_start).days + 1
                            adj_label = f"{adj_start.strftime('%b %d')} - {adj_end.strftime('%b %d, %Y')}"

                            modal_data['adjustment_period'] = True
                            modal_data['adjustment_period_label'] = adj_label
                            modal_data['adjustment_period_days'] = adj_days
                        else:
                            modal_data['adjustment_period'] = False

                        return JsonResponse(modal_data)

                    # STEP 2: If confirmed, apply the changes
                    else:
                        # IMPORTANT: Save ALL form fields first (including period config)
                        # We need the new period config in the database before apply_period_configuration_change
                        form.save()
                        config_manually_saved = True

                        # Reload config to ensure we have fresh data
                        config.refresh_from_db()

                        # Enrich old_config and new_config with period boundaries from impact
                        old_config['current_start'] = impact['current_period'][0]
                        old_config['current_end'] = impact['current_period'][1]

                        new_config['new_start'] = impact['new_current_period'][0]
                        new_config['new_end'] = impact['new_current_period'][1]

                        # Apply the period configuration change
                        from finances.utils import apply_period_configuration_change
                        results = apply_period_configuration_change(
                            family,
                            old_config,
                            new_config,
                            adjustment_period=impact['adjustment_period']
                        )
                        messages.success(
                            request,
                            _("Period configuration updated successfully. Created %(periods)s new periods and copied %(groups)s flow groups.") % {
                                'periods': len(results['periods_created']),
                                'groups': results['flow_groups_copied']
                            }
                        )
                else:
                    # No adjustment needed, just save
                    messages.info(request, _("Period configuration updated. Changes will apply to the current and future periods."))

            # If only tolerance changed (no period or currency change), ensure it's saved
            if tolerance_changed and not config_changed and not currency_changed:
                if not config_manually_saved:
                    form.save()
                    config_manually_saved = True
                    messages.success(request, _("Bank reconciliation tolerance updated successfully!"))

            if currency_changed:
                new_currency = new_config['base_currency']
                old_currency = old_config.get('base_currency', new_currency)
                period = ensure_period_exists(family, start_date, end_date, config.period_type)

                if is_current_period:
                    # Período atual: Atualiza Config e Período
                    # IMPORTANT: Save form first to preserve all fields including bank_reconciliation_tolerance
                    if not config_manually_saved:
                        form.save()
                        config_manually_saved = True
                        config.refresh_from_db()

                    # Now update currency
                    config.base_currency = new_currency
                    config.save()
                    period.currency = new_currency
                    period.save()

                    # Atualiza dados no período atual
                    updated_groups = FlowGroup.objects.filter(family=family, period_start_date=start_date).update(budgeted_amount_currency=new_currency)
                    updated_transactions = Transaction.objects.filter(flow_group__family=family, flow_group__period_start_date=start_date).update(amount_currency=new_currency)
                    updated_balances = BankBalance.objects.filter(family=family, period_start_date=start_date).update(amount_currency=new_currency)
                    updated_investments = Investment.objects.filter(family=family).update(balance_currency=new_currency) # Investimentos não são por período

                    # v1.8.0: renaming the base currency migrates the default
                    # currency silo (legacy '' groups included) in ALL periods,
                    # so no records are orphaned outside every chip.
                    from django.db.models import Q as _Q
                    FlowGroup.objects.filter(family=family).filter(
                        _Q(currency='') | _Q(currency=old_currency)
                    ).exclude(currency=new_currency).update(currency=new_currency)
                    Investment.objects.filter(family=family, currency=old_currency).update(
                        currency=new_currency, balance_currency=new_currency)

                    if old_currency and new_currency and old_currency != new_currency:
                        from ..models import InvestmentAvailableBalance
                        old_avail = InvestmentAvailableBalance.objects.filter(
                            family=family, currency=old_currency
                        ).first()
                        if old_avail is not None:
                            new_avail = InvestmentAvailableBalance.objects.filter(
                                family=family, currency=new_currency
                            ).first()
                            if new_avail is not None:
                                new_avail.amount = (new_avail.amount + old_avail.amount).quantize(Decimal('0.01'))
                                new_avail.updated_by = request.user
                                new_avail.save(update_fields=['amount', 'updated_by', 'updated_at'])
                                old_avail.delete()
                            else:
                                old_avail.currency = new_currency
                                old_avail.updated_by = request.user
                                old_avail.save(update_fields=['currency', 'updated_by', 'updated_at'])
                    
                    messages.success(
                        request,
                        _("Currency updated to %(currency)s for current period. Updated %(groups)s groups, %(transactions)s transactions, %(balances)s bank balances, and %(investments)s investments.") % {
                            'currency': new_currency,
                            'groups': updated_groups,
                            'transactions': updated_transactions,
                            'balances': updated_balances,
                            'investments': updated_investments
                        }
                    )
                else:
                    # Período passado: Atualiza APENAS Período (do NOT fall through to global form.save())
                    period.currency = new_currency
                    period.save()
                    config_manually_saved = True
                    
                    # Atualiza dados para este período específico
                    updated_groups = FlowGroup.objects.filter(family=family, period_start_date=start_date).update(budgeted_amount_currency=new_currency)
                    updated_transactions = Transaction.objects.filter(flow_group__family=family, flow_group__period_start_date=start_date).update(amount_currency=new_currency)
                    updated_balances = BankBalance.objects.filter(family=family, period_start_date=start_date).update(amount_currency=new_currency)

                    messages.success(
                        request,
                        _("Currency updated to %(currency)s for selected period only. Updated %(groups)s groups, %(transactions)s transactions, and %(balances)s bank balances.") % {
                            'currency': new_currency,
                            'groups': updated_groups,
                            'transactions': updated_transactions,
                            'balances': updated_balances
                        }
                    )
                from ..utils.metrics_cache import bump_family_version
                bump_family_version(family.id)
            
            # Nota: O código original tinha uma lógica complexa de atualização de Money
            # A lógica acima (atualizando _currency) é como o django-money *deveria* funcionar
            # Se não funcionar, a lógica de loop (como no original) será necessária.

            # Only save if we haven't manually saved the period config already
            if not config_manually_saved:
                form.save()

            # Broadcast configuration update to all family members
            try:
                from ..websocket_utils import WebSocketBroadcaster
                config.refresh_from_db()
                WebSocketBroadcaster.broadcast_configuration_updated(
                    family_configuration=config,
                    actor_user=request.user
                )
            except Exception as e:
                print(f"[WebSocket] Error broadcasting configuration update: {e}")

            # Only show generic success message if we didn't already show a specific one
            if not (config_changed and impact.get('requires_close')):
                messages.success(request, _("Configuration updated successfully!"))

            return redirect(f'/settings/?period={start_date.strftime("%Y-%m-%d")}')
    else:
        if not is_current_period:
            period_currency = get_period_currency(family, start_date)
            form = FamilyConfigurationForm(instance=config, initial={'base_currency': period_currency})
        else:
            form = FamilyConfigurationForm(instance=config)

    # Disable period configuration fields for non-admin users
    if member.role != 'ADMIN':
        form.fields['period_type'].widget.attrs['disabled'] = 'disabled'
        form.fields['starting_day'].widget.attrs['disabled'] = 'disabled'
        form.fields['base_date'].widget.attrs['disabled'] = 'disabled'

    # Add members data for the Members tab
    # Add permission checks for each member
    from ..permissions import can_edit_user, can_change_password, can_delete_user

    # Create a list of members with their permission info
    members_with_permissions = []
    for member in family_members:
        members_with_permissions.append({
            'member': member,
            'can_edit': can_edit_user(current_member, member),
            'can_change_password': can_change_password(current_member, member),
            'can_delete': can_delete_user(current_member, member),
        })

    credit_cards_for_mapping = []
    if current_member.role in ('ADMIN', 'PARENT'):
        credit_cards_for_mapping = list(
            FlowGroup.objects.filter(
                family=family,
                period_start_date=start_date,
                is_credit_card=True,
                linked_card__isnull=True,
            ).order_by('currency', 'name')
        )

    allowed_tabs = ['configuration', 'members']
    if current_member.role in ('ADMIN', 'PARENT'):
        allowed_tabs.append('amazon')
    if current_member.role == 'ADMIN':
        allowed_tabs.extend(['backup', 'updates'])
    active_tab = request.GET.get('tab', 'configuration')
    if active_tab not in allowed_tabs:
        active_tab = 'configuration'

    context = {
        'form': form,
        'family': family,
        'family_members': family_members,
        'members_with_permissions': members_with_permissions,
        'add_member_form': NewUserAndMemberForm(),
        'is_admin': current_member.role == 'ADMIN',
        'is_parent': current_member.role == 'PARENT',
        'experimental_amazon_enabled': bool(config.experimental_amazon_enabled),
        'credit_cards_for_mapping': credit_cards_for_mapping,
        'selected_period': selected_period,
        'start_date': start_date,
        'end_date': end_date,
        'period_label': period_label,
        'available_periods': available_periods,
        'current_period_label': current_period_label,
        'is_current_period': is_current_period,
        'tab': active_tab,
        'VERSION': VERSION,
        'app_version': VERSION,
    }

    return render(request, 'finances/configurations.html', context)


@login_required
def bank_reconciliation_view(request):
    """View of bank reconciliation."""
    family, current_member, family_members = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    if current_member.role == 'CHILD':
        messages.error(request, _('You do not have permission to access Bank Reconciliation.'))
        return redirect('dashboard')

    # Get tolerance configuration
    config = family.configuration
    tolerance = config.bank_reconciliation_tolerance

    query_period = request.GET.get('period')
    start_date, end_date, _unused = get_current_period_dates(family, query_period)

    # Restrict everything to the viewed period's currency silo (v1.8.1:
    # past periods of a removed currency stay reachable)
    from ..utils.currency_utils import resolve_view_currency, flowgroup_currency_q
    from ..utils.reconciliation_utils import compute_discrepancy_percentage
    active_currency = resolve_view_currency(request, family, query_period)
    fcq_trans = flowgroup_currency_q(family, active_currency, prefix='flow_group__')

    member_role_for_period = get_member_role_for_period(current_member, start_date)

    # Read reconciliation mode from FamilyConfiguration (never mutate DB on GET)
    requested_mode = request.GET.get('mode')
    if requested_mode in ('general', 'detailed'):
        mode = requested_mode
    else:
        mode = config.bank_reconciliation_mode
    
    # Get balance summary from the centralized function
    balance_data = get_balance_summary(family, current_member, family_members, start_date, end_date, currency=active_currency)
    
    # Extract realized income and expenses from balance_data
    total_income_calculated = balance_data['summary_totals']['total_realized_income']
    total_expenses_calculated = balance_data['summary_totals']['total_realized_expense']

    bank_balances = BankBalance.objects.filter(
        family=family,
        period_start_date=start_date,
        amount_currency=active_currency
    ).select_related('member__user').order_by('member', '-date')
    
    # These transaction querysets are still needed for the detailed mode filtering by member.
    # Sum ALL transactions for FlowGroups in this period, regardless of transaction date
    # The FlowGroup's period_start_date determines which period the transaction belongs to
    income_transactions = Transaction.objects.filter(
        flow_group__family=family,
        flow_group__period_start_date=start_date,
        flow_group__group_type=FLOW_TYPE_INCOME,
        realized=True
    ).filter(fcq_trans)

    expense_transactions = Transaction.objects.filter(
        flow_group__family=family,
        flow_group__period_start_date=start_date,
        flow_group__group_type__in=[EXPENSE_MAIN, EXPENSE_SECONDARY],
        realized=True
    ).exclude(flow_group__is_investment=True).filter(fcq_trans)
    
    if mode == 'general':
        # Use the calculated totals from get_balance_summary
        calculated_balance = total_income_calculated - total_expenses_calculated
        
        tot_bank = bank_balances.aggregate(total=Sum('amount'))['total']
        # Handle Money object or None
        if tot_bank is None:
            total_bank_balance = Decimal('0.00')
        elif hasattr(tot_bank, 'amount'):
            total_bank_balance = Decimal(str(tot_bank.amount))
        else:
            total_bank_balance = Decimal(str(tot_bank))

        discrepancy = total_bank_balance - calculated_balance
        discrepancy_percentage, has_warning = compute_discrepancy_percentage(
            discrepancy, calculated_balance, tolerance)
        
        reconciliation_data = {
            'mode': 'general',
            'total_income': total_income_calculated,
            'total_expenses': total_expenses_calculated.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
            'calculated_balance': calculated_balance.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
            'total_bank_balance': total_bank_balance.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
            'discrepancy': discrepancy.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
            'discrepancy_percentage': discrepancy_percentage,
            'has_warning': has_warning,
        }
    else:
        # Modo 'detailed' — 3 grouped SQL queries instead of 3N per-member queries
        inc_by_member = {
            row['member_id']: money_to_decimal(row['total'])
            for row in income_transactions.values('member_id').annotate(total=Sum('amount'))
        }
        exp_by_member = {
            row['member_id']: money_to_decimal(row['total'])
            for row in expense_transactions.values('member_id').annotate(total=Sum('amount'))
        }
        bank_by_member = {
            row['member_id']: money_to_decimal(row['total'])
            for row in bank_balances.values('member_id').annotate(total=Sum('amount'))
        }

        members_data = []
        for member in family_members:
            # Ignorar usuários Admin e Child no modo detalhado
            if member.role in ['ADMIN', 'CHILD']:
                continue

            member_income = inc_by_member.get(member.id, Decimal('0.00'))
            member_expenses = exp_by_member.get(member.id, Decimal('0.00'))
            member_calculated_balance = member_income - member_expenses
            member_bank_balance = bank_by_member.get(member.id, Decimal('0.00'))

            member_discrepancy = member_bank_balance - member_calculated_balance
            member_discrepancy_percentage, member_has_warning = compute_discrepancy_percentage(
                member_discrepancy, member_calculated_balance, tolerance)

            members_data.append({
                'member': member,
                'income': member_income.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
                'expenses': member_expenses.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
                'calculated_balance': member_calculated_balance.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
                'bank_balance': member_bank_balance.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
                'discrepancy': member_discrepancy.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
                'discrepancy_percentage': member_discrepancy_percentage,
                'has_warning': member_has_warning,
            })
        
        # Calculate total bank balance (all accounts, regardless of member)
        tot_bank_all = bank_balances.aggregate(total=Sum('amount'))['total']
        if tot_bank_all is None:
            total_bank_balance_detailed = Decimal('0.00')
        elif hasattr(tot_bank_all, 'amount'):
            total_bank_balance_detailed = Decimal(str(tot_bank_all.amount))
        else:
            total_bank_balance_detailed = Decimal(str(tot_bank_all))

        reconciliation_data = {
            'mode': 'detailed',
            'members_data': members_data,
            'total_bank_balance': total_bank_balance_detailed.quantize(Decimal('0.01'), rounding=ROUND_DOWN),
        }

    # Filtrar apenas membros PARENT para o seletor de usuário
    parent_members = family_members.filter(role='PARENT')

    context = {
        'start_date': start_date,
        'end_date': end_date,
        'bank_balances': bank_balances,
        'family_members': parent_members,  # Apenas PARENTs para o seletor
        'member_role_for_period': member_role_for_period,
        'reconciliation_data': reconciliation_data,
        'mode': mode,
        'currency_symbol': get_currency_symbol(get_period_currency(family, start_date)),
        'discrepancy_percentage_tolerance': tolerance,
    }
    context.update(get_base_template_context(family, query_period, start_date))

    return render(request, 'finances/bank_reconciliation.html', context)


@login_required
def create_flow_group_view(request):
    """View to create a new FlowGroup."""
    family, current_member, family_members = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    query_period = request.GET.get('period') or request.POST.get('period')
    start_date, end_date, _unused = get_current_period_dates(family, query_period)

    # Multi-currency silo for this request (?currency= wins over session)
    from ..utils.currency_utils import get_active_currency
    active_currency = get_active_currency(request, family)

    def build_form_context(form):
        """Shared context for the add-group page (GET and POST error re-renders)."""
        default_date = get_default_date_for_period(start_date, end_date)
        child_max_budget = None
        if current_member.role == 'CHILD':
            from ..utils.currency_utils import flowgroup_currency_q
            child_sum = Transaction.objects.filter(
                flow_group__group_type=FLOW_TYPE_INCOME,
                flow_group__family=family,
                flow_group__period_start_date=start_date,
                member=current_member,
                is_child_manual_income=True
            ).filter(
                flowgroup_currency_q(family, active_currency, prefix='flow_group__')
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            child_max_budget = money_to_decimal(child_sum)

        from ..utils.credit_card_utils import get_card_mode
        family_cfg = getattr(family, 'configuration', None)
        context = {
            'form': form,
            'is_new': True,
            'card_mode': get_card_mode(family, start_date),
            'experimental_amazon_enabled': bool(family_cfg and family_cfg.experimental_amazon_enabled),
            'family_members': family_members,
            'current_member': current_member,
            'current_user_id': request.user.id,
            'today_date': default_date.strftime('%Y-%m-%d'),
            'start_date': start_date,
            'end_date': end_date,
            'child_max_budget': child_max_budget,
            'active_currency': active_currency,
        }
        context.update(get_base_template_context(family, query_period, start_date))
        return context

    if request.method == 'POST':
        post_data = request.POST
        if (
            post_data.get('is_credit_card')
            and not post_data.get('linked_card')
            and not (post_data.get('budgeted_amount') or '').strip()
        ):
            post_data = post_data.copy()
            post_data['budgeted_amount'] = '0.00'
        form = FlowGroupForm(post_data, family=family, period=start_date, currency=active_currency)
        if form.is_valid():
            flow_group = form.save(commit=False)
            flow_group.family = family
            flow_group.owner = request.user
            flow_group.group_type = EXPENSE_MAIN
            flow_group.period_start_date = start_date
            # Stamp the currency silo at creation time (v1.8.0)
            flow_group.currency = active_currency

            # Check for duplicate name in the same period AND currency silo
            group_name = form.cleaned_data.get('name')
            if FlowGroup.objects.filter(
                family=family,
                name=group_name,
                period_start_date=start_date,
                currency=active_currency
            ).exists():
                error_message = _("A Flow Group with the name '%(name)s' already exists in this period.") % {'name': group_name}

                # If AJAX request, return JSON error
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    from django.http import JsonResponse
                    return JsonResponse({
                        'error': str(error_message),
                        'error_type': 'duplicate_name'
                    }, status=400)

                # Otherwise, add error to form and re-render the form page
                form.add_error('name', error_message)
                return render(request, 'finances/FlowGroup.html', build_form_context(form))

            currency = active_currency
            budget_decimal = form.cleaned_data.get('budgeted_amount')
            flow_group.budgeted_amount = Money(budget_decimal, currency)
            
            if current_member.role == 'CHILD':
                from ..utils.currency_utils import flowgroup_currency_q
                child_manual_sum = Transaction.objects.filter(
                    flow_group__group_type=FLOW_TYPE_INCOME,
                    flow_group__family=family,
                    flow_group__period_start_date=start_date,
                    member=current_member,
                    is_child_manual_income=True
                ).filter(
                    flowgroup_currency_q(family, currency, prefix='flow_group__')
                ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
                
                child_manual_income_total = money_to_decimal(child_manual_sum)
                budget_value = flow_group.budgeted_amount.amount

                if budget_value > child_manual_income_total:
                    messages.error(request, _("Budget cannot exceed your available balance (%(balance)s).") % {'balance': f'${child_manual_income_total}'})
                    return render(request, 'finances/FlowGroup.html', build_form_context(form))
                
                flow_group.is_shared = True
                flow_group.is_credit_card = False
                flow_group.is_investment = False
                flow_group.is_amazon = False
                flow_group.is_kids_group = False
                flow_group.linked_card = None
                flow_group.due_day = None
                flow_group.card_last4 = ''
                flow_group.card_brand = ''
                flow_group.is_recurring = False
            
            if flow_group.is_kids_group:
                flow_group.is_shared = True
            
            flow_group.save()
            from ..recurring_utils import invalidate_recurring_cache
            invalidate_recurring_cache(family.id)

            config = getattr(family, 'configuration', None)
            if config:
                from ..utils.currency_utils import ensure_period_exists_cached
                ensure_period_exists_cached(family, start_date, end_date, config.period_type)

            if current_member.role == 'CHILD':
                parents_admins = FamilyMember.objects.filter(family=family, role__in=['ADMIN', 'PARENT'])
                flow_group.assigned_members.set(parents_admins)
            else:
                form.save_m2m()

                # CRITICAL FIX: Ensure creator (current user) is in assigned_members for shared groups
                # When creating a new shared group, the creator should always have access
                if flow_group.is_shared and not flow_group.is_kids_group:
                    flow_group.refresh_from_db()
                    current_assigned = list(flow_group.assigned_members.all())
                    is_creator_member = any(m.user.id == request.user.id for m in current_assigned)

                    if not is_creator_member:
                        # Add the creator to assigned_members
                        flow_group.assigned_members.add(current_member)
                        print(f"[FlowGroup] ADDED: Creator {request.user.username} was added to assigned_members for shared group '{flow_group.name}'")

            # Real-time WebSocket broadcast for FlowGroup creation
            # CRITICAL: Send AFTER saving M2M relationships so assigned_members/assigned_children are included
            try:
                from ..websocket_utils import WebSocketBroadcaster
                WebSocketBroadcaster.broadcast_flowgroup_created(
                    flowgroup=flow_group,
                    actor_user=request.user
                )
            except Exception as e:
                print(f"[WebSocket] Broadcast error on FlowGroup creation: {e}")

            messages.success(request, _("Flow Group '%(name)s' created.") % {'name': flow_group.name})
            redirect_url = f"?period={start_date.strftime('%Y-%m-%d')}"
            return redirect(f"/flow-group/{flow_group.id}/edit/{redirect_url}")
    else:
        form = FlowGroupForm(family=family, period=start_date, currency=active_currency)

    return render(request, 'finances/FlowGroup.html', build_form_context(form))


@login_required
def edit_flow_group_view(request, group_id):
    """View to edit an existing FlowGroup."""
    family, current_member, family_members = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    group = get_object_or_404(
        FlowGroup.objects.select_related(
            'owner', 'family', 'family__configuration', 'linked_card'
        ).prefetch_related(
            'assigned_members__user', 'assigned_children__user'
        ),
        id=group_id,
        family=family,
    )

    if not can_access_flow_group(group, current_member):
        messages.error(request, _("You don't have permission to access this group."))
        return redirect('dashboard')

    from ..utils.credit_card_utils import (
        _bill_label, get_bill_closing_date, get_billing_period,
        get_card_bill_total, get_card_bill_transactions,
        get_card_legacy_migration_sections, get_card_mode,
        get_card_next_bill_total, get_card_next_bill_transactions,
        get_cycle_bill_month, has_next_period_card_copy,
        is_card_bill_locked,
    )
    card_mode = get_card_mode(family, group.period_start_date)

    # Card containers get the simplified credit-card view only in cycle mode
    # (legacy periods keep the v1.7.X CLOSED view).
    is_card_view = (
        card_mode == 'cycle'
        and group.is_credit_card
        and group.linked_card_id is None
    )

    # Opening a card bill directly always synchronizes the selected period to
    # the bill's own period.
    group_period_str = group.period_start_date.strftime('%Y-%m-%d')
    if group.is_credit_card and group.linked_card_id is None:
        query_period = group_period_str
    else:
        query_period = request.GET.get('period') or group_period_str
    start_date, end_date, _unused = get_current_period_dates(family, query_period)

    # Ensure recurring FlowGroups and fixed transactions are created for this period
    from ..recurring_utils import ensure_recurring_data_for_period
    ensure_recurring_data_for_period(family, start_date)

    member_role_for_period = get_member_role_for_period(current_member, start_date)
    
    can_edit_group = (group.owner == request.user or current_member.role in ['ADMIN', 'PARENT'])
    can_edit_budget = can_edit_group
    if current_member.role == 'CHILD':
        can_edit_budget = False
    
    if request.method == 'POST' and can_edit_group:
        # CRITICAL: Store old values BEFORE creating form, because form modifies the instance!
        old_name = group.name
        old_budgeted_amount = group.budgeted_amount
        old_is_shared = group.is_shared
        old_is_investment = group.is_investment
        current_group_id = group.id
        current_period = group.period_start_date

        # Bug 3.1 (v1.8.0): due_day of a closed card bill is locked on the
        # detail page unless explicitly unlocked via the Edit Bill button.
        allow_closed_edit = (
            request.POST.get('allow_closed_edit') == '1'
            and current_member.role in ['ADMIN', 'PARENT']
        )
        if is_card_view:
            post_data = request.POST.copy()
            post_data['budgeted_amount'] = '0.00'
            if is_card_bill_locked(group, family, start_date) and not allow_closed_edit:
                # Disabled inputs (name, due_day) are omitted by browsers on POST; restore them
                # so users can still update card_brand / card_last4 on a locked bill.
                post_data['name'] = group.name
                post_data['due_day'] = '' if group.due_day is None else str(group.due_day)
            form = FlowGroupForm(post_data, instance=group, family=family, period=start_date)
        else:
            form = FlowGroupForm(request.POST, instance=group, family=family, period=start_date)

        # Check for duplicate name validation error
        if not form.is_valid() and 'name' in form.errors:
            # If AJAX request, return JSON error
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                from django.http import JsonResponse
                error_message = form.errors['name'][0]  # Get first error message
                return JsonResponse({
                    'error': str(error_message),
                    'error_type': 'duplicate_name'
                }, status=400)

        if form.is_valid():
            # Get new name from form data
            new_name = form.cleaned_data.get('name')

            # Check if name was changed (rename operation)
            name_changed = (old_name != new_name)

            # IMPORTANT: If this FlowGroup is being renamed AND it was created from a recurring group,
            # we need to unmark the source as recurring BEFORE renaming.
            # This follows the same logic as delete_flow_group_view
            if name_changed:
                # Find the most recent FlowGroup with CURRENT name (old_name) in previous periods
                # that is marked as recurring
                # IMPORTANT: Exclude the current group to avoid unmarking the wrong group
                previous_group = FlowGroup.objects.filter(
                    family=family,
                    name=old_name,
                    currency=group.currency,
                    period_start_date__lt=current_period,
                    is_recurring=True
                ).exclude(id=current_group_id).order_by('-period_start_date').first()

                if previous_group:
                    # Unmark as recurring (DO NOT RENAME IT)
                    previous_group.is_recurring = False
                    previous_group.save()

                    # Unmark all fixed transactions in the previous group
                    Transaction.objects.filter(
                        flow_group=previous_group,
                        is_fixed=True
                    ).update(is_fixed=False)

            # NOW save the renamed group
            flow_group = form.save(commit=False)

            # Currency silo never changes on edit: the group keeps its own
            # currency; legacy (empty) groups resolve to the period currency.
            group_currency = flow_group.currency or get_period_currency(family, start_date)
            if not flow_group.currency:
                flow_group.currency = group_currency
            if current_member.role == 'CHILD':
                flow_group.is_credit_card = False
                flow_group.is_investment = False
                flow_group.is_amazon = False
                flow_group.is_kids_group = False
                flow_group.linked_card = None
                flow_group.due_day = None
                flow_group.card_last4 = ''
                flow_group.card_brand = ''
                flow_group.is_recurring = False
                flow_group.budgeted_amount = old_budgeted_amount
                flow_group.is_shared = old_is_shared
            elif is_card_view:
                flow_group.budgeted_amount = Money(Decimal('0.00'), group_currency)
            else:
                budget_decimal = form.cleaned_data.get('budgeted_amount')
                flow_group.budgeted_amount = Money(budget_decimal, group_currency)

            if flow_group.is_kids_group:
                flow_group.is_shared = True

            # CRITICAL FIX: Preserve current user in assigned_members
            # Store current assigned_members before save_m2m() to prevent accidental removal
            current_assigned_members_before = list(flow_group.assigned_members.all())
            current_assigned_children_before = list(flow_group.assigned_children.all())
            current_user_was_member = any(m.user.id == request.user.id for m in current_assigned_members_before)

            with db_transaction.atomic():
                flow_group.save()
                if current_member.role == 'CHILD':
                    # Children cannot unshare groups or alter parental oversight assignments
                    flow_group.assigned_members.set(current_assigned_members_before)
                    flow_group.assigned_children.set(current_assigned_children_before)
                else:
                    form.save_m2m()

                if old_is_investment != flow_group.is_investment:
                    from ..utils.investment_utils import (
                        adjust_available_balance,
                        flowgroup_realized_investment_total,
                    )
                    inv_total = flowgroup_realized_investment_total(flow_group)
                    if inv_total > 0:
                        delta = inv_total if flow_group.is_investment else -inv_total
                        adjust_available_balance(family, group_currency, delta, user=request.user)
            from ..recurring_utils import invalidate_recurring_cache
            invalidate_recurring_cache(family.id)

            if is_card_view and name_changed:
                CreditCardBillPayment.objects.filter(
                    family=family,
                    card_name=old_name,
                    currency=group_currency,
                    bill_month=current_period,
                ).update(card_name=new_name)

            if is_card_view:
                FlowGroup.objects.filter(
                    family=family,
                    name=flow_group.name,
                    currency=group_currency,
                    is_credit_card=True,
                    linked_card__isnull=True,
                ).exclude(id=flow_group.id).update(
                    card_last4=flow_group.card_last4,
                    card_brand=flow_group.card_brand,
                )

            # RESTORE: If current user was in assigned_members but was removed, add them back
            # This can happen when the current user (non-owner) edits the group and their
            # checkbox is disabled in the template, preventing the value from being sent in POST
            if current_user_was_member:
                flow_group.refresh_from_db()
                current_assigned_members_after = list(flow_group.assigned_members.all())
                is_current_user_still_member = any(m.user.id == request.user.id for m in current_assigned_members_after)

                if not is_current_user_still_member:
                    # Find the current user's member record and add it back
                    try:
                        current_user_member = FamilyMember.objects.get(family=family, user=request.user)
                        flow_group.assigned_members.add(current_user_member)
                        print(f"[FlowGroup] RESTORED: User {request.user.username} was accidentally removed from assigned_members and has been added back")
                    except Exception as e:
                        print(f"[FlowGroup] WARNING: Could not restore user {request.user.username} - {e}")

            # Real-time WebSocket broadcast for FlowGroup update
            try:
                from ..websocket_utils import WebSocketBroadcaster
                WebSocketBroadcaster.broadcast_flowgroup_updated(
                    flowgroup=flow_group,
                    actor_user=request.user
                )
            except Exception as e:
                print(f"[WebSocket] Broadcast error on FlowGroup update: {e}")

            messages.success(request, _("Flow Group '%(name)s' updated.") % {'name': group.name})
            redirect_url = f"?period={query_period}" if query_period else ""
            return redirect(f"/flow-group/{group_id}/edit/{redirect_url}")
    else:
        budget_initial = group.budgeted_amount.amount if hasattr(group.budgeted_amount, 'amount') else group.budgeted_amount
        form = FlowGroupForm(instance=group, family=family, period=start_date, initial={'budgeted_amount': budget_initial})

    transactions_qs = Transaction.objects.filter(flow_group=group).select_related('member__user').order_by('order', '-date')

    linked_transactions = []
    legacy_migration_sections = []
    card_bill_label = _bill_label(family, start_date) if is_card_view else ''
    card_bill_current = None
    card_bill_next = None
    card_has_next_bill = False
    next_bill_tx_ids = set()
    closing_date = None
    can_add_next_bill = False
    card_edit_default_date = ''

    bill_all = None
    next_all = None
    next_copy_exists = False
    if is_card_view and group.due_day is not None:
        closing_date = get_bill_closing_date(group.due_day, start_date)
        next_copy_exists = has_next_period_card_copy(group, start_date)
        can_add_next_bill = bool(not next_copy_exists)
        if closing_date is not None:
            today_local = timezone.localdate()
            current_bill_month = get_cycle_bill_month(group.due_day, start_date)
            if get_billing_period(today_local, group.due_day) == current_bill_month:
                card_edit_default_date = today_local.isoformat()
            else:
                card_edit_default_date = closing_date.isoformat()

        from ..utils.credit_card_utils import _get_cycle_pool_transactions, get_card_cycle_start
        card_cycle_start = get_card_cycle_start(family)
        card_pool_txs = _get_cycle_pool_transactions(group, cycle_start=card_cycle_start)

        bill_all = get_card_bill_transactions(group, start_date, pool_txs=card_pool_txs, cycle_start=card_cycle_start)
        next_all = get_card_next_bill_transactions(group, start_date, pool_txs=card_pool_txs, cycle_start=card_cycle_start)
        current_direct_txs = sorted(
            [t for t in bill_all if t.flow_group.linked_card_id is None],
            key=lambda t: (t.order, -t.date.toordinal(), t.id),
        )
        next_direct_txs = sorted(
            [t for t in next_all if t.flow_group.linked_card_id is None],
            key=lambda t: (t.order, -t.date.toordinal(), t.id),
        )
        transactions = current_direct_txs + next_direct_txs
        next_bill_tx_ids = {t.id for t in next_direct_txs}

        total_estimated = sum(
            (money_to_decimal(t.amount) for t in current_direct_txs),
            Decimal('0.00'),
        )
        total_realized = sum(
            (money_to_decimal(t.amount) for t in current_direct_txs if t.realized),
            Decimal('0.00'),
        )
    else:
        card_pool_txs = None
        card_cycle_start = None
        transactions = list(transactions_qs)
        total_estimated = sum((money_to_decimal(t.amount) for t in transactions), Decimal('0.00'))
        total_realized = sum((money_to_decimal(t.amount) for t in transactions if t.realized), Decimal('0.00'))

    if is_card_view:
        if bill_all is not None:
            card_bill_current = sum(
                (t.amount.amount for t in bill_all), Decimal('0.00')
            ).quantize(Decimal('0.01'))
            card_bill_next = None if next_copy_exists else sum(
                (t.amount.amount for t in (next_all or [])), Decimal('0.00')
            ).quantize(Decimal('0.01'))
        else:
            card_bill_current = get_card_bill_total(group, start_date)
            card_bill_next = get_card_next_bill_total(group, start_date)
        card_has_next_bill = card_bill_next is not None
        direct_ids = {t.id for t in transactions}
        seen_linked_ids = set()

        def _to_linked_entry(t, bucket):
            origin = t.flow_group if t.flow_group.linked_card_id is not None else None
            origin_url = ''
            if origin is not None:
                origin_url = f"/flow-group/{origin.id}/edit/"
                if origin.period_start_date:
                    origin_url += f"?period={origin.period_start_date.isoformat()}"
            return {
                'transaction': t,
                'origin_group': origin,
                'origin_url': origin_url,
                'bill_bucket': bucket,
            }

        def _append_linked(tx_list, bucket):
            nonlocal total_estimated, total_realized
            for t in tx_list:
                if t.flow_group.linked_card_id is None:
                    continue
                if t.id in direct_ids or t.id in seen_linked_ids:
                    continue
                seen_linked_ids.add(t.id)
                linked_transactions.append(_to_linked_entry(t, bucket))
                if bucket == 'current':
                    total_estimated += money_to_decimal(t.amount)
                    if t.realized:
                        total_realized += money_to_decimal(t.amount)

        bill_source = bill_all if bill_all is not None else get_card_bill_transactions(group, start_date)
        bill_transactions = sorted(
            bill_source,
            key=lambda t: (t.date, t.id),
        )
        _append_linked(bill_transactions, 'current')

        if card_has_next_bill:
            next_source = next_all if next_all is not None else get_card_next_bill_transactions(group, start_date)
            next_transactions = sorted(
                next_source,
                key=lambda t: (t.date, t.id),
            )
            _append_linked(next_transactions, 'next')

        for sec in get_card_legacy_migration_sections(
            group, start_date, pool_txs=card_pool_txs, cycle_start=card_cycle_start
        ):
            legacy_migration_sections.append({
                'bill_month': sec['bill_month'],
                'bill_label': sec['bill_label'],
                'transactions': sec['transactions'],
                'linked_transactions': [
                    _to_linked_entry(t, 'legacy_migration')
                    for t in sec['linked_transactions']
                ],
                'total': sec['total'],
            })

    budg_amt_val = money_to_decimal(group.budgeted_amount)

    budget_warning = False if is_card_view else (total_estimated > budg_amt_val if budg_amt_val else False)

    card_cycle = None
    if is_card_view:
        from ..utils.credit_card_utils import build_card_cycle_context
        card_cycle = build_card_cycle_context(
            group, family, start_date, pool_txs=card_pool_txs, cycle_start=card_cycle_start
        )

    is_bill_locked = is_card_bill_locked(group, family, start_date, card_cycle=card_cycle)

    default_date = get_default_date_for_period(start_date, end_date)
    group_currency = group.currency or get_period_currency(family, start_date)
    currency_symbol = get_currency_symbol(group_currency)

    # Experimental Amazon integration context (v1.9.0)
    family_cfg = getattr(family, 'configuration', None)
    experimental_amazon_enabled = bool(family_cfg and family_cfg.experimental_amazon_enabled)
    amazon_credit_summary = None
    amazon_grand_conference_total = Decimal('0.00')
    amazon_queue_items = []
    if group.is_amazon:
        from ..utils.amazon_conference_utils import build_amazon_flowgroup_credit_summary
        amazon_credit_summary = build_amazon_flowgroup_credit_summary(
            family, start_date, group_currency
        )
        amazon_grand_conference_total = (
            Decimal(str(total_estimated))
            + amazon_credit_summary['this_period_credit_total']
            + amazon_credit_summary['next_period_total']
        ).quantize(Decimal('0.01'))
    if is_card_view:
        from ..models import AmazonSyncItem
        queue_statuses = ('PENDING_LAST_CLOSED', 'CONFLICT_DUPLICATE', 'CONFLICT_CURRENCY', 'CONFLICT_REFUND')
        amazon_queue_items = list(
            AmazonSyncItem.objects.filter(
                family=family,
                target_card_name=group.name,
                target_card_currency=group.currency,
                status__in=queue_statuses,
            ).select_related('possible_duplicate_transaction').order_by('-transaction_date', '-id')
        )

    context = {
        'form': form,
        'is_new': False,
        'is_card_view': is_card_view,
        'is_bill_locked': is_bill_locked,
        'card_mode': card_mode,
        'experimental_amazon_enabled': experimental_amazon_enabled,
        'amazon_credit_summary': amazon_credit_summary,
        'amazon_grand_conference_total': amazon_grand_conference_total,
        'amazon_queue_items': amazon_queue_items,
        'flow_group': group,
        'flow_group_owner': group.owner,  # Owner of the FlowGroup
        'transactions': transactions,
        'linked_transactions': linked_transactions,
        'legacy_migration_sections': legacy_migration_sections,
        'card_bill_label': card_bill_label,
        'family_members': family_members,
        'current_member': current_member,
        'current_user_id': request.user.id,  # Current user ID for comparison
        'today_date': default_date.strftime('%Y-%m-%d'),
        'total_estimated': total_estimated,
        'total_realized': total_realized,
        'card_bill_current': money_to_decimal(card_bill_current) if card_bill_current is not None else None,
        'card_bill_next': money_to_decimal(card_bill_next) if card_bill_next is not None else None,
        'card_has_next_bill': card_has_next_bill,
        'next_bill_tx_ids': next_bill_tx_ids,
        'card_closing_date': closing_date.isoformat() if closing_date else '',
        'card_edit_default_date': card_edit_default_date,
        'card_next_bill_default_date': max(timezone.localdate(), closing_date + timedelta(days=1)).isoformat() if closing_date else '',
        'can_add_next_bill': can_add_next_bill,
        'card_cycle': card_cycle,
        'budget_warning': budget_warning,
        'start_date': start_date,
        'end_date': end_date,
        'can_edit_group': can_edit_group,
        'can_edit_budget': can_edit_budget,
        'member_role_for_period' : member_role_for_period,
        'currency_symbol': currency_symbol,
        'active_currency': group_currency,
    }
    context.update(get_base_template_context(family, query_period, start_date))
    return render(request, 'finances/FlowGroup.html', context)


@login_required
def members_view(request):
    """
    DEPRECATED: Members management is now integrated into the Settings page.
    This view redirects to Settings for backward compatibility.
    """
    query_period = request.GET.get('period')
    if query_period:
        return redirect(f'/settings/?period={query_period}')
    return redirect('configuration')


@login_required
@require_POST
@db_transaction.atomic
def add_member_view(request):
    """View (POST) to add a new member."""
    from ..permissions import can_create_user
    from django.conf import settings

    # Block user creation in demo mode
    if getattr(settings, 'DEMO_MODE', False):
        messages.error(request, _('User creation is disabled in demo mode.'))
        query_period = request.GET.get('period')
        redirect_url = f"/settings/?period={query_period}" if query_period else "/settings/"
        return redirect(redirect_url)

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        messages.error(request, _('User is not associated with a family.'))
        return redirect('configuration')

    query_period = request.GET.get('period')
    redirect_url = f"/settings/?period={query_period}&tab=members" if query_period else "/settings/?tab=members"

    form = NewUserAndMemberForm(request.POST)

    if form.is_valid():
        target_role = form.cleaned_data['role']

        # Check permission to create this type of user
        if not can_create_user(current_member, target_role):
            if current_member.role == 'PARENT':
                messages.error(request, _('Parents can only create CHILD users.'))
            else:
                messages.error(request, _('You do not have permission to create users.'))
            return redirect(redirect_url)

        try:
            UserModel = get_user_model()
            new_user = UserModel.objects.create_user(
                username=form.cleaned_data['username'],
                email=form.cleaned_data.get('email', ''),
                password=form.cleaned_data['password']
            )

            new_member = FamilyMember.objects.create(
                user=new_user,
                family=family,
                role=target_role
            )
            messages.success(request, _("Member '%(username)s' added successfully!") % {'username': new_user.username})

            # Broadcast member addition to all family members
            try:
                from ..websocket_utils import WebSocketBroadcaster
                WebSocketBroadcaster.broadcast_member_added(
                    member=new_member,
                    actor_user=request.user
                )
            except Exception as e:
                print(f"[WebSocket] Error broadcasting member addition: {e}")

        except Exception as e:
            messages.error(request, _("Error creating member: %(error)s") % {'error': str(e)})
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"{field}: {error}")

    return redirect(redirect_url)


@login_required
def edit_member_view(request, member_id):
    """View (POST-redirect) to edit a member."""
    from ..permissions import can_edit_user, can_change_password

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    member = get_object_or_404(FamilyMember, id=member_id, family=family)
    query_period = request.GET.get('period')
    redirect_url = f"/settings/?period={query_period}&tab=members" if query_period else "/settings/?tab=members"

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'update_info':
            # Block user editing in demo mode
            from django.conf import settings
            if getattr(settings, 'DEMO_MODE', False):
                messages.error(request, _('User editing is disabled in demo mode.'))
                return redirect(redirect_url)

            # Check permission to edit user info
            if not can_edit_user(current_member, member):
                messages.error(request, _('You do not have permission to edit this user.'))
                return redirect(redirect_url)

            from django.contrib.auth.validators import UnicodeUsernameValidator
            from django.core.exceptions import ValidationError as _ValErr
            from django.core.validators import validate_email
            from ..utils_user import email_taken_by_non_admin, username_taken_in_family

            username = (request.POST.get('username') or '').strip()
            email = (request.POST.get('email') or '').strip()
            role = request.POST.get('role')

            username_valid = True
            email_valid = True
            try:
                UnicodeUsernameValidator()(username)
            except _ValErr:
                username_valid = False
            try:
                validate_email(email)
            except _ValErr:
                email_valid = False

            if member.role == 'ADMIN':
                # Admin usernames are technical (auto-generated) and admins
                # carry no login email.
                messages.info(request, _('Admin accounts have no editable username or email.'))
            elif not username:
                messages.error(request, _('Username cannot be empty.'))
            elif username.lower() == 'admin' or username.lower().startswith('admin_') or not username_valid:
                messages.error(request, _('Invalid or reserved username.'))
            elif username_taken_in_family(family, username, exclude_user_id=member.user.id):
                messages.error(request, _('This username is already taken in your family.'))
            elif not email or not email_valid:
                messages.error(request, _('Please enter a valid email address.'))
            elif email_taken_by_non_admin(email, exclude_user_id=member.user.id):
                messages.error(request, _('This email is already in use by another account.'))
            else:
                member.user.username = username
                member.user.email = email
                member.user.save()

                # Only allow role changes if user has permission
                # Admin can change any role, Parent can change Child roles
                if current_member.role == 'ADMIN':
                    valid_roles = {choice[0] for choice in FamilyMember.ROLES}
                    if role in valid_roles and role != 'ADMIN':
                        member.role = role
                        member.save()
                        messages.success(request, _('Member information updated successfully.'))
                    elif role == member.role:
                        messages.success(request, _('Member information updated successfully.'))
                    else:
                        messages.error(request, _('Invalid role selection.'))
                elif current_member.role == 'PARENT' and member.role == 'CHILD':
                    # Parents cannot change role, only edit name/email
                    messages.success(request, _('Member information updated successfully.'))
                elif current_member.id == member.id:
                    # User editing themselves cannot change role
                    messages.success(request, _('Profile updated successfully.'))
                else:
                    messages.success(request, _('Member information updated successfully.'))

                # Broadcast member update to all family members
                try:
                    from ..websocket_utils import WebSocketBroadcaster
                    member.refresh_from_db()
                    WebSocketBroadcaster.broadcast_member_updated(
                        member=member,
                        actor_user=request.user
                    )
                except Exception as e:
                    print(f"[WebSocket] Error broadcasting member update: {e}")

        elif action == 'change_password':
            # Block password changes in demo mode
            from django.conf import settings
            if getattr(settings, 'DEMO_MODE', False):
                messages.error(request, _('Password changes are disabled in demo mode.'))
                return redirect(redirect_url)

            # Check permission to change password
            if not can_change_password(current_member, member):
                messages.error(request, _("You do not have permission to change this user's password."))
                return redirect(redirect_url)

            new_password = request.POST.get('new_password') or ''
            confirm_password = request.POST.get('confirm_password') or ''

            if not new_password or new_password != confirm_password:
                messages.error(request, _('Passwords do not match.'))
            else:
                try:
                    validate_password(new_password, user=member.user)
                except ValidationError as exc:
                    for err in exc.messages:
                        messages.error(request, err)
                else:
                    member.user.set_password(new_password)
                    member.user.save()
                    messages.success(request, _('Password changed successfully.'))

    return redirect(redirect_url)


@login_required
@require_POST
def remove_member_view(request, member_id):
    """View (POST) to remove a member."""
    from ..permissions import can_delete_user
    from django.conf import settings

    # Block user deletion in demo mode
    if getattr(settings, 'DEMO_MODE', False):
        messages.error(request, _('User deletion is disabled in demo mode.'))
        query_period = request.GET.get('period')
        redirect_url = f"/settings/?period={query_period}" if query_period else "/settings/"
        return redirect(redirect_url)

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        messages.error(request, _('User is not associated with a family.'))
        return redirect('configuration')

    member_to_remove = get_object_or_404(FamilyMember, id=member_id, family=family)

    # Check permission to delete this user
    if not can_delete_user(current_member, member_to_remove):
        if current_member.id == member_to_remove.id:
            messages.error(request, _('You cannot remove yourself from the family.'))
        elif current_member.role == 'PARENT':
            messages.error(request, _('Parents can only remove CHILD users.'))
        else:
            messages.error(request, _('You do not have permission to remove this user.'))

        query_period = request.GET.get('period')
        redirect_url = f"/settings/?period={query_period}" if query_period else "/settings/"
        return redirect(redirect_url)

    username = member_to_remove.user.username
    family_id = member_to_remove.family.id
    member_id_to_remove = member_to_remove.id
    user_to_delete = member_to_remove.user

    # Delete FamilyMember first
    member_to_remove.delete()

    # Delete the User account (this also removes any other related data)
    removed_user_id = user_to_delete.id
    user_to_delete.delete()

    # Force-disconnect any active WebSocket connections held by the removed user
    try:
        from ..websocket_utils import WebSocketBroadcaster
        WebSocketBroadcaster.disconnect_user_sockets(removed_user_id)
    except Exception:
        pass

    messages.success(request, _('Member %(username)s has been removed from the family.') % {'username': username})

    # Broadcast member removal to all family members
    try:
        from ..websocket_utils import WebSocketBroadcaster
        WebSocketBroadcaster.broadcast_member_removed(
            member_id=member_id_to_remove,
            family_id=family_id,
            username=username,
            actor_user=request.user
        )
    except Exception as e:
        print(f"[WebSocket] Error broadcasting member removal: {e}")

    query_period = request.GET.get('period')
    redirect_url = f"/settings/?period={query_period}&tab=members" if query_period else "/settings/?tab=members"
    return redirect(redirect_url)


@login_required
def investments_view(request):
    """Investments screen: global grid (all currencies) plus one summary-card
    pair per currency that has investments (active silo first, v1.8.1).
    """
    family, current_member, _unused2 = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    # Block Child users from accessing investments
    if current_member.role == 'CHILD':
        messages.error(request, _("Child users cannot access investments."))
        return redirect('dashboard')

    from ..utils.currency_utils import get_active_currency, get_family_currencies
    from ..investments.registry import PLUGINS
    from ..views.views_utils import get_total_invested

    query_period = request.GET.get('period')
    start_date, end_date, _unused = get_current_period_dates(family, query_period)
    active_currency = get_active_currency(request, family)

    from collections import defaultdict
    from ..models import InvestmentAvailableBalance
    investments = list(Investment.objects.filter(family=family).order_by('name'))
    totals_by_currency = defaultdict(lambda: Decimal('0.00'))
    all_inv_currencies = set()
    for investment in investments:
        investment.plugin_label = str(investment.plugin.name) if investment.plugin else investment.plugin_code
        investment.currency_symbol = get_currency_symbol(investment.currency)
        if investment.currency:
            all_inv_currencies.add(investment.currency)
            totals_by_currency[investment.currency] += money_to_decimal(investment.balance)

    available_by_currency = {
        rec.currency: rec.amount
        for rec in InvestmentAvailableBalance.objects.filter(family=family)
    }

    # Summary cards: one pair per currency with investments or positive
    # available balance, active silo first.
    positive_available_currencies = {
        code for code, amt in available_by_currency.items() if amt > Decimal('0.00')
    }
    silo_currencies = sorted(all_inv_currencies | positive_available_currencies)
    ordered_silos = [active_currency] + [
        code for code in silo_currencies if code != active_currency]
    silo_summaries = [
        {
            'currency': code,
            'symbol': get_currency_symbol(code),
            'available_balance': available_by_currency.get(code, Decimal('0.00')),
            'total_invested': totals_by_currency[code].quantize(Decimal('0.01'), rounding=ROUND_DOWN),
        }
        for code in ordered_silos
    ]

    currency_symbols = {
        code: get_currency_symbol(code) for code in get_family_currencies(family)
    }
    for code in silo_currencies:
        currency_symbols.setdefault(code, get_currency_symbol(code))
    plugins_json = json.dumps([
        {
            'code': plugin.code,
            'name': str(plugin.name),
            'currency': plugin.currency,
            'group': str(plugin.group or plugin.currency),
        }
        for plugin in PLUGINS.values()
    ])

    context = {
        # Template iterates {% for item in investments %}; the previous
        # 'family_investments' key never matched it, so the grid always
        # rendered the empty placeholder (issue #44 comment 230, render fix).
        'investments': investments,
        'active_currency': active_currency,
        'start_date': start_date,
        'end_date': end_date,
        'currency_symbol': get_currency_symbol(active_currency),
        'silo_summaries': silo_summaries,
        'available_balance': silo_summaries[0]['available_balance'],
        'total_invested': silo_summaries[0]['total_invested'],
        'currency_symbols_json': json.dumps(currency_symbols),
        'plugins_json': plugins_json,
    }
    context.update(get_base_template_context(family, query_period, start_date))
    return render(request, 'finances/invest.html', context)


@login_required
def investment_detail_view(request, investment_id):
    """Investment detail: card data + full InvestmentEvent history (paged)."""
    family, current_member, _unused2 = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    # Block Child users from accessing investments
    if current_member.role == 'CHILD':
        messages.error(request, _("Child users cannot access investments."))
        return redirect('dashboard')

    investment = get_object_or_404(Investment, id=investment_id, family=family)
    investment.plugin_label = str(investment.plugin.name) if investment.plugin else investment.plugin_code
    investment.currency_symbol = get_currency_symbol(investment.currency)

    query_period = request.GET.get('period')
    start_date, _end_date, _unused = get_current_period_dates(family, query_period)

    from django.core.paginator import Paginator
    events_qs = investment.events.select_related('created_by').all()
    paginator = Paginator(events_qs, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    events = []
    for event in page_obj.object_list:
        if event.created_by:
            event.created_by_name = (
                event.created_by.get_full_name() or event.created_by.username
            )
        else:
            event.created_by_name = ''
        events.append(event)

    context = {
        'investment': investment,
        'events': events,
        'page': page_obj.number,
        'has_previous': page_obj.has_previous(),
        'has_next': page_obj.has_next(),
        'previous_page': page_obj.previous_page_number() if page_obj.has_previous() else None,
        'next_page': page_obj.next_page_number() if page_obj.has_next() else None,
    }
    context.update(get_base_template_context(family, query_period, start_date))
    return render(request, 'finances/investment_detail.html', context)


@login_required
def add_receipt_view(request):
    """Shortcut to add a recipe (redirects to the income group)."""
    family, current_member, _unused2 = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')
    if current_member.role == 'CHILD':
        messages.error(request, _('You do not have permission to access family income.'))
        return redirect('dashboard')
    query_period = request.GET.get('period')
    start_date, _unused1, _unused2 = get_current_period_dates(family, query_period)
    from ..utils.currency_utils import get_active_currency
    active_currency = get_active_currency(request, family)
    income_group = get_default_income_flow_group(family, request.user, start_date, currency=active_currency)
    
    redirect_url = f"?period={query_period}" if query_period else ""
    return redirect(f"/flow-group/{income_group.id}/edit/{redirect_url}")


@login_required
@require_POST
def investment_add_view(request):
    """View (POST-redirect) para adicionar investimento (provavelmente um formulário no investments_view)."""
    query_period = request.GET.get('period')
    redirect_url = f"/investments/?period={query_period}" if query_period else "/investments/"
    # A lógica de salvar está no 'investments_view'
    return redirect(redirect_url)


@login_required
@require_POST
def mark_admin_warning_seen(request):
    """
    Marks that the admin warning modal has been seen in this session.
    This prevents the modal from appearing again until the next login.
    """
    request.session['admin_warning_seen'] = True
    from django.http import JsonResponse
    return JsonResponse({'status': 'ok'})


def offline_view(request):
    """
    PWA offline page.
    Displayed when the server is unreachable and service worker serves cached offline.html.
    No authentication required as this is a fallback page.
    """
    return render(request, 'finances/offline.html')


# --- Shopping Lists Views ---

@login_required
def shop_lists_dashboard_view(request):
    """Dashboard showing all visible shopping lists."""
    family, current_member, family_members = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    from django.db.models import Count, Sum as DbSum
    shop_lists_qs = get_visible_shop_lists(family, current_member).annotate(
        item_count=Count('items'),
        total_amount=DbSum('items__amount')
    ).order_by('order', 'name')

    # Evaluate queryset once and attach total_amount_value to each instance.
    # Must convert to list — if we pass a QuerySet to the template, Django will
    # re-evaluate it during iteration, losing the dynamically set attributes.
    config = getattr(family, 'configuration', None)
    currency = config.base_currency if config else 'USD'

    shop_lists = list(shop_lists_qs)
    for sl in shop_lists:
        sl.total_amount_value = money_to_decimal(sl.total_amount)
        sl.currency_symbol = get_currency_symbol(sl.currency or currency)

    context = {
        'shop_lists': shop_lists,
        'current_member': current_member,
        'family_members': family_members,
        'currency_symbol': get_currency_symbol(currency),
        'is_child': current_member.role == 'CHILD',
    }
    start_date, _unused_end, _unused_label = get_current_period_dates(family, request.GET.get('period'))
    context.update(get_base_template_context(family, request.GET.get('period'), start_date))
    return render(request, 'finances/ShopListDashboard.html', context)


@login_required
def create_shop_list_view(request):
    """Create a new shopping list."""
    family, current_member, family_members = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    if request.method == 'POST':
        form = ShopListForm(request.POST, family=family, current_member=current_member)
        if form.is_valid():
            shop_list = form.save(commit=False)
            shop_list.family = family
            shop_list.owner = request.user
            shop_list.save()
            form.save_m2m()

            # v1.8.1 (T23): broadcast the new list so other clients see it
            # on the lists dashboard without a reload (the save above has
            # already committed).
            try:
                from ..websocket_utils import WebSocketBroadcaster
                WebSocketBroadcaster.broadcast_shoplist_created(
                    shop_list, actor_user=request.user)
            except Exception as e:
                print(f"[WebSocket] Broadcast error on shoplist create: {e}")

            return redirect('edit_shop_list', list_id=shop_list.id)
        elif request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'error': form.errors.as_json()}, status=400)
    else:
        from ..utils.currency_utils import get_active_currency
        form = ShopListForm(
            family=family, current_member=current_member,
            default_currency=get_active_currency(request, family))

    config = getattr(family, 'configuration', None)
    currency = config.base_currency if config else 'USD'

    context = {
        'form': form,
        'shop_list': ShopList(),
        'is_new': True,
        'current_member': current_member,
        'family_members': family_members,
        'current_user_id': request.user.id,
        'currency_symbol': get_currency_symbol(currency),
        'is_child': current_member.role == 'CHILD',
    }
    start_date, _unused_end, _unused_label = get_current_period_dates(family, request.GET.get('period'))
    context.update(get_base_template_context(family, request.GET.get('period'), start_date))
    return render(request, 'finances/ShopLists.html', context)


@login_required
def edit_shop_list_view(request, list_id):
    """Edit an existing shopping list."""
    family, current_member, family_members = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    shop_list = get_object_or_404(ShopList, id=list_id, family=family)

    if not can_access_shop_list(shop_list, current_member):
        messages.error(request, _("You don't have permission to access this list."))
        return redirect('shop_lists_dashboard')

    can_edit = (shop_list.owner == request.user or current_member.role in ['ADMIN', 'PARENT'])

    if request.method == 'POST':
        if not can_edit:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'error': _("You don't have permission to edit this list.")}, status=403)
            messages.error(request, _("You don't have permission to edit this list."))
            return redirect('edit_shop_list', list_id=shop_list.id)
        form = ShopListForm(request.POST, instance=shop_list, family=family, current_member=current_member)
        if form.is_valid():
            form.save()

            # v1.8.1 (T23): broadcast list metadata changes (name/sharing)
            # so other clients update their cards/rows without a reload.
            try:
                from ..websocket_utils import WebSocketBroadcaster
                WebSocketBroadcaster.broadcast_shoplist_updated(
                    shop_list, actor_user=request.user)
            except Exception as e:
                print(f"[WebSocket] Broadcast error on shoplist update: {e}")

            request.session.pop('pending_clone_id', None)
            return redirect('edit_shop_list', list_id=shop_list.id)
        elif request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'error': form.errors.as_json()}, status=400)
    else:
        form = ShopListForm(instance=shop_list, family=family, current_member=current_member)

    items = shop_list.items.all().order_by('order')
    total_amount = sum(money_to_decimal(item.amount) for item in items)
    total_realized = sum(money_to_decimal(item.amount) for item in items if item.realized)

    # Extract link domains for display
    from urllib.parse import urlparse
    for item in items:
        if item.link:
            parsed = urlparse(item.link)
            item.link_domain = parsed.netloc
        else:
            item.link_domain = ''

    is_just_cloned = str(request.session.get('pending_clone_id', '')) == str(shop_list.id)

    config = getattr(family, 'configuration', None)
    currency = shop_list.currency or (config.base_currency if config else 'USD')

    context = {
        'form': form,
        'shop_list': shop_list,
        'is_new': False,
        'can_edit_list': can_edit,
        'is_just_cloned': is_just_cloned,
        'items': items,
        'total_amount': total_amount,
        'total_realized': total_realized,
        'current_member': current_member,
        'family_members': family_members,
        'current_user_id': request.user.id,
        'currency_symbol': get_currency_symbol(currency),
        'is_child': current_member.role == 'CHILD',
    }
    start_date, _unused_end, _unused_label = get_current_period_dates(family, request.GET.get('period'))
    context.update(get_base_template_context(family, request.GET.get('period'), start_date))
    return render(request, 'finances/ShopLists.html', context)


@login_required
def whats_new_view(request):
    """Dedicated mobile-first What's New page showing release tutorials (v1.9.0)."""
    from ..whats_new_content import get_all_releases_for_user, get_latest_whats_new_version

    family, current_member, _unused = get_family_context(request.user, request=request)
    role = current_member.role if current_member else 'PARENT'
    all_releases = get_all_releases_for_user(role)

    requested_version = (request.GET.get('version') or get_latest_whats_new_version()).strip()
    selected_release = next((r for r in all_releases if r['version'] == requested_version), None)
    if selected_release is None and all_releases:
        selected_release = all_releases[0]

    context = {
        'all_releases': all_releases,
        'selected_release': selected_release,
        'current_member': current_member,
    }
    if family:
        start_date, _unused_end, _unused_label = get_current_period_dates(family, request.GET.get('period'))
        context.update(get_base_template_context(family, request.GET.get('period'), start_date))
    return render(request, 'finances/whats_new.html', context)