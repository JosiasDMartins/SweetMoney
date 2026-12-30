"""
Database Backup and Restore Views

This module handles all backup and restore operations for both SQLite and PostgreSQL.
"""

import json
import logging
import re
import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import JsonResponse, FileResponse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

logger = logging.getLogger(__name__)

MAX_BACKUP_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
_SAFE_BACKUP_FILENAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')
_ALLOWED_BACKUP_EXTS = {'.json', '.sql', '.sqlite3', '.db', '.backup'}


def _require_admin_member(request):
    """Ensure the requester is an authenticated ADMIN FamilyMember.

    Returns (admin_member, error_response).
    """
    if not request.user.is_authenticated:
        return None, JsonResponse(
            {'success': False, 'error': _('Authentication required.')},
            status=401,
        )

    from finances.models import FamilyMember
    admin_member = FamilyMember.objects.filter(
        user=request.user,
        role='ADMIN',
    ).select_related('family').first()
    if not admin_member:
        return None, JsonResponse(
            {'success': False, 'error': _('Admin permissions required.')},
            status=403,
        )
    return admin_member, None


def _safe_family_prefix(family_name):
    safe_name = "".join(c for c in family_name if c.isalnum() or c in (' ', '-', '_')).strip()
    return safe_name.replace(' ', '_')


@require_http_methods(["POST"])
def create_backup(request):
    """Create a backup of the database.

    Automatically detects database backend (SQLite or PostgreSQL)
    and uses the appropriate backup strategy.

    IMPORTANT: This creates a FAMILY-ISOLATED backup containing ONLY the current user's family data.
    This allows families to export their data and import it into their own self-hosted instance.
    """
    if getattr(settings, 'DEMO_MODE', False):
        return JsonResponse({'success': False, 'error': _('Database backups are disabled in demo mode.')}, status=403)

    admin_member, error_response = _require_admin_member(request)
    if error_response:
        return error_response

    try:
        family_id = admin_member.family_id
        family_name = admin_member.family.name
        logger.info(f"[CREATE_BACKUP] Backup requested by admin: {request.user.username} for family '{family_name}' (ID: {family_id})")

        from finances.utils.db_backup import create_database_backup as create_db_backup
        result = create_db_backup(family_id=family_id)

        if result['success']:
            filename = result['filename']
            logger.info(f"[CREATE_BACKUP] Family-isolated backup created successfully: {filename}")
            logger.info(f"[CREATE_BACKUP] Family: {result.get('family_name')}")
            logger.info(f"[CREATE_BACKUP] Users: {result.get('users_count')}")
            logger.info(f"[CREATE_BACKUP] Rows: {result.get('rows_copied')}")

            return JsonResponse({
                'success': True,
                'message': _('Family backup created successfully for %(family)s') % {'family': family_name},
                'filename': filename,
                'download_url': f'/download-backup/{filename}/',
                'size': result.get('size', 0),
                'family_name': result.get('family_name'),
                'users_count': result.get('users_count'),
                'rows_copied': result.get('rows_copied')
            })

        error_msg = result.get('error') or _('Unknown error creating backup')
        logger.error(f"[CREATE_BACKUP] Failed: {error_msg}")
        return JsonResponse(
            {'success': False, 'error': error_msg if settings.DEBUG else _('Failed to create backup.')},
            status=500,
        )

    except Exception as e:
        logger.exception(f"[CREATE_BACKUP] Exception: {e}")
        return JsonResponse(
            {'success': False, 'error': f'Server error: {str(e)}' if settings.DEBUG else _('Failed to create backup.')},
            status=500,
        )


