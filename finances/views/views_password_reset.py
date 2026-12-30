# finances/views/views_password_reset.py

import hmac
import logging
import secrets
import string
from datetime import timedelta
from django.shortcuts import render, redirect
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_protect
from finances.models import FamilyMember, PasswordResetCode
from finances.utils.rate_limit import (
    clear_rate_limit,
    consume_rate_limit,
    get_client_ip,
    is_rate_limited,
    record_failed_attempt,
)

logger = logging.getLogger(__name__)
User = get_user_model()

MAX_RESET_VERIFY_ATTEMPTS = 5
_RESET_SESSION_KEYS = (
    'password_reset_user_id',
    'password_reset_code_id',
    'password_reset_verified',
    'password_reset_verified_code_id',
    'password_reset_pending',
)


def is_email_configured():
    """
    Check if email is properly configured.
    Returns True if EMAIL_HOST is set and not None.
    """
    return (
        hasattr(settings, 'EMAIL_HOST') and
        settings.EMAIL_HOST is not None and
        settings.EMAIL_HOST != ''
    )


def generate_reset_code(length=6):
    """Generate a cryptographically random numeric code for password reset."""
    return ''.join(secrets.choice(string.digits) for _ in range(length))


def _demo_mode_blocked(request):
    """Return a redirect response if password reset is disabled in demo mode."""
    if getattr(settings, 'DEMO_MODE', False):
        messages.error(request, _('Password reset is disabled in demo mode.'))
        return redirect('login')
    return None


def _clear_reset_session(request):
    """Remove all password-reset state keys from the session."""
    for key in _RESET_SESSION_KEYS:
        request.session.pop(key, None)


def _generic_request_sent_message(request):
    messages.info(
        request,
        _('If an account with that email or username exists, a verification code has been sent.')
    )


@csrf_protect
@require_http_methods(["GET", "POST"])
def password_reset_request(request):
    """
    Step 1: User enters their username or email to request password reset.
    """
    blocked = _demo_mode_blocked(request)
    if blocked:
        return blocked

    if not is_email_configured():
        messages.error(request, _('Password reset is not available. Email system is not configured.'))
        return redirect('login')

    if request.method == 'POST':
        allowed, _retry_after = consume_rate_limit(
            'pw_reset_req', get_client_ip(request), max_attempts=10, window_seconds=900
        )
        if not allowed:
            messages.error(request, _('Too many password reset requests. Please try again later.'))
            return render(request, 'finances/password_reset_request.html', status=429)

        username_or_email = request.POST.get('username_or_email', '').strip()
        if not username_or_email:
            messages.error(request, _('Please enter your username or email.'))
            return render(request, 'finances/password_reset_request.html')

        _clear_reset_session(request)

        # Look up strictly by email (usernames are not unique across families)
        user = User.objects.filter(email__iexact=username_or_email).first()
        is_admin = bool(
            user and FamilyMember.objects.filter(user=user, role='ADMIN').exists()
        )

        # Do not disclose whether the account exists, has an email, or is an admin
        if not user or not user.email or is_admin:
            request.session['password_reset_pending'] = True
            _generic_request_sent_message(request)
            return redirect('password_reset_verify')

        code_length = max(6, int(getattr(settings, 'PASSWORD_RESET_CODE_LENGTH', 6)))
        code = generate_reset_code(code_length)
        timeout = getattr(settings, 'PASSWORD_RESET_TIMEOUT', 3600)
        expires_at = timezone.now() + timedelta(seconds=timeout)

        # Invalidate any previous unused codes for this user
        PasswordResetCode.objects.filter(user=user, is_used=False).update(is_used=True)

        reset_code = PasswordResetCode.objects.create(
            user=user,
            code=code,
            expires_at=expires_at,
            ip_address=get_client_ip(request)
        )

        try:
            subject = 'SweetMoney - Password Reset Verification Code'
            message = f'''Hello {user.username},

You have requested to reset your password for your SweetMoney account.

Your verification code is: {code}

This code will expire in {timeout // 60} minutes.

If you did not request this password reset, please ignore this email.

Best regards,
SweetMoney Team
'''
            from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@sweetmoney.local')
            send_mail(
                subject,
                message,
                from_email,
                [user.email],
                fail_silently=False,
            )

            request.session['password_reset_user_id'] = user.id
            request.session['password_reset_code_id'] = reset_code.id
            request.session['password_reset_pending'] = True

            _generic_request_sent_message(request)
            return redirect('password_reset_verify')

        except Exception as e:
            logger.exception("[PASSWORD_RESET] Failed to send reset email: %s", e)
            reset_code.delete()
            if settings.DEBUG:
                messages.error(request, _('Failed to send email. Please try again later or contact an administrator. Error: %(error)s') % {'error': str(e)})
                return render(request, 'finances/password_reset_request.html')
            # Avoid exposing SMTP failure as an account existence oracle in production
            request.session['password_reset_pending'] = True
            _generic_request_sent_message(request)
            return redirect('password_reset_verify')

    return render(request, 'finances/password_reset_request.html')


