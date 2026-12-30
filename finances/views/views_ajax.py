import json
import logging
import decimal
from decimal import Decimal, InvalidOperation
from datetime import datetime as dt_datetime
from datetime import date

from django.conf import settings
from django.http import Http404, JsonResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.contrib.auth.decorators import login_required
from django.utils.translation import gettext as _
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.db import transaction as db_transaction
from django.db.models import F, Q, Sum, Max
from django.shortcuts import get_object_or_404
from moneyed import Money
from ..utils.notifications_utils import (
    create_new_transaction_notification,
    create_overdue_notifications,
    create_overbudget_notifications
)

# Importações relativas do app (.. sobe um nível, de /views/ para /finances/)
from ..models import Transaction, FlowGroup, FamilyMember, BankBalance, ShopList, ShopListItem, FLOW_TYPE_INCOME, EXPENSE_SECONDARY
from ..models import FamilyCurrency, Investment, Period, CreditCardBillPayment
from ..utils import (
    current_period_has_data,
    copy_previous_period_data,
    get_current_period_dates,
    ensure_period_exists,
    get_period_currency,
    get_available_periods
)
from ..utils.currency_utils import (
    get_family_currencies,
    get_default_currency,
    can_add_currency,
)
from ..websocket_utils import WebSocketBroadcaster

# Importações de utils locais (mesmo pacote /views/)
from .views_utils import (
    get_family_context,
    can_access_flow_group,
    can_access_shop_list,
    get_currency_symbol,
    get_thousand_separator,
    get_decimal_separator,
    get_balance_summary,
    get_year_to_date_metrics,
    get_available_investment_balance,
    money_to_decimal,
    normalize_decimal_input
)


logger = logging.getLogger(__name__)


def _ajax_server_error(exc, include_status=False, fallback=None):
    logger.exception("[AJAX] Unexpected server error: %s", exc)
    msg = str(exc) if settings.DEBUG else (fallback or _('A server error occurred.'))
    payload = {'error': msg}
    if include_status:
        payload['status'] = 'error'
    return JsonResponse(payload, status=500)


@login_required
@require_POST
@db_transaction.atomic
def reorder_flow_items_ajax(request):
    """AJAX: Reorders transactions (items) within a FlowGroup."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))
    
    try:
        data = json.loads(request.body)
        items_data = data.get('items', [])
        
        if not items_data:
            return JsonResponse({'error': _('No items data provided.')}, status=400)

        payload_ids = [d.get('id') for d in items_data if d.get('id')]
        tx_rows = list(
            Transaction.objects.filter(
                id__in=payload_ids,
                flow_group__family=family
            ).select_related('flow_group')
        )
        group_ids = {t.flow_group_id for t in tx_rows}
        if len(group_ids) > 1:
            return JsonResponse(
                {'error': _('All items must belong to the same Flow Group.')},
                status=400
            )

        if tx_rows and can_access_flow_group(tx_rows[0].flow_group, current_member):
            txs_by_id = {t.id: t for t in tx_rows}
            to_update = []
            for item_data in items_data:
                item_id = item_data.get('id')
                new_order = item_data.get('order')
                if item_id and new_order is not None:
                    try:
                        tid = int(item_id)
                    except (TypeError, ValueError):
                        continue
                    tx = txs_by_id.get(tid)
                    if tx is not None and tx.order != new_order:
                        tx.order = new_order
                        to_update.append(tx)
            if to_update:
                Transaction.objects.bulk_update(to_update, ['order'])
                updated_ids = [t.id for t in to_update]

                def _broadcast_flow_items_reordered():
                    reordered_items = Transaction.objects.filter(
                        id__in=updated_ids, flow_group__family=family
                    ).order_by('order')
                    if not reordered_items.exists():
                        return
                    first = reordered_items.first()
                    broadcast_data = {
                        'currency': (first.flow_group.currency if first.flow_group else '') or '',
                        'flow_group_id': first.flow_group_id,
                        'items': [
                            {'id': t.id, 'order': t.order}
                            for t in reordered_items
                        ],
                    }
                    try:
                        child_ids = WebSocketBroadcaster._flowgroup_child_recipient_ids(first.flow_group) if first.flow_group else []
                        WebSocketBroadcaster.broadcast_to_adults_and_children(
                            family_id=family.id,
                            child_member_ids=child_ids,
                            message_type='flowgroup_items_reordered',
                            data=broadcast_data,
                            actor_user=request.user
                        )
                    except Exception as e:
                        print(f"[WebSocket] Broadcast error on flow items reorder: {e}")

                db_transaction.on_commit(_broadcast_flow_items_reordered)

        return JsonResponse({'status': 'success'})
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


def _is_post_closing_next_bill_tx(family, flow_group, tx_date):
    """True when ``tx_date`` falls after ``flow_group``'s cycle closing date."""
    if (
        tx_date is None
        or not flow_group.is_credit_card
        or flow_group.linked_card_id is not None
        or flow_group.due_day is None
    ):
        return False
    from ..utils.credit_card_utils import get_bill_closing_date, uses_cycle_model
    if not uses_cycle_model(family, flow_group.period_start_date):
        return False
    closing_date = get_bill_closing_date(flow_group.due_day, flow_group.period_start_date)
    return bool(closing_date is not None and tx_date > closing_date)


