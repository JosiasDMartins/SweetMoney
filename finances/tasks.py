"""
Celery Tasks for SweetMoney

This module contains all asynchronous tasks that are processed by Celery workers.
Tasks include:
- Daily notification email sending
- Overdue notification processing
- Overbudget notification processing

All tasks use Django's timezone-aware datetime handling and include
automatic retry logic for resilience.
"""
from celery import shared_task
from django.utils import timezone
from django.db.models import Q
import datetime
import logging
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


def _resolve_user_tz(tz_name):
    """Return a valid ZoneInfo for a user timezone string, falling back to UTC."""
    try:
        return ZoneInfo(tz_name or 'UTC')
    except Exception:
        return ZoneInfo('UTC')


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_kwargs={'max_retries': 3, 'countdown': 60},
    retry_backoff=True,
    retry_backoff_max=600,
    retry_jitter=True,
)
def send_daily_notification_emails(self, only_local_midnight=False):
    """
    Main daily task for sending notification emails.

    Scheduled hourly via Celery Beat with ``only_local_midnight=True`` so each
    family member is evaluated at their own local midnight (00:xx). When called
    manually with ``only_local_midnight=False``, all members are processed
    immediately inside their respective configured timezone.

    Returns:
        dict: Summary of emails sent and notifications created
    """
    try:
        from finances.models import Notification, FamilyMember, Family
        from finances.utils.notifications_utils import (
            send_notification_email,
            create_overdue_notifications,
            create_overbudget_notifications
        )

        logger.info("[CELERY] Starting daily notification email task (only_local_midnight=%s)", only_local_midnight)

        now = timezone.now()
        threshold = now - datetime.timedelta(hours=24)

        # Part 1: Re-send emails for existing OVERDUE notifications
        pending = Notification.objects.filter(
            notification_type='OVERDUE',
            is_acknowledged=False,
            email_opted_out=False,
        ).filter(
            Q(last_email_sent_at__isnull=True) | Q(last_email_sent_at__lt=threshold)
        ).select_related('member', 'member__user')

        count = 0
        for notif in pending:
            member_tz = getattr(notif.member.user, 'timezone', 'UTC') or 'UTC'
            if only_local_midnight and timezone.localtime(now, _resolve_user_tz(member_tz)).hour != 0:
                continue
            with timezone.override(_resolve_user_tz(member_tz)):
                if send_notification_email(notif.member, notif):
                    count += 1

        if count > 0:
            logger.info(f"[CELERY] Re-sent {count} overdue email notification(s)")
        else:
            logger.info("[CELERY] No overdue emails to re-send")

        # Part 2: CREATE NEW overdue and overbudget notifications for family members
        all_families = Family.objects.all()

        summary = {
            'families_processed': 0,
            'overdue_emails_resent': count,
            'new_overdue_created': 0,
            'new_overbudget_created': 0,
        }

        for family in all_families:
            all_members = list(family.members.select_related('user'))
            family_overdue_count = 0
            family_overbudget_count = 0

            for member in all_members:
                member_tz = getattr(member.user, 'timezone', 'UTC') or 'UTC'
                zone = _resolve_user_tz(member_tz)
                if only_local_midnight and timezone.localtime(now, zone).hour != 0:
                    continue
                with timezone.override(zone):
                    family_overdue_count += create_overdue_notifications(family, member)
                    family_overbudget_count += create_overbudget_notifications(family, member)

            summary['new_overdue_created'] += family_overdue_count
            summary['new_overbudget_created'] += family_overbudget_count
            summary['families_processed'] += 1

            if family_overdue_count > 0:
                logger.info(
                    f"[CELERY] Family '{family.name}': Created {family_overdue_count} "
                    f"new overdue notifications for {len(all_members)} members"
                )
            if family_overbudget_count > 0:
                logger.info(
                    f"[CELERY] Family '{family.name}': Created {family_overbudget_count} "
                    f"new overbudget notifications for {len(all_members)} members"
                )

        logger.info(
            f"[CELERY] Daily notification task completed. "
            f"Summary: {summary}"
        )

        return summary

    except Exception as exc:
        logger.error(f"[CELERY] Error in send_daily_notification_emails: {exc}")
        # Re-raise to trigger retry
        raise


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_kwargs={'max_retries': 2, 'countdown': 30},
)
def send_overdue_email_resend(self):
    """
    Re-send overdue email notifications for existing notifications.

    This is a standalone task that can be triggered manually or on-demand
    to resend emails for overdue notifications that haven't been sent recently.

    Returns:
        int: Number of emails sent
    """
    try:
        from finances.models import Notification
        from finances.utils.notifications_utils import send_notification_email

        threshold = timezone.now() - datetime.timedelta(hours=24)

        pending = Notification.objects.filter(
            notification_type='OVERDUE',
            is_acknowledged=False,
            email_opted_out=False,
        ).filter(
            Q(last_email_sent_at__isnull=True) | Q(last_email_sent_at__lt=threshold)
        ).select_related('member', 'member__user')

        count = 0
        for notif in pending:
            if send_notification_email(notif.member, notif):
                count += 1

        logger.info(f"[CELERY] Re-sent {count} overdue email(s)")
        return count

    except Exception as exc:
        logger.error(f"[CELERY] Error in send_overdue_email_resend: {exc}")
        raise


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_kwargs={'max_retries': 2, 'countdown': 30},
)
def create_overdue_notifications_task(self, family_id, member_id):
    """
    Create overdue notifications for a specific family member.

    Args:
        family_id: ID of the Family
        member_id: ID of the FamilyMember

    Returns:
        int: Number of notifications created
    """
    try:
        from finances.models import Family, FamilyMember
        from finances.utils.notifications_utils import create_overdue_notifications

        family = Family.objects.get(id=family_id)
        member = FamilyMember.objects.get(id=member_id)

        count = create_overdue_notifications(family, member)
        logger.info(
            f"[CELERY] Created {count} overdue notifications "
            f"for {member.user.username} in family '{family.name}'"
        )
        return count

    except Exception as exc:
        logger.error(f"[CELERY] Error in create_overdue_notifications_task: {exc}")
        raise


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_kwargs={'max_retries': 2, 'countdown': 30},
)
def create_overbudget_notifications_task(self, family_id, member_id):
    """
    Create overbudget notifications for a specific family member.

    Args:
        family_id: ID of the Family
        member_id: ID of the FamilyMember

    Returns:
        int: Number of notifications created
    """
    try:
        from finances.models import Family, FamilyMember
        from finances.utils.notifications_utils import create_overbudget_notifications

        family = Family.objects.get(id=family_id)
        member = FamilyMember.objects.get(id=member_id)

        count = create_overbudget_notifications(family, member)
        logger.info(
            f"[CELERY] Created {count} overbudget notifications "
            f"for {member.user.username} in family '{family.name}'"
        )
        return count

    except Exception as exc:
        logger.error(f"[CELERY] Error in create_overbudget_notifications_task: {exc}")
        raise