@csrf_protect
@require_http_methods(["GET", "POST"])
def password_reset_verify(request):
    """
    Step 2: User enters the verification code sent to their email.
    """
    blocked = _demo_mode_blocked(request)
    if blocked:
        return blocked

    if not is_email_configured():
        messages.error(request, _('Password reset is not available.'))
        return redirect('login')

    user_id = request.session.get('password_reset_user_id')
    code_id = request.session.get('password_reset_code_id')
    is_pending = bool(request.session.get('password_reset_pending'))

    if not is_pending and (not user_id or not code_id):
        messages.error(request, _('No password reset request found. Please start the process again.'))
        return redirect('password_reset_request')

    user = None
    reset_code = None
    if user_id and code_id:
        user = User.objects.filter(id=user_id).first()
        if user:
            reset_code = PasswordResetCode.objects.filter(id=code_id, user=user, is_used=False).first()

    if request.method == 'POST':
        client_ip = get_client_ip(request)
        limited, _retry_after = is_rate_limited(
            'pw_reset_verify', client_ip, max_attempts=15, window_seconds=900
        )
        if limited:
            messages.error(request, _('Too many invalid attempts. Please try again later.'))
            return render(request, 'finances/password_reset_verify.html', status=429)

        entered_code = request.POST.get('code', '').strip()
        if not entered_code:
            messages.error(request, _('Please enter the verification code.'))
            return render(request, 'finances/password_reset_verify.html')

        if not user or not reset_code:
            record_failed_attempt('pw_reset_verify', client_ip, window_seconds=900)
            messages.error(request, _('Invalid verification code. Please try again.'))
            return render(request, 'finances/password_reset_verify.html')

        if not reset_code.is_valid():
            _clear_reset_session(request)
            messages.error(request, _('This verification code has expired or been used. Please request a new one.'))
            return redirect('password_reset_request')

        if not hmac.compare_digest(entered_code, reset_code.code):
            record_failed_attempt('pw_reset_verify', client_ip, window_seconds=900)
            code_attempts = record_failed_attempt('pw_reset_code', str(reset_code.id), window_seconds=900)
            user_attempts = record_failed_attempt('pw_reset_user', str(user.id), window_seconds=900)
            if code_attempts >= MAX_RESET_VERIFY_ATTEMPTS or user_attempts >= MAX_RESET_VERIFY_ATTEMPTS:
                reset_code.is_used = True
                reset_code.save(update_fields=['is_used'])
                _clear_reset_session(request)
                messages.error(request, _('Too many invalid attempts. Please request a new verification code.'))
                return redirect('password_reset_request')
            messages.error(request, _('Invalid verification code. Please try again.'))
            return render(request, 'finances/password_reset_verify.html')

        clear_rate_limit('pw_reset_code', str(reset_code.id))
        clear_rate_limit('pw_reset_user', str(user.id))
        request.session['password_reset_verified'] = True
        request.session['password_reset_verified_code_id'] = reset_code.id
        messages.success(request, _('Code verified! You can now set your new password.'))
        return redirect('password_reset_confirm')

    remaining_minutes = 60
    # Uniform masked email to prevent account/domain enumeration oracle
    masked_email = '***@***'
    if reset_code and user and user.email and '@' in user.email:
        remaining_seconds = max(0, int((reset_code.expires_at - timezone.now()).total_seconds()))
        remaining_minutes = remaining_seconds // 60

    context = {
        'remaining_minutes': remaining_minutes,
        'user_email': masked_email,
    }
    return render(request, 'finances/password_reset_verify.html', context)


