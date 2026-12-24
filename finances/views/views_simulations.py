"""Views and AJAX endpoints for Simulation Mode (strictly isolated sandbox).

All routes are restricted to ADMIN and PARENT roles. Every mutation affects
ONLY Simulation, SimulationFlowGroup, and SimulationTransaction. Real
Investment records are accessed strictly read-only.
"""

import json
from datetime import datetime as dt_datetime
from decimal import Decimal, InvalidOperation, ROUND_DOWN

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction as db_transaction
from django.db.models import Max
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from ..models import (
    EXPENSE_MAIN,
    FLOW_TYPE_INCOME,
    Investment,
    Simulation,
    SimulationFlowGroup,
    SimulationTransaction,
)
from ..utils.currency_utils import get_active_currency, get_default_currency
from ..utils.period_utils import get_current_period_dates
from ..utils.simulation_utils import (
    _unique_sim_group_name,
    clone_period_to_simulation,
    get_or_create_sim_income_group,
    get_readonly_investments_for_simulation,
    get_simulation_clone_options,
    get_simulation_dashboard_data,
    serialize_simulation_summary,
)
from .views_utils import (
    get_base_template_context,
    get_currency_symbol,
    get_family_context,
    money_to_decimal,
    normalize_decimal_input,
)


def _simulation_member_guard(request, ajax=False):
    """Return (family, current_member, error_response_or_redirect)."""
    family, current_member, _members = get_family_context(request.user)
    if not family or not current_member:
        if ajax:
            return None, None, JsonResponse({'error': _('User is not associated with a family.')}, status=403)
        return None, None, redirect('dashboard')
    if current_member.role == 'CHILD':
        if ajax:
            return None, None, JsonResponse({'error': _('Child users cannot access Simulation Mode.')}, status=403)
        messages.error(request, _('Child users cannot access Simulation Mode.'))
        return None, None, redirect('dashboard')
    return family, current_member, None


def _is_ajax(request):
    return request.headers.get('x-requested-with') == 'XMLHttpRequest'


def _touch_simulation(simulation):
    simulation.save(update_fields=['updated_at'])


def _parse_sim_decimal(value):
    if value is None or str(value).strip() == '':
        raise ValueError('Empty amount')
    return normalize_decimal_input(value).quantize(Decimal('0.01'), rounding=ROUND_DOWN)


def _serialize_sim_transaction(tx):
    return {
        'id': tx.id,
        'flow_group_id': tx.flow_group_id,
        'description': tx.description,
        'amount': str(tx.amount),
        'date': tx.date.strftime('%Y-%m-%d'),
        'date_short': tx.date.strftime('%d/%m'),
        'realized': bool(tx.realized),
        'member_name': tx.member_name,
        'is_investment_withdrawal': bool(tx.is_investment_withdrawal),
        'source_investment_id': tx.source_investment_id,
        'order': tx.order,
    }


def _serialize_sim_card(card):
    return {
        'id': card.id,
        'name': card.name,
        'due_day': card.due_day,
        'bill_paid': bool(card.bill_paid),
        'bill_total': str(getattr(card, 'bill_total', Decimal('0.00'))),
        'paid_total': str(getattr(card, 'paid_total', Decimal('0.00'))),
        'linked_groups_count': getattr(card, 'linked_groups_count', 0),
        'order': card.order,
    }


def _simulation_summary_payload(simulation):
    data = get_simulation_dashboard_data(simulation)
    return {
        'summary': serialize_simulation_summary(data['summary_totals']),
        'top_expenses': data['top_expenses'],
        'credit_cards': [_serialize_sim_card(c) for c in data['credit_cards']],
    }


# ============================================================
# Page Views
# ============================================================