@login_required
@require_POST
@db_transaction.atomic
def save_flow_item_ajax(request):
    """AJAX: Saves or updates a transaction (item)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    try:
        data = json.loads(request.body)
        
        flow_group_id = data.get('flow_group_id')
        transaction_id = data.get('transaction_id') 
        description = data.get('description')
        amount_str = data.get('amount')
        date_str = data.get('date')
        member_id = data.get('member_id')
        realized = data.get('realized', False)
        is_child_manual = data.get('is_child_manual', False)
        is_child_expense = data.get('is_child_expense', False)
        is_fixed = bool(data.get('is_fixed', False))
        recurrence_total_raw = data.get('recurrence_total', None)
        recurrence_current_raw = data.get('recurrence_current', None)
        
        from django.conf import settings as django_settings
        _dbg = getattr(django_settings, 'DEBUG', False)
        if _dbg:
            print(f"[DEBUG] save_flow_item_ajax called - transaction_id: {transaction_id}, type: {type(transaction_id)}")
        
        if not all([flow_group_id, description, amount_str, date_str]):
            return JsonResponse({'error': _('Missing required fields.')}, status=400)
        
        flow_group = get_object_or_404(FlowGroup, id=flow_group_id, family=family)
        # Item currency follows the group's silo; legacy (empty) groups fall
        # back to the period currency.
        currency = flow_group.currency or get_period_currency(family, flow_group.period_start_date)
        
        try:
            # Frontend sends locale-formatted values (e.g., "1.234,56" for PT-BR, "1,234.56" for EN)
            # normalize_decimal_input handles locale-aware parsing
            amount = normalize_decimal_input(amount_str)
            if _dbg:
                print(f"[DEBUG] Amount normalized: {amount} from input: '{amount_str}'")
        except (ValueError, decimal.InvalidOperation, InvalidOperation) as e:
            return JsonResponse({'error': _('Invalid amount format: %(amount)s') % {'amount': amount_str}}, status=400)
            
        date = dt_datetime.strptime(date_str, '%Y-%m-%d').date()
        
        is_child_manual_income_save = (
            current_member.role == 'CHILD'
            and flow_group.group_type == FLOW_TYPE_INCOME
        )
        if not is_child_manual_income_save and not can_access_flow_group(flow_group, current_member):
            return HttpResponseForbidden(_("You don't have permission to edit this group."))

        # Determinar se é nova transação ou edição
        is_new = False
        if not transaction_id or transaction_id == '0' or transaction_id == 'NEW' or transaction_id is None:
            is_new = True
            if _dbg:
                print(f"[DEBUG] New transaction detected")
        else:
            if _dbg:
                print(f"[DEBUG] Updating existing transaction: {transaction_id}")
            
        old_flow_group = None
        old_date = None
        old_was_investment = False
        old_realized = False
        old_amount = Decimal('0.00')
        old_currency = currency.strip().upper() if currency else ''
        if is_new:
            # Nova transação
            max_order = Transaction.objects.filter(flow_group=flow_group).aggregate(max_order=Max('order'))['max_order']
            new_order = (max_order or 0) + 1
            transaction = Transaction(flow_group=flow_group, order=new_order)
            
            if current_member.role == 'CHILD':
                member = current_member
            elif member_id:
                member = get_object_or_404(FamilyMember, id=member_id, family=family)
            else:
                member = current_member
            transaction.member = member
        else:
            # Atualização de transação existente
            if (
                flow_group.is_credit_card
                and flow_group.linked_card_id is None
            ):
                from ..utils.credit_card_utils import _get_cycle_card_pool_copies, uses_cycle_model
                if uses_cycle_model(family, flow_group.period_start_date):
                    transaction = get_object_or_404(
                        Transaction,
                        id=transaction_id,
                        flow_group__in=_get_cycle_card_pool_copies(flow_group),
                    )
                else:
                    transaction = get_object_or_404(Transaction, id=transaction_id, flow_group=flow_group)
            else:
                transaction = get_object_or_404(Transaction, id=transaction_id, flow_group=flow_group)

            if is_child_manual_income_save and (
                not transaction.is_child_manual_income
                or transaction.member_id != current_member.id
            ):
                return HttpResponseForbidden(_("You don't have permission to edit this income entry."))

            if not can_access_flow_group(transaction.flow_group, current_member):
                return HttpResponseForbidden(_("You don't have permission to edit transactions in this group."))

            if current_member.role == 'CHILD' and flow_group.is_kids_group and (
                not transaction.is_child_expense or transaction.member_id != current_member.id
            ):
                return HttpResponseForbidden(_("You don't have permission to edit this entry."))

            old_flow_group = transaction.flow_group
            old_date = transaction.date
            from ..utils.investment_utils import resolve_flowgroup_currency
            old_was_investment = bool(transaction.flow_group.is_investment)
            old_realized = bool(transaction.realized)
            old_amount = transaction.amount.amount if transaction.amount is not None else Decimal('0.00')
            old_currency = resolve_flowgroup_currency(family, transaction.flow_group)
            if current_member.role == 'CHILD':
                transaction.member = current_member
            elif member_id:
                member = get_object_or_404(FamilyMember, id=member_id, family=family)
                transaction.member = member

        # Backend-first lock enforcement for closed/paid credit card bills (check target and source copy)
        if flow_group.is_credit_card:
            from ..utils.credit_card_utils import is_card_bill_locked
            target_locked = is_card_bill_locked(flow_group, family, flow_group.period_start_date)
            source_locked = (
                not is_new
                and transaction.flow_group_id != flow_group.id
                and is_card_bill_locked(transaction.flow_group, family, transaction.flow_group.period_start_date)
            )
            if target_locked or source_locked:
                is_next_bill_only = (
                    not source_locked
                    and _is_post_closing_next_bill_tx(family, flow_group, date)
                    and (is_new or _is_post_closing_next_bill_tx(family, flow_group, old_date))
                )
                if not is_next_bill_only:
                    if current_member.role == 'CHILD':
                        return HttpResponseForbidden(
                            _("Only Parents and Admins can edit a closed credit card bill.")
                        )
                    if not data.get('allow_closed_edit'):
                        return JsonResponse(
                            {'error': _('This bill is closed. Click Edit Bill to make corrections.')},
                            status=400,
                        )

        # Enforce CHILD accounting locks (cannot flip is_child_expense or create recurring items)
        if current_member.role == 'CHILD':
            is_fixed = False
            if flow_group.is_kids_group:
                transaction.is_child_expense = True

        transaction.description = description
        # Allow negative amounts for Credit Card groups (refunds), use abs() for other types
        if flow_group.is_credit_card:
            money_obj = Money(amount, currency)
        else:
            money_obj = Money(abs(amount), currency)
        if _dbg:
            print(f"[DEBUG] Creating Money object - Decimal: {amount}, Currency: {currency}, Money.amount: {money_obj.amount}, is_credit_card: {flow_group.is_credit_card}")
        transaction.amount = money_obj
        transaction.date = date
        transaction.realized = realized
        transaction.is_fixed = is_fixed
        if is_fixed:
            if recurrence_total_raw is not None:
                try:
                    rec_total = int(recurrence_total_raw)
                except (TypeError, ValueError):
                    return JsonResponse({'error': _('Invalid recurrence total.')}, status=400)
                if not 0 <= rec_total <= 120:
                    return JsonResponse({'error': _('Recurrence total must be between 0 and 120.')}, status=400)
            else:
                rec_total = getattr(transaction, 'recurrence_total', 0) or 0

            if rec_total > 0:
                if recurrence_current_raw is not None:
                    try:
                        rec_current = int(recurrence_current_raw)
                    except (TypeError, ValueError):
                        return JsonResponse({'error': _('Invalid recurrence installment number.')}, status=400)
                else:
                    rec_current = getattr(transaction, 'recurrence_current', 0) or 1
                rec_current = max(1, min(rec_current, rec_total))
            else:
                rec_current = 0
            transaction.recurrence_total = rec_total
            transaction.recurrence_current = rec_current
        else:
            transaction.recurrence_total = 0
            transaction.recurrence_current = 0

        if is_child_manual_income_save:
            transaction.is_child_manual_income = True

        if is_child_expense and current_member.role == 'CHILD' and flow_group.group_type != FLOW_TYPE_INCOME:
            transaction.is_child_expense = True
        
        transaction.save()

        bill_bucket = 'current'
        moved_to_next_bill = False
        moved_direction = ''
        next_bill_label = ''
        next_bill_url = ''
        target_flow_group = transaction.flow_group
        old_bill_month = None
        new_bill_month = None

        if (
            flow_group.is_credit_card
            and flow_group.linked_card_id is None
            and flow_group.due_day is not None
        ):
            from ..utils.credit_card_utils import (
                _bill_label, _bill_url, _get_cycle_card_pool_copies,
                find_cycle_copy_for_bill_month, get_billing_period,
                get_cycle_bill_month, has_next_period_card_copy,
                uses_cycle_model,
            )
            if uses_cycle_model(family, flow_group.period_start_date):
                current_bill_month = get_cycle_bill_month(
                    flow_group.due_day, flow_group.period_start_date)
                new_bill_month = get_billing_period(date, flow_group.due_day)
                if old_date is not None:
                    old_bill_month = get_billing_period(old_date, flow_group.due_day)

                if new_bill_month == current_bill_month:
                    bill_bucket = 'current'
                    if transaction.flow_group_id != flow_group.id:
                        transaction.flow_group = flow_group
                        transaction.save(update_fields=['flow_group'])
                    target_flow_group = flow_group
                else:
                    target_copy = find_cycle_copy_for_bill_month(flow_group, new_bill_month)
                    if target_copy is not None and target_copy.id != flow_group.id:
                        if transaction.flow_group_id != target_copy.id:
                            transaction.flow_group = target_copy
                            transaction.save(update_fields=['flow_group'])
                        moved_to_next_bill = True
                        moved_direction = (
                            'next' if (current_bill_month and new_bill_month > current_bill_month)
                            else 'previous'
                        )
                        target_flow_group = target_copy
                        next_bill_label = _bill_label(family, target_copy.period_start_date)
                        next_bill_url = _bill_url(target_copy)
                        bill_bucket = (
                            'next' if (current_bill_month and new_bill_month > current_bill_month)
                            else 'current'
                        )
                    elif current_bill_month and new_bill_month > current_bill_month:
                        if has_next_period_card_copy(flow_group, flow_group.period_start_date):
                            latest_copy = _get_cycle_card_pool_copies(flow_group).last()
                            if latest_copy is not None and latest_copy.id != flow_group.id:
                                if transaction.flow_group_id != latest_copy.id:
                                    transaction.flow_group = latest_copy
                                    transaction.save(update_fields=['flow_group'])
                                moved_to_next_bill = True
                                moved_direction = 'next'
                                target_flow_group = latest_copy
                                next_bill_label = _bill_label(family, latest_copy.period_start_date)
                                next_bill_url = _bill_url(latest_copy)
                                bill_bucket = 'next'
                            else:
                                bill_bucket = 'next'
                        else:
                            bill_bucket = 'next'
                    else:
                        bill_bucket = 'legacy_migration'

        groups_to_sync = {flow_group}
        if old_flow_group is not None:
            groups_to_sync.add(old_flow_group)
        if target_flow_group is not None:
            groups_to_sync.add(target_flow_group)
        if (
            flow_group.is_credit_card
            and flow_group.linked_card_id is None
            and flow_group.due_day is not None
        ):
            from ..utils.credit_card_utils import find_cycle_copy_for_bill_month
            for bill_m in (old_bill_month, new_bill_month):
                if bill_m is not None:
                    copy_for_bill = find_cycle_copy_for_bill_month(flow_group, bill_m)
                    if copy_for_bill is not None:
                        groups_to_sync.add(copy_for_bill)
        for sync_group in groups_to_sync:
            _sync_card_bill_after_item_change(family, sync_group)

        # Keep stored Available Investment Balance in sync with realized investment items
        from ..utils.investment_utils import adjust_available_balance, resolve_flowgroup_currency
        old_contrib = old_amount if (old_was_investment and old_realized and old_amount > 0) else Decimal('0.00')
        new_currency = resolve_flowgroup_currency(family, target_flow_group)
        new_amount = transaction.amount.amount
        new_contrib = (
            new_amount
            if (target_flow_group.is_investment and transaction.realized and new_amount > 0)
            else Decimal('0.00')
        )
        if old_currency == new_currency:
            if new_contrib != old_contrib:
                adjust_available_balance(family, new_currency, new_contrib - old_contrib, user=request.user)
        else:
            if old_contrib > 0:
                adjust_available_balance(family, old_currency, -old_contrib, user=request.user)
            if new_contrib > 0:
                adjust_available_balance(family, new_currency, new_contrib, user=request.user)

        if _dbg:
            print(f"[DEBUG] Transaction saved with ID: {transaction.id}")
            print(f"[DEBUG] After save - transaction.amount.amount: {transaction.amount.amount}")

        # Real-time WebSocket broadcast
        try:
            def broadcast_changes():
                if is_new:
                    WebSocketBroadcaster.broadcast_transaction_created(
                        transaction=transaction,
                        actor_user=request.user
                    )
                else:
                    WebSocketBroadcaster.broadcast_transaction_updated(
                        transaction=transaction,
                        actor_user=request.user
                    )

                # Also broadcast FlowGroup update to update Dashboard totals
                WebSocketBroadcaster.broadcast_flowgroup_updated(
                    flowgroup=flow_group,
                    actor_user=request.user
                )
                if target_flow_group.id != flow_group.id:
                    WebSocketBroadcaster.broadcast_flowgroup_updated(
                        flowgroup=target_flow_group,
                        actor_user=request.user
                    )

            db_transaction.on_commit(broadcast_changes)
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")
            import traceback
            traceback.print_exc()

        # Criar notificação SEMPRE (para novas transações e edições)
        if _dbg:
            print(f"[DEBUG] Attempting to create notification for transaction {transaction.id}")
            print(f"[DEBUG] Current member: {current_member.user.username} (ID: {current_member.id})")
            print(f"[DEBUG] FlowGroup: {flow_group.name} (ID: {flow_group.id})")
            print(f"[DEBUG] Is new transaction: {is_new}, Is edit: {not is_new}")

        try:
            # Wrap notification creation in a nested atomic block with savepoint.
            # Use savepoint to isolate database errors without breaking the outer transaction.
            with db_transaction.atomic():
                # ✅ NEW_TRANSACTION notification - notifica outros membros sobre edição/criação
                notif_count = create_new_transaction_notification(
                    transaction=transaction,
                    exclude_member=current_member,
                    is_edit=(not is_new)  # True se é edição, False se é nova
                )
                if _dbg:
                    print(f"[DEBUG] New transaction notification created: {notif_count}")

                # ❌ REMOVED: Overdue and overbudget checks
                # These should ONLY run via the scheduler at midnight, not on every transaction save.
                # Checking the entire family on every edit is inefficient and creates unnecessary notifications.
                # The scheduler (notification_scheduler.py) handles these checks daily.

        except db_transaction.DatabaseError as e:
            # Database-level error (constraint violation, integrity error, etc.)
            # Log error but don't fail the main transaction
            print(f"[ERROR] Database error creating notification: {e}")
            import traceback
            traceback.print_exc()
            # The savepoint will be rolled back automatically, outer transaction continues
        except Exception as e:
            # Other Python exceptions
            print(f"[ERROR] Error creating notification: {e}")
            import traceback
            traceback.print_exc()

        config = getattr(family, 'configuration', None)
        if config:
            from ..utils.currency_utils import ensure_period_exists_cached
            start_date, end_date, _unused = get_current_period_dates(family, target_flow_group.period_start_date.strftime('%Y-%m-%d'))
            ensure_period_exists_cached(family, start_date, end_date, config.period_type)

        amount_value = str(transaction.amount.amount)
        currency_code = transaction.amount.currency.code
        currency_symbol = get_currency_symbol(currency_code)

        return JsonResponse({
            'status': 'success',
            'transaction_id': transaction.id,
            'description': transaction.description,
            'amount': amount_value,
            'currency': currency_code,
            'currency_symbol': currency_symbol,
            'date': transaction.date.strftime('%Y-%m-%d'),
            'member_id': transaction.member.id,
            'member_name': transaction.member.user.username,
            'realized': transaction.realized,
            'is_fixed': transaction.is_fixed,
            'recurrence_total': transaction.recurrence_total,
            'recurrence_current': transaction.recurrence_current,
            'bill_bucket': bill_bucket,
            'moved_to_next_bill': moved_to_next_bill,
            'moved_direction': moved_direction,
            'next_bill_label': next_bill_label,
            'next_bill_url': next_bill_url,
            'target_flow_group_id': target_flow_group.id,
            # Full payload in the same shape as the WebSocket broadcast, so the
            # actor's client can render the row immediately without waiting
            # for (or depending on) the broadcast (issue #41).
            'transaction': WebSocketBroadcaster.transaction_payload(transaction),
        })

    except ValueError as e:
        return JsonResponse({'error': _('Invalid data format: %(error)s') % {'error': str(e)}}, status=400)
    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        print(f"[ERROR] Error in save_flow_item_ajax: {error_trace}")
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def delete_flow_item_ajax(request):
    """AJAX: Deletes a transaction (item)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest("Not an AJAX request.")

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden("User is not associated with a family.")

    try:
        data = json.loads(request.body)
        transaction_id = data.get('transaction_id')

        if not transaction_id:
            return JsonResponse({'error': _('Missing transaction_id.')}, status=400)

        transaction = get_object_or_404(Transaction, id=transaction_id, flow_group__family=family)

        if current_member.role == 'CHILD' and transaction.flow_group.group_type == FLOW_TYPE_INCOME:
            if not transaction.is_child_manual_income or transaction.member_id != current_member.id:
                return HttpResponseForbidden(_("You don't have permission to delete this income entry."))
        elif not can_access_flow_group(transaction.flow_group, current_member):
            return HttpResponseForbidden(_("You don't have permission to delete from this group."))
        elif current_member.role == 'CHILD' and transaction.flow_group.is_kids_group and (
            not transaction.is_child_expense or transaction.member_id != current_member.id
        ):
            return HttpResponseForbidden(_("You don't have permission to delete this entry."))

        if transaction.flow_group.is_credit_card:
            from ..utils.credit_card_utils import is_card_bill_locked
            if is_card_bill_locked(transaction.flow_group, family, transaction.flow_group.period_start_date):
                if not _is_post_closing_next_bill_tx(family, transaction.flow_group, transaction.date):
                    if current_member.role == 'CHILD':
                        return HttpResponseForbidden(
                            _("Only Parents and Admins can edit a closed credit card bill.")
                        )
                    if not data.get('allow_closed_edit'):
                        return JsonResponse(
                            {'error': _('This bill is closed. Click Edit Bill to make corrections.')},
                            status=400,
                        )

        # Store data before deleting
        from ..utils.investment_utils import adjust_available_balance, resolve_flowgroup_currency
        family_id = transaction.flow_group.family.id
        flow_group = transaction.flow_group
        tx_date = transaction.date
        is_investment = transaction.flow_group.is_investment
        is_income = transaction.flow_group.group_type == 'INCOME'
        was_realized = bool(transaction.realized)
        tx_amount = transaction.amount.amount if transaction.amount is not None else Decimal('0.00')
        tx_currency = resolve_flowgroup_currency(family, flow_group)

        transaction.delete()
        if is_investment and was_realized and tx_amount > 0:
            adjust_available_balance(family, tx_currency, -tx_amount, user=request.user)
        delete_sync_groups = {flow_group}
        card_ref = flow_group.linked_card if flow_group.linked_card_id else (
            flow_group if flow_group.is_credit_card else None
        )
        if card_ref is not None and card_ref.due_day is not None:
            from ..utils.credit_card_utils import (
                find_cycle_copy_for_bill_month, get_billing_period, uses_cycle_model,
            )
            if uses_cycle_model(family, flow_group.period_start_date):
                bill_copy = find_cycle_copy_for_bill_month(
                    card_ref, get_billing_period(tx_date, card_ref.due_day))
                if bill_copy is not None:
                    delete_sync_groups.add(bill_copy)
        for sync_group in delete_sync_groups:
            _sync_card_bill_after_item_change(family, sync_group)

        # Real-time WebSocket broadcast
        try:
            def broadcast_delete():
                WebSocketBroadcaster.broadcast_transaction_deleted(
                    transaction_id=transaction_id,
                    family_id=family_id,
                    is_investment=is_investment,
                    is_income=is_income,
                    actor_user=request.user
                )

                # Also broadcast FlowGroup update to update Dashboard totals
                for sync_group in delete_sync_groups:
                    WebSocketBroadcaster.broadcast_flowgroup_updated(
                        flowgroup=sync_group,
                        actor_user=request.user
                    )

            db_transaction.on_commit(broadcast_delete)
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        return JsonResponse({'status': 'success', 'transaction_id': transaction_id})

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


