# finances/notification_utils.py

from django.utils import timezone
from django.urls import reverse
from django.conf import settings
from django.utils.translation import gettext as _
from decimal import Decimal
from ..views.views_utils import money_to_decimal
from django.db import transaction


# Mapping from notification_type to the user preference field
NOTIFICATION_TYPE_TO_EMAIL_FIELD = {
    'OVERDUE': 'email_notify_overdue',
    'OVERBUDGET': 'email_notify_overbudget',
    'NEW_TRANSACTION': 'email_notify_new_transaction',
    'OVERDUE_WARNING': 'email_notify_overdue',  # New type uses same preference as OVERDUE
}

# Human-readable labels for email subjects
NOTIFICATION_TYPE_LABELS = {
    'OVERDUE': 'Overdue Transaction',
    'OVERBUDGET': 'Over Budget',
    'NEW_TRANSACTION': 'New Transaction',
    'OVERDUE_WARNING': 'Upcoming Due Date',  # New type for upcoming warnings
}

# Human-readable descriptions for email body summaries
NOTIFICATION_TYPE_DESCRIPTIONS = {
    'OVERDUE': 'A payment is overdue and needs attention.',
    'OVERDUE_WARNING': 'A payment is coming due soon.',
    'OVERBUDGET': 'Spending has exceeded the budgeted amount.',
    'NEW_TRANSACTION': 'A new transaction was added to your account.',
}


def send_notification_email(member, notification):
    """
    Sends an email notification to a member if they have email notifications enabled
    for the given notification type.
    """
    user = member.user
    debug_enabled = getattr(settings, 'DEBUG', False)

    # Check if user opted out of emails for this specific notification
    if notification.email_opted_out:
        if debug_enabled:
            print(f"[DEBUG NOTIF EMAIL] Skipped (user opted out): {notification.id}")
        return False

    # Check if email system is configured
    if not (hasattr(settings, 'EMAIL_HOST') and settings.EMAIL_HOST):
        if debug_enabled:
            print(f"[DEBUG NOTIF EMAIL] Skipped (EMAIL_HOST not configured) - Email system is not configured in settings")
        return False

    # Check if user has email
    if not user.email:
        if debug_enabled:
            print(f"[DEBUG NOTIF EMAIL] Skipped (user {user.username} has no email)")
        return False

    # Check if user has email notifications enabled
    if not user.email_notifications_enabled:
        if debug_enabled:
            print(f"[DEBUG NOTIF EMAIL] Skipped (user {user.username} has email_notifications_enabled=False)")
        return False

    # Check if user has this specific notification type enabled
    email_field = NOTIFICATION_TYPE_TO_EMAIL_FIELD.get(notification.notification_type)
    if not email_field or not getattr(user, email_field, False):
        if debug_enabled:
            print(f"[DEBUG NOTIF EMAIL] Skipped (user {user.username} has {email_field}=False for type {notification.notification_type})")
        return False

    if debug_enabled:
        print(f"[DEBUG NOTIF EMAIL] Attempting to send email to {user.email} for notification {notification.id} (type: {notification.notification_type})")

    try:
        from django.core.mail import send_mail

        type_label = NOTIFICATION_TYPE_LABELS.get(notification.notification_type, notification.notification_type)
        type_description = NOTIFICATION_TYPE_DESCRIPTIONS.get(notification.notification_type, '')

        subject = f'SweetMoney - {type_label}'

        base_url = getattr(settings, 'SITE_URL', '').rstrip('/')
        full_url = f'{base_url}{notification.target_url}' if base_url and notification.target_url else notification.target_url

        # Generate unsubscribe URL
        unsubscribe_url = f'{base_url}/notifications/{notification.id}/unsubscribe/{notification.unsubscribe_token}' if base_url else ''

        # Build email with summary and full hyperlink
        message = f'''Hi {user.first_name or user.username},

{type_label}
{type_description}

{notification.message}

'''

        # Only include links if SITE_URL is configured
        if base_url:
            if full_url:
                message += f'''
View details: {full_url}
'''
            if unsubscribe_url:
                message += f'''
Unsubscribe from these emails: {unsubscribe_url}
'''

        message += '''
--
SweetMoney - Family Finance Management
'''

        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@sweetmoney.local')

        send_mail(
            subject,
            message,
            from_email,
            [user.email],
            fail_silently=True,
        )

        # Defer the database update until after the current transaction completes
        # This prevents "You can't execute queries until the end of the 'atomic' block" errors
        def update_email_timestamp():
            notification.last_email_sent_at = timezone.now()
            notification.save(update_fields=['last_email_sent_at'])

        transaction.on_commit(update_email_timestamp)
        return True

    except Exception as e:
        debug_enabled = getattr(settings, 'DEBUG', False)
        if debug_enabled:
            print(f"[DEBUG NOTIF EMAIL] Error sending email to {user.email}: {e}")
        return False