@login_required
def simulations_list_view(request):
    """Main Simulation Mode screen: intro, simulation cards, and Add block."""
    family, _current_member, error = _simulation_member_guard(request, ajax=False)
    if error:
        return error

    query_period = request.GET.get('period')
    start_date, _end_date, _label = get_current_period_dates(family, query_period)
    active_currency = get_active_currency(request, family)

    simulations = list(Simulation.objects.filter(family=family).order_by('-updated_at', '-id'))
    cards = []
    for sim in simulations:
        data = get_simulation_dashboard_data(sim)
        cards.append({
            'simulation': sim,
            'currency_symbol': get_currency_symbol(sim.currency),
            'summary_totals': data['summary_totals'],
        })

    clone_options = get_simulation_clone_options(family)

    context = {
        'simulation_cards': cards,
        'clone_options_json': json.dumps(clone_options),
        'active_currency': active_currency,
        'currency_symbol': get_currency_symbol(active_currency),
        'hide_period_header': True,
    }
    context.update(get_base_template_context(family, query_period, start_date))
    return render(request, 'finances/simulations.html', context)


@login_required
def simulation_dashboard_view(request, sim_id):
    """Isolated dashboard view for a single Simulation."""
    family, _current_member, error = _simulation_member_guard(request, ajax=False)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    data = get_simulation_dashboard_data(simulation)
    currency_symbol = get_currency_symbol(simulation.currency)

    query_period = request.GET.get('period')
    start_date, _end_date, _label = get_current_period_dates(family, query_period)

    context = {
        'simulation': simulation,
        'expense_groups': data['expense_groups'],
        'credit_cards': data['credit_cards'],
        'income_transactions': data['income_transactions'],
        'income_group': data['income_group'],
        'summary_totals': data['summary_totals'],
        'top_expenses_json': json.dumps(data['top_expenses']),
        'currency_symbol': currency_symbol,
        'active_currency': simulation.currency,
        'today_date': timezone.localdate().strftime('%Y-%m-%d'),
        'hide_period_header': True,
    }
    context.update(get_base_template_context(family, query_period, start_date))
    return render(request, 'finances/simulation_dashboard.html', context)