def _sync_card_bill_after_item_change(family, flow_group):
    """Keep closed legacy card budgets and paid cycle totals aligned after edits."""
    if not flow_group.is_credit_card:
        return
    from ..utils.credit_card_utils import (
        _card_currency_code, get_card_bill_total, get_card_cycle_start,
        get_payment_amount, uses_cycle_model,
    )
    if not uses_cycle_model(family, flow_group.period_start_date):
        if flow_group.closed:
            total_actual = Transaction.objects.filter(
                flow_group=flow_group
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
            currency = flow_group.budgeted_amount.currency.code
            flow_group.budgeted_amount = Money(total_actual, currency)
            flow_group.save(update_fields=['budgeted_amount'])
        return

    card = flow_group.linked_card if flow_group.linked_card_id else (
        flow_group if flow_group.is_card else None
    )
    if card is None:
        return
    currency_code = _card_currency_code(card)
    payment = CreditCardBillPayment.objects.filter(
        family=family,
        card_name=card.name,
        currency=currency_code,
        bill_month=card.period_start_date,
    ).first()
    if payment is not None:
        new_total = get_card_bill_total(card, card.period_start_date)
        if payment.amount != new_total:
            payment.amount = new_total
            payment.save(update_fields=['amount'])

    cycle_start = get_card_cycle_start(family)
    if cycle_start is not None and card.period_start_date == cycle_start:
        for legacy_payment in CreditCardBillPayment.objects.filter(
            family=family,
            card_name=card.name,
            currency=currency_code,
            bill_month__lt=cycle_start,
        ):
            new_legacy_total = get_payment_amount(family, legacy_payment)
            if legacy_payment.amount != new_legacy_total:
                legacy_payment.amount = new_legacy_total
                legacy_payment.save(update_fields=['amount'])


@login_required
@require_POST
@db_transaction.atomic
def toggle_kids_group_realized_ajax(request):
    """AJAX: Toggles the 'realized' status of a Kids group (allowance)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role not in ['ADMIN', 'PARENT']:
        return HttpResponseForbidden(_("Only Parents and Admins can mark Kids groups as realized."))

    try:
        data = json.loads(request.body)
        flow_group_id = data.get('flow_group_id')
        new_realized_status = data.get('realized', False)

        if not flow_group_id:
            return JsonResponse({'error': _('Missing flow_group_id.')}, status=400)

        flow_group = get_object_or_404(FlowGroup, id=flow_group_id, family=family)

        if not flow_group.is_kids_group:
            return JsonResponse({'error': _('Can only toggle realized for Kids groups.')}, status=400)

        flow_group.realized = new_realized_status
        flow_group.save()

        # Real-time WebSocket broadcast
        try:
            db_transaction.on_commit(lambda: WebSocketBroadcaster.broadcast_flowgroup_updated(
                flowgroup=flow_group,
                actor_user=request.user
            ))
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        budget_value = str(flow_group.budgeted_amount.amount)

        return JsonResponse({
            'status': 'success',
            'flow_group_id': flow_group.id,
            'realized': flow_group.realized,
            'budget': budget_value
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def toggle_credit_card_closed_ajax(request):
    """AJAX: Toggles the 'closed' status of a Credit Card group."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role not in ['ADMIN', 'PARENT']:
        return HttpResponseForbidden(_("Only Parents and Admins can mark Credit Card groups as closed."))

    try:
        data = json.loads(request.body)
        flow_group_id = data.get('flow_group_id')
        new_closed_status = data.get('closed', False)

        if not flow_group_id:
            return JsonResponse({'error': _('Missing flow_group_id.')}, status=400)

        flow_group = get_object_or_404(FlowGroup, id=flow_group_id, family=family)
        if not can_access_flow_group(flow_group, current_member):
            return HttpResponseForbidden(_("You don't have permission to access this credit card."))

        if not flow_group.is_credit_card:
            return JsonResponse({'error': _('Can only toggle closed for Credit Card groups.')}, status=400)

        from ..utils.credit_card_utils import uses_cycle_model
        if uses_cycle_model(family, flow_group.period_start_date):
            return JsonResponse(
                {'error': _('Use the Paid button to settle bills in this cycle.')},
                status=400,
            )

        flow_group.closed = new_closed_status

        # Legacy v1.7.X behavior: closing marks all transactions in this group
        # as realized and sets budgeted_amount to the sum of its transactions.
        if new_closed_status:
            from django.db.models import Sum
            transactions_updated = Transaction.objects.filter(
                flow_group=flow_group
            ).update(realized=True)

            total_actual = Transaction.objects.filter(
                flow_group=flow_group
            ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

            currency = flow_group.budgeted_amount.currency.code
            flow_group.budgeted_amount = Money(total_actual, currency)
        else:
            transactions_updated = 0

        flow_group.save()
        budget_value = str(flow_group.budgeted_amount.amount)

        # Real-time WebSocket broadcast
        try:
            db_transaction.on_commit(lambda: WebSocketBroadcaster.broadcast_flowgroup_updated(
                flowgroup=flow_group,
                actor_user=request.user
            ))
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        return JsonResponse({
            'status': 'success',
            'flow_group_id': flow_group.id,
            'closed': flow_group.closed,
            'budget': budget_value,
            'transactions_updated': transactions_updated
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


def _serialize_credit_card(card):
    """Serialize a card (container FlowGroup) for JSON responses."""
    return {
        'id': card.id,
        'name': card.name,
        'due_day': card.due_day,
        'card_last4': getattr(card, 'card_last4', '') or '',
        'card_brand': getattr(card, 'card_brand', '') or '',
        'is_shared': card.is_shared,
        'closed': card.closed,
        'order': card.order,
        'period_start_date': card.period_start_date.isoformat(),
    }


@login_required
def list_credit_card_closed_cycles_ajax(request):
    """AJAX: Payable per-cycle bills of a card for the Paid toggle modal."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role == 'CHILD':
        return HttpResponseForbidden(_("Access denied."))

    card_id = request.GET.get('card_id')
    if not card_id:
        return JsonResponse({'error': _('Missing card_id.')}, status=400)
    card = get_object_or_404(
        FlowGroup, id=card_id, family=family,
        is_credit_card=True, linked_card__isnull=True)
    if not can_access_flow_group(card, current_member):
        return HttpResponseForbidden(_("You don't have permission to access this credit card."))

    from ..utils.credit_card_utils import (
        _bill_label, get_card_bill_payment, get_payable_bills,
        serialize_bill, serialize_card_bill_payment, uses_cycle_model,
    )

    period_raw = request.GET.get('period')
    if period_raw:
        try:
            paid_in_period = date.fromisoformat(str(period_raw))
        except ValueError:
            return JsonResponse({'error': _('Invalid period.')}, status=400)
        # Normalize mid-period dates (e.g. 2026-12-24) to the canonical period start date
        paid_in_period, _unused_end, _unused_label = get_current_period_dates(
            family, paid_in_period.isoformat()
        )
    else:
        paid_in_period = card.period_start_date

    if not uses_cycle_model(family, paid_in_period):
        return JsonResponse(
            {'error': _('This period uses the legacy Closed credit card mode.')},
            status=400,
        )

    bills = get_payable_bills(card, family, paid_in_period)
    own_payment = get_card_bill_payment(family, card, paid_in_period)
    return JsonResponse({
        'status': 'success',
        'card_id': card.id,
        'card_name': card.name,
        'paid_in_period': paid_in_period.isoformat(),
        'paid_in_label': _bill_label(family, paid_in_period),
        'bills': [serialize_bill(family, b) for b in bills],
        'own_bill_paid': (
            serialize_card_bill_payment(own_payment, family)
            if (own_payment and own_payment.paid_in_period != paid_in_period)
            else None
        ),
    })


@login_required
@require_POST
@db_transaction.atomic
def mark_credit_card_bill_paid_ajax(request):
    """AJAX: Sets the paid bills recorded in ``paid_in_period`` (toggle/multi/revert).

    Registry-only: no FlowGroup/transaction is created and no bank balance
    is touched. Amounts are computed server-side from each bill copy.
    """
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role not in ['ADMIN', 'PARENT']:
        return HttpResponseForbidden(
            _("Only Parents and Admins can register bill payments."))

    try:
        data = json.loads(request.body)
        card_id = data.get('card_id')
        paid_in_period_raw = data.get('paid_in_period')

        if not card_id or not paid_in_period_raw:
            return JsonResponse({'error': _(
                'Missing card_id or paid_in_period.')}, status=400)

        card = get_object_or_404(
            FlowGroup, id=card_id, family=family,
            is_credit_card=True, linked_card__isnull=True)
        if not can_access_flow_group(card, current_member):
            return HttpResponseForbidden(_("You don't have permission to access this credit card."))

        try:
            paid_in_period = date.fromisoformat(str(paid_in_period_raw))
        except ValueError:
            return JsonResponse({'error': _(
                'Invalid payment period.')}, status=400)
        # Normalize mid-period dates (e.g. 2026-12-24) to the canonical period start date
        paid_in_period, _unused_end, _unused_label = get_current_period_dates(
            family, paid_in_period.isoformat()
        )

        from ..utils.credit_card_utils import (
            build_card_cycle_context, set_bill_payments, uses_cycle_model,
        )

        if not uses_cycle_model(family, paid_in_period):
            return JsonResponse({'error': _(
                'This period uses the legacy Closed credit card mode.')},
                status=400)

        if 'bill_periods' in data:
            raw_periods = data.get('bill_periods')
            if not isinstance(raw_periods, list):
                return JsonResponse(
                    {'error': _('bill_periods must be a list.')}, status=400)
        else:
            single = data.get('bill_period') or data.get('bill_month')
            raw_periods = [single] if single else []

        parsed_periods = []
        for raw in raw_periods:
            try:
                parsed_periods.append(date.fromisoformat(str(raw)))
            except ValueError:
                return JsonResponse(
                    {'error': _('Invalid bill period.')}, status=400)

        try:
            created, removed = set_bill_payments(
                card, family, paid_in_period, parsed_periods, user=request.user)
        except ValueError:
            return JsonResponse(
                {'error': _('One or more selected bills are not payable in this period.')},
                status=400)

        cycle_ctx = build_card_cycle_context(card, family, paid_in_period)

        db_transaction.on_commit(
            lambda: WebSocketBroadcaster.broadcast_credit_card_bill_paid(
                card=card,
                paid_in_period=paid_in_period,
                cycle_context=cycle_ctx,
                actor_user=request.user,
            )
        )

        return JsonResponse({
            'status': 'success',
            'card_id': card.id,
            'paid_in_period': paid_in_period.isoformat(),
            'created': [d.isoformat() for d in created],
            'removed': [d.isoformat() for d in removed],
            'card_cycle': cycle_ctx,
        })

    except json.JSONDecodeError:
        return JsonResponse({'error': _('Invalid JSON body.')}, status=400)
    except Exception as e:
        return JsonResponse({'error': _(
            'A server error occurred: %(error)s') % {'error': str(e)}},
            status=500)


def _validate_credit_card_payload(family, data, exclude_id=None):
    """Validate shared fields for card create/update.

    Returns (name, due_day, is_shared, budget_decimal, assigned_ids, error_response).
    error_response is None when validation passes.
    """
    name = (data.get('name') or '').strip()
    if not name:
        return None, None, None, None, None, JsonResponse(
            {'error': _('Card name is required.')}, status=400)

    due_day_raw = data.get('due_day')
    try:
        due_day = int(due_day_raw)
    except (TypeError, ValueError):
        return None, None, None, None, None, JsonResponse(
            {'error': _('Due day must be a number between 1 and 28.')}, status=400)
    if not 1 <= due_day <= 28:
        return None, None, None, None, None, JsonResponse(
            {'error': _('Due day must be a number between 1 and 28.')}, status=400)

    is_shared = bool(data.get('is_shared', False))

    budget_str = data.get('budgeted_amount')
    budget_decimal = Decimal('0.00')
    if budget_str not in (None, ''):
        try:
            budget_decimal = normalize_decimal_input(budget_str)
        except (ValueError, decimal.InvalidOperation, InvalidOperation):
            return None, None, None, None, None, JsonResponse(
                {'error': _('Invalid amount format: %(amount)s') % {'amount': budget_str}},
                status=400)

    assigned_ids = data.get('assigned_member_ids') or []
    if is_shared and assigned_ids:
        valid_ids = set(FamilyMember.objects.filter(
            family=family, id__in=assigned_ids
        ).values_list('id', flat=True))
        assigned_ids = [aid for aid in assigned_ids if aid in valid_ids]

    return name, due_day, is_shared, budget_decimal, assigned_ids, None


def _validate_card_identifiers(data):
    """Validate optional card_last4 and card_brand fields (v1.9.0)."""
    last4 = (data.get('card_last4') or '').strip()
    if last4 and (len(last4) != 4 or not last4.isdigit()):
        return '', '', JsonResponse(
            {'error': _('Last 4 digits must be exactly 4 numeric digits.')}, status=400)
    brand = (data.get('card_brand') or '').strip().upper()
    valid_brands = {code for code, _label in FlowGroup.CARD_BRAND_CHOICES}
    if brand not in valid_brands:
        return '', '', JsonResponse(
            {'error': _('Invalid card brand.')}, status=400)
    return last4, brand, None


@login_required
@require_POST
@db_transaction.atomic
def create_credit_card_ajax(request):
    """AJAX: Creates a credit card (container FlowGroup) for the current period."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role not in ['ADMIN', 'PARENT']:
        return HttpResponseForbidden(_("Only Parents and Admins can manage credit cards."))

    try:
        data = json.loads(request.body)
        name, due_day, is_shared, budget_decimal, assigned_ids, error = \
            _validate_credit_card_payload(family, data)
        if error is not None:
            return error

        card_last4, card_brand, id_error = _validate_card_identifiers(data)
        if id_error is not None:
            return id_error

        start_date, end_date, _unused_label = get_current_period_dates(family)

        # Card belongs to the requester's active currency silo (v1.8.0)
        from ..utils.currency_utils import get_active_currency
        currency = get_active_currency(request, family)

        if FlowGroup.objects.filter(
            family=family, name=name, period_start_date=start_date,
            currency=currency
        ).exists():
            return JsonResponse(
                {'error': _('A Flow Group with the name \'%(name)s\' already exists in this period.') % {'name': name}},
                status=400)

        from ..utils.credit_card_utils import uses_cycle_model
        if uses_cycle_model(family, start_date):
            budget_decimal = Decimal('0.00')

        card = FlowGroup.objects.create(
            family=family,
            owner=request.user,
            name=name,
            group_type=EXPENSE_SECONDARY,
            budgeted_amount=Money(budget_decimal, currency),
            period_start_date=start_date,
            currency=currency,
            is_shared=is_shared,
            is_credit_card=True,
            due_day=due_day,
            card_last4=card_last4,
            card_brand=card_brand,
            closed=False,
            is_recurring=True,
            order=0
        )

        if is_shared:
            if assigned_ids:
                card.assigned_members.set(
                    FamilyMember.objects.filter(family=family, id__in=assigned_ids))
            else:
                parents_admins = FamilyMember.objects.filter(
                    family=family, role__in=['ADMIN', 'PARENT'])
                card.assigned_members.set(parents_admins)
            if not card.assigned_members.filter(user=request.user).exists():
                card.assigned_members.add(current_member)

        # Real-time WebSocket broadcast
        try:
            db_transaction.on_commit(lambda: WebSocketBroadcaster.broadcast_flowgroup_created(
                flowgroup=card,
                actor_user=request.user
            ))
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        return JsonResponse({
            'status': 'success',
            'credit_card': _serialize_credit_card(card)
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def update_credit_card_ajax(request):
    """AJAX: Updates name, due_day and sharing of a credit card."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role not in ['ADMIN', 'PARENT']:
        return HttpResponseForbidden(_("Only Parents and Admins can manage credit cards."))

    try:
        data = json.loads(request.body)
        card_id = data.get('credit_card_id')
        if not card_id:
            return JsonResponse({'error': _('Missing credit_card_id.')}, status=400)

        card = get_object_or_404(FlowGroup, id=card_id, family=family)
        if not can_access_flow_group(card, current_member):
            return HttpResponseForbidden(_("You don't have permission to access this credit card."))
        if not card.is_card:
            return JsonResponse({'error': _('This Flow Group is not a credit card.')}, status=400)

        name, due_day, is_shared, budget_decimal, assigned_ids, error = \
            _validate_credit_card_payload(family, data, exclude_id=card.id)
        if error is not None:
            return error

        if 'card_last4' in data or 'card_brand' in data:
            id_payload = {
                'card_last4': data.get('card_last4', card.card_last4),
                'card_brand': data.get('card_brand', card.card_brand),
            }
            card_last4, card_brand, id_error = _validate_card_identifiers(id_payload)
            if id_error is not None:
                return id_error
        else:
            card_last4, card_brand = card.card_last4, card.card_brand

        # Bug 3.1 (v1.8.0): the due day of a closed bill is locked. Only the
        # Dashboard's global bill-edit flow (source='bill_edit') may change it.
        from ..utils.credit_card_utils import is_card_bill_locked
        if is_card_bill_locked(card, family, card.period_start_date) and due_day != card.due_day and data.get('source') != 'bill_edit':
            return JsonResponse(
                {'error': _('The due day of a closed bill can only be changed through the bill edit on the Dashboard.')},
                status=400)

        # Name collision is scoped to the card's own currency silo (v1.8.0)
        duplicate = FlowGroup.objects.filter(
            family=family, name=name,
            period_start_date=card.period_start_date,
            currency=card.currency
        ).exclude(id=card.id).exists()
        if duplicate:
            return JsonResponse(
                {'error': _('A Flow Group with the name \'%(name)s\' already exists in this period.') % {'name': name}},
                status=400)

        old_name = card.name
        card.name = name
        card.due_day = due_day
        card.card_last4 = card_last4
        card.card_brand = card_brand
        card.is_shared = is_shared

        if is_shared:
            if assigned_ids:
                card.assigned_members.set(
                    FamilyMember.objects.filter(family=family, id__in=assigned_ids))
            else:
                parents_admins = FamilyMember.objects.filter(
                    family=family, role__in=['ADMIN', 'PARENT'])
                card.assigned_members.set(parents_admins)
            if not card.assigned_members.filter(user=request.user).exists():
                card.assigned_members.add(current_member)
        else:
            card.assigned_members.clear()

        card.save()

        # Propagate card identifiers to current and future copies of the card identity
        FlowGroup.objects.filter(
            family=family,
            name=name,
            currency=card.currency,
            is_credit_card=True,
            linked_card__isnull=True,
            period_start_date__gte=card.period_start_date,
        ).exclude(id=card.id).update(card_last4=card_last4, card_brand=card_brand)

        if old_name != name:
            CreditCardBillPayment.objects.filter(
                family=family,
                card_name=old_name,
                currency=card.currency,
                bill_month=card.period_start_date,
            ).update(card_name=name)

        # Real-time WebSocket broadcast
        try:
            db_transaction.on_commit(lambda: WebSocketBroadcaster.broadcast_credit_card_updated(
                card=card,
                actor_user=request.user
            ))
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        return JsonResponse({
            'status': 'success',
            'credit_card': _serialize_credit_card(card)
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
def list_credit_cards_ajax(request):
    """AJAX: Lists the family's credit cards for a period (default: current)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role == 'CHILD':
        return HttpResponseForbidden(_("Access denied."))

    try:
        query_period = request.GET.get('period')
        start_date, end_date, _unused_label = get_current_period_dates(family, query_period)

        cards = FlowGroup.objects.filter(
            family=family,
            period_start_date=start_date,
            is_credit_card=True,
            linked_card__isnull=True
        ).order_by('order', 'name')

        # Restrict to the viewed period's currency silo (v1.8.1: past periods
        # of a removed currency stay reachable)
        from ..utils.currency_utils import resolve_view_currency, flowgroup_currency_q
        active_currency = resolve_view_currency(request, family, query_period)
        cards = cards.filter(flowgroup_currency_q(family, active_currency))

        from ..utils.credit_card_utils import (
            get_card_bill_total, get_card_mode, get_card_next_bill_total,
            get_card_cycle_start, _get_cycle_pool_transactions,
        )

        card_mode = get_card_mode(family, start_date)
        include_totals = request.GET.get('include_totals') == '1'
        serialized = []
        shared_cycle_start = get_card_cycle_start(family) if include_totals else None
        if include_totals:
            from ..utils.credit_card_utils import (
                is_card_bill_overdue, build_card_cycle_context
            )
            from django.db.models import Count
            from ..models import AmazonSyncItem
            amazon_pending_map = {}
            queue_statuses = ('PENDING_LAST_CLOSED', 'CONFLICT_DUPLICATE', 'CONFLICT_CURRENCY', 'CONFLICT_REFUND')
            for row in (
                AmazonSyncItem.objects.filter(family=family, status__in=queue_statuses)
                .values('target_card_name', 'target_card_currency')
                .annotate(cnt=Count('id'))
            ):
                amazon_pending_map[(row['target_card_name'], row['target_card_currency'])] = row['cnt']
        for card in cards:
            if not can_access_flow_group(card, current_member):
                continue
            card_data = _serialize_credit_card(card)
            if include_totals:
                pool_txs = _get_cycle_pool_transactions(card, cycle_start=shared_cycle_start)
                bill_total = get_card_bill_total(card, start_date, pool_txs=pool_txs, cycle_start=shared_cycle_start)
                next_total = get_card_next_bill_total(card, start_date, pool_txs=pool_txs, cycle_start=shared_cycle_start)
                card_data['bill_total'] = str(bill_total)
                card_data['next_bill_total'] = str(next_total) if next_total is not None else None
                card_data['bill_overdue'] = is_card_bill_overdue(card, start_date)
                card_data['amazon_pending_count'] = amazon_pending_map.get((card.name, card.currency), 0)
                if card_mode == 'cycle':
                    card_data['over_budget'] = False
                    card_data['budgeted_amount'] = '0.00'
                else:
                    budgeted = money_to_decimal(card.budgeted_amount)
                    card_data['over_budget'] = bool(budgeted) and bill_total > budgeted
                    card_data['budgeted_amount'] = str(budgeted)
                card_data.update(build_card_cycle_context(card, family, start_date, pool_txs=pool_txs, cycle_start=shared_cycle_start))
            serialized.append(card_data)

        return JsonResponse({
            'status': 'success',
            'period_start_date': start_date.isoformat(),
            'card_mode': card_mode,
            'credit_cards': serialized
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def reorder_flow_groups_ajax(request):
    """AJAX: Reorders FlowGroups on the dashboard."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))
    
    try:
        data = json.loads(request.body)
        groups_data = data.get('groups', [])
        
        if not groups_data:
            return JsonResponse({'error': _('No groups data provided.')}, status=400)
        
        affected_ids = [g.get('id') for g in groups_data if g.get('id')]
        groups_by_id = {
            g.id: g for g in FlowGroup.objects.filter(id__in=affected_ids, family=family)
            .prefetch_related('assigned_members', 'assigned_children')
        }
        to_update = []
        for group_data in groups_data:
            group_id = group_data.get('id')
            new_order = group_data.get('order')
            if group_id and new_order is not None:
                try:
                    gid = int(group_id)
                except (TypeError, ValueError):
                    continue
                flow_group = groups_by_id.get(gid)
                if flow_group and can_access_flow_group(flow_group, current_member):
                    if flow_group.order != new_order:
                        flow_group.order = new_order
                        to_update.append(flow_group)
        if to_update:
            FlowGroup.objects.bulk_update(to_update, ['order'])

            # Only broadcast groups that the caller actually updated
            updated_ids = [g.id for g in to_update]
            reordered_groups = FlowGroup.objects.filter(
                id__in=updated_ids, family=family
            ).order_by('order')
            broadcast_data = {
                'currency': reordered_groups.first().currency if reordered_groups.exists() else '',
                'groups': [
                    {'id': g.id, 'order': g.order, 'currency': g.currency}
                    for g in reordered_groups
                ],
            }
            try:
                WebSocketBroadcaster.broadcast_to_adults(
                    family_id=family.id,
                    message_type='flowgroup_reordered',
                    data=broadcast_data,
                    actor_user=request.user
                )
            except Exception as e:
                print(f"[WebSocket] Broadcast error on FlowGroup reorder: {e}")

        return JsonResponse({'status': 'success'})
        
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def reorder_income_items_ajax(request):
    """AJAX: Reorders Income items on the dashboard."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    try:
        data = json.loads(request.body)
        items_data = data.get('items', [])

        if not items_data:
            return JsonResponse({'error': _('No items data provided.')}, status=400)

        affected_ids = [d.get('id') for d in items_data if d.get('id')]
        items_by_id = {
            t.id: t for t in Transaction.objects.filter(
                id__in=affected_ids,
                flow_group__family=family,
                flow_group__group_type='INCOME'
            ).select_related('member__user', 'flow_group')
        }
        to_update = []
        for item_data in items_data:
            item_id = item_data.get('id')
            new_order = item_data.get('order')

            if item_id and new_order is not None:
                try:
                    tid = int(item_id)
                except (TypeError, ValueError):
                    continue
                income_item = items_by_id.get(tid)
                if income_item:
                    can_reorder = (
                        current_member.role == 'ADMIN'
                        or (income_item.member and income_item.member.user_id == request.user.id)
                    )
                    if can_reorder and income_item.order != new_order:
                        income_item.order = new_order
                        to_update.append(income_item)

        if to_update:
            Transaction.objects.bulk_update(to_update, ['order'])
            updated_ids = [t.id for t in to_update]

            def _broadcast_income_items_reordered():
                reordered_items = list(
                    Transaction.objects.filter(
                        id__in=updated_ids,
                        flow_group__family=family,
                        flow_group__group_type='INCOME'
                    ).select_related('flow_group').order_by('order')
                )
                if not reordered_items:
                    return
                first = reordered_items[0]
                broadcast_data = {
                    'currency': (first.flow_group.currency if first.flow_group else '') or '',
                    'items': [
                        {'id': t.id, 'order': t.order}
                        for t in reordered_items
                    ],
                }
                try:
                    WebSocketBroadcaster.broadcast_to_adults(
                        family_id=family.id,
                        message_type='income_items_reordered',
                        data=broadcast_data,
                        actor_user=request.user
                    )
                except Exception as e:
                    print(f"[WebSocket] Broadcast error on income items reorder: {e}")

            db_transaction.on_commit(_broadcast_income_items_reordered)

        return JsonResponse({'status': 'success'})

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def delete_flow_group_view(request, group_id):
    """AJAX: Deletes a FlowGroup and all its transactions."""
    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return JsonResponse({'error': _('User is not associated with a family.')}, status=403)

    try:
        flow_group = get_object_or_404(FlowGroup, id=group_id, family=family)

        if flow_group.owner != request.user and current_member.role != 'ADMIN':
            return JsonResponse({'error': _('Permission denied.')}, status=403)

        group_name = flow_group.name
        group_id_str = str(flow_group.id)
        family_id = flow_group.family.id
        delete_child_ids = WebSocketBroadcaster._flowgroup_child_recipient_ids(flow_group)

        # Steps 1-3: unmark the recurring chain so nothing is recreated later
        from ..recurring_utils import suppress_group_recreation
        suppress_group_recreation(family, flow_group)

        from ..utils.investment_utils import (
            adjust_available_balance,
            flowgroup_realized_investment_total,
            resolve_flowgroup_currency,
        )
        inv_total = Decimal('0.00')
        group_currency = ''
        if flow_group.is_investment:
            inv_total = flowgroup_realized_investment_total(flow_group)
            group_currency = resolve_flowgroup_currency(family, flow_group)

        # Step 4: Now safely delete the FlowGroup
        flow_group.delete()
        if inv_total > 0:
            adjust_available_balance(family, group_currency, -inv_total, user=request.user)
        from ..recurring_utils import invalidate_recurring_cache
        invalidate_recurring_cache(family_id)

        # Real-time WebSocket broadcast scoped to authorized recipients only
        try:
            WebSocketBroadcaster.broadcast_to_adults_and_children(
                family_id=family_id,
                child_member_ids=delete_child_ids,
                message_type='flowgroup_deleted',
                data={'id': group_id_str, 'name': group_name},
                actor_user=request.user
            )
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        return JsonResponse({
            'status': 'success',
            'message': _("Flow Group '%(name)s' and all its data have been deleted.") % {'name': group_name}
        })
        
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def copy_previous_period_ajax(request):
    """AJAX: Copies data from the previous period to the current one."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))
    
    if current_member.role not in ['ADMIN', 'PARENT']:
        return HttpResponseForbidden(_("Only Admins and Parents can copy period data."))
    
    try:
        if current_period_has_data(family):
            return JsonResponse({'error': _('Current period already has data. Cannot copy.')}, status=400)

        from datetime import timedelta as _timedelta
        from ..utils.period_utils import calculate_period_for_date

        start_date, end_date, _unused = get_current_period_dates(family)
        previous_day = start_date - _timedelta(days=1)
        config = getattr(family, 'configuration', None)
        period_type = config.period_type if config else 'M'
        starting_day = config.starting_day if config else 1
        base_date = config.base_date if config else start_date
        previous_start, _prev_end = calculate_period_for_date(
            family, previous_day, period_type,
            starting_day=starting_day, base_date=base_date
        )

        result = copy_previous_period_data(family, previous_start, start_date, end_date)

        # v1.8.1 (T20): tell other clients viewing the target period that
        # data was just imported so they refresh. Deferred to on_commit:
        # this view is atomic and the broadcast must never fire for a
        # rolled-back copy.
        config = getattr(family, 'configuration', None)

        def _broadcast_period_data_imported():
            try:
                WebSocketBroadcaster.broadcast_to_family(
                    family_id=family.id,
                    message_type='period_data_imported',
                    data={
                        'period_start': start_date.strftime('%Y-%m-%d'),
                        'period_end': end_date.strftime('%Y-%m-%d'),
                        'groups_copied': result['groups_copied'],
                        'transactions_copied': result['transactions_copied'],
                        'currency': config.base_currency if config else '',
                    },
                    actor_user=request.user
                )
            except Exception as e:
                print(f"[WebSocket] Broadcast error on period data imported: {e}")

        db_transaction.on_commit(_broadcast_period_data_imported)

        return JsonResponse({
            'status': 'success',
            'groups_copied': result['groups_copied'],
            'transactions_copied': result['transactions_copied'],
            'message': _("Copied %(groups)s groups and %(transactions)s transactions.") % {
                'groups': result['groups_copied'],
                'transactions': result['transactions_copied']
            }
        })
        
    except Exception as e:
        return _ajax_server_error(e, fallback=_('Error copying period.'))


@login_required
def check_period_empty_ajax(request):
    """AJAX: Checks if the current period is empty (to show the copy button)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))
    
    try:
        has_data = current_period_has_data(family)
        
        return JsonResponse({
            'status': 'success',
            'has_data': has_data,
            'can_copy': not has_data and current_member.role in ['ADMIN', 'PARENT']
        })
        
    except Exception as e:
        return _ajax_server_error(e, fallback=_('Error checking period.'))


@login_required
def get_periods_ajax(request):
    """AJAX: Returns the available time periods in JSON format."""
    family, _unused1, _unused2 = get_family_context(request.user, request=request)
    if not family:
        return JsonResponse({'error': 'User is not associated with a family.'}, status=403)
    
    periods = get_available_periods(family)
    
    periods_data = [{
        'label': p['label'],
        'value': p['value'],
        'is_current': p['is_current'],
        'has_data': p['has_data']
    } for p in periods]
    
    return JsonResponse({'periods': periods_data})


@login_required
@require_POST
def save_bank_balance_ajax(request):
    """AJAX: Saves a bank balance entry."""
    try:
        data = json.loads(request.body)
        
        family, current_member, _unused2 = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)
        if current_member.role == 'CHILD':
            return JsonResponse({'status': 'error', 'error': _('Access denied.')}, status=403)
        
        description = data.get('description', '').strip()
        amount_str = data.get('amount', '0')
        date_str = data.get('date')
        member_id = data.get('member_id')
        period_start_date_str = data.get('period_start_date')
        balance_id = data.get('id')

        # Frontend sends locale-formatted values - use normalize_decimal_input for parsing
        amount = normalize_decimal_input(amount_str)

        date = dt_datetime.strptime(date_str, '%Y-%m-%d').date()
        period_start_date = dt_datetime.strptime(period_start_date_str, '%Y-%m-%d').date()

        member = None
        if member_id and member_id != 'null':
            member = FamilyMember.objects.get(id=member_id, family=family)

        # Bank balances live in the requester's active currency silo (v1.8.0)
        from ..utils.currency_utils import get_active_currency
        currency = get_active_currency(request, family)
        money_amount = Money(amount, currency)

        is_new = not (balance_id and balance_id != 'new')

        if balance_id and balance_id != 'new':
            bank_balance = BankBalance.objects.get(id=balance_id, family=family)
            bank_balance.description = description
            bank_balance.amount = money_amount
            bank_balance.date = date
            bank_balance.member = member
            bank_balance.save()
        else:
            bank_balance = BankBalance.objects.create(
                family=family,
                member=member,
                description=description,
                amount=money_amount,
                date=date,
                period_start_date=period_start_date
            )

        # Calculate new total after save (active currency silo only)
        tot_bank = BankBalance.objects.filter(
            family=family,
            period_start_date=period_start_date,
            amount_currency=currency
        ).aggregate(total=Sum('amount'))['total']

        total_bank_balance = money_to_decimal(tot_bank)

        # Real-time WebSocket broadcast (reuse already-computed total)
        try:
            db_transaction.on_commit(
                lambda: WebSocketBroadcaster.broadcast_bank_balance_updated(
                    bank_balance=bank_balance,
                    actor_user=request.user,
                    total_bank_balance=total_bank_balance,
                )
            )
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        amount_value = str(bank_balance.amount.amount)
        
        return JsonResponse({
            'status': 'success',
            'id': bank_balance.id,
            'description': bank_balance.description,
            'amount': amount_value,
            'date': bank_balance.date.strftime('%Y-%m-%d'),
            'member_id': bank_balance.member.id if bank_balance.member else None,
            'member_name': bank_balance.member.user.username if bank_balance.member else 'Family',
            'total_bank_balance': str(total_bank_balance.quantize(Decimal('0.01'))),
        })
        
    except Exception as e:
        return JsonResponse({'status': 'error', 'error': str(e)}, status=400)


@login_required
@require_POST
def delete_bank_balance_ajax(request):
    """AJAX: Deletes a bank balance entry."""
    try:
        data = json.loads(request.body)
        balance_id = data.get('id')

        family, current_member, _unused2 = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)
        if current_member.role == 'CHILD':
            return JsonResponse({'status': 'error', 'error': _('Access denied.')}, status=403)

        bank_balance = BankBalance.objects.get(id=balance_id, family=family)
        family_id = bank_balance.family.id
        period_start_date = bank_balance.period_start_date
        entry_currency = bank_balance.amount_currency

        bank_balance.delete()

        # Calculate new total after deletion (same currency silo as the entry)
        tot_bank = BankBalance.objects.filter(
            family=family,
            period_start_date=period_start_date,
            amount_currency=entry_currency
        ).aggregate(total=Sum('amount'))['total']

        total_bank_balance = money_to_decimal(tot_bank)

        # Real-time WebSocket broadcast
        try:
            db_transaction.on_commit(
                lambda: WebSocketBroadcaster.broadcast_to_adults(
                    family_id=family_id,
                    message_type='bank_balance_deleted',
                    data={
                        'id': balance_id,
                        'total_bank_balance': str(total_bank_balance.quantize(Decimal('0.01'))),
                    },
                    actor_user=request.user
                )
            )
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        return JsonResponse({'status': 'success'})

    except Exception as e:
        return JsonResponse({'status': 'error', 'error': str(e)}, status=400)


@login_required
@require_POST
def validate_period_overlap_ajax(request):
    """AJAX: Validates if a new period would overlap with existing periods."""
    try:
        data = json.loads(request.body)
        start_date_str = data.get('start_date')
        end_date_str = data.get('end_date')

        family, current_member, _unused = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)

        # Only ADMIN and PARENT can create periods
        if current_member.role not in ['ADMIN', 'PARENT']:
            return JsonResponse({'status': 'error', 'error': _('Permission denied')}, status=403)

        # Parse dates
        start_date = dt_datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = dt_datetime.strptime(end_date_str, '%Y-%m-%d').date()

        # Validate: end_date must be after start_date
        if end_date <= start_date:
            return JsonResponse({
                'status': 'error',
                'error': _('End date must be after start date'),
                'has_overlap': False
            })

        # Check for overlapping periods
        from ..models import Period
        overlapping_periods = Period.objects.filter(
            family=family
        ).filter(
            Q(start_date__lte=end_date, end_date__gte=start_date)
        )

        if overlapping_periods.exists():
            overlap_details = []
            for period in overlapping_periods:
                overlap_details.append({
                    'start': period.start_date.strftime('%Y-%m-%d'),
                    'end': period.end_date.strftime('%Y-%m-%d'),
                    'label': f"{period.start_date.strftime('%b %d')} - {period.end_date.strftime('%b %d, %Y')}"
                })

            return JsonResponse({
                'status': 'warning',
                'has_overlap': True,
                'message': _('This period overlaps with existing periods'),
                'overlapping_periods': overlap_details
            })

        return JsonResponse({
            'status': 'success',
            'has_overlap': False,
            'message': _('No overlap detected')
        })

    except Exception as e:
        return JsonResponse({'status': 'error', 'error': str(e)}, status=400)


@login_required
@require_POST
@db_transaction.atomic
def create_period_ajax(request):
    """AJAX: Creates a new period."""
    try:
        data = json.loads(request.body)
        start_date_str = data.get('start_date')
        end_date_str = data.get('end_date')

        family, current_member, _unused = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)

        # Only ADMIN and PARENT can create periods
        if current_member.role not in ['ADMIN', 'PARENT']:
            return JsonResponse({'status': 'error', 'error': _('Permission denied')}, status=403)

        # Parse dates
        start_date = dt_datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = dt_datetime.strptime(end_date_str, '%Y-%m-%d').date()

        # Validate: end_date must be after start_date
        if end_date <= start_date:
            return JsonResponse({
                'status': 'error',
                'error': _('End date must be after start date')
            }, status=400)

        # Check for overlapping periods (double-check)
        from ..models import Period
        overlapping_periods = Period.objects.filter(
            family=family
        ).filter(
            Q(start_date__lte=end_date, end_date__gte=start_date)
        )

        if overlapping_periods.exists():
            return JsonResponse({
                'status': 'error',
                'error': _('This period overlaps with existing periods')
            }, status=400)

        # Get family configuration
        config = getattr(family, 'configuration', None)
        if not config:
            return JsonResponse({
                'status': 'error',
                'error': _('Family configuration not found')
            }, status=400)

        # Create the new period
        period = Period.objects.create(
            family=family,
            start_date=start_date,
            end_date=end_date,
            period_type=config.period_type,
            currency=config.base_currency
        )

        # Replicate recurring FlowGroups and fixed transactions
        from ..recurring_utils import replicate_recurring_flowgroups
        replication_result = replicate_recurring_flowgroups(family, start_date)

        # v1.8.1 (T19): tell every other client a period was created so they
        # can refresh the base period dropdown without a reload. Deferred to
        # on_commit: this view is atomic and the broadcast must never fire for
        # a rolled-back creation.
        def _broadcast_period_created():
            try:
                WebSocketBroadcaster.broadcast_to_family(
                    family_id=family.id,
                    message_type='period_created',
                    data={
                        'period_start': period.start_date.strftime('%Y-%m-%d'),
                        'period_end': period.end_date.strftime('%Y-%m-%d'),
                        'label': f"{period.start_date.strftime('%b %d')} - {period.end_date.strftime('%b %d, %Y')}",
                        'currency': period.currency,
                        'groups_created': replication_result['groups_created'],
                        'transactions_created': replication_result['transactions_created'],
                    },
                    actor_user=request.user
                )
            except Exception as e:
                print(f"[WebSocket] Broadcast error on period created: {e}")

        db_transaction.on_commit(_broadcast_period_created)

        return JsonResponse({
            'status': 'success',
            'message': _('Period created successfully'),
            'period': {
                'id': period.id,
                'start_date': period.start_date.strftime('%Y-%m-%d'),
                'end_date': period.end_date.strftime('%Y-%m-%d'),
                'label': f"{period.start_date.strftime('%b %d')} - {period.end_date.strftime('%b %d, %Y')}"
            },
            'recurring_replication': {
                'groups_created': replication_result['groups_created'],
                'transactions_created': replication_result['transactions_created']
            }
        })

    except Exception as e:
        return JsonResponse({'status': 'error', 'error': str(e)}, status=400)


@login_required
def get_period_details_ajax(request):
    """AJAX: Returns details and summary of a specific period."""
    try:
        period_start_str = request.GET.get('period_start')

        family, current_member, _unused = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)

        # Only ADMIN and PARENT can view period details for deletion
        if current_member.role not in ['ADMIN', 'PARENT']:
            return JsonResponse({'status': 'error', 'error': 'Permission denied'}, status=403)

        # Parse period start date
        period_start = dt_datetime.strptime(period_start_str, '%Y-%m-%d').date()

        # Get current period to check if this is current
        current_start, current_end, _unused = get_current_period_dates(family, None)
        is_current_period = (period_start == current_start)

        # Get period dates
        start_date, end_date, period_label = get_current_period_dates(family, period_start_str)

        # Count FlowGroups
        flow_groups = FlowGroup.objects.filter(
            family=family,
            period_start_date=period_start
        )
        flow_group_count = flow_groups.count()

        # Count Transactions
        transaction_count = Transaction.objects.filter(
            flow_group__in=flow_groups
        ).count()

        # Calculate key metrics
        income_transactions = Transaction.objects.filter(
            flow_group__family=family,
            flow_group__period_start_date=period_start,
            flow_group__group_type=FLOW_TYPE_INCOME,
        )

        from ..models import EXPENSE_MAIN, EXPENSE_SECONDARY
        expense_transactions = Transaction.objects.filter(
            flow_group__family=family,
            flow_group__period_start_date=period_start,
            flow_group__group_type__in=[EXPENSE_MAIN, EXPENSE_SECONDARY],
        )

        # Total income
        total_income_agg = income_transactions.aggregate(
            estimated=Sum('amount'),
            realized=Sum('amount', filter=Q(realized=True))
        )

        total_income_estimated = total_income_agg['estimated']
        total_income_realized = total_income_agg['realized']

        if total_income_estimated:
            total_income_estimated = money_to_decimal(total_income_estimated)
        else:
            total_income_estimated = Decimal('0.00')

        if total_income_realized:
            total_income_realized = money_to_decimal(total_income_realized)
        else:
            total_income_realized = Decimal('0.00')

        # Total expenses
        total_expense_agg = expense_transactions.aggregate(
            estimated=Sum('amount'),
            realized=Sum('amount', filter=Q(realized=True))
        )

        total_expense_estimated = total_expense_agg['estimated']
        total_expense_realized = total_expense_agg['realized']

        if total_expense_estimated:
            total_expense_estimated = money_to_decimal(total_expense_estimated)
        else:
            total_expense_estimated = Decimal('0.00')

        if total_expense_realized:
            total_expense_realized = money_to_decimal(total_expense_realized)
        else:
            total_expense_realized = Decimal('0.00')

        # Get currency
        period_currency = get_period_currency(family, period_start)
        currency_symbol = get_currency_symbol(period_currency)

        return JsonResponse({
            'status': 'success',
            'period': {
                'start_date': start_date.strftime('%Y-%m-%d'),
                'end_date': end_date.strftime('%Y-%m-%d'),
                'label': period_label,
                'is_current': is_current_period
            },
            'summary': {
                'flow_group_count': flow_group_count,
                'transaction_count': transaction_count,
                'total_income_estimated': str(total_income_estimated),
                'total_income_realized': str(total_income_realized),
                'total_expense_estimated': str(total_expense_estimated),
                'total_expense_realized': str(total_expense_realized),
                'currency_symbol': currency_symbol
            }
        })

    except Exception as e:
        return JsonResponse({'status': 'error', 'error': str(e)}, status=400)


@login_required
@require_POST
@db_transaction.atomic
def delete_period_ajax(request):
    """AJAX: Deletes a period or clears current period data."""
    try:
        data = json.loads(request.body)
        period_start_str = data.get('period_start')

        family, current_member, _unused = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)

        # Only ADMIN and PARENT can delete periods
        if current_member.role not in ['ADMIN', 'PARENT']:
            return JsonResponse({'status': 'error', 'error': 'Permission denied'}, status=403)

        # Parse period start date
        period_start = dt_datetime.strptime(period_start_str, '%Y-%m-%d').date()

        # Get current period to check if this is current
        current_start, current_end, _unused = get_current_period_dates(family, None)
        is_current_period = (period_start == current_start)

        if is_current_period:
            # Current period: Clear all FlowGroups and Transactions, but keep Period entry
            from ..utils.investment_utils import adjust_available_balance, resolve_flowgroup_currency
            flow_groups = FlowGroup.objects.filter(
                family=family,
                period_start_date=period_start
            )

            # Capture realized investment totals per currency before deleting current period data
            inv_totals_by_currency = {}
            for tx in Transaction.objects.filter(
                flow_group__in=flow_groups,
                flow_group__is_investment=True,
                realized=True,
                amount__gt=0,
            ).select_related('flow_group'):
                curr = resolve_flowgroup_currency(family, tx.flow_group)
                inv_totals_by_currency[curr] = (
                    inv_totals_by_currency.get(curr, Decimal('0.00')) + tx.amount.amount
                )

            # Delete transactions first
            transaction_count = Transaction.objects.filter(
                flow_group__in=flow_groups
            ).count()

            Transaction.objects.filter(flow_group__in=flow_groups).delete()

            # Delete flow groups
            flow_group_count = flow_groups.count()
            flow_groups.delete()

            for curr, total in inv_totals_by_currency.items():
                if total > 0:
                    adjust_available_balance(family, curr, -total, user=request.user)

            # Delete bank balances for this period
            BankBalance.objects.filter(
                family=family,
                period_start_date=period_start
            ).delete()

            # Broadcast period deletion to all family members
            try:
                db_transaction.on_commit(
                    lambda: WebSocketBroadcaster.broadcast_to_family(
                        family_id=family.id,
                        message_type='period_deleted',
                        data={
                            'period_start': period_start.strftime('%Y-%m-%d'),
                            'action': 'cleared',
                            'message': _('Current period cleared by %(user)s') % {'user': request.user.username}
                        },
                        actor_user=request.user
                    )
                )
            except Exception as e:
                print(f"[WebSocket] Broadcast error: {e}")

            return JsonResponse({
                'status': 'success',
                'action': 'cleared',
                'message': _('Current period cleared: %(groups)s flow groups and %(transactions)s transactions removed') % {
                    'groups': flow_group_count,
                    'transactions': transaction_count
                },
                'redirect': '/'
            })
        else:
            # Past period: Delete everything including Period entry
            flow_groups = FlowGroup.objects.filter(
                family=family,
                period_start_date=period_start
            )

            # Count before deleting
            transaction_count = Transaction.objects.filter(
                flow_group__in=flow_groups
            ).count()
            flow_group_count = flow_groups.count()

            # Delete transactions
            Transaction.objects.filter(flow_group__in=flow_groups).delete()

            # Delete flow groups
            flow_groups.delete()

            # Delete bank balances
            BankBalance.objects.filter(
                family=family,
                period_start_date=period_start
            ).delete()

            # Delete the Period entry itself
            from ..models import Period
            Period.objects.filter(
                family=family,
                start_date=period_start
            ).delete()

            # Broadcast period deletion to all family members
            try:
                db_transaction.on_commit(
                    lambda: WebSocketBroadcaster.broadcast_to_family(
                        family_id=family.id,
                        message_type='period_deleted',
                        data={
                            'period_start': period_start.strftime('%Y-%m-%d'),
                            'action': 'deleted',
                            'message': _('Period deleted by %(user)s') % {'user': request.user.username}
                        },
                        actor_user=request.user
                    )
                )
            except Exception as e:
                print(f"[WebSocket] Broadcast error: {e}")

            return JsonResponse({
                'status': 'success',
                'action': 'deleted',
                'message': _('Period deleted: %(groups)s flow groups and %(transactions)s transactions removed') % {
                    'groups': flow_group_count,
                    'transactions': transaction_count
                },
                'redirect': '/'
            })

    except Exception as e:
        return JsonResponse({'status': 'error', 'error': str(e)}, status=400)


