import io
import json
from django.shortcuts import render, redirect
from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.contrib.auth import get_user_model, authenticate, logout as auth_logout, login
from django.contrib import messages
from django.utils import timezone
from django.utils.translation import gettext as _
from django.db import transaction as db_transaction
from django.db.utils import OperationalError
from django.core.management import call_command
from django.contrib.auth import update_session_auth_hash, views as auth_views
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

# Importações relativas do app (.. sobe um nível, de /views/ para /finances/)
from ..models import Family, FamilyMember, FamilyConfiguration, SystemVersion
from ..forms import InitialSetupForm
from ..utils import get_current_period_dates
from ..utils_user import (
    build_admin_username,
    email_taken_by_non_admin,
    username_taken_in_family,
)

# Importações de utils locais (mesmo pacote /views/)
from .views_utils import (
    get_family_context,
    get_base_template_context,
)
from ..utils.rate_limit import (
    clear_rate_limit,
    consume_rate_limit,
    get_client_ip,
    is_rate_limited,
    record_failed_attempt,
)

from ..context_processors import VERSION


class RateLimitedLoginView(auth_views.LoginView):
    """Login view enforcing cache-backed per-account and per-IP rate limits."""

    def _rate_limit_keys(self, request):
        ip = get_client_ip(request)
        email = (request.POST.get('username') or '').strip().lower()
        return ip, f"{ip}:{email}"

    def post(self, request, *args, **kwargs):
        ip_key, acct_key = self._rate_limit_keys(request)
        acct_limited, _acct_retry = is_rate_limited('login_acct', acct_key, max_attempts=5, window_seconds=900)
        ip_limited, _ip_retry = is_rate_limited('login_ip', ip_key, max_attempts=20, window_seconds=900)
        if acct_limited or ip_limited:
            form = self.get_form()
            form.add_error(None, _('Too many failed login attempts. Please try again later.'))
            return self.render_to_response(self.get_context_data(form=form), status=429)
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        ip_key, acct_key = self._rate_limit_keys(self.request)
        record_failed_attempt('login_acct', acct_key, window_seconds=900)
        record_failed_attempt('login_ip', ip_key, window_seconds=900)
        return super().form_invalid(form)

    def form_valid(self, form):
        _ip_key, acct_key = self._rate_limit_keys(self.request)
        clear_rate_limit('login_acct', acct_key)
        return super().form_valid(form)


def initial_setup_view(request):
    """Initial setup view for the first installation."""
    
    # === PASSO 1: Garantir que o banco de dados e as tabelas existam ===
    try:
        UserModel = get_user_model()
        users_exist = UserModel.objects.exists()
        
        if users_exist:
            if request.user.is_authenticated:
                return redirect('dashboard')
            return redirect('login')
            
    except OperationalError as e:
        # If the error is about a missing table, it's safe to assume migrations are needed.
        if 'no such table' in str(e).lower() and request.method != 'POST':
            context = {
                'needs_migration': True,
                'error_message': _('Database setup required. Running migrations...')
            }
            try:
                out = io.StringIO()
                call_command('migrate', '--noinput', stdout=out, stderr=out)
                migration_output = out.getvalue()
                context['migration_success'] = True
                context['migration_output'] = migration_output
            except Exception as migration_error:
                context['migration_error'] = str(migration_error)
            
            return render(request, 'finances/setup.html', {'form': InitialSetupForm(), **context})
        
        # For other OperationalErrors (like 'database is locked'), just show an error.
        messages.error(request, _("Database error: %(error)s") % {'error': str(e)})
        context = {
            'form': InitialSetupForm(),
            'database_error': str(e)
        }
        return render(request, 'finances/setup.html', context)
    
    except Exception as e:
        messages.error(request, _("Database error: %(error)s") % {'error': str(e)})
        context = {
            'form': InitialSetupForm(),
            'database_error': str(e)
        }
        return render(request, 'finances/setup.html', context)
    
    # === PASSO 2: Lidar com o envio do formulário ===
    if request.method == 'POST':
        form = InitialSetupForm(request.POST)
        
        if form.is_valid():
            try:
                with db_transaction.atomic():
                    UserModel = get_user_model()

                    family = Family.objects.create(
                        name=form.cleaned_data['family_name']
                    )

                    # Technical admin account: auto-generated username
                    # (admin_<family_slug>_01), no email, cannot log in.
                    admin_user = UserModel.objects.create_user(
                        username=build_admin_username(family.name),
                        password=form.cleaned_data['password'],
                        last_seen_whats_new_version=VERSION,
                    )
                    FamilyMember.objects.create(
                        user=admin_user,
                        family=family,
                        role='ADMIN'
                    )

                    # First PARENT account: the one the user logs in with
                    # (strictly by email).
                    parent_user = UserModel.objects.create_user(
                        username=form.cleaned_data['username'],
                        email=form.cleaned_data['email'],
                        password=form.cleaned_data['password'],
                        last_seen_whats_new_version=VERSION,
                    )
                    FamilyMember.objects.create(
                        user=parent_user,
                        family=family,
                        role='PARENT'
                    )
                    
                    base_date = form.cleaned_data.get('base_date') or timezone.localdate()
                    base_currency = form.cleaned_data.get('base_currency', 'BRL')
                    
                    FamilyConfiguration.objects.create(
                        family=family,
                        starting_day=form.cleaned_data['starting_day'],
                        period_type=form.cleaned_data['period_type'],
                        base_date=base_date,
                        base_currency=base_currency,
                        card_cycle_migrated=True,
                    )
                    
                    SystemVersion.set_version(VERSION)
                    
                    login(request, parent_user)
                    
                    messages.success(
                        request,
                        _("Welcome to SweetMoney! Your family '%(family_name)s' has been created successfully.") % {'family_name': family.name}
                    )
                    return redirect('dashboard')

            except Exception as e:
                messages.error(
                    request,
                    _("An error occurred during setup: %(error)s. Please try again.") % {'error': str(e)}
                )
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f"{field}: {error}")
    else:
        initial_data = {
            'base_date': timezone.localdate(),
            'starting_day': 5,
            'period_type': 'M',
            'base_currency': 'BRL'
        }
        form = InitialSetupForm(initial=initial_data)
    
    return render(request, 'finances/setup.html', {'form': form, 'version': VERSION})


