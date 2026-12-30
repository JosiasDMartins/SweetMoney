from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
import json
import logging
from datetime import datetime
from decimal import Decimal
from django.utils import timezone
from finances.websocket_sanitizer import sanitize_broadcast_data

logger = logging.getLogger(__name__)


def _to_json_safe(value):
    """Recursively normalize non-JSON-native types (Decimal, date, datetime) without double JSON encode/decode."""
    if isinstance(value, dict):
        return {k: _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


class WebSocketBroadcaster:
    """Helper class for broadcasting messages to WebSocket clients"""

    @staticmethod
    def _send_to_groups(group_names, message_type, data, actor_user=None):
        """Sanitize and send a message payload to one or more channel groups."""
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        message = {
            'type': message_type,
            'timestamp': timezone.now().isoformat(),
            'data': data
        }

        if actor_user:
            message['actor'] = {
                'id': actor_user.id,
                'username': actor_user.username
            }

        message = sanitize_broadcast_data(_to_json_safe(message))
        event = {'type': 'send_update', 'message': message}

        for group_name in dict.fromkeys(group_names):
            try:
                async_to_sync(channel_layer.group_send)(group_name, event)
            except Exception as e:
                logger.error(f"[WebSocket] Broadcast error ({group_name}): {e}")

    @staticmethod
    def broadcast_to_member(family_id, member_id, message_type, data, actor_user=None):
        """Broadcast a private message only to a single family member's sockets."""
        if member_id is None:
            return
        WebSocketBroadcaster._send_to_groups(
            [f'family_{family_id}_member_{member_id}'], message_type, data, actor_user=actor_user
        )

    @staticmethod
    def disconnect_user_sockets(user_id):
        """Force-disconnect all active WebSocket connections for a user."""
        if not user_id:
            return
        channel_layer = get_channel_layer()
        if not channel_layer:
            return
        try:
            async_to_sync(channel_layer.group_send)(
                f'user_{user_id}', {'type': 'force_disconnect'}
            )
        except Exception as e:
            logger.error(f"[WebSocket] Disconnect signal error (user {user_id}): {e}")

    @staticmethod
    def broadcast_to_family(family_id, message_type, data, actor_user=None):
        """Broadcast a shared message to all members of a family."""
        WebSocketBroadcaster._send_to_groups(
            [f'family_{family_id}'], message_type, data, actor_user=actor_user
        )

    @staticmethod
    def broadcast_to_adults(family_id, message_type, data, actor_user=None):
        """Broadcast a sensitive message only to ADMIN/PARENT sockets."""
        WebSocketBroadcaster._send_to_groups(
            [f'family_{family_id}_adults'], message_type, data, actor_user=actor_user
        )

    @staticmethod
    def broadcast_to_adults_and_children(family_id, child_member_ids, message_type, data, actor_user=None):
        """Broadcast to ADMIN/PARENT sockets and specific CHILD member sockets."""
        groups = [f'family_{family_id}_adults']
        for cid in (child_member_ids or ()):
            if cid is not None:
                groups.append(f'family_{family_id}_child_{cid}')
        WebSocketBroadcaster._send_to_groups(
            groups, message_type, data, actor_user=actor_user
        )

    @staticmethod
    def _flowgroup_child_recipient_ids(flowgroup):
        """Return CHILD member IDs permitted to receive updates for this FlowGroup."""
        if getattr(flowgroup, 'is_kids_group', False):
            return list(flowgroup.assigned_children.values_list('id', flat=True))
        if getattr(flowgroup, 'owner_id', None):
            from .models import FamilyMember
            owner_child_id = FamilyMember.objects.filter(
                family_id=flowgroup.family_id,
                user_id=flowgroup.owner_id,
                role='CHILD',
            ).values_list('id', flat=True).first()
            if owner_child_id is not None:
                return [owner_child_id]
        return []

    @staticmethod
    def _shoplist_child_recipient_ids(shop_list):
        """Return CHILD member IDs assigned to a shopping list."""
        return list(
            shop_list.assigned_members.filter(role='CHILD').values_list('id', flat=True)
        )

    @staticmethod
    def transaction_payload(transaction):
        """Build the canonical serialized form of a transaction.

        Used by both the WebSocket broadcast (transaction_created /
        transaction_updated) and the AJAX save responses, so the client can
        render the same row shape no matter which channel delivered the
        data (issue #41: the actor's own client must not depend on the
        WebSocket broadcast to see its own save).
        """
        from .views.views_utils import get_currency_symbol

        # Extract numeric amount and currency code
        amount_value = str(transaction.amount.amount)
        currency_code = transaction.amount.currency.code
        currency_symbol = get_currency_symbol(currency_code)

        return {
            'id': transaction.id,
            'description': transaction.description,
            'amount': amount_value,
            'currency': currency_code,
            'currency_symbol': currency_symbol,
            'date': transaction.date.isoformat(),
            'realized': transaction.realized,
            'is_income': transaction.flow_group.group_type == 'INCOME',
            'is_investment': transaction.flow_group.is_investment,
            'is_fixed': getattr(transaction, 'is_fixed', False),
            'recurrence_total': getattr(transaction, 'recurrence_total', 0) or 0,
            'recurrence_current': getattr(transaction, 'recurrence_current', 0) or 0,
            'flow_group': {
                'id': transaction.flow_group.id,
                'name': transaction.flow_group.name,
                'type': transaction.flow_group.group_type,
                'is_credit_card': transaction.flow_group.is_credit_card,
                'is_card': transaction.flow_group.is_card,
                'is_amazon': getattr(transaction.flow_group, 'is_amazon', False),
                'linked_card_id': transaction.flow_group.linked_card_id,
                'due_day': transaction.flow_group.due_day,
                'card_last4': getattr(transaction.flow_group, 'card_last4', ''),
                'card_brand': getattr(transaction.flow_group, 'card_brand', ''),
                'currency': transaction.flow_group.currency,
            },
            'member': transaction.member.user.username if transaction.member else None,
            'member_id': transaction.member.id if transaction.member else None,
        }

    @staticmethod
    def _transaction_child_recipient_ids(transaction):
        fg = transaction.flow_group
        if fg.group_type == 'INCOME':
            if getattr(transaction, 'is_child_manual_income', False) and transaction.member_id:
                return [transaction.member_id]
            return []
        return WebSocketBroadcaster._flowgroup_child_recipient_ids(fg)

    @staticmethod
    def broadcast_transaction_created(transaction, actor_user):
        """Broadcast transaction creation"""
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=transaction.flow_group.family.id,
            child_member_ids=WebSocketBroadcaster._transaction_child_recipient_ids(transaction),
            message_type='transaction_created',
            data=WebSocketBroadcaster.transaction_payload(transaction),
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_transaction_updated(transaction, actor_user):
        """Broadcast transaction update (canonical payload, issue #41)"""
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=transaction.flow_group.family.id,
            child_member_ids=WebSocketBroadcaster._transaction_child_recipient_ids(transaction),
            message_type='transaction_updated',
            data=WebSocketBroadcaster.transaction_payload(transaction),
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_transaction_deleted(transaction_id, family_id, is_investment=False, is_income=False, actor_user=None, child_member_ids=None):
        """Broadcast transaction deletion"""
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=family_id,
            child_member_ids=child_member_ids,
            message_type='transaction_deleted',
            data={
                'id': transaction_id,
                'is_investment': is_investment,
                'is_income': is_income,
            },
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_flowgroup_updated(flowgroup, actor_user):
        """Broadcast FlowGroup update"""
        data = WebSocketBroadcaster._flowgroup_payload(flowgroup)
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=flowgroup.family.id,
            child_member_ids=WebSocketBroadcaster._flowgroup_child_recipient_ids(flowgroup),
            message_type='flowgroup_updated',
            data=data,
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_flowgroup_created(flowgroup, actor_user):
        """Broadcast FlowGroup creation (full payload, created message type)"""
        data = WebSocketBroadcaster._flowgroup_payload(flowgroup)
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=flowgroup.family.id,
            child_member_ids=WebSocketBroadcaster._flowgroup_child_recipient_ids(flowgroup),
            message_type='flowgroup_created',
            data=data,
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_credit_card_updated(card, actor_user):
        """Broadcast credit card (container FlowGroup) update"""
        data = WebSocketBroadcaster._flowgroup_payload(card)
        data['credit_card'] = WebSocketBroadcaster._credit_card_summary(card)
        WebSocketBroadcaster.broadcast_to_adults(
            family_id=card.family.id,
            message_type='credit_card_updated',
            data=data,
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_credit_card_deleted(card_id, family_id, actor_user=None):
        """Broadcast credit card deletion"""
        WebSocketBroadcaster.broadcast_to_adults(
            family_id=family_id,
            message_type='credit_card_deleted',
            data={'id': card_id},
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_credit_card_bill_paid(card, paid_in_period, cycle_context=None, actor_user=None):
        """Broadcast a card bill payment / reversal update (v1.8.2)."""
        from .utils.credit_card_utils import (
            _card_currency_code, build_card_cycle_context,
        )
        ctx = cycle_context or build_card_cycle_context(
            card, card.family, paid_in_period)
        data = {
            'card_id': card.id,
            'card_name': card.name,
            'currency': _card_currency_code(card),
            'paid_in_period': paid_in_period.isoformat(),
            'card_cycle': ctx,
        }
        WebSocketBroadcaster.broadcast_to_adults(
            family_id=card.family.id,
            message_type='credit_card_bill_paid',
            data=data,
            actor_user=actor_user
        )

    @staticmethod
    def _flowgroup_payload(flowgroup):
        """Build the shared FlowGroup broadcast payload."""
        from decimal import Decimal
        from django.db.models import Sum, Q
        from .views.views_utils import money_to_decimal

        is_cycle_card_container = False
        if (
            getattr(flowgroup, 'is_credit_card', False)
            and flowgroup.linked_card_id is None
            and flowgroup.family_id
            and flowgroup.period_start_date
        ):
            from .utils.credit_card_utils import uses_cycle_model
            is_cycle_card_container = uses_cycle_model(
                flowgroup.family, flowgroup.period_start_date
            )

        if is_cycle_card_container:
            from .utils.credit_card_utils import get_card_bill_transactions
            bill_txs = get_card_bill_transactions(
                flowgroup, flowgroup.period_start_date
            )
            estimated_total = sum(
                (money_to_decimal(t.amount) for t in bill_txs),
                Decimal('0.00'),
            ).quantize(Decimal('0.01'))
            realized_total = sum(
                (money_to_decimal(t.amount) for t in bill_txs if t.realized),
                Decimal('0.00'),
            ).quantize(Decimal('0.01'))
        else:
            agg = flowgroup.transactions.aggregate(
                estimated=Sum('amount'),
                realized=Sum('amount', filter=Q(realized=True)),
            )
            estimated_total = money_to_decimal(agg['estimated'])
            realized_total = money_to_decimal(agg['realized'])

        assigned_members = list(flowgroup.assigned_members.values_list('id', flat=True))
        assigned_children = list(flowgroup.assigned_children.values_list('id', flat=True))

        budgeted = flowgroup.budgeted_amount.amount if flowgroup.budgeted_amount else Decimal('0.00')
        budget_warning = False
        if not is_cycle_card_container and flowgroup.group_type in ['EXPENSE_MAIN', 'EXPENSE_SECONDARY']:
            budget_warning = estimated_total > budgeted

        # Issue #44 (comment 322): next-bill commitment travels with every
        # FlowGroup broadcast. Card containers carry the card-level split
        # (lineage-aware, same source as the detail page); linked groups
        # carry the group-scoped projection used by the dashboard table.
        next_bill_total = None
        if getattr(flowgroup, 'is_credit_card', False):
            from .utils.credit_card_utils import (
                get_card_next_bill_total,
                get_group_next_bill_total,
            )

            if flowgroup.linked_card_id is None:
                card_next = get_card_next_bill_total(
                    flowgroup, flowgroup.period_start_date
                )
                next_bill_total = (
                    str(card_next) if card_next is not None else None
                )
            else:
                group_next = get_group_next_bill_total(
                    flowgroup, flowgroup.period_start_date
                )
                next_bill_total = (
                    str(group_next) if group_next is not None else None
                )

        return {
            'id': flowgroup.id,
            'name': flowgroup.name,
            'owner_id': flowgroup.owner_id if hasattr(flowgroup, 'owner_id') else None,
            'budgeted_amount': str(flowgroup.budgeted_amount.amount) if flowgroup.budgeted_amount else '0.00',
            'currency': flowgroup.budgeted_amount.currency.code if flowgroup.budgeted_amount else '',
            'group_currency': flowgroup.currency,
            'total_estimated': str(estimated_total),
            'total_realized': str(realized_total),
            'budget_warning': budget_warning,
            'next_bill_total': next_bill_total,
            'is_shared': flowgroup.is_shared,
            'is_kids_group': flowgroup.is_kids_group,
            'is_investment': flowgroup.is_investment,
            'is_credit_card': flowgroup.is_credit_card,
            'is_amazon': getattr(flowgroup, 'is_amazon', False),
            'is_recurring': flowgroup.is_recurring,
            'realized': flowgroup.realized,
            'closed': flowgroup.closed if hasattr(flowgroup, 'closed') else False,
            'due_day': flowgroup.due_day,
            'card_last4': getattr(flowgroup, 'card_last4', ''),
            'card_brand': getattr(flowgroup, 'card_brand', ''),
            'linked_card_id': flowgroup.linked_card_id,
            'linked_card_name': (
                flowgroup.linked_card.name if flowgroup.linked_card_id else None
            ),
            'assigned_members': assigned_members,
            'assigned_children': assigned_children,
        }

    @staticmethod
    def _credit_card_summary(card):
        """Compact card summary for credit-card specific events."""
        return {
            'id': card.id,
            'name': card.name,
            'due_day': card.due_day,
            'card_last4': getattr(card, 'card_last4', ''),
            'card_brand': getattr(card, 'card_brand', ''),
            'is_shared': card.is_shared,
            'closed': card.closed,
            'order': card.order,
            'period_start_date': card.period_start_date.isoformat(),
        }

    @staticmethod
    def broadcast_investment_updated(investment, actor_user=None):
        """Canonical investment payload: WebSocket broadcast AND AJAX
        responses use the same dict (issue #41 pattern)."""
        WebSocketBroadcaster.broadcast_to_adults(
            family_id=investment.family_id,
            message_type='investment_updated',
            data=WebSocketBroadcaster.investment_payload(investment),
            actor_user=actor_user
        )

    @staticmethod
    def investment_payload(investment):
        """Canonical serialized form of an investment (global screen,
        per-record currency badge)."""
        plugin = investment.plugin
        return {
            'id': investment.id,
            'name': investment.name,
            'plugin_code': investment.plugin_code,
            'plugin_name': str(plugin.name),
            'supports_interest': plugin.supports_interest,
            'currency': investment.currency or (
                investment.balance.currency.code if investment.balance else ''),
            'balance': str(investment.balance.amount),
            'annual_rate': str(investment.annual_rate) if investment.annual_rate is not None else None,
            'maturity_date': investment.maturity_date.isoformat() if investment.maturity_date else None,
            'ir_rate': str(investment.ir_rate),
        }

    @staticmethod
    def available_balance_payload(currency, available_balance):
        """Canonical serialized form of one currency silo's stored Available
        Investment Balance (used by the WebSocket broadcast AND the AJAX
        responses)."""
        return {
            'currency': currency,
            'available_balance': str(available_balance.quantize(Decimal('0.01'))),
        }

    @staticmethod
    def broadcast_investment_balance_updated(family, currency, available_balance, actor_user=None):
        """Broadcast the stored Available Investment Balance of one silo."""
        WebSocketBroadcaster.broadcast_to_adults(
            family_id=family.id,
            message_type='investment_balance_updated',
            data=WebSocketBroadcaster.available_balance_payload(currency, available_balance),
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_bank_balance_updated(bank_balance, actor_user, total_bank_balance=None):
        """Broadcast bank balance update"""
        from django.db.models import Sum
        from .models import BankBalance
        from decimal import Decimal

        # Imported lazily: views.* imports websocket_utils at module level,
        # so a module-level import here creates a circular import whenever
        # websocket_utils is the first `finances` module loaded (e.g. by the
        # investment deposit/withdraw helpers).
        from .views.views_utils import money_to_decimal

        if total_bank_balance is None:
            # Calculate total bank balance for the period (same currency silo)
            tot_bank = BankBalance.objects.filter(
                family=bank_balance.family,
                period_start_date=bank_balance.period_start_date,
                amount_currency=bank_balance.amount_currency
            ).aggregate(total=Sum('amount'))['total']
            total_bank_balance = money_to_decimal(tot_bank)
        else:
            total_bank_balance = money_to_decimal(total_bank_balance)

        WebSocketBroadcaster.broadcast_to_adults(
            family_id=bank_balance.family.id,
            message_type='bank_balance_updated',
            data={
                'id': bank_balance.id,
                'description': bank_balance.description,
                'amount': str(bank_balance.amount.amount),
                'currency': bank_balance.amount_currency,
                'date': bank_balance.date.strftime('%Y-%m-%d'),
                'member_id': bank_balance.member.id if bank_balance.member else None,
                'member_name': bank_balance.member.user.username if bank_balance.member else 'Family',
                'total_bank_balance': str(total_bank_balance.quantize(Decimal('0.01'))),
            },
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_notification(family_id, title, message, level='info'):
        """
        Broadcast a notification to all family members

        Args:
            family_id: ID of the family
            title: Notification title
            message: Notification message
            level: Notification level (info, success, warning, error)
        """
        WebSocketBroadcaster.broadcast_to_family(
            family_id=family_id,
            message_type='notification',
            data={
                'title': title,
                'message': message,
                'level': level
            },
            actor_user=None
        )

    @staticmethod
    def broadcast_configuration_updated(family_configuration, actor_user):
        """Broadcast family configuration update"""
        WebSocketBroadcaster.broadcast_to_family(
            family_id=family_configuration.family.id,
            message_type='configuration_updated',
            data={
                'base_currency': family_configuration.base_currency,
                'period_type': family_configuration.period_type,
                'starting_day': family_configuration.starting_day,
                'base_date': family_configuration.base_date.strftime('%Y-%m-%d') if family_configuration.base_date else None,
                'bank_reconciliation_tolerance': str(family_configuration.bank_reconciliation_tolerance),
            },
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_member_added(member, actor_user):
        """Broadcast new family member addition (email restricted to adult sockets)."""
        WebSocketBroadcaster.broadcast_to_adults(
            family_id=member.family.id,
            message_type='member_added',
            data={
                'id': member.id,
                'username': member.user.username,
                'email': member.user.email or '',
                'role': member.role,
                'role_display': member.get_role_display(),
            },
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_member_updated(member, actor_user):
        """Broadcast family member update (email restricted to adult sockets)."""
        WebSocketBroadcaster.broadcast_to_adults(
            family_id=member.family.id,
            message_type='member_updated',
            data={
                'id': member.id,
                'username': member.user.username,
                'email': member.user.email or '',
                'role': member.role,
                'role_display': member.get_role_display(),
            },
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_member_removed(member_id, family_id, username, actor_user):
        """Broadcast family member removal"""
        WebSocketBroadcaster.broadcast_to_family(
            family_id=family_id,
            message_type='member_removed',
            data={
                'id': member_id,
                'username': username,
            },
            actor_user=actor_user
        )

    # ==============================================
    # SHOPPING LISTS (v1.8.1 T23)
    # ==============================================

    @staticmethod
    def _shoplist_payload(shop_list):
        """Canonical serialized form of a shopping list (list-level).

        Carries everything the lists dashboard needs to upsert a list
        card/row client-side: identity, name, currency silo, item count
        and total. Single source of truth for shoplist_created /
        shoplist_updated broadcasts.
        """
        from django.db.models import Count, Sum
        from .views.views_utils import get_currency_symbol, money_to_decimal

        agg = shop_list.items.aggregate(cnt=Count('id'), total=Sum('amount'))
        item_count = agg['cnt'] or 0
        total_amount = money_to_decimal(agg['total'])
        config = getattr(shop_list.family, 'configuration', None)
        currency_code = shop_list.currency or (
            config.base_currency if config else 'USD')

        return {
            'id': shop_list.id,
            'name': shop_list.name,
            'currency': currency_code,
            'currency_symbol': get_currency_symbol(currency_code),
            'item_count': item_count,
            'total_amount': str(total_amount),
            'is_shared': shop_list.is_shared,
        }

    @staticmethod
    def _shoplist_item_payload(item):
        """Canonical serialized form of one shopping list item.

        Mirrors the save_shop_list_item_ajax AJAX response shape and adds
        the parent list id plus the list aggregates so the lists dashboard
        can update counts/totals without a refetch.
        """
        from urllib.parse import urlparse
        from django.db.models import Count, Sum
        from .views.views_utils import money_to_decimal

        link_domain = ''
        if item.link:
            parsed = urlparse(item.link)
            link_domain = parsed.netloc

        shop_list = item.shop_list
        agg = shop_list.items.aggregate(cnt=Count('id'), total=Sum('amount'))
        item_count = agg['cnt'] or 0
        total_amount = money_to_decimal(agg['total'])
        config = getattr(shop_list.family, 'configuration', None)
        currency_code = shop_list.currency or (
            config.base_currency if config else 'USD')

        return {
            'shop_list_id': shop_list.id,
            'item_id': item.id,
            'description': item.description,
            'amount': str(money_to_decimal(item.amount)),
            'currency': currency_code,
            'link': item.link,
            'link_domain': link_domain,
            'realized': item.realized,
            'order': item.order,
            'list_item_count': item_count,
            'list_total_amount': str(total_amount),
        }

    @staticmethod
    def broadcast_shoplist_created(shop_list, actor_user):
        """Broadcast a new (or cloned) shopping list"""
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=shop_list.family.id,
            child_member_ids=WebSocketBroadcaster._shoplist_child_recipient_ids(shop_list),
            message_type='shoplist_created',
            data=WebSocketBroadcaster._shoplist_payload(shop_list),
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_shoplist_updated(shop_list, actor_user):
        """Broadcast a shopping list metadata update (name/sharing)"""
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=shop_list.family.id,
            child_member_ids=WebSocketBroadcaster._shoplist_child_recipient_ids(shop_list),
            message_type='shoplist_updated',
            data=WebSocketBroadcaster._shoplist_payload(shop_list),
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_shoplist_deleted(list_id, family_id, actor_user):
        """Broadcast a shopping list deletion"""
        WebSocketBroadcaster.broadcast_to_family(
            family_id=family_id,
            message_type='shoplist_deleted',
            data={'id': list_id},
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_shoplist_item_saved(item, actor_user):
        """Broadcast a shopping list item create/update"""
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=item.shop_list.family.id,
            child_member_ids=WebSocketBroadcaster._shoplist_child_recipient_ids(item.shop_list),
            message_type='shoplist_item_saved',
            data=WebSocketBroadcaster._shoplist_item_payload(item),
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_shoplist_item_deleted(item_id, shop_list, actor_user):
        """Broadcast a shopping list item deletion.

        Carries the post-delete list aggregates so the lists dashboard can
        update counts/totals.
        """
        from django.db.models import Count, Sum
        from .views.views_utils import get_currency_symbol, money_to_decimal

        agg = shop_list.items.aggregate(cnt=Count('id'), total=Sum('amount'))
        item_count = agg['cnt'] or 0
        total_amount = money_to_decimal(agg['total'])
        config = getattr(shop_list.family, 'configuration', None)
        currency_code = shop_list.currency or (
            config.base_currency if config else 'USD')

        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=shop_list.family.id,
            child_member_ids=WebSocketBroadcaster._shoplist_child_recipient_ids(shop_list),
            message_type='shoplist_item_deleted',
            data={
                'shop_list_id': shop_list.id,
                'item_id': item_id,
                'currency': currency_code,
                'currency_symbol': get_currency_symbol(currency_code),
                'list_item_count': item_count,
                'list_total_amount': str(total_amount),
            },
            actor_user=actor_user
        )

    @staticmethod
    def broadcast_shoplist_items_reordered(shop_list, items_data, actor_user):
        """Broadcast a shopping list item reorder.

        ``items_data`` is the [{id, order}] sequence as saved.
        """
        WebSocketBroadcaster.broadcast_to_adults_and_children(
            family_id=shop_list.family.id,
            child_member_ids=WebSocketBroadcaster._shoplist_child_recipient_ids(shop_list),
            message_type='shoplist_items_reordered',
            data={
                'shop_list_id': shop_list.id,
                'items': items_data,
            },
            actor_user=actor_user
        )