@login_required
def get_balance_summary_ajax(request):
    """
    AJAX: Returns updated balance summary (income, expense, result).
    Used by dashboard to refresh balance after income/expense changes.
    """
    try:
        from .views_utils import get_balance_summary

        family, current_member, family_members = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)

        # Get period from query parameter
        query_period = request.GET.get('period')
        start_date, end_date, _unused = get_current_period_dates(family, query_period)

        # Viewed period's currency silo (v1.8.1: past periods of a removed
        # currency stay reachable)
        from ..utils.currency_utils import resolve_view_currency
        active_currency = resolve_view_currency(request, family, query_period)

        # Get balance summary using the new shared function
        balance_data = get_balance_summary(family, current_member, family_members, start_date, end_date, currency=active_currency)
        summary = balance_data['summary_totals']

        # Get currency symbol for formatting
        currency_symbol = get_currency_symbol(active_currency)

        # Return formatted values as strings, maintaining the original structure for the JS
        return JsonResponse({
            'status': 'success',
            'balance': {
                'estimated_income': str(summary['total_budgeted_income']),
                'realized_income': str(summary['total_realized_income']),
                'estimated_expense': str(summary['total_budgeted_expense']),
                'realized_expense': str(summary['total_realized_expense']),
                'realized_investment': str(summary['total_realized_investment']),
                'income_commitment': str(summary['income_commitment']),
                'estimated_result': str(summary['estimated_result']),
                'realized_result': str(summary['realized_result']),
                'currency_symbol': currency_symbol
            }
        })

    except Exception as e:
        return _ajax_server_error(e, include_status=True, fallback=_('A server error occurred.'))


