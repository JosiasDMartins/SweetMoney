"""
Per-family version epoch cache for expensive dashboard metrics (Item 5).

Stores a single monotonically increasing integer per family (`sm:family_ver:<id>`).
Derived cache keys embed that version so every write path invalidates derived
keys in O(1) via atomic INCR on `transaction.on_commit()` — zero key scanning,
zero stale totals after mutations.
"""
import logging
import sys

from django.conf import settings
from django.core.cache import cache
from django.db import transaction as db_transaction
from django.db.models.signals import post_delete, post_save

logger = logging.getLogger(__name__)

METRICS_CACHE_TTL = 300  # 5 minutes safety TTL
_VER_TTL = 86400 * 7  # 7 days
_signals_registered = False


def is_metrics_cache_enabled():
    """Disable metrics cache under `manage.py test` so rolled-back tests stay isolated."""
    return not getattr(settings, 'DISABLE_METRICS_CACHE', 'test' in sys.argv)


def _version_key(family_id):
    return f'sm:family_ver:{family_id}'


def get_family_cache_version(family_id):
    key = _version_key(family_id)
    try:
        ver = cache.get(key)
        if ver is None:
            ver = 1
            cache.set(key, ver, _VER_TTL)
        return ver
    except Exception:
        logger.debug("metrics_cache: failed reading version for family %s", family_id)
        return None


def bump_family_version(family_id):
    """Atomically increment the family's cache version epoch."""
    if not family_id:
        return
    key = _version_key(family_id)
    try:
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 2, _VER_TTL)
    except Exception:
        logger.debug("metrics_cache: failed bumping version for family %s", family_id)


def bump_all_family_versions():
    """Bump version epoch for every family (used after backup restores)."""
    try:
        from finances.models import Family
        for family_id in Family.objects.values_list('id', flat=True):
            bump_family_version(family_id)
    except Exception:
        logger.debug("metrics_cache: failed bumping all family versions")


def _schedule_bump(family_id):
    if not family_id:
        return
    try:
        db_transaction.on_commit(lambda fid=family_id: bump_family_version(fid))
    except Exception:
        bump_family_version(family_id)


def _extract_family_id(sender, instance):
    family_id = getattr(instance, 'family_id', None)
    if family_id:
        return family_id
    # Transaction links to Family via flow_group
    fg = getattr(instance, 'flow_group', None)
    if fg is not None:
        return getattr(fg, 'family_id', None)
    return None


def _on_financial_model_change(sender, instance, **kwargs):
    if not is_metrics_cache_enabled():
        return
    family_id = _extract_family_id(sender, instance)
    if family_id:
        _schedule_bump(family_id)


def register_metrics_cache_signals():
    """Connect post_save/post_delete receivers idempotently."""
    global _signals_registered
    if _signals_registered:
        return
    _signals_registered = True

    from finances.models import (
        CreditCardBillPayment,
        FamilyCurrency,
        FlowGroup,
        Period,
        Transaction,
    )

    models_to_watch = (
        Transaction,
        FlowGroup,
        CreditCardBillPayment,
        Period,
        FamilyCurrency,
    )
    for model in models_to_watch:
        uid_base = f'sm_metrics_cache_{model.__name__}'
        post_save.connect(_on_financial_model_change, sender=model, dispatch_uid=f'{uid_base}_save')
        post_delete.connect(_on_financial_model_change, sender=model, dispatch_uid=f'{uid_base}_delete')
