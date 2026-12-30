# finances/middleware.py

import logging
import sqlite3
import sys
import time
from pathlib import Path
from datetime import datetime
from django.shortcuts import redirect
from django.urls import reverse, resolve, Resolver404
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.utils import OperationalError, DatabaseError
from django.core.exceptions import ImproperlyConfigured
from django.utils import translation
from django.utils import timezone as django_timezone
from django.conf import settings

logger = logging.getLogger(__name__)

# Short-TTL in-process caches for hot per-request middleware checks.
# Automatically disabled under `manage.py test` so rolled-back TestCase
# transactions never leak state across tests (override via DISABLE_MIDDLEWARE_CACHE).
_MIDDLEWARE_CACHE_TTL = 60.0
_users_exist_cache = {'value': False, 'expires_at': 0.0}
_db_version_cache = {'set': False, 'value': None, 'expires_at': 0.0}
_sqlite_restore_pending = False


def _middleware_cache_enabled():
    return not getattr(settings, 'DISABLE_MIDDLEWARE_CACHE', 'test' in sys.argv)


def invalidate_middleware_caches():
    """Clear SetupRequired and PostUpdateRequired middleware caches."""
    _users_exist_cache['value'] = False
    _users_exist_cache['expires_at'] = 0.0
    _db_version_cache['set'] = False
    _db_version_cache['value'] = None
    _db_version_cache['expires_at'] = 0.0


def mark_sqlite_restored():
    """Signal middleware to reopen DB connections once after an explicit restore."""
    global _sqlite_restore_pending
    _sqlite_restore_pending = True
    invalidate_middleware_caches()


def get_cached_db_version():
    """Return SystemVersion.get_current_version() backed by the 60s middleware TTL cache."""
    from finances.models import SystemVersion
    cache_enabled = _middleware_cache_enabled()
    now = time.monotonic()
    if cache_enabled and _db_version_cache['set'] and now < _db_version_cache['expires_at']:
        return _db_version_cache['value']
    db_version = SystemVersion.get_current_version()
    if cache_enabled and db_version:
        _db_version_cache['set'] = True
        _db_version_cache['value'] = db_version
        _db_version_cache['expires_at'] = now + _MIDDLEWARE_CACHE_TTL
    return db_version


def handle_corrupted_database():
    """
    TEMPORARY: Disabled during restore operations.

    Handles a corrupted database by renaming it with a timestamp and redirecting to setup.

    Returns:
        True if database was corrupted and renamed, False otherwise

    TODO: Modularize this function and make it safe to run during restore operations.
    Current issue: Opens SQLite connections that lock the database file on Windows.
    """
    # DISABLED: This function opens SQLite connections that can lock the database
    # during restore operations, preventing file deletion/renaming on Windows
    logger.warning("[handle_corrupted_database] Function temporarily disabled to avoid DB locks")
    return False

    # Original implementation commented out:
    # try:
    #     db_path = Path(settings.DATABASES['default']['NAME'])
    #     if not db_path.exists():
    #         return False
    #     try:
    #         conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=1.0)
    #         cursor = conn.cursor()
    #         cursor.execute("PRAGMA integrity_check")
    #         result = cursor.fetchone()
    #         cursor.close()
    #         conn.close()
    #         del cursor
    #         del conn
    #         if result and result[0] == 'ok':
    #             return False
    #     except sqlite3.DatabaseError as e:
    #         logger.error(f"Corrupted database detected: {e}")
    #     timestamp = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
    #     corrupted_name = db_path.parent / f'{db_path.stem}_corrupted_{timestamp}{db_path.suffix}'
    #     logger.warning(f"Renaming corrupted database from {db_path} to {corrupted_name}")
    #     db_path.rename(corrupted_name)
    #     return True
    # except Exception as e:
    #     logger.error(f"Error handling corrupted database: {e}")
    #     return False


class SecurityHeadersMiddleware:
    """Attach modern browser security headers not emitted by Django defaults."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault(
            'Permissions-Policy',
            'camera=(), microphone=(), geolocation=(), payment=()',
        )
        return response


class UserLanguageMiddleware:
    """
    Middleware to activate the user's preferred language.
    Must be placed after AuthenticationMiddleware in settings.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            if request.user.is_authenticated and hasattr(request.user, 'language'):
                user_language = request.user.language
                if user_language:
                    translation.activate(user_language)
                    request.LANGUAGE_CODE = user_language
        except (OperationalError, DatabaseError) as e:
            # If there's a DB error (like missing django_session table),
            # just skip language activation and let SetupRequiredMiddleware handle it
            logger.debug(f"Database error in UserLanguageMiddleware, skipping language activation: {e}")
            pass

        response = self.get_response(request)
        return response