def dispatch_notification_email(member, notification):
    """
    Dispatches notification email sending without blocking HTTP responses.
    - In tests: runs synchronously so mocks/assertions work deterministically.
    - With Redis + Celery (non-eager): enqueues Celery task on transaction commit.
    - Local dev without Redis: spawns a daemon thread on transaction commit.
    """
    import sys
    import threading
    from django.db import close_old_connections

    is_testing = (
        getattr(settings, 'TESTING', False)
        or 'test' in sys.argv
        or getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False)
    )
    if is_testing:
        return send_notification_email(member, notification)

    member_id = member.id
    notification_id = notification.id

    def _enqueue():
        if getattr(settings, 'REDIS_AVAILABLE', False):
            try:
                from ..tasks import send_notification_email_task
                send_notification_email_task.delay(member_id, notification_id)
                return
            except Exception:
                pass

        def _worker():
            close_old_connections()
            try:
                from ..models import FamilyMember, Notification
                m = FamilyMember.objects.select_related('user').filter(id=member_id).first()
                n = Notification.objects.filter(id=notification_id).first()
                if m and n:
                    send_notification_email(m, n)
            finally:
                close_old_connections()

        threading.Thread(target=_worker, daemon=True).start()

    transaction.on_commit(_enqueue)
    return True