@login_required
def simulation_flow_group_view(request, sim_id, group_id=None):
    """Create or edit a SimulationFlowGroup and manage its transactions."""
    family, _current_member, error = _simulation_member_guard(request, ajax=False)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    is_new = group_id is None
    flow_group = None
    if not is_new:
        flow_group = get_object_or_404(SimulationFlowGroup, id=group_id, simulation=simulation)

    available_cards = list(
        SimulationFlowGroup.objects.filter(
            simulation=simulation,
            is_credit_card=True,
            linked_card__isnull=True,
        ).order_by('order', 'name')
    )
    if flow_group:
        available_cards = [c for c in available_cards if c.id != flow_group.id]

    form_errors = []
    form_values = {}

    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()
        raw_budget = request.POST.get('budgeted_amount', '0')
        is_kids = request.POST.get('is_kids_group') == 'on'
        is_investment = request.POST.get('is_investment') == 'on'
        is_credit_card = request.POST.get('is_credit_card') == 'on'
        raw_due_day = (request.POST.get('due_day') or '').strip()
        raw_linked_card_id = (request.POST.get('linked_card') or '').strip()

        is_card_view = bool(flow_group and flow_group.is_card)
        if is_card_view:
            is_credit_card = True
            is_kids = False
            is_investment = False

        form_values = {
            'name': name,
            'budgeted_amount': raw_budget,
            'is_kids_group': is_kids,
            'is_investment': is_investment,
            'is_credit_card': is_credit_card,
            'due_day': raw_due_day,
            'linked_card': raw_linked_card_id,
        }

        if not name:
            form_errors.append(_('Group name is required.'))
        else:
            dup_qs = SimulationFlowGroup.objects.filter(simulation=simulation, name=name)
            if flow_group:
                dup_qs = dup_qs.exclude(id=flow_group.id)
            if dup_qs.exists():
                form_errors.append(_('A group with this name already exists in this simulation.'))

        budgeted_amount = Decimal('0.00')
        if not is_card_view and raw_budget != '':
            try:
                budgeted_amount = abs(_parse_sim_decimal(raw_budget))
            except (ValueError, InvalidOperation):
                form_errors.append(_('Invalid budgeted amount.'))

        due_day = None
        if is_card_view and raw_due_day:
            try:
                due_day_int = int(raw_due_day)
                if not 1 <= due_day_int <= 31:
                    raise ValueError('Range')
                due_day = due_day_int
            except (ValueError, TypeError):
                form_errors.append(_('Closing day must be a number between 1 and 31.'))

        # Mutually exclusive flags
        if sum([bool(is_kids), bool(is_investment), bool(is_credit_card)]) > 1:
            form_errors.append(_('Select only one special type: Kids, Investment, or Credit Card.'))

        linked_card = None
        if is_credit_card and not is_card_view and raw_linked_card_id:
            linked_card = SimulationFlowGroup.objects.filter(
                id=raw_linked_card_id,
                simulation=simulation,
                is_credit_card=True,
                linked_card__isnull=True,
            ).first()
            if not linked_card:
                form_errors.append(_('Invalid linked credit card.'))

        if not form_errors:
            with db_transaction.atomic():
                if is_new:
                    max_order = (
                        SimulationFlowGroup.objects.filter(simulation=simulation)
                        .aggregate(m=Max('order'))['m'] or 0
                    )
                    flow_group = SimulationFlowGroup.objects.create(
                        simulation=simulation,
                        name=name[:100],
                        group_type=EXPENSE_MAIN,
                        budgeted_amount=budgeted_amount,
                        is_kids_group=is_kids,
                        is_investment=is_investment,
                        is_credit_card=is_credit_card,
                        due_day=due_day,
                        linked_card=linked_card,
                        order=max_order + 1,
                    )
                    _touch_simulation(simulation)
                    messages.success(request, _('Simulation group created.'))
                    return redirect('simulation_edit_flow_group', sim_id=simulation.id, group_id=flow_group.id)
                else:
                    flow_group.name = name[:100]
                    if not is_card_view:
                        flow_group.budgeted_amount = budgeted_amount
                    if flow_group.group_type != FLOW_TYPE_INCOME:
                        flow_group.is_kids_group = is_kids
                        flow_group.is_investment = is_investment
                        flow_group.is_credit_card = is_credit_card
                        if is_card_view:
                            flow_group.due_day = due_day
                        else:
                            flow_group.linked_card = linked_card if is_credit_card else None
                    flow_group.save()
                    _touch_simulation(simulation)
                    messages.success(request, _('Simulation group saved.'))
                    return redirect('simulation_edit_flow_group', sim_id=simulation.id, group_id=flow_group.id)

    is_card_view = bool(flow_group and flow_group.is_card)
    transactions = []
    linked_transactions = []
    total_estimated = Decimal('0.00')
    total_realized = Decimal('0.00')
    budget_warning = False

    if flow_group:
        transactions = list(flow_group.transactions.all().order_by('order', '-date', 'id'))
        tx_sum = sum((t.amount for t in transactions), Decimal('0.00'))
        tx_realized_sum = sum((t.amount for t in transactions if t.realized), Decimal('0.00'))

        if is_card_view:
            for lg in flow_group.linked_groups.prefetch_related('transactions').order_by('order', 'name'):
                origin_url = reverse('simulation_edit_flow_group', args=[simulation.id, lg.id])
                for lt in lg.transactions.all().order_by('order', '-date', 'id'):
                    linked_transactions.append({
                        'transaction': lt,
                        'origin_group': lg,
                        'origin_url': origin_url,
                    })
                    tx_sum += lt.amount
                    if lt.realized:
                        tx_realized_sum += lt.amount
            total_estimated = tx_sum
            total_realized = tx_realized_sum
        else:
            budgeted = flow_group.budgeted_amount or Decimal('0.00')
            total_estimated = tx_sum
            total_realized = tx_realized_sum
            budget_warning = tx_sum > budgeted

    if not form_values and flow_group:
        form_values = {
            'name': flow_group.name,
            'budgeted_amount': str(flow_group.budgeted_amount),
            'is_kids_group': flow_group.is_kids_group,
            'is_investment': flow_group.is_investment,
            'is_credit_card': flow_group.is_credit_card,
            'due_day': '' if flow_group.due_day is None else str(flow_group.due_day),
            'linked_card': '' if not flow_group.linked_card_id else str(flow_group.linked_card_id),
        }

    currency_symbol = get_currency_symbol(simulation.currency)
    query_period = request.GET.get('period')
    start_date, _end_date, _label = get_current_period_dates(family, query_period)

    context = {
        'simulation': simulation,
        'flow_group': flow_group,
        'is_new': is_new,
        'is_card_view': is_card_view,
        'available_cards': available_cards,
        'transactions': transactions,
        'linked_transactions': linked_transactions,
        'total_estimated': total_estimated,
        'total_realized': total_realized,
        'budget_warning': budget_warning,
        'form_errors': form_errors,
        'form_values': form_values,
        'currency_symbol': currency_symbol,
        'active_currency': simulation.currency,
        'today_date': timezone.localdate().strftime('%Y-%m-%d'),
        'current_username': request.user.username,
        'hide_period_header': True,
    }
    context.update(get_base_template_context(family, query_period, start_date))
    return render(request, 'finances/simulation_flow_group.html', context)