@require_http_methods(["GET"])
def download_backup(request, filename):
    """Provides a downloadable backup file scoped to the admin's family."""
    if getattr(settings, 'DEMO_MODE', False):
        return JsonResponse({'error': _('Backup downloads are disabled in demo mode.')}, status=403)

    admin_member, error_response = _require_admin_member(request)
    if error_response:
        return error_response

    if not filename or '..' in filename or not _SAFE_BACKUP_FILENAME_RE.fullmatch(filename):
        logger.warning(f"[DOWNLOAD_BACKUP] Rejected invalid filename: {filename}")
        return JsonResponse({'error': _('Invalid file path')}, status=403)

    try:
        base_backups_dir = (Path(settings.BASE_DIR) / 'db' / 'backups').resolve()
        family_dir = (base_backups_dir / f'family_{admin_member.family_id}').resolve()

        resolved_path = None
        allowed_dir = None

        candidate_family = (family_dir / filename).resolve()
        if candidate_family.is_relative_to(family_dir) and candidate_family.is_file():
            resolved_path = candidate_family
            allowed_dir = family_dir
        else:
            # Legacy flat directory fallback strictly scoped to this family's exact timestamped filename
            safe_prefix = _safe_family_prefix(admin_member.family.name)
            if (
                safe_prefix
                and (request.user.is_superuser or not filename.startswith('backup_full_'))
                and re.fullmatch(rf'backup_{re.escape(safe_prefix)}_\d{{8}}_\d{{6}}\.(json|sql|sqlite3)', filename)
            ):
                candidate_legacy = (base_backups_dir / filename).resolve()
                if candidate_legacy.is_relative_to(base_backups_dir) and candidate_legacy.is_file():
                    resolved_path = candidate_legacy
                    allowed_dir = base_backups_dir

        if resolved_path is None or allowed_dir is None:
            logger.error(f"[DOWNLOAD_BACKUP] File not found or not owned by family {admin_member.family_id}: {filename}")
            return JsonResponse({'error': _('Backup file not found')}, status=404)

        logger.info(f"[DOWNLOAD_BACKUP] Serving file: {resolved_path}")
        return FileResponse(open(resolved_path, 'rb'), as_attachment=True, filename=resolved_path.name)

    except Exception as e:
        logger.exception(f"[DOWNLOAD_BACKUP] Error: {e}")
        return JsonResponse(
            {'error': str(e) if settings.DEBUG else _('Failed to download backup.')},
            status=500,
        )