@login_required
def get_ytd_metrics_ajax(request):
    """
    AJAX: Returns updated YTD metrics (income, savings, investments).
    Used by dashboard to refresh YTD metrics after income/expense changes in real-time.
    """
    try:
        family, current_member, family_members = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)

        # Get period from query parameter
        query_period = request.GET.get('period')
        start_date, end_date, _unused = get_current_period_dates(family, query_period)

        # Viewed period's currency silo (v1.8.1: past periods of a removed
        # currency stay reachable)
        from ..utils.currency_utils import resolve_view_currency
        active_currency = resolve_view_currency(request, family, query_period)

        # Get YTD metrics (using end_date as current_period_end)
        ytd_data = get_year_to_date_metrics(family, end_date, current_member, currency=active_currency)

        # Get currency symbol for formatting
        currency_symbol = get_currency_symbol(active_currency)

        # Return formatted values as strings
        return JsonResponse({
            'status': 'success',
            'ytd_metrics': {
                'ytd_income': str(ytd_data['ytd_income']),
                'ytd_savings': str(ytd_data['ytd_savings']),
                'ytd_investments': str(ytd_data['ytd_investments']),
                'currency_symbol': currency_symbol
            }
        })

    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        print(f"[ERROR] Error in get_ytd_metrics_ajax: {error_trace}")
        return _ajax_server_error(e, include_status=True, fallback=_('A server error occurred.'))


