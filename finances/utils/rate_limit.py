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


def _incr_counter(cache_key, window_seconds):
    """Atomically initialize or increment an integer rate-limit counter."""
    # cache.add is atomic across Redis and LocMemCache backends
    if cache.add(cache_key, 1, timeout=window_seconds):
        return 1
    try:
        return int(cache.incr(cache_key))
    except ValueError:
        # Key expired between add() and incr()
        if cache.add(cache_key, 1, timeout=window_seconds):
            return 1
        try:
            return int(cache.incr(cache_key))
        except ValueError:
            cache.set(cache_key, 1, timeout=window_seconds)
            return 1


def is_rate_limited(scope, key, max_attempts=5, window_seconds=900):
    """Check whether (scope, key) has reached max_attempts within window_seconds."""
    cache_key = _rate_limit_key(scope, key)
    data = cache.get(cache_key)
    if data is None:
        return False, 0

    if isinstance(data, dict):
        count = int(data.get('count', 0))
    else:
        count = int(data)

    if count >= max_attempts:
        return True, window_seconds

    return False, 0


def record_failed_attempt(scope, key, window_seconds=900):
    """Atomically increment the failed attempt counter for (scope, key) and return the new count."""
    return _incr_counter(_rate_limit_key(scope, key), window_seconds)


def clear_rate_limit(scope, key):
    """Clear the rate limit entry for (scope, key)."""
    cache.delete(_rate_limit_key(scope, key))


def consume_rate_limit(scope, key, max_attempts=10, window_seconds=900):
    """Atomically check and consume one request quota slot.

    Returns (allowed: bool, retry_after: int).
    """
    count = _incr_counter(_rate_limit_key(scope, key), window_seconds)
    if count > max_attempts:
        return False, window_seconds
    return True, 0
