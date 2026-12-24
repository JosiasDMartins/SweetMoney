"""Shared cache-backed rate limiting and safe client IP helpers."""

import time
from django.conf import settings
from django.core.cache import cache


def get_client_ip(request):
    """Return the client IP address without blindly trusting spoofed headers."""
    remote_addr = (request.META.get('REMOTE_ADDR') or '0.0.0.0').strip()
    if getattr(settings, 'TRUST_PROXY_HEADERS', False):
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
        if x_forwarded_for:
            parts = [part.strip() for part in x_forwarded_for.split(',') if part.strip()]
            if parts:
                return parts[-1]
        x_real_ip = (request.META.get('HTTP_X_REAL_IP') or '').strip()
        if x_real_ip:
            return x_real_ip
    return remote_addr


def _rate_limit_key(scope, key):
    return f"sm:rl:{scope}:{key}"


def is_rate_limited(scope, key, max_attempts=5, window_seconds=900):
    """Check whether (scope, key) has reached max_attempts within window_seconds."""
    cache_key = _rate_limit_key(scope, key)
    data = cache.get(cache_key)
    if not data:
        return False, 0

    now = time.time()
    elapsed = now - data.get('first_attempt', now)
    if elapsed >= window_seconds:
        cache.delete(cache_key)
        return False, 0

    count = int(data.get('count', 0))
    if count >= max_attempts:
        retry_after = max(1, int(window_seconds - elapsed))
        return True, retry_after

    return False, 0


def record_failed_attempt(scope, key, window_seconds=900):
    """Increment the failed attempt counter for (scope, key) and return the new count."""
    cache_key = _rate_limit_key(scope, key)
    now = time.time()
    data = cache.get(cache_key)

    if not data or (now - data.get('first_attempt', now)) >= window_seconds:
        new_data = {'count': 1, 'first_attempt': now}
        cache.set(cache_key, new_data, window_seconds)
        return 1

    count = int(data.get('count', 0)) + 1
    remaining_ttl = max(1, int(window_seconds - (now - data['first_attempt'])))
    cache.set(cache_key, {'count': count, 'first_attempt': data['first_attempt']}, remaining_ttl)
    return count


def clear_rate_limit(scope, key):
    """Clear the rate limit entry for (scope, key)."""
    cache.delete(_rate_limit_key(scope, key))


def consume_rate_limit(scope, key, max_attempts=10, window_seconds=900):
    """Atomically check and consume one request quota slot.

    Returns (allowed: bool, retry_after: int).
    """
    limited, retry_after = is_rate_limited(scope, key, max_attempts=max_attempts, window_seconds=window_seconds)
    if limited:
        return False, retry_after
    record_failed_attempt(scope, key, window_seconds=window_seconds)
    return True, 0