@shared_task(
    bind=True,
)
def debug_celery_task(self):
    """
    Debug task for testing Celery connectivity.

    This task can be used to verify that Celery is properly configured
    and tasks are being executed.

    Returns:
        dict: Task information
    """
    logger.info(f"[CELERY DEBUG] Task executed successfully: {self.request.id}")
    return {
        'task_id': self.request.id,
        'timestamp': timezone.now().isoformat(),
        'message': 'Celery is working correctly!'
    }


@shared_task(bind=True)
def sync_amazon_connection_task(self, connection_id, triggered_by_user_id=None):
    """Synchronize a single AmazonConnection with a cache/Redis concurrency lock (v1.9.0)."""
    from django.contrib.auth import get_user_model
    from django.core.cache import cache
    from finances.integrations.amazon.sync import sync_amazon_connection
    from finances.models import AmazonConnection, Notification

    lock_key = f'amazon_sync_lock:{connection_id}'
    if not cache.add(lock_key, '1', timeout=300):
        logger.info("[CELERY] Amazon sync already running for connection %s; skipping", connection_id)
        return {'status': 'LOCKED', 'connection_id': connection_id}

    try:
        conn = AmazonConnection.objects.select_related('family', 'member').get(id=connection_id)
        actor_user = None
        if triggered_by_user_id:
            actor_user = get_user_model().objects.filter(id=triggered_by_user_id).first()

        result = sync_amazon_connection(conn, actor_user=actor_user)

        # Alert Admins/Parents internally if session expired, OTP, or CAPTCHA is required
        if result.get('status') in ('AUTH_EXPIRED', 'CAPTCHA_REQUIRED', 'OTP_REQUIRED'):
            msg = (
                f"Amazon connection '{conn.label}' ({conn.amazon_domain}) requires attention: "
                f"{result.get('error') or result.get('status')}"
            )
            adults = conn.family.members.filter(role__in=['ADMIN', 'PARENT'])
            for adult in adults:
                if not Notification.objects.filter(
                    family=conn.family,
                    member=adult,
                    is_acknowledged=False,
                    message=msg,
                ).exists():
                    Notification.objects.create(
                        family=conn.family,
                        member=adult,
                        notification_type='NEW_TRANSACTION',
                        message=msg,
                        target_url='/settings/?tab=amazon',
                    )
        return result
    except AmazonConnection.DoesNotExist:
        logger.warning("[CELERY] AmazonConnection %s not found", connection_id)
        return {'status': 'NOT_FOUND', 'connection_id': connection_id}
    finally:
        cache.delete(lock_key)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_kwargs={'max_retries': 2, 'countdown': 30},
)
def send_notification_email_task(self, member_id, notification_id):
    """Send a single notification email asynchronously off Daphne's request thread."""
    from finances.models import FamilyMember, Notification
    from finances.utils.notifications_utils import send_notification_email

    try:
        member = FamilyMember.objects.select_related('user').get(id=member_id)
        notif = Notification.objects.get(id=notification_id)
    except (FamilyMember.DoesNotExist, Notification.DoesNotExist):
        logger.debug("[CELERY] Skipping email task: member=%s or notif=%s missing", member_id, notification_id)
        return False
    return send_notification_email(member, notif)


@shared_task(bind=True, ignore_result=True)
def sync_all_amazon_connections_task(self):
    """Periodic task syncing all active auto-sync Amazon connections (v1.9.0)."""
    from finances.models import AmazonConnection

    connections = AmazonConnection.objects.filter(
        is_active=True,
        auto_sync_enabled=True,
        family__configuration__experimental_amazon_enabled=True,
    ).values_list('id', flat=True)

    dispatched = []
    for conn_id in connections:
        sync_amazon_connection_task.delay(conn_id)
        dispatched.append(conn_id)
    return {'dispatched': dispatched, 'count': len(dispatched)}