@require_http_methods(["POST"])
def restore_backup(request):
    """Restores the database from a backup file.

    Unauthenticated restore is permitted ONLY during empty first-time setup
    (no users exist yet). Once users exist, requires authenticated ADMIN.
    """
    if getattr(settings, 'DEMO_MODE', False):
        return JsonResponse({'success': False, 'error': _('Database restore is disabled in demo mode.')}, status=403)

    users_exist = get_user_model().objects.exists()
    admin_member = None
    if users_exist:
        admin_member, error_response = _require_admin_member(request)
        if error_response:
            return error_response

    dry_run = (
        request.GET.get('dry_run') == 'true'
        or request.POST.get('dry_run') == 'true'
    )
    allow_name_mismatch = request.POST.get('allow_name_mismatch') == 'true'
    target_family_name = (request.POST.get('target_family_name') or '').strip() or None

    email_overrides = None
    raw_overrides = request.POST.get('email_overrides')
    if raw_overrides:
        try:
            parsed_overrides = json.loads(raw_overrides)
            if isinstance(parsed_overrides, dict):
                email_overrides = parsed_overrides
        except (ValueError, TypeError):
            return JsonResponse({'success': False, 'error': _('Invalid email overrides format.')}, status=400)

    if not users_exist:
        restore_mode = 'FRESH_IMPORT'
        target_family_id = None
    elif request.user.is_superuser and request.POST.get('mode') in ('IMPORT_NEW_FAMILY', 'REPLACE_TARGET_FAMILY'):
        restore_mode = request.POST.get('mode')
        raw_target_id = request.POST.get('target_family_id')
        if restore_mode == 'REPLACE_TARGET_FAMILY':
            try:
                target_family_id = int(raw_target_id)
            except (TypeError, ValueError):
                return JsonResponse({'success': False, 'error': _('Valid target_family_id is required.')}, status=400)
        else:
            target_family_id = None
    else:
        restore_mode = 'REPLACE_OWN_FAMILY'
        target_family_id = admin_member.family_id if admin_member else None

    if 'backup_file' not in request.FILES:
        return JsonResponse({'success': False, 'error': _('No backup file provided')}, status=400)

    backup_file = request.FILES['backup_file']
    if backup_file.size and backup_file.size > MAX_BACKUP_UPLOAD_BYTES:
        return JsonResponse(
            {'success': False, 'error': _('Backup file exceeds maximum allowed size (50 MB).')},
            status=413,
        )

    # STEP 1: Detect current database engine
    db_engine = settings.DATABASES['default']['ENGINE']

    if 'sqlite3' in db_engine:
        current_db_type = 'sqlite'
    elif 'postgresql' in db_engine:
        current_db_type = 'postgresql'
    else:
        return JsonResponse({
            'success': False,
            'error': _('Unsupported database engine.') if not settings.DEBUG else _('Unsupported database engine: %(engine)s') % {'engine': db_engine}
        }, status=400)

    logger.info(f"[RESTORE_BACKUP] Current database type: {current_db_type}")

    # STEP 2: Save uploaded file to temporary location with safe extension & streaming size cap
    original_filename = Path(backup_file.name).name
    original_ext = Path(original_filename).suffix.lower()
    if original_ext not in _ALLOWED_BACKUP_EXTS:
        original_ext = '.backup'

    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=original_ext)
    temp_path = Path(temp_file.name)
    temp_file.close()

    try:
        total_written = 0
        with open(temp_path, 'wb') as f:
            for chunk in backup_file.chunks():
                total_written += len(chunk)
                if total_written > MAX_BACKUP_UPLOAD_BYTES:
                    return JsonResponse(
                        {'success': False, 'error': _('Backup file exceeds maximum allowed size (50 MB).')},
                        status=413,
                    )
                f.write(chunk)

        logger.info(f"[RESTORE_BACKUP] Backup file saved to temp: {temp_path} ({total_written} bytes)")

        # STEP 3: Detect backup file type
        from finances.utils.db_utils_common import detect_backup_type
        backup_file_type = detect_backup_type(temp_path)

        logger.info(f"[RESTORE_BACKUP] Backup file type: {backup_file_type}")

        if backup_file_type == 'unknown':
            return JsonResponse({
                'success': False,
                'error': _('Could not determine backup file type. Please ensure this is a valid SQLite or PostgreSQL backup file.')
            }, status=400)

        # Restrict legacy raw .sql and full-DB .sqlite3 restores
        if backup_file_type == 'postgresql':
            if not users_exist or not request.user.is_superuser:
                return JsonResponse({
                    'success': False,
                    'error': _('Legacy SQL restore requires an authenticated superuser. Please use a JSON v3.0 backup instead.')
                }, status=403)
        elif backup_file_type == 'sqlite' and users_exist and not request.user.is_superuser:
            return JsonResponse({
                'success': False,
                'error': _('Full SQLite database restore requires a superuser. Please use a JSON v3.0 backup instead.')
            }, status=403)

        # STEP 4: Check if migration is needed and if confirmation was provided
        migration_needed = (backup_file_type == 'sqlite' and current_db_type == 'postgresql')
        migration_confirmed = request.POST.get('confirm_migration') == 'true'

        logger.info(f"[RESTORE_BACKUP] Migration needed: {migration_needed}, Confirmed: {migration_confirmed}")

        # STEP 5: Handle different restore scenarios
        if backup_file_type == 'json':
            logger.info(f"[RESTORE_BACKUP] JSON Backup (Universal) to {current_db_type}")
            with open(temp_path, 'rb') as f:
                from django.core.files.uploadedfile import InMemoryUploadedFile
                from io import BytesIO

                file_content = f.read()
                backup_file_for_restore = InMemoryUploadedFile(
                    BytesIO(file_content),
                    'backup_file',
                    original_filename,
                    'application/octet-stream',
                    len(file_content),
                    None
                )

            from finances.utils.db_backup import restore_database_backup
            result = restore_database_backup(
                backup_file_for_restore,
                mode=restore_mode,
                target_family_id=target_family_id,
                email_overrides=email_overrides,
                target_family_name=target_family_name,
                dry_run=dry_run,
                allow_name_mismatch=allow_name_mismatch,
            )

        elif backup_file_type == 'postgresql' and current_db_type == 'sqlite':
            logger.error(f"[RESTORE_BACKUP] Attempted to restore PostgreSQL SQL dump to SQLite system")
            return JsonResponse({
                'success': False,
                'error': _('Cannot restore PostgreSQL SQL dump to SQLite database'),
                'details': _('Your system is currently running with SQLite database, but you are trying to restore a PostgreSQL SQL dump file (.sql). This operation is not supported because .sql files contain PostgreSQL-specific syntax. Please use a JSON backup instead, which works with any database.')
            }, status=400)

        elif backup_file_type == 'sqlite' and current_db_type == 'postgresql':
            if not migration_confirmed:
                logger.info(f"[RESTORE_BACKUP] Migration required, asking for confirmation")
                return JsonResponse({
                    'success': False,
                    'needs_migration_confirmation': True,
                    'backup_type': 'sqlite',
                    'current_db_type': 'postgresql',
                    'error': _('Migration Required'),
                    'message': _('The backup file is from SQLite, but your system is running PostgreSQL. The data will be migrated from SQLite to PostgreSQL. This operation will drop all current data in PostgreSQL. Do you want to proceed?')
                }, status=200)
            else:
                logger.info(f"[RESTORE_BACKUP] Migration confirmed, proceeding")
                with open(temp_path, 'rb') as f:
                    from django.core.files.uploadedfile import InMemoryUploadedFile
                    from io import BytesIO

                    file_content = f.read()
                    backup_file_for_migration = InMemoryUploadedFile(
                        BytesIO(file_content),
                        'backup_file',
                        'backup.sqlite3',
                        'application/octet-stream',
                        len(file_content),
                        None
                    )

                from finances.utils.db_restore_migration import restore_sqlite_backup_to_postgres
                result = restore_sqlite_backup_to_postgres(backup_file_for_migration)

        elif backup_file_type == 'sqlite' and current_db_type == 'sqlite':
            logger.info(f"[RESTORE_BACKUP] SQLite to SQLite restore")
            with open(temp_path, 'rb') as f:
                from django.core.files.uploadedfile import InMemoryUploadedFile
                from io import BytesIO

                file_content = f.read()
                backup_file_for_restore = InMemoryUploadedFile(
                    BytesIO(file_content),
                    'backup_file',
                    'backup.sqlite3',
                    'application/octet-stream',
                    len(file_content),
                    None
                )

            from finances.utils.db_utils_sqlite import restore_sqlite_from_file
            result = restore_sqlite_from_file(backup_file_for_restore)

        elif backup_file_type == 'postgresql' and current_db_type == 'postgresql':
            logger.info(f"[RESTORE_BACKUP] PostgreSQL to PostgreSQL restore")
            with open(temp_path, 'rb') as f:
                from django.core.files.uploadedfile import InMemoryUploadedFile
                from io import BytesIO

                file_content = f.read()
                backup_file_for_restore = InMemoryUploadedFile(
                    BytesIO(file_content),
                    'backup_file',
                    original_filename,
                    'application/octet-stream',
                    len(file_content),
                    None
                )

            from finances.utils.db_backup import restore_database_backup
            result = restore_database_backup(
                backup_file_for_restore,
                mode=restore_mode,
                target_family_id=target_family_id,
                email_overrides=email_overrides,
                target_family_name=target_family_name,
                dry_run=dry_run,
                allow_name_mismatch=allow_name_mismatch,
            )

        else:
            logger.error(f"[RESTORE_BACKUP] Unexpected scenario: {backup_file_type} → {current_db_type}")
            return JsonResponse({
                'success': False,
                'error': _('Unexpected restore scenario')
            }, status=500)

    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
                logger.info(f"[RESTORE_BACKUP] Temporary file deleted")
        except Exception as e:
            logger.warning(f"[RESTORE_BACKUP] Could not delete temp file: {e}")

    if dry_run:
        return JsonResponse(result, status=200 if result.get('success') else 400)

    if not result['success']:
        safe_result = dict(result)
        if not settings.DEBUG:
            safe_result.pop('details', None)
            safe_result.pop('traceback', None)
        return JsonResponse(safe_result, status=400 if 'corrupted' in str(result.get('error', '')).lower() or result.get('email_conflicts') else 500)

    # Non-JSON restores still clear UpdatePhaseState globally; JSON restores
    # handle global SystemVersion/UpdatePhaseState safely inside import_family_backup.
    if backup_file_type != 'json':
        try:
            from finances.models import UpdatePhaseState
            UpdatePhaseState.objects.all().delete()
        except Exception:
            pass

    try:
        from finances.middleware import mark_sqlite_restored
        if backup_file_type == 'sqlite':
            mark_sqlite_restored()
    except Exception:
        pass
    try:
        from finances.utils.metrics_cache import bump_all_family_versions
        if backup_file_type != 'json':
            bump_all_family_versions()
    except Exception:
        pass
    try:
        from finances.recurring_utils import invalidate_recurring_cache
        if backup_file_type != 'json':
            invalidate_recurring_cache()
    except Exception:
        pass

    response = JsonResponse(result)
    # Preserve Superadmin session when importing/replacing another family
    if restore_mode in ('FRESH_IMPORT', 'REPLACE_OWN_FAMILY'):
        session_cookie_name = settings.SESSION_COOKIE_NAME
        response.delete_cookie(
            session_cookie_name,
            path=settings.SESSION_COOKIE_PATH,
            domain=settings.SESSION_COOKIE_DOMAIN,
        )
    return response