# ============================================================
# AJAX Endpoints
# ============================================================

@login_required
@require_POST
def create_simulation_ajax(request):
    """AJAX: Create a new Simulation (blank or cloned from a period + currency)."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    try:
        data = json.loads(request.body)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': _('Simulation name is required.')}, status=400)

        source_period_raw = (data.get('source_period') or '').strip()
        requested_currency = (data.get('currency') or '').strip().upper()
        default_currency = get_default_currency(family)

        period_start_date = None
        period_label = ''
        clone_options = get_simulation_clone_options(family)

        if source_period_raw and source_period_raw != '__blank__':
            try:
                period_start_date = dt_datetime.strptime(source_period_raw, '%Y-%m-%d').date()
            except ValueError:
                return JsonResponse({'error': _('Invalid period selected.')}, status=400)

            matched = next(
                (p for p in clone_options['periods'] if p['value'] == source_period_raw),
                None,
            )
            if matched:
                period_label = matched['label']
                allowed_codes = [c['code'] for c in matched['currencies']]
                if requested_currency:
                    if requested_currency not in allowed_codes:
                        return JsonResponse({'error': _('Selected currency is not available for this period.')}, status=400)
                    currency = requested_currency
                else:
                    currency = allowed_codes[0] if allowed_codes else default_currency
            else:
                currency = requested_currency or default_currency
        else:
            allowed_codes = [c['code'] for c in clone_options['family_currencies']]
            if requested_currency and requested_currency in allowed_codes:
                currency = requested_currency
            elif allowed_codes:
                currency = allowed_codes[0]
            else:
                currency = default_currency

        simulation = clone_period_to_simulation(
            family=family,
            user=request.user,
            name=name,
            period_start_date=period_start_date,
            currency=currency,
            period_label=period_label,
        )
        return JsonResponse({
            'status': 'success',
            'simulation': {
                'id': simulation.id,
                'name': simulation.name,
                'currency': simulation.currency,
                'currency_symbol': get_currency_symbol(simulation.currency),
                'source_period_label': simulation.source_period_label,
                'url': reverse('simulation_dashboard', args=[simulation.id]),
            },
        })
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
def rename_simulation_ajax(request, sim_id):
    """AJAX: Rename a Simulation."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    try:
        data = json.loads(request.body)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': _('Simulation name is required.')}, status=400)
        simulation.name = name[:150]
        simulation.save(update_fields=['name', 'updated_at'])
        return JsonResponse({'status': 'success', 'id': simulation.id, 'name': simulation.name})
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
def delete_simulation_ajax(request, sim_id):
    """AJAX: Delete a Simulation and cascade its isolated groups/transactions."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    try:
        simulation.delete()
        return JsonResponse({'status': 'success', 'deleted_id': sim_id})
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
def simulation_summary_ajax(request, sim_id):
    """AJAX: Fetch fresh summary totals, chart data, and credit card states."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    payload = _simulation_summary_payload(simulation)
    return JsonResponse({'status': 'success', **payload})