@login_required
@require_POST
def toggle_flowgroup_recurring_ajax(request):
    """
    AJAX: Toggle the is_recurring status of a FlowGroup.
    Only ADMIN and PARENT users can toggle recurring status.
    """
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    # Only ADMIN and PARENT can mark groups as recurring
    if current_member.role == 'CHILD':
        return HttpResponseForbidden(_("Children cannot mark groups as recurring."))

    try:
        data = json.loads(request.body)
        flow_group_id = data.get('flow_group_id')

        if not flow_group_id:
            return JsonResponse({'status': 'error', 'error': _('FlowGroup ID is required')}, status=400)

        flow_group = get_object_or_404(FlowGroup, id=flow_group_id, family=family)

        # Check access permissions
        if not can_access_flow_group(flow_group, current_member):
            return HttpResponseForbidden(_("You do not have permission to modify this FlowGroup."))

        # Check if trying to unmark a group that has fixed transactions
        if flow_group.is_recurring:
            # User is trying to unmark as recurring
            # Automatically unmark all fixed transactions since recurring is being disabled
            fixed_transactions = flow_group.transactions.filter(is_fixed=True)
            fixed_count = fixed_transactions.count()

            if fixed_count > 0:
                # Get list of transactions before updating (for WebSocket broadcast)
                transactions_to_update = list(fixed_transactions)

                # Unmark all fixed transactions
                fixed_transactions.update(is_fixed=False)
                from ..utils.metrics_cache import bump_family_version
                bump_family_version(family.id)
                print(f"[FlowGroup] Unmarked {fixed_count} fixed transactions when disabling recurring")

                # Broadcast WebSocket update for each unmarked transaction
                for transaction in transactions_to_update:
                    try:
                        # Update in-memory state instead of issuing N refresh_from_db queries
                        transaction.is_fixed = False
                        WebSocketBroadcaster.broadcast_transaction_updated(
                            transaction=transaction,
                            actor_user=request.user
                        )
                    except Exception as e:
                        print(f"[WebSocket] Error broadcasting transaction {transaction.id} update: {e}")

        # Toggle the recurring status
        flow_group.is_recurring = not flow_group.is_recurring
        flow_group.save()
        from ..recurring_utils import invalidate_recurring_cache
        invalidate_recurring_cache(family.id)

        # Real-time WebSocket broadcast
        try:
            WebSocketBroadcaster.broadcast_flowgroup_updated(
                flowgroup=flow_group,
                actor_user=request.user
            )
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        return JsonResponse({
            'status': 'success',
            'is_recurring': flow_group.is_recurring,
            'message': _('Recurring status updated successfully')
        })

    except Http404:
        raise
    except Exception as e:
        return _ajax_server_error(e, include_status=True, fallback=_('A server error occurred.'))


@login_required
@require_POST
def toggle_transaction_fixed_ajax(request):
    """
    AJAX: Toggle the is_fixed status of a Transaction.
    When marking first transaction as fixed, automatically marks parent FlowGroup as recurring.
    Only ADMIN and PARENT users can toggle fixed status.
    """
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    # Only ADMIN and PARENT can mark transactions as fixed
    if current_member.role == 'CHILD':
        return HttpResponseForbidden(_("Children cannot mark transactions as fixed."))

    try:
        data = json.loads(request.body)
        transaction_id = data.get('transaction_id')

        if not transaction_id:
            return JsonResponse({'status': 'error', 'error': _('Transaction ID is required')}, status=400)

        transaction = get_object_or_404(Transaction, id=transaction_id, flow_group__family=family)
        flow_group = transaction.flow_group

        # Check access permissions
        if not can_access_flow_group(flow_group, current_member):
            return HttpResponseForbidden(_("You do not have permission to modify this transaction."))

        if flow_group.is_credit_card:
            from ..utils.credit_card_utils import is_card_bill_locked
            if is_card_bill_locked(flow_group, family, flow_group.period_start_date):
                if (
                    not _is_post_closing_next_bill_tx(family, flow_group, transaction.date)
                    and not data.get('allow_closed_edit')
                ):
                    return JsonResponse(
                        {'error': _('This bill is closed. Click Edit Bill to make corrections.')},
                        status=400,
                    )

        # Toggle the fixed status (or explicitly update recurrence_total)
        explicit_set = data.get('set_fixed')
        if explicit_set is not None:
            transaction.is_fixed = bool(explicit_set)
        else:
            transaction.is_fixed = not transaction.is_fixed

        if transaction.is_fixed:
            rec_total_raw = data.get('recurrence_total')
            if rec_total_raw is not None:
                try:
                    rec_total = int(rec_total_raw)
                except (TypeError, ValueError):
                    return JsonResponse({'status': 'error', 'error': _('Invalid recurrence total.')}, status=400)
                if not 0 <= rec_total <= 120:
                    return JsonResponse({'status': 'error', 'error': _('Recurrence total must be between 0 and 120.')}, status=400)
                transaction.recurrence_total = rec_total
                transaction.recurrence_current = 1 if rec_total > 0 else 0
            elif transaction.recurrence_total > 0 and transaction.recurrence_current < 1:
                transaction.recurrence_current = 1
        else:
            transaction.recurrence_total = 0
            transaction.recurrence_current = 0
        transaction.save()

        # If this is the first fixed transaction in the group, auto-mark group as recurring
        flow_group_updated = False
        if transaction.is_fixed and not flow_group.is_recurring:
            flow_group.is_recurring = True
            flow_group.save()
            flow_group_updated = True

        # Real-time WebSocket broadcast
        try:
            WebSocketBroadcaster.broadcast_transaction_updated(
                transaction=transaction,
                actor_user=request.user
            )

            # Also broadcast FlowGroup update
            WebSocketBroadcaster.broadcast_flowgroup_updated(
                flowgroup=flow_group,
                actor_user=request.user
            )
        except Exception as e:
            print(f"[WebSocket] Broadcast error: {e}")

        return JsonResponse({
            'status': 'success',
            'is_fixed': transaction.is_fixed,
            'recurrence_total': transaction.recurrence_total,
            'recurrence_current': transaction.recurrence_current,
            'flow_group_is_recurring': flow_group.is_recurring,
            'flow_group_updated': flow_group_updated,
            'message': _('Fixed status updated successfully')
        })

    except Exception as e:
        return _ajax_server_error(e, include_status=True, fallback=_('A server error occurred.'))


def health_check_api(request):
    """
    Simple health check endpoint for the updater and Docker healthchecks.
    Returns minimal {"status": "ok"} for unauthenticated callers and includes
    version diagnostics only for authenticated ADMIN users.
    """
    from ..models import SystemVersion
    from ..context_processors import VERSION

    try:
        db_version = SystemVersion.get_current_version()
        payload = {'status': 'ok'}
        if request.user.is_authenticated:
            is_admin = FamilyMember.objects.filter(user=request.user, role='ADMIN').exists()
            if is_admin:
                payload['db_version'] = db_version or '0.0.0'
                payload['code_version'] = VERSION
        return JsonResponse(payload)
    except Exception:
        return JsonResponse({'status': 'error'}, status=503)

