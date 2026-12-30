# finances/views/views_post_update.py
"""
Post-update screen: runs on the first startup after an update (OTA local,
OTA GitHub or backup restore) and locks the system until finalized.

Flow:
1. GET  /post-update/               - runs migrations + pending update scripts
                                      (once, retried on failure) and renders
                                      the screen
2. POST /post-update/identify/      - authorization gate: selects an admin
                                      user from a dropdown and authenticates
                                      with that admin's password
3. POST /post-update/choose-admin/  - assign_emails stage: chooses the single
                                      general admin of the family (an existing
                                      admin or a newly created one), sets its
                                      password and demotes every other admin
                                      of that family to PARENT
4. GET  /post-update/step-data/     - stage payloads for the current stage
5. POST /post-update/save-emails/   - saves emails for the non-admin users
                                      of the identified family
6. POST /post-update/finalize/      - writes SystemVersion = VERSION and
                                      unlocks the system

Updating and restoring are admin duties: every action below (retry, card
boundary, emails, finalize) requires an admin identification on this screen
or an authenticated ADMIN/PARENT session, and is scoped to that family.
"""

from datetime import date
import json
from django.db.models import Q

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction as db_transaction
from django.http import HttpResponseForbidden, JsonResponse, HttpResponseRedirect
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from ..context_processors import VERSION
from ..models import Family, FamilyConfiguration, FamilyMember, SystemVersion, UpdatePhaseState
from ..post_update_steps import get_pending_steps
from ..utils.rate_limit import (
    clear_rate_limit,
    get_client_ip,
    is_rate_limited,
    record_failed_attempt,
)
from ..utils_user import build_admin_username, email_taken_by_non_admin, get_users_missing_email
from .views_updater import (
    execute_update_script,
    get_available_update_scripts,
    get_db_version,
    run_migrations,
)

MAX_PASSWORD_ATTEMPTS = 5

# Session keys granted by the identify step; they belong to a single family
IDENTIFICATION_SESSION_KEYS = (
    'post_update_authed',
    'post_update_admin_family_id',
    'post_update_family_id',
)


def _redirect_to_post_update():
    return HttpResponseRedirect(reverse('post_update'))


def _is_ajax_request(request):
    return (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or request.content_type == 'application/json'
    )


def _require_update_in_progress(request):
    """Block all post-update endpoints once DB version matches code version."""
    if get_db_version() == VERSION:
        msg = _('No update in progress.')
        if _is_ajax_request(request) or request.path.endswith(('/step-data/', '/identify/', '/choose-admin/', '/save-emails/', '/save-card-cycle/')):
            return _json_error(msg, status=403)
        return HttpResponseForbidden(msg)
    return None


def _is_authorized_for_post_update(request):
    """Return (authorized: bool, member: FamilyMember | None).

    Allows either a post-update admin identification (``post_update_authed``
    session) or an authenticated ADMIN/PARENT user. ``member`` carries the
    family of the authenticated user and is None when the authorization comes
    from the identify step.
    """
    if request.session.get('post_update_authed'):
        return True, None
    if request.user.is_authenticated:
        member = FamilyMember.objects.filter(user=request.user).select_related('family').first()
        if member and member.role in ('ADMIN', 'PARENT'):
            return True, member
    return False, None


def _family_has_pending_work(family_id):
    """True while the family still has users without email or a credit-card
    billing boundary left to confirm."""
    if get_users_missing_email(family_id=family_id):
        return True
    return FamilyConfiguration.objects.filter(
        card_cycle_migrated=False,
        family_id=family_id,
        family__flow_groups__is_credit_card=True,
    ).exists()


def _identify_candidate_family_ids():
    """Family ids whose admins may identify: the ones with pending work.

    Returns None when no family has pending work, meaning any admin may
    identify to review the applied steps and finalize.
    """
    candidates = {
        family_id
        for family_id in FamilyMember.objects.filter(role='ADMIN')
        .values_list('family_id', flat=True)
        .distinct()
        if _family_has_pending_work(family_id)
    }
    return candidates or None


def _identify_admins_payload():
    """Admins offered on the identification gate."""
    admins = _admins_payload()
    candidate_family_ids = _identify_candidate_family_ids()
    if candidate_family_ids is None:
        return admins
    return [admin for admin in admins if admin['family_id'] in candidate_family_ids]