@login_required
@require_POST
@db_transaction.atomic
def save_simulation_item_ajax(request, sim_id):
    """AJAX: Create or update a SimulationTransaction inside a Simulation."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    try:
        data = json.loads(request.body)
        flow_group_id = data.get('flow_group_id')
        tx_id = data.get('transaction_id')
        description = (data.get('description') or '').strip()
        amount_raw = data.get('amount')
        date_str = (data.get('date') or '').strip()
        realized = bool(data.get('realized', False))
        member_name = (data.get('member_name') or '').strip()

        if not description or amount_raw is None or str(amount_raw).strip() == '' or not date_str:
            return JsonResponse({'error': _('Description, Amount, and Date are required.')}, status=400)

        if flow_group_id:
            flow_group = get_object_or_404(SimulationFlowGroup, id=flow_group_id, simulation=simulation)
        else:
            flow_group = get_or_create_sim_income_group(simulation)

        try:
            amount = _parse_sim_decimal(amount_raw)
        except (ValueError, InvalidOperation):
            return JsonResponse({'error': _('Invalid amount format.')}, status=400)

        try:
            tx_date = dt_datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return JsonResponse({'error': _('Invalid date format.')}, status=400)

        is_new = not tx_id or str(tx_id) in ('0', 'NEW', '')
        if is_new:
            max_order = SimulationTransaction.objects.filter(flow_group=flow_group).aggregate(m=Max('order'))['m'] or 0
            tx = SimulationTransaction(
                flow_group=flow_group,
                order=max_order + 1,
                member_name=member_name or request.user.username,
            )
        else:
            tx = get_object_or_404(SimulationTransaction, id=tx_id, flow_group=flow_group)
            if member_name:
                tx.member_name = member_name

        tx.description = description[:255]
        # Allow negative amounts (refunds) only on credit card groups
        tx.amount = amount if flow_group.is_credit_card else abs(amount)
        tx.date = tx_date
        tx.realized = realized
        tx.save()
        _touch_simulation(simulation)

        summary_payload = _simulation_summary_payload(simulation)
        return JsonResponse({
            'status': 'success',
            'is_new': is_new,
            'transaction': _serialize_sim_transaction(tx),
            **summary_payload,
        })
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
@db_transaction.atomic
def delete_simulation_item_ajax(request, sim_id):
    """AJAX: Delete a SimulationTransaction."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    try:
        data = json.loads(request.body)
        tx_id = data.get('transaction_id')
        tx = get_object_or_404(
            SimulationTransaction,
            id=tx_id,
            flow_group__simulation=simulation,
        )
        tx.delete()
        _touch_simulation(simulation)
        summary_payload = _simulation_summary_payload(simulation)
        return JsonResponse({'status': 'success', 'deleted_id': tx_id, **summary_payload})
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
@db_transaction.atomic
def reorder_simulation_items_ajax(request, sim_id):
    """AJAX: Reorder SimulationTransactions within a group."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    try:
        data = json.loads(request.body)
        item_ids = data.get('item_ids') or []
        txs_by_id = {
            t.id: t for t in SimulationTransaction.objects.filter(
                id__in=item_ids,
                flow_group__simulation=simulation,
            )
        }
        to_update = []
        for index, raw_id in enumerate(item_ids):
            try:
                tx_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            tx = txs_by_id.get(tx_id)
            if tx is not None and tx.order != index:
                tx.order = index
                to_update.append(tx)
        if to_update:
            SimulationTransaction.objects.bulk_update(to_update, ['order'])
        _touch_simulation(simulation)
        return JsonResponse({'status': 'success'})
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
@db_transaction.atomic
def reorder_simulation_groups_ajax(request, sim_id):
    """AJAX: Reorder SimulationFlowGroups within a Simulation."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    try:
        data = json.loads(request.body)
        group_ids = data.get('group_ids') or []
        groups_by_id = {
            g.id: g for g in SimulationFlowGroup.objects.filter(
                id__in=group_ids,
                simulation=simulation,
            )
        }
        to_update = []
        for index, raw_id in enumerate(group_ids):
            try:
                gid = int(raw_id)
            except (TypeError, ValueError):
                continue
            group = groups_by_id.get(gid)
            if group is not None and group.order != index:
                group.order = index
                to_update.append(group)
        if to_update:
            SimulationFlowGroup.objects.bulk_update(to_update, ['order'])
        _touch_simulation(simulation)
        return JsonResponse({'status': 'success'})
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
@db_transaction.atomic
def delete_simulation_flow_group_ajax(request, sim_id, group_id):
    """AJAX: Delete a SimulationFlowGroup (and unlink any child groups if card container)."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    group = get_object_or_404(SimulationFlowGroup, id=group_id, simulation=simulation)
    try:
        if group.group_type == FLOW_TYPE_INCOME:
            return JsonResponse({'error': _('Cannot delete the simulation income group.')}, status=400)
        group.delete()
        _touch_simulation(simulation)
        summary_payload = _simulation_summary_payload(simulation)
        return JsonResponse({'status': 'success', 'deleted_id': group_id, **summary_payload})
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
@db_transaction.atomic
def toggle_simulation_kids_realized_ajax(request, sim_id, group_id):
    """AJAX: Toggle realized flag on a simulated Kids group."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    group = get_object_or_404(SimulationFlowGroup, id=group_id, simulation=simulation, is_kids_group=True)
    group.realized = not group.realized
    group.save(update_fields=['realized'])
    _touch_simulation(simulation)
    summary_payload = _simulation_summary_payload(simulation)
    return JsonResponse({'status': 'success', 'realized': group.realized, **summary_payload})


