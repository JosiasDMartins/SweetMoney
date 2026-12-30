import io
import os
import sys
import time
import json
import traceback
import importlib.util
import logging
from pathlib import Path

from django.core.management import call_command
from django.http import JsonResponse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST, require_http_methods
from django.conf import settings

from ..models import SkippedUpdate, FamilyMember
from ..version_utils import Version, needs_update
from ..github_utils import (
    check_github_update,
    requires_container_update,
    download_and_extract_release
)
from ..utils.rate_limit import (
    clear_rate_limit,
    get_client_ip,
    is_rate_limited,
    record_failed_attempt,
)
from ..version_utils import SKIP_LOCAL_UPDATE
from ..context_processors import VERSION
from ..docker_utils import create_reload_flag, create_migrate_flag

logger = logging.getLogger(__name__)

ADMIN_UPDATE_AUTH_TTL_SECONDS = 600  # 10 minutes


def get_db_version():
    from ..middleware import get_cached_db_version
    return get_cached_db_version()


def _require_authenticated(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': _('Authentication required.')}, status=401)
    return None


def _require_admin(request):
    """Return (admin_member, error_response) ensuring an authenticated ADMIN."""
    auth_error = _require_authenticated(request)
    if auth_error:
        return None, auth_error

    admin_member = FamilyMember.objects.filter(
        user=request.user,
        role='ADMIN',
    ).select_related('family').first()
    if not admin_member:
        return None, JsonResponse({'success': False, 'error': _('Admin permissions required.')}, status=403)
    return admin_member, None


def _has_recent_admin_auth(request, family_id):
    verified_at = request.session.get('admin_update_verified_at')
    verified_family_id = request.session.get('admin_update_verified_family_id')
    if not isinstance(verified_at, (int, float)) or verified_family_id != family_id:
        return False
    return (time.time() - verified_at) <= ADMIN_UPDATE_AUTH_TTL_SECONDS


def check_for_updates(request):
    """
    Check for local and GitHub updates.
    Priority: Local > GitHub
    """
    auth_error = _require_authenticated(request)
    if auth_error:
        return auth_error

    member = FamilyMember.objects.filter(user=request.user).first()
    is_admin = bool(member and member.role == 'ADMIN')

    target_version = VERSION
    db_version = get_db_version()

    if settings.DEBUG:
        logger.debug(f"[CHECK_UPDATES] DB: {db_version}, Code: {target_version}, User: {request.user.username}, Is Admin: {is_admin}")

    local_update_needed = False
    if not SKIP_LOCAL_UPDATE:
        try:
            local_update_needed = needs_update(db_version, target_version)
        except ValueError:
            local_update_needed = True

    if local_update_needed:
        local_scripts = get_available_update_scripts(db_version, target_version)
        public_scripts = [
            {'filename': s['filename'], 'version': s['version'], 'description': s['description']}
            for s in local_scripts
        ] if is_admin else []
        return JsonResponse({
            'needs_update': True,
            'update_type': 'local',
            'current_version': db_version,
            'target_version': target_version,
            'has_scripts': len(local_scripts) > 0,
            'update_scripts': public_scripts,
            'can_skip': False,
            'is_admin': is_admin
        })

    has_github_update, github_release = check_github_update(target_version)

    if has_github_update:
        github_version = github_release['version']

        if SkippedUpdate.is_version_skipped(github_version):
            return JsonResponse({
                'needs_update': False,
                'current_version': target_version,
                'target_version': target_version,
                'is_admin': is_admin
            })

        container_required = requires_container_update(target_version, github_version)

        return JsonResponse({
            'needs_update': True,
            'update_type': 'github',
            'current_version': target_version,
            'target_version': github_version,
            'github_release': github_release,
            'requires_container': container_required,
            'can_skip': True,
            'is_admin': is_admin
        })

    return JsonResponse({
        'needs_update': False,
        'current_version': target_version,
        'target_version': target_version,
        'is_admin': is_admin
    })


@require_http_methods(["GET"])
def manual_check_updates(request):
    """Manually check for updates on the settings page (ADMIN only)."""
    _admin_member, error_response = _require_admin(request)
    if error_response:
        return error_response

    is_admin = True
    target_version = VERSION
    db_version = get_db_version()

    logger.info(f"[MANUAL_CHECK] DB: {db_version}, Code: {target_version}, User: {request.user.username}")

    local_update_needed = False
    if not SKIP_LOCAL_UPDATE:
        try:
            local_update_needed = needs_update(db_version, target_version)
        except ValueError:
            local_update_needed = True

    if local_update_needed:
        local_scripts = get_available_update_scripts(db_version, target_version)
        public_scripts = [
            {'filename': s['filename'], 'version': s['version'], 'description': s['description']}
            for s in local_scripts
        ] if is_admin else []
        return JsonResponse({
            'needs_update': True,
            'update_type': 'local',
            'current_version': db_version,
            'target_version': target_version,
            'has_scripts': len(local_scripts) > 0,
            'update_scripts': public_scripts,
            'can_skip': False,
            'is_admin': is_admin
        })

    SkippedUpdate.clear_skipped_versions()
    has_github_update, github_release = check_github_update(target_version, force_refresh=True)

    if has_github_update:
        github_version = github_release['version']
        container_required = requires_container_update(target_version, github_version)

        return JsonResponse({
            'needs_update': True,
            'update_type': 'github',
            'current_version': target_version,
            'target_version': github_version,
            'github_release': github_release,
            'requires_container': container_required,
            'can_skip': True,
            'is_admin': is_admin
        })

    return JsonResponse({
        'needs_update': False,
        'current_version': target_version,
        'target_version': target_version,
        'is_admin': is_admin
    })


def get_available_update_scripts(from_version, to_version):
    """Find update scripts that need to be run."""
    scripts_dir = Path(settings.BASE_DIR) / 'update_scripts'

    if not scripts_dir.exists():
        return []

    try:
        from_ver = Version(from_version if from_version != "0.0.0" else "0.0.0")
    except ValueError:
        from_ver = Version("0.0.0")

    try:
        to_ver = Version(to_version)
    except ValueError:
        return []

    applicable_scripts = []

    for script_file in sorted(scripts_dir.glob('v*_*.py')):
        filename = script_file.name

        try:
            version_str = filename.split('_')[0][1:]
            script_version = Version(version_str)

            if from_ver < script_version <= to_ver:
                description = '_'.join(filename.split('_')[1:]).replace('.py', '').replace('_', ' ').title()

                applicable_scripts.append({
                    'filename': filename,
                    'version': version_str,
                    'description': description,
                    'path': str(script_file)
                })
        except (ValueError, IndexError):
            continue

    applicable_scripts.sort(key=lambda s: Version(s['version']))

    return applicable_scripts


def _web_updates_allowed():
    """Return False when in-app web updates are disabled (e.g. immutable Docker container)."""
    setting_val = getattr(settings, 'ALLOW_WEB_UPDATES', None)
    if isinstance(setting_val, bool):
        return setting_val
    return os.environ.get('ALLOW_WEB_UPDATES', 'true').strip().lower() not in ('0', 'false', 'no', 'off')


def run_migrations():
    """Execute Django 'migrate' without generating migrations at runtime."""
    try:
        output = io.StringIO()
        call_command('migrate', stdout=output, stderr=output, interactive=False)
        return True, output.getvalue()
    except Exception as e:
        logger.exception(f"[RUN_MIGRATIONS] Error: {e}")
        return False, str(e) if settings.DEBUG else _('Migration failed.')


@require_http_methods(["POST"])
def apply_local_updates(request):
    """Applies local updates: runs migrations and server-selected update scripts."""
    admin_member, error_response = _require_admin(request)
    if error_response:
        return error_response

    if not _has_recent_admin_auth(request, admin_member.family_id):
        return JsonResponse(
            {'success': False, 'error': _('Admin password verification required.')},
            status=403,
        )

    from ..models import Family
    if Family.objects.count() > 1 and not request.user.is_superuser:
        return JsonResponse(
            {'success': False, 'error': _('Superuser permission is required for global updates on multi-family servers.')},
            status=403,
        )

    try:
        # Always compute scripts strictly server-side; never trust client-supplied paths
        scripts = get_available_update_scripts(get_db_version(), VERSION)
        logger.info(f"[APPLY_UPDATES] Found {len(scripts)} scripts from DB version {get_db_version()}")

        results = []
        all_success = True

        migration_success, migration_output = run_migrations()
        results.append({
            'type': 'migration',
            'status': 'success' if migration_success else 'error',
            'output': migration_output if settings.DEBUG else ('OK' if migration_success else _('Migration failed'))
        })

        if not migration_success:
            return JsonResponse({
                'success': False,
                'results': results,
                'error': _('Migration failed')
            })

        if scripts:
            for script in scripts:
                script_path = script['path']
                script_version = script.get('version', 'unknown')

                result = {
                    'type': 'script',
                    'filename': Path(script_path).name,
                    'version': script_version,
                    'status': 'pending'
                }

                try:
                    output = execute_update_script(script_path)
                    result['status'] = 'success'
                    result['output'] = output if settings.DEBUG else 'OK'
                except Exception as e:
                    logger.exception(f"[APPLY_UPDATES] Script failed ({script_path}): {e}")
                    result['status'] = 'error'
                    result['error'] = str(e) if settings.DEBUG else _('Update script failed.')
                    if settings.DEBUG:
                        result['traceback'] = traceback.format_exc()
                    all_success = False
                    results.append(result)
                    break

                results.append(result)

        if all_success:
            if create_reload_flag():
                logger.info("[APPLY_UPDATES] Reload flag created for Docker")

        return JsonResponse({
            'success': all_success,
            'results': results,
            'new_version': VERSION if all_success else get_db_version(),
            'post_update_required': all_success,
        })

    except Exception as e:
        logger.exception(f"[APPLY_UPDATES] Exception: {e}")
        payload = {
            'success': False,
            'error': str(e) if settings.DEBUG else _('Failed to apply updates.'),
        }
        if settings.DEBUG:
            payload['traceback'] = traceback.format_exc()
        return JsonResponse(payload, status=500)


def apply_updates_programmatically():
    """
    Apply local updates programmatically (without request object).
    Used by restore functions to ensure database is up-to-date after restore.

    Returns:
        bool: True if all updates applied successfully, False otherwise
    """
    try:
        logger.info("[AUTO_APPLY_UPDATES] Starting automatic update application...")
        scripts = get_available_update_scripts(get_db_version(), VERSION)
        all_success = True

        migration_success, migration_output = run_migrations()
        if not migration_success:
            logger.error(f"[AUTO_APPLY_UPDATES] Migration failed: {migration_output}")
            return False

        if scripts:
            for script in scripts:
                script_path = script['path']
                script_version = script.get('version', 'unknown')
                try:
                    output = execute_update_script(script_path)
                    logger.info(f"[AUTO_APPLY_UPDATES] Script v{script_version} success: {output}")
                except Exception as e:
                    logger.exception(f"[AUTO_APPLY_UPDATES] Script v{script_version} failed: {e}")
                    all_success = False
                    break

        if all_success:
            if create_reload_flag():
                logger.info("[AUTO_APPLY_UPDATES] Reload flag created for Docker")

        return all_success

    except Exception as e:
        logger.exception(f"[AUTO_APPLY_UPDATES] Exception: {e}")
        return False


class _SafeStdout:
    """Stdout proxy that survives a dead consumer (EPIPE / closed stream)."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, s):
        try:
            return self._stream.write(s)
        except (BrokenPipeError, ValueError, OSError):
            return len(s)

    def flush(self):
        try:
            self._stream.flush()
        except (BrokenPipeError, ValueError, OSError):
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


def execute_update_script(script_path):
    """Executes a validated update script inside BASE_DIR/update_scripts."""
    scripts_dir = (Path(settings.BASE_DIR) / 'update_scripts').resolve()
    raw_path = Path(script_path)
    resolved = raw_path.resolve() if raw_path.is_absolute() else (scripts_dir / raw_path.name).resolve()

    if not resolved.is_relative_to(scripts_dir) or resolved.suffix != '.py' or not resolved.is_file():
        raise ValueError("Invalid update script path")

    real_stdout = sys.stdout
    sys.stdout = _SafeStdout(real_stdout)
    try:
        logger.info(f"[EXECUTE_SCRIPT] Loading from: {resolved}")
        spec = importlib.util.spec_from_file_location("update_script", resolved)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        if not hasattr(module, 'run'):
            raise ValueError(f"Script {resolved.name} must have a run() function")

        result = module.run()
    finally:
        sys.stdout = real_stdout

    if not result.get('success', False):
        raise Exception(result.get('message', 'Script failed without message'))

    return result.get('message', 'Success')


@require_http_methods(["POST"])
def download_github_update(request):
    """
    Download and install the latest verified GitHub release (ADMIN + recent password auth).
    """
    admin_member, error_response = _require_admin(request)
    if error_response:
        return error_response

    if not _has_recent_admin_auth(request, admin_member.family_id):
        return JsonResponse(
            {'success': False, 'error': _('Admin password verification required.')},
            status=403,
        )

    if not _web_updates_allowed():
        return JsonResponse(
            {
                'success': False,
                'error': _('Web updates are disabled in this container. Please update by pulling the latest Docker image.'),
            },
            status=403,
        )

    try:
        data = json.loads(request.body)
        zipball_url = data.get('zipball_url')

        if not zipball_url:
            return JsonResponse({
                'success': False,
                'error': _('Missing required parameter: zipball_url'),
            }, status=400)

        from ..models import Family
        if Family.objects.count() > 1 and not request.user.is_superuser:
            return JsonResponse(
                {'success': False, 'error': _('Superuser permission is required for global updates on multi-family servers.')},
                status=403,
            )

        has_github_update, github_release = check_github_update(VERSION, force_refresh=True)
        if not has_github_update or not github_release:
            return JsonResponse({
                'success': False,
                'error': _('Could not verify GitHub release information')
            }, status=400)

        target_version = github_release.get('version')
        expected_zipball_url = github_release.get('zipball_url')

        if zipball_url != expected_zipball_url:
            logger.warning("[DOWNLOAD_GITHUB_UPDATE] Rejected mismatched zipball_url")
            return JsonResponse({
                'success': False,
                'error': _('Invalid download URL'),
            }, status=403)

        if not target_version:
            return JsonResponse({
                'success': False,
                'error': _('Could not determine target version from GitHub')
            }, status=400)

        success, message, update_logs = download_and_extract_release(
            zipball_url, expected_version=target_version
        )
        logs_text = "\n".join(update_logs) if update_logs else "No detailed logs available"

        if not success:
            return JsonResponse({
                'success': False,
                'error': message if settings.DEBUG else _('Update download failed.'),
                'filename': 'GitHub Update',
                'logs': logs_text if settings.DEBUG else ''
            })

        from ..docker_utils import is_running_in_docker

        if is_running_in_docker():
            create_migrate_flag()
            create_reload_flag()
            reload_msg = "Docker flags created. Container will apply migrations and reload automatically."
        else:
            try:
                migration_success, migration_output = run_migrations()
                if migration_success:
                    reload_msg = "Migrations applied successfully. Please restart the development server."
                else:
                    reload_msg = f"Warning: Migrations failed: {migration_output}"
            except Exception as e:
                logger.exception(f"[DOWNLOAD_GITHUB_UPDATE] Migration exception: {e}")
                reload_msg = "Warning: Migrations failed."

        return JsonResponse({
            'success': True,
            'message': f"{message}\n{reload_msg}",
            'new_version': target_version,
            'needs_reload': True,
            'filename': 'GitHub Update',
            'logs': logs_text if settings.DEBUG else ''
        })

    except (json.JSONDecodeError, ValueError) as e:
        payload = {
            'success': False,
            'error': f"Invalid JSON in request body: {str(e)}" if settings.DEBUG else _('Invalid request.'),
        }
        if settings.DEBUG:
            payload['traceback'] = traceback.format_exc()
        return JsonResponse(payload, status=400)
    except Exception as e:
        logger.exception(f"[DOWNLOAD_GITHUB_UPDATE] Unexpected error: {e}")
        payload = {
            'success': False,
            'error': f"Unexpected error: {str(e)}" if settings.DEBUG else _('Failed to install update.'),
        }
        if settings.DEBUG:
            payload['traceback'] = traceback.format_exc()
        return JsonResponse(payload, status=500)


@require_POST
def verify_admin_password(request):
    """
    Verify the admin password for the current user's family (PARENT/ADMIN only, rate-limited).
    Sets a short-lived session authorization token for OTA update actions.
    """
    auth_error = _require_authenticated(request)
    if auth_error:
        return auth_error

    try:
        data = json.loads(request.body)
    except (ValueError, json.JSONDecodeError):
        return JsonResponse({'success': False, 'error': _('Invalid request.')}, status=400)

    password = data.get('password', '')
    if not password:
        return JsonResponse({'success': False, 'error': _('Password is required.')}, status=400)

    member = FamilyMember.objects.filter(user=request.user).select_related('family').first()
    if not member:
        return JsonResponse({'success': False, 'error': _('Family member not found.')}, status=400)

    if member.role not in ('ADMIN', 'PARENT'):
        return JsonResponse({'success': False, 'error': _('Only Parents and Admins can verify the admin password.')}, status=403)

    rl_key = f"{request.user.id}:{get_client_ip(request)}"
    admin_member = FamilyMember.objects.filter(
        family=member.family,
        role='ADMIN'
    ).select_related('user').first()

    if not admin_member:
        return JsonResponse({'success': False, 'error': _('No Admin user found for this family.')}, status=400)

    admin_rl_key = str(admin_member.user_id)
    limited, _retry_after = is_rate_limited('verify_admin_pw', rl_key, max_attempts=5, window_seconds=900)
    admin_limited, _admin_retry = is_rate_limited('admin_pw_check', admin_rl_key, max_attempts=10, window_seconds=900)
    if limited or admin_limited:
        return JsonResponse({'success': False, 'error': _('Too many failed attempts. Please try again later.')}, status=429)

    if not admin_member.user.check_password(password):
        record_failed_attempt('verify_admin_pw', rl_key, window_seconds=900)
        record_failed_attempt('admin_pw_check', admin_rl_key, window_seconds=900)
        return JsonResponse({'success': False, 'error': _('Incorrect admin password.')}, status=400)

    clear_rate_limit('verify_admin_pw', rl_key)
    clear_rate_limit('admin_pw_check', admin_rl_key)
    request.session.cycle_key()
    request.session['admin_update_verified_at'] = time.time()
    request.session['admin_update_verified_family_id'] = member.family_id
    return JsonResponse({'success': True, 'message': _('Admin password verified.')})


@require_http_methods(["POST"])
def skip_updates(request):
    """Skip GitHub updates by marking the version as skipped in the database (ADMIN only)."""
    _admin_member, error_response = _require_admin(request)
    if error_response:
        return error_response

    from ..models import Family
    if Family.objects.count() > 1 and not request.user.is_superuser:
        return JsonResponse(
            {'success': False, 'error': _('Superuser permission is required to skip updates on multi-family servers.')},
            status=403,
        )

    try:
        data = json.loads(request.body)
        update_type = data.get('update_type', 'local')
        version = data.get('version')

        if update_type == 'local':
            return JsonResponse({'success': False, 'error': _('Local updates cannot be skipped')}, status=400)

        if not version:
            return JsonResponse({'success': False, 'error': _('Version is required')}, status=400)

        SkippedUpdate.skip_version(version)
        logger.info(f"[SKIP_UPDATES] Version {version} marked as skipped")

        return JsonResponse({
            'success': True,
            'skipped_version': version,
            'message': _('Version %(version)s will not be shown again until a newer version is available') % {'version': version}
        })

    except Exception as e:
        logger.exception(f"[SKIP_UPDATES] Error: {e}")
        return JsonResponse(
            {'success': False, 'error': str(e) if settings.DEBUG else _('Failed to skip update.')},
            status=500,
        )