def _release_identification_if_idle(request):
    """Drop the identification once its family has nothing left while another
    family still has: the screen returns to the identification gate so an
    admin of that family can continue. With no pending family the session is
    kept, so the final OK stays authorized.
    """
    if not request.session.get('post_update_authed'):
        return
    family_id = request.session.get('post_update_admin_family_id')
    candidate_family_ids = _identify_candidate_family_ids()
    if candidate_family_ids is not None and family_id not in candidate_family_ids:
        for key in IDENTIFICATION_SESSION_KEYS:
            request.session.pop(key, None)


def _scope_steps_to_family(steps, family_id):
    """Narrow the pending steps payload to what the authorized family still
    has to do, so the screen never shows another family's data."""
    if family_id is None:
        return steps
    scoped = []
    for step in steps:
        if step.get('error'):
            # Unknown payload: keep it visible so the step is not hidden
            scoped.append(step)
        elif step['id'] == 'assign_emails':
            missing = get_users_missing_email(family_id=family_id)
            if missing:
                scoped.append({
                    **step,
                    'count': len(missing),
                    'families': sorted({m.family.name for m in missing}),
                })
        elif step['id'] == 'credit_card_cycle_boundary':
            families = [fam for fam in step['families'] if fam['family_id'] == family_id]
            if families:
                scoped.append({**step, 'families': families})
    return scoped


def _apply_update_phase():
    """
    Run migrations + pending update scripts. Returns (ok, results) where
    results is a list of {'type', 'status', 'output'} dicts.
    """
    results = []
    ok, output = run_migrations()
    results.append({'type': 'migration', 'status': 'ok' if ok else 'error', 'output': output[-2000:]})
    if not ok:
        return False, results

    for script in get_available_update_scripts(get_db_version(), VERSION):
        entry = {'type': 'script', 'filename': script['filename'], 'version': script['version']}
        try:
            entry['output'] = execute_update_script(script['path'])[-2000:]
            entry['status'] = 'ok'
        except Exception as exc:
            entry['status'] = 'error'
            entry['output'] = str(exc)
            results.append(entry)
            return False, results
        results.append(entry)

    return True, results


def _admins_payload(family_id=None):
    """ADMIN members (optionally scoped to one family)."""
    qs = FamilyMember.objects.filter(role='ADMIN').select_related('user', 'family')
    if family_id is not None:
        qs = qs.filter(family_id=family_id)
    return [
        {
            'member_id': m.id,
            'family_id': m.family_id,
            'username': m.user.username,
            'family': m.family.name,
        }
        for m in qs.order_by('family__name', 'user__username')
    ]


def _users_payload(family_id=None):
    """Non-ADMIN members (optionally scoped to one family)."""
    qs = FamilyMember.objects.exclude(role='ADMIN').select_related('user', 'family')
    if family_id is not None:
        qs = qs.filter(family_id=family_id)
    return [
        {
            'member_id': m.id,
            'username': m.user.username,
            'family': m.family.name,
            'role': m.role,
            'email': m.user.email or '',
        }
        for m in qs.order_by('family__name', 'user__username')
    ]


@require_GET
def post_update_view(request):
    """Render the post-update screen; run the automatic phase once."""
    if get_db_version() == VERSION:
        return redirect('dashboard')

    results = request.session.get('post_update_results')
    phase_ok = request.session.get('post_update_phase_ok')

    if results is None or not phase_ok:
        if UpdatePhaseState.has_run_for(VERSION):
            phase_ok = True
            results = [{'type': 'script', 'status': 'ok',
                        'output': _('Update steps already applied for this version.')}]
        else:
            phase_ok, results = _apply_update_phase()
            if phase_ok:
                UpdatePhaseState.mark_run_for(VERSION)
            request.session['post_update_phase_ok'] = phase_ok
            request.session['post_update_results'] = results

    _release_identification_if_idle(request)
    authorized, member = _is_authorized_for_post_update(request)
    authed = bool(request.session.get('post_update_authed'))
    admin_family_id = request.session.get('post_update_admin_family_id')
    scope_family_id = member.family_id if member is not None else (admin_family_id if authorized else None)

    all_pending = get_pending_steps() if phase_ok else []
    # The assign-emails step resets the family admin password, so even an
    # authenticated adult must identify while it is pending.
    needs_identification = not authed and (
        not authorized
        or any(step['id'] == 'assign_emails' for step in all_pending)
    )

    if authed:
        admins = _admins_payload(family_id=admin_family_id)
    elif needs_identification:
        admins = _identify_admins_payload()
    else:
        admins = []

    context = {
        'db_version': get_db_version(),
        'target_version': VERSION,
        'phase_results': results,
        'phase_ok': phase_ok,
        'pending_steps': _scope_steps_to_family(all_pending, scope_family_id),
        'has_pending_steps': bool(all_pending),
        'admins': admins,
        'authed': authed,
        'family_id': request.session.get('post_update_family_id') if authed else None,
        'needs_identification': needs_identification,
        'show_card_review_notice': bool(request.session.get('post_update_card_cycle_notice')),
    }
    return render(request, 'finances/post_update.html', context)