@login_required
@require_POST
@db_transaction.atomic
def create_simulation_card_ajax(request, sim_id):
    """AJAX: Create a simulated credit card container."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    try:
        data = json.loads(request.body)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': _('Card name is required.')}, status=400)
        if SimulationFlowGroup.objects.filter(simulation=simulation, name=name).exists():
            return JsonResponse({'error': _('A group or card with this name already exists in this simulation.')}, status=400)

        due_day = None
        raw_due = data.get('due_day')
        if raw_due is not None and str(raw_due).strip() != '':
            try:
                due_day = int(raw_due)
                if not 1 <= due_day <= 31:
                    raise ValueError('Range')
            except (ValueError, TypeError):
                return JsonResponse({'error': _('Due day must be a number between 1 and 31.')}, status=400)

        max_order = SimulationFlowGroup.objects.filter(
            simulation=simulation, is_credit_card=True, linked_card__isnull=True
        ).aggregate(m=Max('order'))['m'] or 0

        card = SimulationFlowGroup.objects.create(
            simulation=simulation,
            name=name[:100],
            group_type=EXPENSE_MAIN,
            budgeted_amount=Decimal('0.00'),
            is_credit_card=True,
            due_day=due_day,
            bill_paid=False,
            order=max_order + 1,
        )
        _touch_simulation(simulation)
        summary_payload = _simulation_summary_payload(simulation)
        return JsonResponse({
            'status': 'success',
            'card': {
                'id': card.id,
                'name': card.name,
                'due_day': card.due_day,
                'bill_paid': False,
                'bill_total': '0.00',
                'paid_total': '0.00',
                'url': reverse('simulation_edit_flow_group', args=[simulation.id, card.id]),
            },
            **summary_payload,
        })
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
@db_transaction.atomic
def update_simulation_card_ajax(request, sim_id, card_id):
    """AJAX: Update name/due_day of a simulated credit card."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    card = get_object_or_404(
        SimulationFlowGroup,
        id=card_id,
        simulation=simulation,
        is_credit_card=True,
        linked_card__isnull=True,
    )
    try:
        data = json.loads(request.body)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'error': _('Card name is required.')}, status=400)
        if SimulationFlowGroup.objects.filter(simulation=simulation, name=name).exclude(id=card.id).exists():
            return JsonResponse({'error': _('A group or card with this name already exists in this simulation.')}, status=400)

        due_day = None
        raw_due = data.get('due_day')
        if raw_due is not None and str(raw_due).strip() != '':
            try:
                due_day = int(raw_due)
                if not 1 <= due_day <= 31:
                    raise ValueError('Range')
            except (ValueError, TypeError):
                return JsonResponse({'error': _('Due day must be a number between 1 and 31.')}, status=400)

        card.name = name[:100]
        card.due_day = due_day
        card.save(update_fields=['name', 'due_day'])
        _touch_simulation(simulation)
        summary_payload = _simulation_summary_payload(simulation)
        return JsonResponse({'status': 'success', 'id': card.id, 'name': card.name, 'due_day': card.due_day, **summary_payload})
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)