def create_overdue_notifications(family, member):
    """
    Creates notifications for overdue transactions AND upcoming due dates.
    Removes notifications when transactions are no longer overdue (paid or date updated).
    Does not create duplicates for transactions that have already been notified.

    IMPORTANT: Only creates notifications for FlowGroups the member has access to.
    This ensures users only receive notifications for transactions in FlowGroups
    they can actually see and access.
    """
    from ..models import Transaction, Notification, FlowGroupAccess
    import datetime as dt
    from django.db.models import Q

    today = timezone.localdate()
    days_before = member.email_notify_overdue_days_before

    # Calculate warning threshold date
    warning_date = today + dt.timedelta(days=days_before) if days_before > 0 else today

    debug_enabled = getattr(settings, 'DEBUG', False)

    if debug_enabled:
        print(f"[DEBUG OVERDUE] Checking for member: {member.user.username}")
        print(f"[DEBUG OVERDUE] Today: {today}")
        print(f"[DEBUG OVERDUE] Days before setting: {days_before}")
        print(f"[DEBUG OVERDUE] Warning date: {warning_date}")

    # Prefetch M2Ms and owner to avoid N+1 queries inside check_member_access_to_flow_group
    transactions_to_check = list(
        Transaction.objects.filter(
            flow_group__family=family,
            realized=False,
        ).filter(
            Q(date__lt=today) | Q(date=warning_date)
        ).select_related('flow_group', 'flow_group__owner', 'member')
        .prefetch_related('flow_group__assigned_members', 'flow_group__assigned_children')
    )

    if debug_enabled:
        print(f"[DEBUG OVERDUE] Transactions to check: {len(transactions_to_check)}")

    explicit_access_ids = None
    if member.role == 'CHILD':
        explicit_access_ids = set(
            FlowGroupAccess.objects.filter(member=member).values_list('flow_group_id', flat=True)
        )

    # Pre-load existing overdue/warning notifications for this member in a single query
    all_overdue_notifs = list(
        Notification.objects.filter(
            member=member,
            notification_type__in=['OVERDUE', 'OVERDUE_WARNING']
        ).select_related('transaction')
    )
    existing_notif_keys = {
        (n.notification_type, n.transaction_id) for n in all_overdue_notifs if n.transaction_id
    }

    notifications_created = 0
    from finances.websocket_utils import WebSocketBroadcaster

    for tx in transactions_to_check:
        has_access = check_member_access_to_flow_group(
            member, tx.flow_group, tx, explicit_access_ids=explicit_access_ids
        )

        if debug_enabled:
            print(f"[DEBUG OVERDUE] Transaction {tx.id} ({tx.description}): Member {member.user.username} has access: {has_access}")

        if not has_access:
            continue

        if tx.date < today:
            days_overdue = (today - tx.date).days
            if days_overdue == 1:
                message = _("Transaction '%(description)s' is %(days)d day overdue") % {
                    'description': tx.description,
                    'days': days_overdue
                }
            else:
                message = _("Transaction '%(description)s' is %(days)d days overdue") % {
                    'description': tx.description,
                    'days': days_overdue
                }
            notification_type = 'OVERDUE'
        elif tx.date == warning_date and days_before > 0:
            message = _("Transaction '%(description)s' is due in %(days)d day(s)") % {
                'description': tx.description,
                'days': days_before
            }
            notification_type = 'OVERDUE_WARNING'
        else:
            continue

        if (notification_type, tx.id) in existing_notif_keys:
            continue

        target_url = reverse('edit_flow_group', kwargs={'group_id': tx.flow_group.id}) + f"?period={tx.flow_group.period_start_date.strftime('%Y-%m-%d')}"

        if debug_enabled:
            print(f"[DEBUG OVERDUE] Creating notification: {notification_type} - {message}")

        notif, created = Notification.objects.get_or_create(
            family=family,
            member=member,
            notification_type=notification_type,
            transaction=tx,
            defaults={
                'flow_group': tx.flow_group,
                'message': message,
                'target_url': target_url
            }
        )

        if created:
            existing_notif_keys.add((notification_type, tx.id))
            send_notification_email(member, notif)
            WebSocketBroadcaster.broadcast_to_member(
                family_id=family.id,
                member_id=member.id,
                message_type='notification_created',
                data={
                    'notification_id': notif.id,
                    'type': notif.notification_type,
                    'message': notif.message,
                    'target_url': notif.target_url,
                    'created_at': notif.created_at.isoformat()
                }
            )
            notifications_created += 1

    # Remove stale notifications in a single bulk delete
    to_remove = []
    for notif in all_overdue_notifs:
        tx = notif.transaction
        if not tx:
            to_remove.append((notif.id, notif.notification_type, None))
        elif tx.realized or tx.date >= today:
            to_remove.append((notif.id, notif.notification_type, tx.id))

    if to_remove:
        Notification.objects.filter(id__in=[item[0] for item in to_remove]).delete()
        from finances.utils.metrics_cache import invalidate_unread_notif_count
        invalidate_unread_notif_count(member.id)
        for notif_id, notif_type, tx_id in to_remove:
            WebSocketBroadcaster.broadcast_to_member(
                family_id=family.id,
                member_id=member.id,
                message_type='notification_removed',
                data={
                    'notification_id': notif_id,
                    'type': notif_type,
                    'transaction_id': tx_id
                }
            )

    return notifications_created