@login_required
def get_bank_reconciliation_summary_ajax(request):
    """
    AJAX: Returns updated bank reconciliation summary.
    """
    try:
        family, current_member, family_members = get_family_context(request.user, request=request)
        if not family:
            return JsonResponse({'status': 'error', 'error': _('User not in family')}, status=403)
        if current_member.role == 'CHILD':
            return JsonResponse({'status': 'error', 'error': _('Access denied.')}, status=403)

        query_period = request.GET.get('period')
        start_date, end_date, _unused = get_current_period_dates(family, query_period)
        mode = request.GET.get('mode', 'general')
        
        config = family.configuration
        tolerance = config.bank_reconciliation_tolerance

        # Viewed period's currency silo (v1.8.1: past periods of a removed
        # currency stay reachable)
        from ..utils.currency_utils import resolve_view_currency, flowgroup_currency_q
        active_currency = resolve_view_currency(request, family, query_period)
        fcq_trans = flowgroup_currency_q(family, active_currency, prefix='flow_group__')

        # This logic is duplicated from bank_reconciliation_view.
        # It should be refactored into a reusable function if needed elsewhere.
        bank_balances = BankBalance.objects.filter(
            family=family, period_start_date=start_date, amount_currency=active_currency)
        
        balance_data = get_balance_summary(family, current_member, family_members, start_date, end_date, currency=active_currency)
        
        from ..utils.reconciliation_utils import compute_discrepancy_percentage
        reconciliation_data = {}

        if mode == 'general':
            total_income = balance_data['summary_totals']['total_realized_income']
            total_expenses = balance_data['summary_totals']['total_realized_expense']
            
            calculated_balance = total_income - total_expenses
            
            tot_bank = bank_balances.aggregate(total=Sum('amount'))['total']
            total_bank_balance = money_to_decimal(tot_bank)

            discrepancy = total_bank_balance - calculated_balance
            discrepancy_percentage, has_warning = compute_discrepancy_percentage(
                discrepancy, calculated_balance, tolerance)

            reconciliation_data = {
                'mode': 'general',
                'total_income': str(total_income.quantize(Decimal('0.01'))),
                'total_expenses': str(total_expenses.quantize(Decimal('0.01'))),
                'calculated_balance': str(calculated_balance.quantize(Decimal('0.01'))),
                'total_bank_balance': str(total_bank_balance.quantize(Decimal('0.01'))),
                'discrepancy': str(discrepancy.quantize(Decimal('0.01'))),
                'discrepancy_percentage': (
                    str(discrepancy_percentage) if discrepancy_percentage is not None else None),
                'has_warning': has_warning,
            }
        else:
            income_by_member = {
                row['member_id']: money_to_decimal(row['total'])
                for row in Transaction.objects.filter(
                    flow_group__family=family,
                    flow_group__period_start_date=start_date,
                    flow_group__group_type=FLOW_TYPE_INCOME,
                    realized=True
                ).filter(fcq_trans).values('member_id').annotate(total=Sum('amount'))
            }
            expenses_by_member = {
                row['member_id']: money_to_decimal(row['total'])
                for row in Transaction.objects.filter(
                    flow_group__family=family,
                    flow_group__period_start_date=start_date,
                    flow_group__group_type__in=['EXPENSE_MAIN', 'EXPENSE_SECONDARY'],
                    realized=True
                ).exclude(flow_group__is_investment=True).filter(fcq_trans).values('member_id').annotate(total=Sum('amount'))
            }
            bank_by_member = {
                row['member_id']: money_to_decimal(row['total'])
                for row in bank_balances.values('member_id').annotate(total=Sum('amount'))
            }

            members_data = []
            for member in family_members:
                member_income = income_by_member.get(member.id, Decimal('0.00'))
                member_expenses = expenses_by_member.get(member.id, Decimal('0.00'))
                member_calculated_balance = member_income - member_expenses
                member_bank_balance = bank_by_member.get(member.id, Decimal('0.00'))

                member_discrepancy = member_bank_balance - member_calculated_balance
                member_discrepancy_percentage, member_has_warning = compute_discrepancy_percentage(
                    member_discrepancy, member_calculated_balance, tolerance)

                members_data.append({
                    'member_id': member.id,
                    'member_name': member.user.username,
                    'income': str(member_income.quantize(Decimal('0.01'))),
                    'expenses': str(member_expenses.quantize(Decimal('0.01'))),
                    'calculated_balance': str(member_calculated_balance.quantize(Decimal('0.01'))),
                    'bank_balance': str(member_bank_balance.quantize(Decimal('0.01'))),
                    'discrepancy': str(member_discrepancy.quantize(Decimal('0.01'))),
                    'discrepancy_percentage': (
                        str(member_discrepancy_percentage)
                        if member_discrepancy_percentage is not None else None),
                    'has_warning': member_has_warning,
                })

            total_bank_balance_detailed = sum(bank_by_member.values(), Decimal('0.00'))

            reconciliation_data = {
                'mode': 'detailed',
                'members_data': members_data,
                'total_bank_balance': str(total_bank_balance_detailed.quantize(Decimal('0.01'))),
            }

        return JsonResponse({
            'status': 'success',
            'reconciliation_data': reconciliation_data
        })

    except Exception as e:
        return _ajax_server_error(e, include_status=True, fallback=_('A server error occurred.'))


@login_required
@require_POST
def toggle_reconciliation_mode_ajax(request):
    """AJAX: Toggle bank reconciliation mode between 'general' and 'detailed'."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))
    if current_member.role == 'CHILD':
        return JsonResponse({'status': 'error', 'error': _('Access denied.')}, status=403)

    try:
        data = json.loads(request.body)
        mode = data.get('mode')

        if mode not in ['general', 'detailed']:
            return JsonResponse({
                'status': 'error',
                'error': _('Invalid mode. Must be "general" or "detailed".')
            }, status=400)

        # Update configuration
        config = family.configuration
        config.bank_reconciliation_mode = mode
        config.save(update_fields=['bank_reconciliation_mode'])

        # Broadcast to all family members
        db_transaction.on_commit(
            lambda: WebSocketBroadcaster.broadcast_to_adults(
                family_id=family.id,
                message_type='reconciliation_mode_changed',
                data={'mode': mode},
                actor_user=request.user
            )
        )

        return JsonResponse({
            'status': 'success',
            'mode': mode
        })

    except Exception as e:
        return _ajax_server_error(e, include_status=True, fallback=_('A server error occurred.'))


@login_required
def get_investment_balance_ajax(request):
    """AJAX: stored Available Investment Balance + Total Invested for one
    currency silo (canonical source for the summary cards, v1.8.1)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, error = _investment_member_guard(request)
    if error:
        return error

    try:
        from ..utils.currency_utils import get_active_currency
        from ..views.views_utils import get_total_invested

        currency = str(request.GET.get('currency') or '').strip().upper()
        if not currency:
            currency = get_active_currency(request, family)
        error_response = _validate_silo_currency(family, currency)
        if error_response:
            return error_response

        available_balance = get_available_investment_balance(family, currency)

        return JsonResponse({
            'status': 'success',
            'currency': currency,
            'available_balance': str(available_balance),
            'total_invested': str(get_total_invested(family, currency)),
        })

    except Exception as e:
        return _ajax_server_error(e, include_status=True, fallback=_('A server error occurred.'))


# --- Shopping List AJAX Views ---