@require_POST
def post_update_retry(request):
    """Clear the recorded phase result and retry migrations/scripts."""
    blocked = _require_update_in_progress(request)
    if blocked:
        return blocked

    authorized, _member = _is_authorized_for_post_update(request)
    if not authorized:
        return HttpResponseForbidden(_('Authorization required.'))

    request.session.pop('post_update_results', None)
    request.session.pop('post_update_phase_ok', None)
    UpdatePhaseState.clear_for(VERSION)
    return _redirect_to_post_update()


def _json_error(message, status=400):
    return JsonResponse({'success': False, 'error': message}, status=status)


def _parse_json_body(request):
    try:
        return json.loads(request.body), None
    except (json.JSONDecodeError, ValueError):
        return None, _json_error(_('Invalid request.'), status=400)


@require_POST
def post_update_identify(request):
    """
    Authorization gate of the post-update screen: authenticate with one of
    the admin users listed in the dropdown. Rate-limited server-side via cache.
    """
    blocked = _require_update_in_progress(request)
    if blocked:
        return blocked

    data, error = _parse_json_body(request)
    if error:
        return error

    admin_id = data.get('admin_id')
    password = data.get('password') or ''
    try:
        admin_id = int(admin_id)
    except (TypeError, ValueError):
        return _json_error(_('Select an admin user and enter its password.'))

    if not password:
        return _json_error(_('Select an admin user and enter its password.'))

    rl_key = f"{get_client_ip(request)}:{admin_id}"
    admin_member = FamilyMember.objects.filter(
        id=admin_id,
        role='ADMIN',
    ).select_related('user', 'family').first()
    admin_rl_key = str(admin_member.user_id) if admin_member else None

    limited, _retry_after = is_rate_limited(
        'post_update_identify', rl_key, max_attempts=MAX_PASSWORD_ATTEMPTS, window_seconds=900
    )
    admin_limited = False
    if admin_rl_key:
        admin_limited, _admin_retry = is_rate_limited(
            'admin_pw_check', admin_rl_key, max_attempts=10, window_seconds=900
        )
    if limited or admin_limited:
        return _json_error(
            _('Too many attempts. Please try again later.'), status=429
        )

    if not admin_member or not admin_member.user.check_password(password):
        attempts = record_failed_attempt('post_update_identify', rl_key, window_seconds=900)
        if admin_rl_key:
            record_failed_attempt('admin_pw_check', admin_rl_key, window_seconds=900)
        remaining = max(0, MAX_PASSWORD_ATTEMPTS - attempts)
        return _json_error(
            _('Incorrect admin password. Attempts left: %(remaining)s') % {'remaining': remaining}
        )

    clear_rate_limit('admin_pw_check', admin_rl_key)

    candidate_family_ids = _identify_candidate_family_ids()
    if candidate_family_ids is not None and admin_member.family_id not in candidate_family_ids:
        return _json_error(
            _('This family has nothing left to do in this update. '
              'Select an admin of a family with pending steps.')
        )

    clear_rate_limit('post_update_identify', rl_key)
    request.session.cycle_key()
    request.session['post_update_authed'] = True
    request.session['post_update_admin_family_id'] = admin_member.family_id
    request.session.pop('post_update_family_id', None)
    return JsonResponse({'success': True, 'admins': _admins_payload(family_id=admin_member.family_id)})