def create_overbudget_notifications(family, member, flow_group_to_check=None):
    """
    Cria notificações para FlowGroups que excederam o orçamento.
    Remove notificações de overbudget quando o budget volta ao normal.

    IMPORTANTE: Cria APENAS UMA notificação por FlowGroup, independentemente
    de quantos itens/transações o FlowGroup possui.

    IMPORTANTE: Apenas cria notificações para FlowGroups que o membro tem acesso.
    Isso garante que usuários só recebam notificações de grupos que podem ver.

    Args:
    family: Family object
    member: FamilyMember object
    flow_group_to_check: Optional - se fornecido, verifica apenas este FlowGroup
    """
    from ..models import FlowGroup, Notification, FlowGroupAccess
    from ..utils.credit_card_utils import uses_cycle_model
    from ..utils.period_utils import get_current_period_dates
    from django.db.models import Sum, Q
    import logging
    logger = logging.getLogger(__name__)

    debug_enabled = getattr(settings, 'DEBUG', False)

    if debug_enabled:
        print(f"[DEBUG OVERBUDGET] Checking overbudget notifications for {member.user.username}")
        print(f"[DEBUG OVERBUDGET] Family: {family.name} (ID: {family.id})")
        if flow_group_to_check:
            print(f"[DEBUG OVERBUDGET] Checking ONLY flow_group: {flow_group_to_check.name}")

    # Se fornecido flow_group_to_check, verifica apenas aquele FlowGroup
    if flow_group_to_check:
        if not (flow_group_to_check.group_type == 'EXPENSE_MAIN' or flow_group_to_check.group_type == 'EXPENSE_SECONDARY'):
            if debug_enabled:
                print(f"[DEBUG OVERBUDGET] FlowGroup is not expense type, skipping")
            return 0

        expense_groups = list(
            FlowGroup.objects.filter(id=flow_group_to_check.id)
            .select_related('owner')
            .prefetch_related('assigned_members', 'assigned_children')
            .annotate(total_spent=Sum('transactions__amount'))
        )
    else:
        # Scope to current period so historical periods aren't rescanned daily
        current_start_date, _end_date, _label = get_current_period_dates(family)
        expense_groups = list(
            FlowGroup.objects.filter(
                family=family,
                period_start_date=current_start_date,
                group_type__in=['EXPENSE_MAIN', 'EXPENSE_SECONDARY'],
            )
            .select_related('owner')
            .prefetch_related('assigned_members', 'assigned_children')
            .annotate(total_spent=Sum('transactions__amount'))
        )

    if debug_enabled:
        print(f"[DEBUG OVERBUDGET] Found {len(expense_groups)} expense groups to check")

    explicit_access_ids = None
    if member.role == 'CHILD':
        explicit_access_ids = set(
            FlowGroupAccess.objects.filter(member=member).values_list('flow_group_id', flat=True)
        )

    # Pre-load existing OVERBUDGET notifications for this member & candidate groups
    group_ids = [fg.id for fg in expense_groups]
    existing_notifs_by_group = {}
    if group_ids:
        for n in Notification.objects.filter(
            member=member,
            flow_group_id__in=group_ids,
            notification_type='OVERBUDGET',
        ):
            existing_notifs_by_group.setdefault(n.flow_group_id, []).append(n)

    notifications_created = 0
    to_remove = []
    from finances.websocket_utils import WebSocketBroadcaster

    for flow_group in expense_groups:
        if debug_enabled:
            print(f"[DEBUG OVERBUDGET] Checking group: {flow_group.name} (ID: {flow_group.id}, type: {flow_group.group_type})")

        has_access = check_member_access_to_flow_group(
            member, flow_group, explicit_access_ids=explicit_access_ids
        )

        if debug_enabled:
            print(f"[DEBUG OVERBUDGET] Member {member.user.username} has access: {has_access}")

        if not has_access:
            continue

        group_existing = existing_notifs_by_group.get(flow_group.id, [])

        # Starting in v1.8.1, cycle-mode credit card containers have no budget.
        is_cycle_card_container = bool(
            flow_group.is_credit_card
            and flow_group.linked_card_id is None
            and uses_cycle_model(family, flow_group.period_start_date)
        )
        if is_cycle_card_container:
            for n in group_existing:
                to_remove.append((n.id, flow_group.id))
            continue

        transaction_total = money_to_decimal(flow_group.total_spent or Decimal('0'))
        budgeted = money_to_decimal(flow_group.budgeted_amount)

        if debug_enabled:
            print(f"[DEBUG OVERBUDGET]   Realized total: {transaction_total}")
            print(f"[DEBUG OVERBUDGET]   Budgeted amount: {budgeted}")
            print(f"[DEBUG OVERBUDGET]   Is over budget? {transaction_total > budgeted}")

        if transaction_total > budgeted:
            if group_existing:
                logger.debug(f"[OVERBUDGET] Notification already existed: {flow_group.name}")
                continue

            over_amount = (transaction_total - budgeted).quantize(Decimal('0.01'))
            message = _("%(name)s is over budget by %(amount)s") % {
                'name': flow_group.name,
                'amount': over_amount
            }
            target_url = reverse('edit_flow_group', kwargs={'group_id': flow_group.id}) + f"?period={flow_group.period_start_date.strftime('%Y-%m-%d')}"

            if debug_enabled:
                print(f"[DEBUG OVERBUDGET]   Creating overbudget notification!")
                print(f"[DEBUG OVERBUDGET]   Message: {message}")
                print(f"[DEBUG OVERBUDGET]   Target URL: {target_url}")

            notif, created = Notification.objects.get_or_create(
                family=family,
                member=member,
                notification_type='OVERBUDGET',
                flow_group=flow_group,
                defaults={
                    'message': message,
                    'target_url': target_url
                }
            )

            if created:
                logger.info(f"[OVERBUDGET] Created notification for {member.user.username}: {flow_group.name} over by {over_amount}")
                send_notification_email(member, notif)
                WebSocketBroadcaster.broadcast_to_member(
                    family_id=family.id,
                    member_id=member.id,
                    message_type='notification_created',
                    data={
                        'notification_id': notif.id,
                        'type': notif.notification_type,
                        'message': notif.message,
                        'target_url': notif.target_url,
                        'created_at': notif.created_at.isoformat(),
                        'flow_group_id': flow_group.id
                    }
                )
                notifications_created += 1
            else:
                logger.debug(f"[OVERBUDGET] Notification already existed (race condition avoided): {flow_group.name}")
        else:
            for n in group_existing:
                to_remove.append((n.id, flow_group.id))

    if to_remove:
        Notification.objects.filter(id__in=[item[0] for item in to_remove]).delete()
        from finances.utils.metrics_cache import invalidate_unread_notif_count
        invalidate_unread_notif_count(member.id)
        for notif_id, fg_id in to_remove:
            WebSocketBroadcaster.broadcast_to_member(
                family_id=family.id,
                member_id=member.id,
                message_type='notification_removed',
                data={
                    'notification_id': notif_id,
                    'type': 'OVERBUDGET',
                    'flow_group_id': fg_id
                }
            )

    return notifications_created


