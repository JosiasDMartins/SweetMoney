import json
import logging
from django.db.utils import OperationalError, ProgrammingError
from django.conf import settings
from django.utils.formats import get_format
from .models import SystemVersion
from .models import Notification

logger = logging.getLogger(__name__)

#Files version
VERSION = "1.9.2"

_UNSET = object()
_CURRENCY_CHOICES_JSON = None


def _get_request_member(request):
    """Fetch the authenticated user's FamilyMember once per request."""
    cached = getattr(request, '_cached_family_member', _UNSET)
    if cached is not _UNSET:
        return cached
    from .models import FamilyMember
    member = FamilyMember.objects.select_related(
        'family', 'family__configuration'
    ).filter(user=request.user).first()
    request._cached_family_member = member
    return member


#General contect for the entire system
def database_version(request):
    """
    Context processor that provides the current database version.
    Reuses the version fetched by PostUpdateRequiredMiddleware when available.
    """
    cached = getattr(request, '_cached_db_version', _UNSET)
    if cached is not _UNSET:
        return {'db_version': cached or '0.0.0'}
    try:
        db_version = SystemVersion.get_current_version()
        request._cached_db_version = db_version
        return {'db_version': db_version or '0.0.0'}
    except (OperationalError, ProgrammingError) as e:
        logger.warning(f"Could not fetch database version: {e}")
        return {'db_version': '0.0.0'}

def app_version(request):
    """Context processor that provides the application version."""
    return {'app_version': VERSION}

def demo_mode_processor(request):
    """
    Context processor that provides demo mode settings to all templates.
    """
    return {
        'DEMO_MODE': getattr(settings, 'DEMO_MODE', False),
        'DEMO_REPO_URL': getattr(settings, 'DEMO_REPO_URL', '')
    }


def user_role_processor(request):
    """
    Context processor that provides user role information.
    Adds 'is_admin', 'is_parent', 'is_child' booleans and 'admin_warning_seen' to all templates.
    """
    if not request.user.is_authenticated:
        return {
            'is_admin': False,
            'is_parent': False,
            'is_child': False,
            'admin_warning_seen': True
        }

    try:
        member = _get_request_member(request)
        if not member:
            logger.debug(f"FamilyMember not found for user {request.user.username}")
            return {
                'is_admin': False,
                'is_parent': False,
                'is_child': False,
                'admin_warning_seen': True
            }

        admin_warning_seen = request.session.get('admin_warning_seen', False)
        return {
            'is_admin': member.role == 'ADMIN',
            'is_parent': member.role == 'PARENT',
            'is_child': member.role == 'CHILD',
            'admin_warning_seen': admin_warning_seen
        }
    except FamilyMember.DoesNotExist:
        logger.debug(f"FamilyMember.DoesNotExist for user {request.user.username}")
        return {
            'is_admin': False,
            'is_parent': False,
            'is_child': False,
            'admin_warning_seen': True
        }
    except Exception as e:
        logger.error(f"Unexpected error in user_role_processor for user {request.user.username}: {e}")
        return {
            'is_admin': False,
            'is_parent': False,
            'is_child': False,
            'admin_warning_seen': True
        }


def is_dashboard_view(request):
    """
    Context processor that checks if current view is dashboard and whether
    the request is an opt-in partial navigation fetch.
    """
    return {
        'is_dashboard': bool(request.resolver_match and request.resolver_match.url_name == 'dashboard'),
        'is_partial': request.headers.get('X-SM-Partial') == '1',
    }


def user_timezone_processor(request):
    """
    Context processor that provides the user's timezone to all templates.
    """
    if not request.user.is_authenticated:
        return {'user_timezone': 'UTC'}

    try:
        user_tz = getattr(request.user, 'timezone', 'UTC')
        if not user_tz:
            user_tz = 'UTC'
        return {'user_timezone': user_tz}
    except Exception as e:
        logger.error(f"Error in user_timezone_processor: {e}")
        return {'user_timezone': 'UTC'}