@csrf_protect
@require_http_methods(["GET", "POST"])
def password_reset_confirm(request):
    """
    Step 3: User sets their new password after verification.
    """
    blocked = _demo_mode_blocked(request)
    if blocked:
        return blocked

    if not is_email_configured():
        messages.error(request, _('Password reset is not available.'))
        return redirect('login')

    user_id = request.session.get('password_reset_user_id')
    code_id = request.session.get('password_reset_code_id')
    is_verified = request.session.get('password_reset_verified') is True
    verified_code_id = request.session.get('password_reset_verified_code_id')

    if not user_id or not code_id or not is_verified or verified_code_id != code_id:
        _clear_reset_session(request)
        messages.error(request, _('Please verify your reset code first.'))
        return redirect('password_reset_request')

    user = User.objects.filter(id=user_id).first()
    reset_code = PasswordResetCode.objects.filter(id=code_id, user_id=user_id, is_used=False).first()
    if not user or not reset_code:
        _clear_reset_session(request)
        messages.error(request, _('Invalid reset request. Please start again.'))
        return redirect('password_reset_request')

    if not reset_code.is_valid():
        _clear_reset_session(request)
        messages.error(request, _('Your verification code has expired. Please request a new one.'))
        return redirect('password_reset_request')

    if request.method == 'POST':
        new_password = request.POST.get('new_password', '')
        confirm_password = request.POST.get('confirm_password', '')

        if not new_password or not confirm_password:
            messages.error(request, _('Please fill in both password fields.'))
            return render(request, 'finances/password_reset_confirm.html', {'username': user.username})

        if new_password != confirm_password:
            messages.error(request, _('Passwords do not match.'))
            return render(request, 'finances/password_reset_confirm.html', {'username': user.username})

        try:
            validate_password(new_password, user=user)
        except ValidationError as exc:
            for err in exc.messages:
                messages.error(request, err)
            return render(request, 'finances/password_reset_confirm.html', {'username': user.username})

        user.set_password(new_password)
        user.save()

        reset_code.mark_as_used(get_client_ip(request))
        _clear_reset_session(request)

        messages.success(request, _('Your password has been successfully reset! You can now log in with your new password.'))
        return redirect('login')

    return render(request, 'finances/password_reset_confirm.html', {'username': user.username})


@require_http_methods(["POST"])
def password_reset_resend_code(request):
    """
    Resend verification code to user's email.
    """
    blocked = _demo_mode_blocked(request)
    if blocked:
        return blocked

    if not is_email_configured():
        messages.error(request, _('Password reset is not available.'))
        return redirect('login')

    allowed, _retry_after = consume_rate_limit(
        'pw_reset_resend', get_client_ip(request), max_attempts=5, window_seconds=900
    )
    if not allowed:
        messages.error(request, _('Too many resend requests. Please try again later.'))
        return redirect('password_reset_verify')

    user_id = request.session.get('password_reset_user_id')
    if not user_id:
        if request.session.get('password_reset_pending'):
            _generic_request_sent_message(request)
            return redirect('password_reset_verify')
        messages.error(request, _('No password reset request found.'))
        return redirect('password_reset_request')

    user = User.objects.filter(id=user_id).first()
    if not user or not user.email or FamilyMember.objects.filter(user=user, role='ADMIN').exists():
        _clear_reset_session(request)
        messages.error(request, _('Invalid reset request. Please start again.'))
        return redirect('password_reset_request')

    user_allowed, _user_retry = consume_rate_limit(
        'pw_reset_resend_user', str(user.id), max_attempts=3, window_seconds=900
    )
    if not user_allowed:
        messages.error(request, _('Too many resend requests. Please try again later.'))
        return redirect('password_reset_verify')

    code_length = max(6, int(getattr(settings, 'PASSWORD_RESET_CODE_LENGTH', 6)))
    code = generate_reset_code(code_length)
    timeout = getattr(settings, 'PASSWORD_RESET_TIMEOUT', 3600)
    expires_at = timezone.now() + timedelta(seconds=timeout)

    PasswordResetCode.objects.filter(user=user, is_used=False).update(is_used=True)

    reset_code = PasswordResetCode.objects.create(
        user=user,
        code=code,
        expires_at=expires_at,
        ip_address=get_client_ip(request)
    )

    try:
        subject = 'SweetMoney - Password Reset Verification Code (Resent)'
        message = f'''Hello {user.username},

Here is your new verification code for password reset:

{code}

This code will expire in {timeout // 60} minutes.

If you did not request this, please ignore this email.

Best regards,
SweetMoney Team
'''
        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@sweetmoney.local')
        send_mail(
            subject,
            message,
            from_email,
            [user.email],
            fail_silently=False,
        )

        request.session['password_reset_code_id'] = reset_code.id
        request.session['password_reset_verified'] = False
        request.session.pop('password_reset_verified_code_id', None)

        messages.success(request, _('A new verification code has been sent to your email.'))
        return redirect('password_reset_verify')

    except Exception as e:
        logger.exception("[PASSWORD_RESET] Failed to resend reset email: %s", e)
        reset_code.delete()
        if settings.DEBUG:
            messages.error(request, _('Failed to send email. Please try again later. Error: %(error)s') % {'error': str(e)})
        else:
            messages.error(request, _('Failed to send email. Please try again later.'))
        return redirect('password_reset_verify')