def create_new_transaction_notification(transaction, exclude_member=None, is_edit=False):
    """
    Creates notifications for a new or edited transaction.
    Removes old notifications from the same transaction before creating a new one.

    Args:
    transaction: Transaction instance
    exclude_member: FamilyMember who should not receive notifications (who created/edited)
    is_edit: Boolean indicating if this is an edit (True) or new transaction (False)
    """
    from ..models import FamilyMember, Notification

    debug_enabled = getattr(settings, 'DEBUG', False)

    if debug_enabled:
        print(f"[DEBUG NOTIF] Starting create_new_transaction_notification")
        print(f"[DEBUG NOTIF] Transaction: {transaction.id} - {transaction.description}")
        print(f"[DEBUG NOTIF] Exclude member: {exclude_member.user.username if exclude_member else 'None'}")

    family = transaction.flow_group.family
    flow_group = transaction.flow_group

    if debug_enabled:
        print(f"[DEBUG NOTIF] Family: {family.name}")
        print(f"[DEBUG NOTIF] FlowGroup: {flow_group.name} (ID: {flow_group.id})")
        print(f"[DEBUG NOTIF] FlowGroup type: {flow_group.group_type}")
        print(f"[DEBUG NOTIF] Is shared: {flow_group.is_shared}")
        print(f"[DEBUG NOTIF] Is kids group: {flow_group.is_kids_group}")
        print(f"[DEBUG NOTIF] Transaction is_child_expense: {transaction.is_child_expense}")
        print(f"[DEBUG NOTIF] Transaction is_child_manual_income: {transaction.is_child_manual_income}")

    # Determines who should receive the notification
    members_to_notify = []

    # For each family member
    all_members = family.members.all()

    if debug_enabled:
        print(f"[DEBUG NOTIF] Total family members: {all_members.count()}")

    for member in all_members:
        if debug_enabled:
            print(f"[DEBUG NOTIF] Checking member: {member.user.username} (role: {member.role}, ID: {member.id})")

        # Does not notify who created/edited the transaction
        if exclude_member and member.id == exclude_member.id:
            if debug_enabled:
                print(f"[DEBUG NOTIF]   -> Skipped (is the editor)")
            continue

        # Verifica se o membro tem acesso ao FlowGroup
        has_access = check_member_access_to_flow_group(member, flow_group, transaction)

        if has_access:
            members_to_notify.append(member)
            if debug_enabled:
                print(f"[DEBUG NOTIF]   -> WILL BE NOTIFIED")
        else:
            if debug_enabled:
                print(f"[DEBUG NOTIF]   -> NO ACCESS - will not be notified")

    if debug_enabled:
        print(f"[DEBUG NOTIF] Total members to notify: {len(members_to_notify)}")
    
    # Remove notifications for members who should NO LONGER be notified
    # (e.g., they lost access to the FlowGroup)
    members_to_notify_ids = [m.id for m in members_to_notify]
    deleted_count = Notification.objects.filter(
        transaction=transaction,
        notification_type='NEW_TRANSACTION',
        is_acknowledged=False
    ).exclude(
        member_id__in=members_to_notify_ids
    ).delete()[0]

    if deleted_count > 0:
        from finances.utils.metrics_cache import invalidate_family_notif_counts
        invalidate_family_notif_counts(family.id)
    if debug_enabled and deleted_count > 0:
        print(f"[DEBUG NOTIF] Deleted {deleted_count} notifications for members who lost access")

    # Create or update notifications
    notifications_created = 0
    for member in members_to_notify:
        creator_name = exclude_member.user.username if exclude_member else _("Someone")

        # Mensagem simplificada - diferente para edição vs criação
        if is_edit:
            message = _("%(creator)s edited '%(description)s' in '%(group)s'") % {
                'creator': creator_name,
                'description': transaction.description,
                'group': flow_group.name
            }
        else:
            message = _("%(creator)s added '%(description)s' in '%(group)s'") % {
                'creator': creator_name,
                'description': transaction.description,
                'group': flow_group.name
            }

        # URL para o FlowGroup específico
        target_url = reverse('edit_flow_group', kwargs={'group_id': flow_group.id}) + f"?period={flow_group.period_start_date.strftime('%Y-%m-%d')}"

        if debug_enabled:
            print(f"[DEBUG NOTIF] Creating/updating notification for {member.user.username}")
            print(f"[DEBUG NOTIF]   Message: {message}")
            print(f"[DEBUG NOTIF]   Target URL: {target_url}")

        # Use update_or_create to prevent duplicate notifications and broadcasts
        notif, created = Notification.objects.update_or_create(
            family=family,
            member=member,
            notification_type='NEW_TRANSACTION',
            transaction=transaction,
            is_acknowledged=False,  # Only update unacknowledged notifications
            defaults={
                'flow_group': flow_group,
                'message': message,
                'target_url': target_url
            }
        )

        if debug_enabled:
            print(f"[DEBUG NOTIF]   Notification {'created' if created else 'updated'} with ID: {notif.id}")

        # Only send email and broadcast if this is a NEW notification
        if created:
            # Dispatch email notification asynchronously (Celery / daemon thread)
            dispatch_notification_email(member, notif)

            # Broadcast notification only to the recipient member's sockets
            from finances.websocket_utils import WebSocketBroadcaster
            WebSocketBroadcaster.broadcast_to_member(
                family_id=family.id,
                member_id=member.id,
                message_type='notification_created',
                data={
                    'notification_id': notif.id,
                    'type': notif.notification_type,
                    'message': notif.message,
                    'target_url': notif.target_url,
                    'created_at': notif.created_at.isoformat()
                }
            )

            notifications_created += 1

    if debug_enabled:
        print(f"[DEBUG NOTIF] Total NEW notifications created: {notifications_created}")

    return notifications_created