def notifications_processor(request):
    """
    Context processor that adds unread notifications to all templates.
    """
    if not request.user.is_authenticated:
        logger.debug("notifications_processor: User not authenticated")
        return {
            'unread_notifications_count': 0,
            'unread_notifications': []
        }

    try:
        member = _get_request_member(request)
        if not member:
            logger.debug(f"notifications_processor: Member not found for user {request.user.username}")
            return {
                'unread_notifications_count': 0,
                'unread_notifications': []
            }

        logger.debug(f"notifications_processor: Loading notifications for {member.user.username} (ID: {member.id})")

        # base.html only renders the badge count; the dropdown list lazy-loads via AJAX.
        from .utils.metrics_cache import get_unread_notif_count_cached
        count = get_unread_notif_count_cached(member)
        logger.debug(f"notifications_processor: User {request.user.username} has {count} unread notifications")

        return {
            'unread_notifications_count': min(count, 99),
            'unread_notifications': []
        }

    except Exception as e:
        logger.error(f"Error loading notifications for user {request.user.username}: {e}", exc_info=True)
        return {
            'unread_notifications_count': 0,
            'unread_notifications': []
        }


def locale_settings(request):
    """
    Context processor that provides locale formatting settings to all templates.
    Provides decimal_separator, thousand_separator globally so individual views
    don't need to pass them manually.
    """
    try:
        return {
            'decimal_separator': get_format('DECIMAL_SEPARATOR'),
            'thousand_separator': get_format('THOUSAND_SEPARATOR'),
        }
    except Exception:
        return {
            'decimal_separator': '.',
            'thousand_separator': ',',
        }


def currency_menu(request):
    """
    Context processor for the sidebar multi-currency menu (v1.8.0).

    Resolves the active currency (?currency= wins over the session, invalid
    values fall back to the family default), persists the choice in the
    session and exposes the currency chips server-side to base.html.
    """
    if not request.user.is_authenticated:
        return {}

    from .utils.currency_utils import (
        get_family_currencies, set_session_currency, resolve_view_currency
    )

    try:
        member = _get_request_member(request)
        if not member:
            return {}

        family = member.family
        cached_codes = getattr(request, '_cached_family_currencies', None)
        if cached_codes is not None and cached_codes[0] == family.id:
            codes = cached_codes[1]
        else:
            codes = get_family_currencies(family)
            request._cached_family_currencies = (family.id, codes)
        # v1.8.1: viewing a past period of a removed currency resolves to
        # that currency for display only; never persist it in the session.
        query_period = request.GET.get('period')
        cached_currency = getattr(request, '_resolved_view_currency', None)
        if cached_currency is not None and cached_currency[0] == (query_period, family.id):
            active = cached_currency[1]
        else:
            active = resolve_view_currency(request, family, query_period)
        if active in codes and request.session.get('currency') != active:
            set_session_currency(request, active)

        global _CURRENCY_CHOICES_JSON
        if _CURRENCY_CHOICES_JSON is None:
            from .forms import CURRENCY_CHOICES
            _CURRENCY_CHOICES_JSON = json.dumps(
                [{'code': code, 'label': label} for code, label in CURRENCY_CHOICES]
            )
        return {
            'family_currencies': codes,
            'family_currencies_json': json.dumps(codes),
            'default_currency': codes[0] if codes else '',
            'active_currency': active,
            'currency_choices_json': _CURRENCY_CHOICES_JSON,
        }
    except Exception:
        logger.exception("currency_menu context processor failed")
        return {}


def whats_new_processor(request):
    """Expose What's New unseen status and role-filtered modal release (v1.9.0)."""
    if not request.user.is_authenticated:
        return {
            'has_unseen_whats_new': False,
            'latest_whats_new_version': '',
            'whats_new_modal_release': None,
        }
    try:
        from .whats_new_content import (
            get_latest_whats_new_version,
            get_release_for_user,
            user_has_unseen_whats_new,
        )
        latest = get_latest_whats_new_version()
        unseen = user_has_unseen_whats_new(request.user)
        modal_release = None
        is_dash = bool(request.resolver_match and request.resolver_match.url_name == 'dashboard')
        if unseen and is_dash:
            member = _get_request_member(request)
            role = member.role if member else 'PARENT'
            modal_release = get_release_for_user(latest, role)
        return {
            'has_unseen_whats_new': unseen,
            'latest_whats_new_version': latest,
            'whats_new_modal_release': modal_release,
        }
    except Exception:
        logger.exception("whats_new_processor failed")
        return {
            'has_unseen_whats_new': False,
            'latest_whats_new_version': '',
            'whats_new_modal_release': None,
        }