@require_POST
@login_required
def elevate_to_admin_view(request):
    """
    Elevate the current PARENT user to ADMIN by verifying the admin password
    and logging in as the family's admin user.
    """
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'success': False, 'error': _('Invalid request.')}, status=400)

    password = data.get('password', '')
    if not password:
        return JsonResponse({'success': False, 'error': _('Password is required.')}, status=400)

    family, current_member, _members = get_family_context(request.user, request=request)
    if not family:
        return JsonResponse({'success': False, 'error': _('Family not found.')}, status=400)

    if current_member.role != 'PARENT':
        return JsonResponse({'success': False, 'error': _('Only Parent users can elevate to Admin.')}, status=403)

    # Find the admin FamilyMember for this family
    admin_member = FamilyMember.objects.filter(
        family=family,
        role='ADMIN'
    ).select_related('user').first()

    if not admin_member:
        return JsonResponse({'success': False, 'error': _('No Admin user found for this family.')}, status=400)

    rl_key = f"{request.user.id}:{get_client_ip(request)}"
    admin_user = admin_member.user
    admin_rl_key = str(admin_user.id)
    limited, _retry_after = is_rate_limited('elevate_admin', rl_key, max_attempts=5, window_seconds=900)
    admin_limited, _admin_retry = is_rate_limited('admin_pw_check', admin_rl_key, max_attempts=10, window_seconds=900)
    if limited or admin_limited:
        return JsonResponse({'success': False, 'error': _('Too many failed attempts. Please try again later.')}, status=429)

    # Verify the admin password using the standard ModelBackend (bypasses NonAdminModelBackend)
    if not admin_user.check_password(password):
        record_failed_attempt('elevate_admin', rl_key, window_seconds=900)
        record_failed_attempt('admin_pw_check', admin_rl_key, window_seconds=900)
        return JsonResponse({'success': False, 'error': _('Incorrect admin password.')}, status=400)

    clear_rate_limit('elevate_admin', rl_key)
    clear_rate_limit('admin_pw_check', admin_rl_key)

    # Log out the current user and log in as admin. login() selects the
    # single configured backend (NonAdminModelBackend); its get_user()
    # accepts ADMIN users so the admin session stays valid on subsequent
    # requests, while authenticate() keeps blocking direct admin login.
    auth_logout(request)
    login(request, admin_user)

    return JsonResponse({
        'success': True,
        'message': _('Admin mode activated successfully.'),
        'redirect_url': '/'
    })


@require_POST
def logout_view(request):
    """Faz logout do usuário."""
    auth_logout(request)
    return redirect('logout_success')


def logout_success_view(request):
    """Página de sucesso após o logout."""
    return render(request, 'finances/logged_out.html')