@require_POST
def post_update_choose_admin(request):
    """
    Stage 2 of the assign-emails step: choose the general admin scoped to
    the identified admin's family.
    """
    blocked = _require_update_in_progress(request)
    if blocked:
        return blocked

    if not request.session.get('post_update_authed'):
        return _json_error(_('Identify with an admin user first.'), status=403)

    if 'assign_emails' not in [p['id'] for p in get_pending_steps()]:
        return _json_error(_('This update step is not pending.'), status=403)

    admin_family_id = request.session.get('post_update_admin_family_id')
    if not admin_family_id:
        return _json_error(_('Identify with an admin user first.'), status=403)

    data, error = _parse_json_body(request)
    if error:
        return error

    choice = str(data.get('choice') or '')
    password = data.get('password') or ''
    confirm = data.get('confirm') or ''

    if not choice:
        return _json_error(_('Choose the general admin of the account.'))
    if not password or password != confirm:
        return _json_error(_('Password and confirmation are required and must match.'))

    try:
        validate_password(password)
    except ValidationError as exc:
        return _json_error(' '.join(exc.messages))

    with db_transaction.atomic():
        if choice == 'new':
            family = Family.objects.filter(id=admin_family_id).first()
            if family is None:
                return _json_error(_('No family found to create the admin for.'))

            UserModel = get_user_model()
            new_user = UserModel.objects.create_user(
                username=build_admin_username(family.name),
                password=password,
            )
            chosen = FamilyMember.objects.create(
                user=new_user,
                family=family,
                role='ADMIN',
            )
        else:
            try:
                member_id = int(choice)
            except (TypeError, ValueError):
                return _json_error(_('Invalid admin selection.'))
            chosen = FamilyMember.objects.filter(
                id=member_id,
                family_id=admin_family_id,
                role='ADMIN',
            ).select_related('user', 'family').first()
            if not chosen:
                return _json_error(_('Invalid admin selection.'))
            chosen.user.set_password(password)
            chosen.user.save()

        # Demote other admins strictly within the authenticated family
        FamilyMember.objects.filter(
            family_id=admin_family_id, role='ADMIN'
        ).exclude(id=chosen.id).update(role='PARENT')

    request.session['post_update_family_id'] = chosen.family_id
    return JsonResponse({
        'success': True,
        'admin_username': chosen.user.username,
        'members': _users_payload(family_id=chosen.family_id),
    })


@require_GET
def post_update_step_data(request):
    """Return the payload of the current assign-emails stage."""
    blocked = _require_update_in_progress(request)
    if blocked:
        return blocked

    family_id = request.session.get('post_update_family_id')
    if family_id and request.session.get('post_update_authed'):
        return JsonResponse({
            'success': True,
            'stage': 'emails',
            'members': _users_payload(family_id=family_id),
            'pending_steps': [p['id'] for p in get_pending_steps()],
        })

    if request.session.get('post_update_authed'):
        admin_family_id = request.session.get('post_update_admin_family_id')
        return JsonResponse({
            'success': True,
            'stage': 'choose_admin',
            'admins': _admins_payload(family_id=admin_family_id),
            'pending_steps': [p['id'] for p in get_pending_steps()],
        })

    return JsonResponse({
        'success': True,
        'stage': 'identify',
        'admins': [],
        'pending_steps': [p['id'] for p in get_pending_steps()],
    })