class UserTimezoneMiddleware:
    """
    Middleware to activate the user's preferred timezone.
    Must be placed after AuthenticationMiddleware in settings.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            if request.user.is_authenticated and hasattr(request.user, 'timezone'):
                user_timezone = request.user.timezone
                if user_timezone:
                    try:
                        django_timezone.activate(user_timezone)
                    except Exception:
                        django_timezone.activate('UTC')
                else:
                    django_timezone.deactivate()
            else:
                django_timezone.deactivate()
        except (OperationalError, DatabaseError) as e:
            logger.debug(f"Database error in UserTimezoneMiddleware: {e}")
            django_timezone.deactivate()

        try:
            return self.get_response(request)
        finally:
            django_timezone.deactivate()


class SetupRequiredMiddleware:
    """
    Middleware that redirects to setup page if:
    1. No users exist in the database (first-time setup needed)
    2. User is not on the setup page already
    
    This middleware runs BEFORE login_required decorator.
    """
    
    def __init__(self, get_response):
        self.get_response = get_response
        self._exempt_paths = None

    def _get_exempt_paths(self):
        if self._exempt_paths is None:
            try:
                self._exempt_paths = frozenset([reverse('initial_setup'), reverse('restore_backup')])
            except (Resolver404, ImproperlyConfigured) as e:
                logger.debug(f"URL reverse failed in middleware: {e}")
                return frozenset(['/setup/', '/restore-backup/'])
        return self._exempt_paths

    def __call__(self, request):
        global _sqlite_restore_pending

        # Get current path
        current_path = request.path

        # Always allow static files
        if current_path.startswith('/static/'):
            return self.get_response(request)

        # Always allow health-check endpoint (used by updater to verify server is running)
        if current_path == '/api/health-check/':
            return self.get_response(request)

        # Always allow PWA files (must be accessible for browsers to detect installable PWA)
        # These files must be publicly accessible without authentication
        if current_path in ['/manifest.json', '/serviceworker.js', '/offline/']:
            return self.get_response(request)

        # Always allow setup page itself and restore-backup API
        if current_path in self._get_exempt_paths():
            return self.get_response(request)

        # Check if database is accessible and if users exist
        try:
            db_config = settings.DATABASES['default']
            is_sqlite = 'sqlite3' in db_config.get('ENGINE', '')
            db_path = Path(db_config['NAME']) if is_sqlite else None

            # Reconnect DB connections ONLY after an explicit restore_backup() marker
            # (replaces the old mtime < 10s check that slept 1s + ran gc.collect() on every SQLite write).
            db_restored = False
            if is_sqlite and _sqlite_restore_pending:
                _sqlite_restore_pending = False
                db_restored = True
                invalidate_middleware_caches()
                from django.db import connections
                logger.info("[MIDDLEWARE] Explicit SQLite restore pending - closing connections to reconnect")
                for conn in connections.all():
                    try:
                        conn.close()
                    except Exception:
                        pass

            cache_enabled = _middleware_cache_enabled() and not db_restored
            now = time.monotonic()
            if cache_enabled and _users_exist_cache['value'] and now < _users_exist_cache['expires_at']:
                users_exist = True
            else:
                # Try to access the database
                UserModel = get_user_model()

                # Check if users table exists and has any records
                users_exist = UserModel.objects.exists()
                if cache_enabled and users_exist:
                    _users_exist_cache['value'] = True
                    _users_exist_cache['expires_at'] = now + _MIDDLEWARE_CACHE_TTL
                logger.debug(f"[MIDDLEWARE] Path: {current_path}, DB exists: {db_path.exists() if db_path else True}, Users exist: {users_exist}")

            if not users_exist:
                # No users exist - redirect to setup
                # This takes priority over everything, including login
                logger.warning(f"[MIDDLEWARE] No users found, redirecting to setup from {current_path}")
                try:
                    return redirect('initial_setup')
                except (Resolver404, ImproperlyConfigured):
                    # If reverse fails, use direct path
                    return redirect('/setup/')
        except OperationalError as e:
            # Check if this is a session error due to missing/corrupted DB
            error_str = str(e).lower()
            is_session_table_error = 'django_session' in error_str and 'no such table' in error_str

            if is_session_table_error:
                # Session table missing - verify if DB exists and is functional
                logger.warning(f"Session table missing: {e}")

                # Check if database file exists
                db_path = Path(settings.DATABASES['default']['NAME'])
                db_missing_or_corrupted = False

                if not db_path.exists():
                    logger.error("Database file does not exist")
                    db_missing_or_corrupted = True
                else:
                    # DB exists but session table is missing
                    # TEMPORARY: Integrity check disabled during restore operations
                    # TODO: Modularize this into a separate function that can be disabled during restore
                    logger.warning("DB exists but session table missing - skipping integrity check during restore")
                    db_missing_or_corrupted = True

                if db_missing_or_corrupted:
                    # Clear the session cookie to prevent repeated errors
                    from django.http import HttpResponseRedirect
                    from django.conf import settings as django_settings

                    try:
                        redirect_url = reverse('initial_setup')
                    except (Resolver404, ImproperlyConfigured):
                        redirect_url = '/setup/'

                    response = HttpResponseRedirect(redirect_url)

                    # Delete the session cookie
                    session_cookie_name = django_settings.SESSION_COOKIE_NAME
                    response.delete_cookie(
                        session_cookie_name,
                        path=django_settings.SESSION_COOKIE_PATH,
                        domain=django_settings.SESSION_COOKIE_DOMAIN,
                    )

                    logger.info(f"Cleared session cookie '{session_cookie_name}' and redirecting to setup")
                    return response

            # Other OperationalError cases (not session-related)
            # Database doesn't exist yet or tables not created
            # Redirect to setup page which will handle DB creation
            try:
                return redirect('initial_setup')
            except (Resolver404, ImproperlyConfigured):
                return redirect('/setup/')
        except DatabaseError as e:
            # Check if database is corrupted ("database disk image is malformed")
            if 'malformed' in str(e).lower() or 'corrupt' in str(e).lower():
                logger.error(f"Corrupted database detected: {e}")
                # Rename corrupted database and redirect to setup
                if handle_corrupted_database():
                    logger.info("Corrupted database renamed, redirecting to setup")
                try:
                    return redirect('initial_setup')
                except (Resolver404, ImproperlyConfigured):
                    return redirect('/setup/')
            else:
                # Other database errors
                logger.warning(f"Database error in middleware: {e}")
                try:
                    return redirect('initial_setup')
                except (Resolver404, ImproperlyConfigured):
                    return redirect('/setup/')
        except Exception as e:
            # Any other database error - check if it's a corruption issue
            error_str = str(e).lower()
            if 'malformed' in error_str or 'corrupt' in error_str or 'database disk image' in error_str:
                logger.error(f"Corrupted database detected: {e}")
                if handle_corrupted_database():
                    logger.info("Corrupted database renamed, redirecting to setup")
            else:
                logger.warning(f"Database check error in middleware: {e}")
            try:
                return redirect('initial_setup')
            except (Resolver404, ImproperlyConfigured):
                return redirect('/setup/')
        
        # Users exist - continue normal flow
        response = self.get_response(request)
        return response


class PostUpdateRequiredMiddleware:
    """
    Locks the whole system while an update is waiting to be finalized.

    The condition SystemVersion (DB) != VERSION (code) means "update files
    applied, waiting for post-update finalization" — true on the first
    startup after an OTA update (local or GitHub) or after restoring a
    backup taken on an older version. Every request is redirected to
    /post-update/, where migrations/scripts run and corrective steps are
    executed; the version is written (system unlocked) only when the user
    finalizes the post-update screen.

    Runs AFTER SetupRequiredMiddleware (a fresh install finalizes its
    version during setup and never sees this screen).
    """

    # Paths always accessible while the system is locked
    ALWAYS_ALLOWED_PREFIXES = ('/static/', '/post-update/')
    ALWAYS_ALLOWED_PATHS = (
        '/api/health-check/',
        '/manifest.json',
        '/serviceworker.js',
        '/offline/',
        '/setup/',
        '/restore-backup/',
        '/auth/logout/',
        '/auth/logged-out/',
        '/logout/',
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        current_path = request.path

        for prefix in self.ALWAYS_ALLOWED_PREFIXES:
            if current_path.startswith(prefix):
                return self.get_response(request)

        if current_path in self.ALWAYS_ALLOWED_PATHS:
            return self.get_response(request)

        from .context_processors import VERSION

        cache_enabled = _middleware_cache_enabled()
        now = time.monotonic()
        if cache_enabled and _db_version_cache['set'] and _db_version_cache['value'] == VERSION and now < _db_version_cache['expires_at']:
            request._cached_db_version = _db_version_cache['value']
            return self.get_response(request)

        try:
            from .models import SystemVersion

            db_version = SystemVersion.get_current_version()
        except Exception as e:
            # DB not ready (missing tables, locked, etc.) — let the normal
            # flow (setup view / error handling) deal with it.
            logger.debug(f"[POST_UPDATE] Skipping check, DB not accessible: {e}")
            return self.get_response(request)

        if db_version == VERSION:
            if cache_enabled:
                _db_version_cache['set'] = True
                _db_version_cache['value'] = db_version
                _db_version_cache['expires_at'] = now + _MIDDLEWARE_CACHE_TTL
            request._cached_db_version = db_version
            return self.get_response(request)

        logger.info(
            f"[POST_UPDATE] DB version {db_version} != code version {VERSION} "
            f"for path {current_path} — redirecting to post-update screen"
        )
        return redirect('post_update')
