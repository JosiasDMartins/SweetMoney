# finances/views/views_notifications.py

import logging
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.contrib.auth.decorators import login_required
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods
from django.utils import timezone
from django.conf import settings
from ..models import Notification, FamilyMember

logger = logging.getLogger(__name__)


@login_required
@require_http_methods(["GET"])
def get_notifications_ajax(request):
    """
    Returns unacknowledged user notifications in JSON format.
    """
    try:
        member = FamilyMember.objects.filter(user=request.user).first()
        if not member:
            return JsonResponse({'success': False, 'error': _('Member not found')}, status=404)

        notifications = Notification.objects.filter(
            member=member,
            is_acknowledged=False
        ).order_by('-created_at')[:99]

        notifications_data = []
        for notif in notifications:
            notifications_data.append({
                'id': notif.id,
                'type': notif.notification_type,
                'message': notif.message,
                'target_url': notif.target_url,
                'created_at': timezone.localtime(notif.created_at).strftime('%Y-%m-%d %H:%M'),
            })

        return JsonResponse({
            'success': True,
            'count': len(notifications_data),
            'notifications': notifications_data
        })

    except Exception as e:
        logger.exception("[NOTIF API] Failed to load notifications: %s", e)
        return JsonResponse(
            {'success': False, 'error': str(e) if settings.DEBUG else _('Failed to load notifications.')},
            status=500,
        )


@login_required
@require_http_methods(["POST"])
def acknowledge_notification_ajax(request):
    """
    Mark a notification as acknowledged.
    """
    try:
        notification_id = request.POST.get('notification_id')
        if not notification_id:
            return JsonResponse({'success': False, 'error': _('Notification ID required')}, status=400)

        member = FamilyMember.objects.filter(user=request.user).first()
        if not member:
            return JsonResponse({'success': False, 'error': _('Member not found')}, status=404)

        notification = Notification.objects.filter(
            id=notification_id,
            member=member
        ).first()

        if not notification:
            return JsonResponse({'success': False, 'error': _('Notification not found')}, status=404)

        notification.acknowledge()

        remaining_count = Notification.objects.filter(
            member=member,
            is_acknowledged=False
        ).count()

        return JsonResponse({
            'success': True,
            'remaining_count': min(remaining_count, 99)
        })

    except Exception as e:
        logger.exception("[NOTIF ACK] Failed to acknowledge notification: %s", e)
        return JsonResponse(
            {'success': False, 'error': str(e) if settings.DEBUG else _('Failed to acknowledge notification.')},
            status=500,
        )


@login_required
@require_http_methods(["POST"])
def acknowledge_all_notifications_ajax(request):
    """
    Marks all user notifications as acknowledged.
    """
    try:
        member = FamilyMember.objects.filter(user=request.user).first()
        if not member:
            return JsonResponse({'success': False, 'error': _('Member not found')}, status=404)

        updated_count = Notification.objects.filter(
            member=member,
            is_acknowledged=False
        ).update(
            is_acknowledged=True,
            acknowledged_at=timezone.now()
        )
        from ..utils.metrics_cache import invalidate_unread_notif_count
        invalidate_unread_notif_count(member.id)

        return JsonResponse({
            'success': True,
            'acknowledged_count': updated_count,
            'remaining_count': 0
        })

    except Exception as e:
        logger.exception("[NOTIF ACK ALL] Failed to acknowledge all notifications: %s", e)
        return JsonResponse(
            {'success': False, 'error': str(e) if settings.DEBUG else _('Failed to acknowledge notifications.')},
            status=500,
        )


@login_required
@require_http_methods(["GET", "POST"])
def unsubscribe_notification_email(request, notification_id, token):
    """
    Handle email unsubscribe link using confirmation GET + CSRF-protected POST.
    Never mutates state on GET requests.
    """
    notification = get_object_or_404(Notification, id=notification_id, member__user=request.user)

    if not notification.verify_unsubscribe_token(token):
        return render(request, 'notifications/unsubscribe_failed.html', status=400)

    if request.method == 'GET':
        return render(request, 'notifications/unsubscribe_confirm.html', {
            'notification': notification,
        })

    notification.email_opted_out = True
    notification.email_opted_out_at = timezone.now()
    notification.save(update_fields=['email_opted_out', 'email_opted_out_at'])

    return render(request, 'notifications/unsubscribe_success.html', {
        'notification': notification,
    })