@require_POST
def post_update_save_emails(request):
    """
    Save emails for non-admin users within the identified admin's family.
    """
    blocked = _require_update_in_progress(request)
    if blocked:
        return blocked

    family_id = request.session.get('post_update_family_id')
    if not request.session.get('post_update_authed') or not family_id:
        return _json_error(_('Complete the admin selection step first.'), status=403)

    if 'assign_emails' not in [p['id'] for p in get_pending_steps()]:
        return _json_error(_('This update step is not pending.'), status=403)

    data, error = _parse_json_body(request)
    if error:
        return error

    emails = data.get('emails') or {}
    if not isinstance(emails, dict) or not emails:
        return _json_error(_('No emails to save.'))

    members = {
        m.id: m for m in FamilyMember.objects
        .filter(family_id=family_id)
        .filter(Q(user__email__isnull=True) | Q(user__email=''))
        .exclude(role='ADMIN')
        .select_related('user')
    }

    errors = []
    seen_emails = set()
    for member_id_raw, email in emails.items():
        try:
            member_id = int(member_id_raw)
        except (TypeError, ValueError):
            errors.append(_('Invalid member.'))
            continue

        member = members.get(member_id)
        if not member:
            errors.append(_('Invalid member.'))
            continue

        email = (email or '').strip()
        try:
            validate_email(email)
        except ValidationError:
            errors.append(_("%(username)s: invalid email.") % {'username': member.user.username})
            continue

        email_lc = email.lower()
        if email_lc in seen_emails or email_taken_by_non_admin(email, exclude_user_id=member.user_id):
            errors.append(_("%(username)s: this email is already in use.") % {'username': member.user.username})
            continue
        seen_emails.add(email_lc)

        member.user.email = email
        member.user.save()

    pending = get_pending_steps()
    if not errors:
        _release_identification_if_idle(request)
    return JsonResponse({
        'success': len(errors) == 0,
        'errors': errors,
        'pending_steps': [p['id'] for p in pending],
        'complete': not pending,
    })


@require_POST
def post_update_save_card_cycle(request):
    """Apply the user-selected last legacy period for credit-card migration."""
    blocked = _require_update_in_progress(request)
    if blocked:
        return blocked

    authorized, member = _is_authorized_for_post_update(request)
    if not authorized:
        return _json_error(_('Authorization required.'), status=403)

    from ..utils.credit_card_utils import apply_credit_card_cycle_boundary

    data, error = _parse_json_body(request)
    if error:
        return error

    selections = data.get('selections') or {}
    if not isinstance(selections, dict):
        return _json_error(_('Invalid period selection.'))

    if request.session.get('post_update_authed'):
        scope_family_id = request.session.get('post_update_admin_family_id')
    else:
        scope_family_id = member.family_id if member is not None else None

    pending_configs = list(
        FamilyConfiguration.objects.filter(
            card_cycle_migrated=False, family_id=scope_family_id,
            family__flow_groups__is_credit_card=True,
        ).select_related('family').distinct().order_by('id')
    )

    parsed = []
    for cfg in pending_configs:
        raw_val = selections.get(str(cfg.family_id))
        if not raw_val:
            return _json_error(_('Select a period for every family.'))
        if raw_val == 'none':
            last_legacy = None
        else:
            try:
                last_legacy = date.fromisoformat(str(raw_val))
            except ValueError:
                return _json_error(_('Invalid period selection.'))
        parsed.append((cfg.family, last_legacy))

    with db_transaction.atomic():
        for family, last_legacy in parsed:
            apply_credit_card_cycle_boundary(family, last_legacy)

    request.session['post_update_card_cycle_notice'] = True
    pending = get_pending_steps()
    _release_identification_if_idle(request)
    return JsonResponse({
        'success': True,
        'pending_steps': [p['id'] for p in pending],
        'complete': not pending,
    })


@require_POST
def post_update_finalize(request):
    """Write the code version to the DB and unlock the system."""
    blocked = _require_update_in_progress(request)
    if blocked:
        return blocked

    authorized, _member = _is_authorized_for_post_update(request)
    if not authorized:
        if _is_ajax_request(request):
            return _json_error(_('Authorization required.'), status=403)
        return HttpResponseForbidden(_('Authorization required.'))

    pending = get_pending_steps()
    if pending:
        if _is_ajax_request(request):
            return JsonResponse({
                'success': False,
                'error': _('There are still pending post-update steps.'),
                'pending_steps': [p['id'] for p in pending],
            }, status=400)
        return _redirect_to_post_update()

    with db_transaction.atomic():
        FamilyConfiguration.objects.filter(card_cycle_migrated=False).update(
            card_cycle_migrated=True
        )
        SystemVersion.set_version(VERSION)

    for key in IDENTIFICATION_SESSION_KEYS + (
        'post_update_results',
        'post_update_phase_ok',
        'post_update_card_cycle_notice',
    ):
        request.session.pop(key, None)

    if _is_ajax_request(request):
        return JsonResponse({'success': True, 'redirect_url': reverse('dashboard')})
    return redirect('dashboard')