def check_member_access_to_flow_group(member, flow_group, transaction=None, explicit_access_ids=None):
    """
    Checks if a member has access to a FlowGroup.
    Considers child transactions.

    Args:

    member: FamilyMember instance
    flow_group: FlowGroup instance
    transaction: Transaction instance (optional, for special cases)
    explicit_access_ids: Optional pre-fetched set of flow_group IDs with explicit FlowGroupAccess

    Returns:
    bool: True if the member has access

    """
    from ..models import FlowGroupAccess

    debug_enabled = getattr(settings, 'DEBUG', False)

    if debug_enabled:
        print(f"[DEBUG ACCESS] Checking access for {member.user.username} to {flow_group.name}")
        print(f"[DEBUG ACCESS]   Member role: {member.role}")
        print(f"[DEBUG ACCESS]   FlowGroup owner: {flow_group.owner.username if flow_group.owner else 'None'}")
        print(f"[DEBUG ACCESS]   Is shared: {flow_group.is_shared}")
        print(f"[DEBUG ACCESS]   Is kids group: {flow_group.is_kids_group}")

    # ADMIN sempre tem acesso
    if member.role == 'ADMIN':
        if debug_enabled:
            print(f"[DEBUG ACCESS]   -> Access GRANTED (ADMIN)")
        return True

    prefetched = getattr(flow_group, '_prefetched_objects_cache', {})

    # PARENT verifica vários critérios
    if member.role == 'PARENT':
        # Dono do FlowGroup
        if flow_group.owner_id == member.user_id:
            if debug_enabled:
                print(f"[DEBUG ACCESS]   -> Access GRANTED (owner)")
            return True

        # FlowGroup compartilhado
        if flow_group.is_shared:
            if debug_enabled:
                print(f"[DEBUG ACCESS]   -> Access GRANTED (shared group)")
            return True

        # Kids group (PARENT sempre vê)
        if flow_group.is_kids_group:
            if debug_enabled:
                print(f"[DEBUG ACCESS]   -> Access GRANTED (kids group)")
            return True

        # Membro explicitamente atribuído
        if 'assigned_members' in prefetched:
            is_assigned = any(m.id == member.id for m in prefetched['assigned_members'])
        else:
            is_assigned = flow_group.assigned_members.filter(id=member.id).exists()
        if is_assigned:
            if debug_enabled:
                print(f"[DEBUG ACCESS]   -> Access GRANTED (assigned member)")
            return True

        # Transação de criança (PARENT sempre vê)
        if transaction and (transaction.is_child_expense or transaction.is_child_manual_income):
            if debug_enabled:
                print(f"[DEBUG ACCESS]   -> Access GRANTED (child transaction)")
            return True

    # CHILD verifica critérios específicos
    if member.role == 'CHILD':
        # Kids group onde foi atribuído
        if flow_group.is_kids_group:
            if 'assigned_children' in prefetched:
                is_assigned_child = any(c.id == member.id for c in prefetched['assigned_children'])
            else:
                is_assigned_child = flow_group.assigned_children.filter(id=member.id).exists()
            if is_assigned_child:
                if debug_enabled:
                    print(f"[DEBUG ACCESS]   -> Access GRANTED (assigned to kids group)")
                return True

        # Acesso explícito via FlowGroupAccess
        if explicit_access_ids is not None:
            has_explicit = flow_group.id in explicit_access_ids
        else:
            has_explicit = FlowGroupAccess.objects.filter(member=member, flow_group=flow_group).exists()
        if has_explicit:
            if debug_enabled:
                print(f"[DEBUG ACCESS]   -> Access GRANTED (explicit access)")
            return True

    if debug_enabled:
        print(f"[DEBUG ACCESS]   -> Access DENIED")
    return False