@login_required
def user_profile_view(request):
    """View and edit the user's profile (name, email, password)."""
    family, current_member, _unused = get_family_context(request.user, request=request)
    if not family:
        return redirect('dashboard')

    query_period = request.GET.get('period')
    start_date, end_date, _unused_period = get_current_period_dates(family, query_period)
    
    if request.method == 'POST':
        action = request.POST.get('action')

        # Block all profile editing in demo mode (except language change)
        from django.conf import settings
        if getattr(settings, 'DEMO_MODE', False) and action != 'change_language':
            messages.error(request, _('Profile editing is disabled in demo mode.'))
            redirect_url = f"?period={query_period}" if query_period else ""
            return redirect(f"/profile/{redirect_url}")

        if action == 'update_profile':
            from django.contrib.auth.validators import UnicodeUsernameValidator
            from django.core.validators import validate_email
            username = request.POST.get('username', '').strip()
            email = request.POST.get('email', '').strip()

            username_valid = True
            email_valid = True
            try:
                UnicodeUsernameValidator()(username)
            except ValidationError:
                username_valid = False
            try:
                validate_email(email)
            except ValidationError:
                email_valid = False

            if current_member.role == 'ADMIN':
                # Admin usernames are technical (auto-generated) and admins
                # carry no login email; only password/notifications apply.
                messages.info(request, _('Admin accounts have no editable username or email.'))
            elif not username:
                messages.error(request, _('Username cannot be empty.'))
            elif username.lower() == 'admin' or username.lower().startswith('admin_') or not username_valid:
                messages.error(request, _('Invalid or reserved username.'))
            elif username_taken_in_family(family, username, exclude_user_id=request.user.id):
                messages.error(request, _('This username is already taken in your family.'))
            elif not email or not email_valid:
                messages.error(request, _('Please enter a valid email address.'))
            elif email_taken_by_non_admin(email, exclude_user_id=request.user.id):
                messages.error(request, _('This email is already in use by another account.'))
            else:
                request.user.username = username
                request.user.email = email
                request.user.save()
                messages.success(request, _('Profile updated successfully.'))

        elif action == 'change_password':
            allowed_pw, _pw_retry = consume_rate_limit(
                'pw_change', str(request.user.id), max_attempts=10, window_seconds=900
            )
            if not allowed_pw:
                messages.error(request, _('Too many password change attempts. Please try again later.'))
                redirect_url = f"?period={query_period}" if query_period else ""
                return redirect(f"/profile/{redirect_url}")

            current_password = request.POST.get('current_password') or ''
            new_password = request.POST.get('new_password') or ''
            confirm_password = request.POST.get('confirm_password') or ''

            if not request.user.check_password(current_password):
                messages.error(request, _('Current password is incorrect.'))
            elif new_password != confirm_password:
                messages.error(request, _('New passwords do not match.'))
            else:
                try:
                    validate_password(new_password, user=request.user)
                except ValidationError as exc:
                    for err in exc.messages:
                        messages.error(request, err)
                else:
                    request.user.set_password(new_password)
                    request.user.save()
                    update_session_auth_hash(request, request.user)
                    messages.success(request, _('Password changed successfully.'))

        elif action == 'update_email_notifications':
            email_notifications_enabled = request.POST.get('email_notifications_enabled') == 'on'
            request.user.email_notifications_enabled = email_notifications_enabled

            if email_notifications_enabled:
                request.user.email_notify_overdue = request.POST.get('email_notify_overdue') == 'on'
                request.user.email_notify_overbudget = request.POST.get('email_notify_overbudget') == 'on'
                request.user.email_notify_new_transaction = request.POST.get('email_notify_new_transaction') == 'on'

                # Save days_before setting to FamilyMember (not User)
                days_before_str = request.POST.get('email_notify_overdue_days_before', '0').strip()
                try:
                    days_before = int(days_before_str)
                    if days_before < 0:
                        days_before = 0
                    elif days_before > 30:
                        days_before = 30
                    current_member.email_notify_overdue_days_before = days_before
                    current_member.save()
                except (ValueError, TypeError):
                    messages.error(request, _('Invalid value for days before. Must be a number between 0 and 30.'))
            else:
                request.user.email_notify_overdue = False
                request.user.email_notify_overbudget = False
                request.user.email_notify_new_transaction = False

            request.user.save()
            messages.success(request, _('Notification preferences updated successfully.'))

        elif action == 'change_language':
            language = request.POST.get('language', '').strip()
            valid_languages = ['en', 'pt-br']

            if language in valid_languages:
                request.user.language = language
                request.user.save()
                messages.success(request, _('Language preference updated successfully.'))
            else:
                messages.error(request, _('Invalid language selection.'))

        elif action == 'update_timezone':
            import zoneinfo
            user_tz = request.POST.get('timezone', '').strip()

            if user_tz and user_tz in zoneinfo.available_timezones():
                request.user.timezone = user_tz
                request.user.save()
                messages.success(request, _('Timezone preference updated successfully.'))
            else:
                messages.error(request, _('Invalid timezone selection.'))
        redirect_url = f"?period={query_period}" if query_period else ""
        return redirect(f"/profile/{redirect_url}")
    
    context = {
        'start_date': start_date,
        'end_date': end_date,
        'current_member': current_member,
        'is_parent': current_member.role == 'PARENT',
    }
    context.update(get_base_template_context(family, query_period, start_date))
    return render(request, 'finances/profile.html', context)