@login_required
@require_POST
def save_shop_list_item_ajax(request):
    """AJAX: Saves or updates a shopping list item."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    try:
        data = json.loads(request.body)
        shop_list_id = data.get('shop_list_id')
        item_id = data.get('item_id')
        description = data.get('description', '').strip()
        amount_str = data.get('amount', '0')
        link = data.get('link', '').strip()
        realized = data.get('realized', False)

        if not all([shop_list_id, description, amount_str]):
            return JsonResponse({'error': _('Description and Amount are required.')}, status=400)

        shop_list = get_object_or_404(ShopList, id=shop_list_id, family=family)

        if not can_access_shop_list(shop_list, current_member):
            return HttpResponseForbidden(_("You don't have permission to edit this list."))

        if link:
            from urllib.parse import urlparse as _urlparse
            parsed_link = _urlparse(link)
            if parsed_link.scheme.lower() not in ('http', 'https') or not parsed_link.netloc:
                return JsonResponse(
                    {'error': _('Invalid URL. Only http:// and https:// links are allowed.')},
                    status=400,
                )

        try:
            amount = normalize_decimal_input(amount_str)
        except (ValueError, decimal.InvalidOperation, InvalidOperation):
            return JsonResponse({'error': _('Invalid amount format.')}, status=400)

        config = getattr(family, 'configuration', None)
        currency = shop_list.currency or (config.base_currency if config else 'USD')

        is_new = not item_id or item_id == '0' or item_id == 'NEW'

        if is_new:
            max_order = ShopListItem.objects.filter(shop_list=shop_list).aggregate(
                max_order=Max('order')
            )['max_order']
            new_order = (max_order or 0) + 1
            item = ShopListItem(
                shop_list=shop_list,
                description=description,
                amount=Money(amount, currency),
                link=link,
                realized=bool(realized),
                order=new_order
            )
            item.save()
            item_id = item.id
        else:
            item = get_object_or_404(ShopListItem, id=item_id, shop_list=shop_list)
            item.description = description
            item.amount = Money(amount, currency)
            item.link = link
            item.realized = bool(realized)
            item.save()

        from urllib.parse import urlparse
        link_domain = ''
        if item.link:
            parsed = urlparse(item.link)
            link_domain = parsed.netloc

        # v1.8.1 (T23): realtime broadcast. This view is not atomic — the
        # save above already auto-committed.
        try:
            WebSocketBroadcaster.broadcast_shoplist_item_saved(
                item, actor_user=request.user)
        except Exception as e:
            print(f"[WebSocket] Broadcast error on shoplist item save: {e}")

        return JsonResponse({
            'status': 'success',
            'item_id': item.id,
            'description': item.description,
            'amount': str(money_to_decimal(item.amount)),
            'link': item.link,
            'link_domain': link_domain,
            'realized': item.realized,
            'is_new': is_new,
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
def delete_shop_list_item_ajax(request):
    """AJAX: Deletes a shopping list item."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    try:
        data = json.loads(request.body)
        item_id = data.get('item_id')

        if not item_id:
            return JsonResponse({'error': _('Item ID is required.')}, status=400)

        item = get_object_or_404(ShopListItem, id=item_id, shop_list__family=family)

        if not can_access_shop_list(item.shop_list, current_member):
            return HttpResponseForbidden(_("You don't have permission to edit this list."))

        shop_list = item.shop_list
        item.delete()

        # v1.8.1 (T23): realtime broadcast with post-delete list aggregates.
        try:
            WebSocketBroadcaster.broadcast_shoplist_item_deleted(
                item_id, shop_list, actor_user=request.user)
        except Exception as e:
            print(f"[WebSocket] Broadcast error on shoplist item delete: {e}")

        return JsonResponse({'status': 'success'})

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def reorder_shop_list_items_ajax(request):
    """AJAX: Reorders items within a shopping list."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    try:
        data = json.loads(request.body)
        items_data = data.get('items', [])

        if not items_data:
            return JsonResponse({'error': _('No items data provided.')}, status=400)

        affected_ids = [d.get('id') for d in items_data if d.get('id')]
        items_by_id = {
            i.id: i for i in ShopListItem.objects.filter(
                id__in=affected_ids,
                shop_list__family=family
            ).select_related('shop_list')
        }
        to_update = []
        for item_data in items_data:
            item_id = item_data.get('id')
            new_order = item_data.get('order')
            if item_id and new_order is not None:
                try:
                    iid = int(item_id)
                except (TypeError, ValueError):
                    continue
                item = items_by_id.get(iid)
                if item and can_access_shop_list(item.shop_list, current_member):
                    if item.order != new_order:
                        item.order = new_order
                        to_update.append(item)
        if to_update:
            ShopListItem.objects.bulk_update(to_update, ['order'])

        def _broadcast_shoplist_items_reordered():
            items_by_list = {}
            for saved_item in ShopListItem.objects.filter(
                id__in=affected_ids, shop_list__family=family
            ).select_related('shop_list'):
                items_by_list.setdefault(saved_item.shop_list, []).append(
                    {'id': saved_item.id, 'order': saved_item.order})
            for sl, saved_items in items_by_list.items():
                try:
                    WebSocketBroadcaster.broadcast_shoplist_items_reordered(
                        sl, saved_items, actor_user=request.user)
                except Exception as e:
                    print(f"[WebSocket] Broadcast error on shoplist items reorder: {e}")

        db_transaction.on_commit(_broadcast_shoplist_items_reordered)

        return JsonResponse({'status': 'success'})

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
def delete_shop_list_ajax(request, list_id):
    """AJAX: Deletes a shopping list and all its items."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    try:
        shop_list = get_object_or_404(ShopList, id=list_id, family=family)

        # Only the owner or an ADMIN can delete a list
        if shop_list.owner != request.user and current_member.role != 'ADMIN':
            return HttpResponseForbidden(_("Permission denied. Only the list owner or an Admin can delete it."))

        family_id = shop_list.family_id
        deleted_list_id = shop_list.id
        shop_list.delete()

        # v1.8.1 (T23): realtime broadcast (this view is not atomic — the
        # delete above already auto-committed).
        try:
            WebSocketBroadcaster.broadcast_shoplist_deleted(
                deleted_list_id, family_id, actor_user=request.user)
        except Exception as e:
            print(f"[WebSocket] Broadcast error on shoplist delete: {e}")

        return JsonResponse({
            'status': 'success',
            'redirect_url': '/lists/'
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def clone_shop_list_ajax(request, list_id):
    """AJAX: Clones a shopping list with all its items."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    try:
        original = get_object_or_404(ShopList, id=list_id, family=family)

        if not can_access_shop_list(original, current_member):
            return HttpResponseForbidden(_("You don't have permission to clone this list."))

        cloned = ShopList(
            name=f"{original.name} ({_('Copy')})",
            family=family,
            owner=request.user,
            is_shared=False,
            currency=original.currency,
            order=0,
        )
        cloned.save()

        original_items = original.items.all().order_by('order')
        cloned_items = []
        for orig_item in original_items:
            cloned_items.append(ShopListItem(
                shop_list=cloned,
                description=orig_item.description,
                amount=orig_item.amount,
                link=orig_item.link,
                order=orig_item.order,
            ))
        ShopListItem.objects.bulk_create(cloned_items)

        request.session['pending_clone_id'] = cloned.id

        # v1.8.1 (T23): broadcast the new list so other clients see it on
        # the lists dashboard without a reload. Deferred to on_commit:
        # this view is atomic.
        def _broadcast_shoplist_cloned():
            try:
                WebSocketBroadcaster.broadcast_shoplist_created(
                    cloned, actor_user=request.user)
            except Exception as e:
                print(f"[WebSocket] Broadcast error on shoplist clone: {e}")

        db_transaction.on_commit(_broadcast_shoplist_cloned)

        return JsonResponse({
            'status': 'success',
            'new_list_id': cloned.id,
            'redirect_url': f'/list/{cloned.id}/edit/'
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def add_family_currency_ajax(request):
    """AJAX: Adds a secondary currency to the family (max 3 total)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role not in ['ADMIN', 'PARENT']:
        return HttpResponseForbidden(_("Only Parents and Admins can manage currencies."))

    try:
        from ..forms import CURRENCY_CHOICES
        data = json.loads(request.body)
        code = (data.get('code') or '').strip().upper()

        if code not in [choice for choice, _label in CURRENCY_CHOICES]:
            return JsonResponse({'error': _('Invalid currency code.')}, status=400)

        error_key, allowed = can_add_currency(family, code)
        if not allowed:
            if error_key == 'already_added':
                message = _("Currency %(code)s is already enabled for this family.") % {'code': code}
            else:
                message = _(
                    "Currency limit reached: a family can have at most %(limit)d currencies."
                ) % {'limit': 3}
            return JsonResponse({'error': message, 'error_key': error_key}, status=400)

        FamilyCurrency.objects.create(family=family, code=code, is_default=False)

        try:
            db_transaction.on_commit(lambda: WebSocketBroadcaster.broadcast_to_family(
                family_id=family.id,
                message_type='family_currency_changed',
                data={'currencies': get_family_currencies(family)},
                actor_user=request.user
            ))
        except Exception:
            pass

        return JsonResponse({
            'status': 'success',
            'currencies': get_family_currencies(family),
            'default_currency': get_default_currency(family),
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
@db_transaction.atomic
def remove_family_currency_ajax(request):
    """AJAX: Removes a secondary currency (default cannot be removed).

    Past periods of the removed currency stay available; the CURRENT
    period's FlowGroups/transactions of that currency are deleted (with
    recreation suppression so future periods are not recreated) and a
    current Period row stamped with the removed currency is deleted too.
    BankBalances and Investments are preserved.
    """
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return HttpResponseForbidden(_("User is not associated with a family."))

    if current_member.role not in ['ADMIN', 'PARENT']:
        return HttpResponseForbidden(_("Only Parents and Admins can manage currencies."))

    try:
        data = json.loads(request.body)
        code = (data.get('code') or '').strip().upper()

        if code == get_default_currency(family):
            return JsonResponse(
                {'error': _('The default currency cannot be removed.')},
                status=400)

        deleted, _unused_count = FamilyCurrency.objects.filter(
            family=family, code=code).delete()
        if not deleted:
            return JsonResponse({'error': _('Currency not found.')}, status=404)

        # Delete the currency's CURRENT-period data (v1.8.1); past periods
        # stay accessible. Suppression stops future periods from being
        # recreated by the recurring engine.
        from ..recurring_utils import suppress_group_recreation
        from ..utils.period_utils import get_current_period_dates
        current_start, _unused_end, _unused_label = get_current_period_dates(family, None)
        current_groups = FlowGroup.objects.filter(
            family=family,
            period_start_date=current_start,
            currency=code
        )
        for group in current_groups:
            suppress_group_recreation(family, group)
            group.delete()
        Period.objects.filter(
            family=family, start_date=current_start, currency=code).delete()

        if request.session.get('currency') == code:
            request.session['currency'] = get_default_currency(family)

        try:
            db_transaction.on_commit(lambda: WebSocketBroadcaster.broadcast_to_family(
                family_id=family.id,
                message_type='family_currency_changed',
                data={'currencies': get_family_currencies(family)},
                actor_user=request.user
            ))
        except Exception:
            pass

        return JsonResponse({
            'status': 'success',
            'currencies': get_family_currencies(family),
            'default_currency': get_default_currency(family),
        })

    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


# --- Investments AJAX (v1.8.0) ---


def _investment_member_guard(request):
    """Family/member context for investment endpoints.

    Returns (family, current_member, error_response). CHILD members have no
    access to the investments module (sidebar rule, enforced server-side).
    """
    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return None, None, HttpResponseForbidden(_("User is not associated with a family."))
    if current_member.role == 'CHILD':
        return None, None, HttpResponseForbidden(_("Child users cannot access investments."))
    return family, current_member, None


def _parse_amount(value):
    """Decimal from a plain decimal string (getRawValue output). Raises ValueError."""
    amount = Decimal(str(value))
    if amount.is_nan() or amount.is_infinite():
        raise ValueError
    return amount.quantize(Decimal('0.01'))


def _validate_silo_currency(family, currency):
    """Server-side guard for a silo currency code: non-empty uppercase
    3-letter code that is either an active family currency or a currency
    with existing investments (e.g. Custom/International records). Returns
    a 400 JsonResponse when invalid, None when valid."""
    import re
    if not re.fullmatch(r'[A-Z]{3}', currency or ''):
        return JsonResponse({'error': _('Invalid currency.')}, status=400)
    from ..utils.currency_utils import get_family_currencies
    from ..models import Investment, InvestmentAvailableBalance
    if (
        currency not in get_family_currencies(family)
        and not Investment.objects.filter(family=family, currency=currency).exists()
        and not InvestmentAvailableBalance.objects.filter(
            family=family, currency=currency, amount__gt=0
        ).exists()
    ):
        return JsonResponse({'error': _('Unknown currency for this family.')}, status=400)
    return None


def _resolve_period(family, query_period):
    from ..utils.period_utils import get_current_period_dates
    from ..utils.currency_utils import ensure_period_exists
    start_date, end_date, _unused = get_current_period_dates(family, query_period)
    config = getattr(family, 'configuration', None)
    period_type = config.period_type if config else 'M'
    return ensure_period_exists(family, start_date, end_date, period_type)


@login_required
@require_POST
def add_investment_ajax(request):
    """AJAX: Creates an investment record (currency comes from the plugin;
    free-currency plugins (Custom/International) take the validated client
    currency — issue #44 comment 324)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, _current_member, error = _investment_member_guard(request)
    if error:
        return error

    try:
        data = json.loads(request.body)
        from ..investments.registry import get_plugin, PLUGINS
        name = (data.get('name') or '').strip()
        plugin_code = data.get('plugin_code') or 'cash'
        if not name:
            return JsonResponse({'error': _('Name is required.')}, status=400)
        if plugin_code not in PLUGINS:
            return JsonResponse({'error': _('Invalid investment type.')}, status=400)
        plugin = get_plugin(plugin_code)

        currency = plugin.currency
        if not currency:
            from ..forms import CURRENCY_CHOICES
            currency = (data.get('currency') or '').strip().upper()
            if currency not in [choice for choice, _label in CURRENCY_CHOICES]:
                return JsonResponse({'error': _('Invalid currency.')}, status=400)

        annual_rate = None
        if data.get('annual_rate') not in (None, ''):
            annual_rate = Decimal(str(data.get('annual_rate')))
            if annual_rate < 0:
                return JsonResponse({'error': _('Interest rate cannot be negative.')}, status=400)
            if annual_rate > Decimal('999.99'):
                return JsonResponse(
                    {'error': _('Interest rate must be XXX.YY: at most 999.99.')},
                    status=400)
            annual_rate = annual_rate.quantize(Decimal('0.01'))

        maturity_date = data.get('maturity_date') or None
        if maturity_date and plugin_code != 'gic':
            maturity_date = None
        if maturity_date:
            from datetime import date as _date
            try:
                maturity_date = _date.fromisoformat(maturity_date)
            except ValueError:
                return JsonResponse({'error': _('Invalid maturity date.')}, status=400)

        ir_rate = Decimal(str(data.get('ir_rate') or 0))
        if ir_rate < 0 or ir_rate > 100:
            return JsonResponse({'error': _('Invalid income-tax rate.')}, status=400)
        ir_rate = ir_rate.quantize(Decimal('0.01'))

        investment = Investment.objects.create(
            family=family,
            name=name,
            plugin_code=plugin_code,
            currency=currency,
            annual_rate=annual_rate,
            balance=Money(Decimal('0.00'), currency),
            maturity_date=maturity_date,
            ir_rate=ir_rate,
        )
        WebSocketBroadcaster.broadcast_investment_updated(investment, actor_user=request.user)
        return JsonResponse({
            'status': 'success',
            'investment': WebSocketBroadcaster.investment_payload(investment),
        })
    except (InvalidOperation, ValueError):
        return JsonResponse({'error': _('Invalid numeric value.')}, status=400)
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
def edit_investment_ajax(request, investment_id):
    """AJAX: Edits an investment; optional manual balance overwrite."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, _current_member, error = _investment_member_guard(request)
    if error:
        return error

    investment = get_object_or_404(Investment, id=investment_id, family=family)
    try:
        data = json.loads(request.body)
        from ..utils.investment_utils import adjust_balance

        name = (data.get('name') or '').strip()
        if name:
            investment.name = name
        if 'annual_rate' in data:
            if data.get('annual_rate') in (None, ''):
                investment.annual_rate = None
            else:
                annual_rate = Decimal(str(data.get('annual_rate')))
                if annual_rate < 0:
                    return JsonResponse({'error': _('Interest rate cannot be negative.')}, status=400)
                if annual_rate > Decimal('999.99'):
                    return JsonResponse(
                        {'error': _('Interest rate must be XXX.YY: at most 999.99.')},
                        status=400)
                investment.annual_rate = annual_rate.quantize(Decimal('0.01'))

        maturity_date = data.get('maturity_date') or None
        if maturity_date:
            from datetime import date as _date
            try:
                maturity_date = _date.fromisoformat(maturity_date)
            except ValueError:
                return JsonResponse({'error': _('Invalid maturity date.')}, status=400)
        investment.maturity_date = maturity_date if investment.plugin_code == 'gic' else None

        if 'ir_rate' in data:
            ir_rate = Decimal(str(data.get('ir_rate') or 0))
            if ir_rate < 0 or ir_rate > 100:
                return JsonResponse({'error': _('Invalid income-tax rate.')}, status=400)
            investment.ir_rate = ir_rate.quantize(Decimal('0.01'))

        investment.save()

        if data.get('new_balance') not in (None, ''):
            new_balance = _parse_amount(data.get('new_balance'))
            if new_balance < 0:
                return JsonResponse({'error': _('Balance cannot be negative.')}, status=400)
            investment = adjust_balance(
                investment, new_balance,
                user=request.user,
                note=data.get('adjust_note') or '',
            )
        else:
            WebSocketBroadcaster.broadcast_investment_updated(investment, actor_user=request.user)

        return JsonResponse({
            'status': 'success',
            'investment': WebSocketBroadcaster.investment_payload(investment),
        })
    except (InvalidOperation, ValueError):
        return JsonResponse({'error': _('Invalid numeric value.')}, status=400)
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
def deposit_investment_ajax(request, investment_id):
    """AJAX: Deposit; consumes the stored Available Investment Balance of
    the investment's currency (no dashboard FlowGroup/Transaction)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, _current_member, error = _investment_member_guard(request)
    if error:
        return error

    investment = get_object_or_404(Investment, id=investment_id, family=family)
    try:
        data = json.loads(request.body)
        amount = _parse_amount(data.get('amount'))
        from ..utils.investment_utils import deposit, InsufficientBalanceError
        investment = deposit(investment, amount, user=request.user)
        currency = investment.currency or str(investment.balance.currency)
        from ..views.views_utils import get_total_invested
        return JsonResponse({
            'status': 'success',
            'investment': WebSocketBroadcaster.investment_payload(investment),
            'available_balance': str(get_available_investment_balance(family, currency)),
            'total_invested': str(get_total_invested(family, currency)),
        })
    except InsufficientBalanceError as e:
        return JsonResponse({'error': str(e)}, status=400)
    except (InvalidOperation, ValueError):
        return JsonResponse({'error': _('Invalid amount.')}, status=400)
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
def withdraw_investment_ajax(request, investment_id):
    """AJAX: Withdrawal; writes realized income on the investment's currency."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, _current_member, error = _investment_member_guard(request)
    if error:
        return error

    investment = get_object_or_404(Investment, id=investment_id, family=family)
    try:
        data = json.loads(request.body)
        amount = _parse_amount(data.get('amount'))
        period = _resolve_period(family, data.get('period'))
        from ..utils.investment_utils import withdraw, InsufficientBalanceError
        investment = withdraw(investment, amount, user=request.user, period=period)
        currency = investment.currency or str(investment.balance.currency)
        from ..views.views_utils import get_total_invested
        return JsonResponse({
            'status': 'success',
            'investment': WebSocketBroadcaster.investment_payload(investment),
            'available_balance': str(get_available_investment_balance(family, currency)),
            'total_invested': str(get_total_invested(family, currency)),
        })
    except InsufficientBalanceError as e:
        return JsonResponse({'error': str(e)}, status=400)
    except (InvalidOperation, ValueError):
        return JsonResponse({'error': _('Invalid amount.')}, status=400)
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
def list_investments_ajax(request):
    """AJAX: Full investment list (global screen) + active-currency totals."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, _current_member, error = _investment_member_guard(request)
    if error:
        return error

    try:
        from ..utils.currency_utils import get_active_currency
        active_currency = get_active_currency(request, family)
        investments = list(Investment.objects.filter(family=family).order_by('name'))
        payload = [WebSocketBroadcaster.investment_payload(i) for i in investments]
        total = sum(
            (money_to_decimal(i.balance) for i in investments if i.currency == active_currency),
            Decimal('0.00'),
        ).quantize(Decimal('0.01'))
        return JsonResponse({
            'status': 'success',
            'investments': payload,
            'active_currency': active_currency,
            'currency_symbol': get_currency_symbol(active_currency),
            'total_invested': str(total),
        })
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
def edit_available_balance_ajax(request):
    """AJAX: Store the Available Investment Balance for one currency silo
    (v1.8.1: the balance is a stored, on-screen editable value)."""
    if not request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))

    family, _current_member, error = _investment_member_guard(request)
    if error:
        return error

    try:
        data = json.loads(request.body)
        currency = str(data.get('currency') or '').strip().upper()
        error_response = _validate_silo_currency(family, currency)
        if error_response:
            return error_response
        amount = _parse_amount(data.get('amount'))
        if amount < 0:
            return JsonResponse({'error': _('Amount must be non-negative.')}, status=400)

        from ..models import InvestmentAvailableBalance
        balance, _created = InvestmentAvailableBalance.objects.get_or_create(
            family=family, currency=currency,
            defaults={'amount': Decimal('0.00')})
        balance.amount = amount
        balance.updated_by = request.user
        balance.save(update_fields=['amount', 'updated_by', 'updated_at'])

        payload = WebSocketBroadcaster.available_balance_payload(currency, balance.amount)
        WebSocketBroadcaster.broadcast_investment_balance_updated(
            family, currency, balance.amount, actor_user=request.user)
        return JsonResponse({'status': 'success', **payload})
    except (InvalidOperation, ValueError):
        return JsonResponse({'error': _('Invalid amount.')}, status=400)
    except Exception as e:
        return _ajax_server_error(e, fallback=_('A server error occurred.'))


@login_required
@require_POST
def dismiss_whats_new_ajax(request):
    """AJAX: Mark the latest What's New release tutorial as seen for this user (v1.9.0)."""
    if request.headers.get('x-requested-with') != 'XMLHttpRequest':
        return HttpResponseBadRequest(_("Not an AJAX request."))
    from ..whats_new_content import get_latest_whats_new_version

    latest = get_latest_whats_new_version()
    request.user.last_seen_whats_new_version = latest
    request.user.save(update_fields=['last_seen_whats_new_version'])
    return JsonResponse({'status': 'success', 'version': latest})