def get_accessible_flow_groups(family, member):
    """
    Returns a QuerySet of FlowGroups accessible to the member.
    """
    from ..models import FlowGroup, FlowGroupAccess
    from django.db.models import Q
    
    if member.role == 'ADMIN':
        # Admin vê tudo
        return FlowGroup.objects.filter(family=family)
    
    elif member.role == 'PARENT':
        # Parent views: own, shared, kids groups, and where it was explicitly added
        return FlowGroup.objects.filter(
            Q(family=family) & (
                Q(owner=member.user) |
                Q(is_shared=True) |
                Q(is_kids_group=True) |
                Q(assigned_members=member)
            )
        ).distinct()
    
    elif member.role == 'CHILD':
        # Child sees: kids groups where it was assigned and flow groups with explicit access
        accessible_ids = set()
        
        # Kids groups
        kids_groups = FlowGroup.objects.filter(
            family=family,
            is_kids_group=True,
            assigned_children=member
        ).values_list('id', flat=True)
        accessible_ids.update(kids_groups)
        
        # FlowGroups with explicit access
        explicit_access = FlowGroupAccess.objects.filter(
            member=member
        ).values_list('flow_group_id', flat=True)
        accessible_ids.update(explicit_access)
        
        return FlowGroup.objects.filter(id__in=accessible_ids)
    
    return FlowGroup.objects.none()


def check_and_create_notifications(family, member):
    """
    Verifica e cria todas as notificações necessárias para um membro.
    Chamada periodicamente ou quando o usuário acessa o sistema.
    Nota: Esta função verifica TODOS os FlowGroups (uso periódico/scheduler)
    """
    overdue_count = create_overdue_notifications(family, member)
    overbudget_count = create_overbudget_notifications(family, member)  # Sem flow_group_to_check = verifica todos
    
    return {
        'overdue': overdue_count,
        'overbudget': overbudget_count
    }