@login_required
@require_POST
@db_transaction.atomic
def toggle_simulation_card_paid_ajax(request, sim_id, card_id):
    """AJAX: Toggle simulated bill_paid state on a simulation credit card."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    card = get_object_or_404(
        SimulationFlowGroup,
        id=card_id,
        simulation=simulation,
        is_credit_card=True,
        linked_card__isnull=True,
    )
    card.bill_paid = not card.bill_paid
    card.save(update_fields=['bill_paid'])
    _touch_simulation(simulation)
    summary_payload = _simulation_summary_payload(simulation)
    return JsonResponse({'status': 'success', 'card_id': card.id, 'bill_paid': card.bill_paid, **summary_payload})


@login_required
def list_simulation_readonly_investments_ajax(request, sim_id):
    """AJAX: Strictly read-only list of real family investments matching simulation.currency."""
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    investments = get_readonly_investments_for_simulation(family, simulation)
    return JsonResponse({
        'status': 'success',
        'currency': simulation.currency,
        'currency_symbol': get_currency_symbol(simulation.currency),
        'investments': investments,
    })


@login_required
@require_POST
@db_transaction.atomic
def simulate_investment_withdrawal_ajax(request, sim_id):
    """AJAX: Simulate withdrawing from a real Investment into the simulation's income.

    STRICT READ-ONLY GUARANTEE: The real Investment, InvestmentEvent, and
    InvestmentAvailableBalance models are NEVER modified.
    """
    if not _is_ajax(request):
        return HttpResponseBadRequest(_('Not an AJAX request.'))
    family, _member, error = _simulation_member_guard(request, ajax=True)
    if error:
        return error

    simulation = get_object_or_404(Simulation, id=sim_id, family=family)
    try:
        data = json.loads(request.body)
        investment_id = data.get('investment_id')
        amount_raw = data.get('amount')

        if not investment_id:
            return JsonResponse({'error': _('Select an investment.')}, status=400)

        try:
            amount = _parse_sim_decimal(amount_raw)
        except (ValueError, InvalidOperation):
            return JsonResponse({'error': _('Invalid amount format.')}, status=400)

        if amount <= Decimal('0.00'):
            return JsonResponse({'error': _('Amount must be greater than zero.')}, status=400)

        # Strictly read-only fetch of the real investment
        inv = Investment.objects.filter(
            id=investment_id,
            family=family,
            currency=simulation.currency,
        ).first()
        if not inv:
            return JsonResponse({'error': _('Investment not found for this currency.')}, status=404)

        readonly_list = get_readonly_investments_for_simulation(family, simulation)
        inv_info = next((item for item in readonly_list if item['id'] == inv.id), None)
        remaining = Decimal(inv_info['simulated_remaining']) if inv_info else money_to_decimal(inv.balance)

        if amount > remaining:
            return JsonResponse(
                {'error': _('Simulated withdrawal exceeds remaining simulated balance (%(remaining)s).') % {'remaining': remaining}},
                status=400,
            )

        income_group = get_or_create_sim_income_group(simulation)
        max_order = SimulationTransaction.objects.filter(flow_group=income_group).aggregate(m=Max('order'))['m'] or 0
        description = _("%(name)s — simulated withdrawal") % {'name': inv.name}

        tx = SimulationTransaction.objects.create(
            flow_group=income_group,
            description=description[:255],
            amount=amount,
            date=timezone.localdate(),
            realized=True,
            member_name=request.user.username,
            is_investment_withdrawal=True,
            source_investment_id=inv.id,
            order=max_order + 1,
        )
        _touch_simulation(simulation)

        summary_payload = _simulation_summary_payload(simulation)
        return JsonResponse({
            'status': 'success',
            'transaction': _serialize_sim_transaction(tx),
            'investments': get_readonly_investments_for_simulation(family, simulation),
            **summary_payload,
        })
    except Exception as e:
        return JsonResponse({'error': _('A server error occurred: %(error)s') % {'error': str(e)}}, status=500)
