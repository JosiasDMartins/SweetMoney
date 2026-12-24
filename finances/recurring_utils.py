# finances/recurring_utils.py
"""
Utilities for handling recurring FlowGroups and fixed transactions.
When a new period is created, this module replicates recurring data.
"""

from datetime import date
import sys
import time
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from .models import FlowGroup, Transaction
from .utils.flowgroup_utils import find_card_in_period

import logging

logger = logging.getLogger(__name__)

# Short-TTL shared cache (Redis when available) for periods already verified to have all recurring data.
_RECURRING_CACHE_TTL = 60
_RECURRING_VER_TTL = 86400 * 7


def _recurring_cache_enabled():
    return not getattr(settings, 'DISABLE_RECURRING_CACHE', 'test' in sys.argv)


def _recurring_ver_key(family_id):
    return f'sm:recurring_ver:{family_id}'


def _get_recurring_version(family_id):
    key = _recurring_ver_key(family_id)
    try:
        ver = cache.get(key)
        if ver is None:
            ver = 1
            cache.set(key, ver, _RECURRING_VER_TTL)
        return ver
    except Exception:
        return None


def _recurring_period_key(family_id, ver, period_start_date):
    return f'sm:recurring:{family_id}:v{ver}:{period_start_date.isoformat()}'


def invalidate_recurring_cache(family_id=None):
    """Invalidate cached recurring-check entries across all workers."""
    if family_id is None:
        try:
            from .models import Family
            for fid in Family.objects.values_list('id', flat=True):
                invalidate_recurring_cache(fid)
        except Exception:
            pass
        return
    key = _recurring_ver_key(family_id)
    try:
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 2, _RECURRING_VER_TTL)
    except Exception:
        logger.debug("recurring_utils: failed bumping version for family %s", family_id)


def credit_interest_for_previous_period(family, new_period_start_date):
    """Credit investment interest for the period closing at this rollover
    (v1.8.0). Idempotent per period (see investment_utils); failures must
    never block the rollover itself."""
    from .models import Period
    from .utils.investment_utils import calculate_interest_on_period_close
    previous = Period.objects.filter(
        family=family, start_date__lt=new_period_start_date
    ).order_by('-start_date').first()
    if previous:
        try:
            calculate_interest_on_period_close(family, previous)
        except Exception:
            logger.exception("Investment interest crediting failed at period rollover")


def _resolve_linked_card(family, source_group, new_period_start):
    """Re-point a copied group's linked_card to the card copy of the new period.

    Returns None when the source has no link or no card copy exists yet.
    """
    if not source_group.linked_card_id:
        return None
    return find_card_in_period(family, source_group, new_period_start)


def suppress_group_recreation(family, flow_group):
    """Neutralize the recurring-recreation chain for a group about to be
    deleted: unmark the group itself, unmark its fixed transactions and
    unmark the most recent same-(name, currency) recurring group in a
    previous period (with its fixed transactions). Callers still delete
    the group afterwards. Mirrors the semantics of delete_flow_group_view.
    """
    if flow_group.is_recurring:
        flow_group.is_recurring = False
        flow_group.save()

    Transaction.objects.filter(
        flow_group=flow_group,
        is_fixed=True
    ).update(is_fixed=False)

    previous_group = FlowGroup.objects.filter(
        family=family,
        name=flow_group.name,
        currency=flow_group.currency,
        period_start_date__lt=flow_group.period_start_date,
        is_recurring=True
    ).order_by('-period_start_date').first()

    if previous_group:
        previous_group.is_recurring = False
        previous_group.save()
        Transaction.objects.filter(
            flow_group=previous_group,
            is_fixed=True
        ).update(is_fixed=False)
    invalidate_recurring_cache(family.id)


def _get_previous_period_date(family, current_period_start):
    """
    Gets the start date of the immediate previous period from the database.

    This looks at actual FlowGroup records to find the most recent period
    that exists before the current period, regardless of configuration changes.

    Args:
        family: Family instance
        current_period_start: date object for current period start

    Returns:
        date object for the previous period start, or None if no previous period exists
    """
    # Find the most recent period start date that is before the current period
    # This looks at actual FlowGroup records, not calculated periods
    previous_period = FlowGroup.objects.filter(
        family=family,
        period_start_date__lt=current_period_start
    ).order_by('-period_start_date').values_list('period_start_date', flat=True).first()

    return previous_period

def _move_post_closing_transactions_between_periods(family, prev_period_date, new_period_date):
    """Move post-closing direct card items from ``prev_period_date`` to ``new_period_date``."""
    if not prev_period_date:
        return 0
    from .utils.credit_card_utils import (
        move_post_closing_card_transactions, resolve_card_copy, uses_cycle_model,
    )
    if not uses_cycle_model(family, prev_period_date):
        return 0
    moved = 0
    prev_cards = FlowGroup.objects.filter(
        family=family,
        period_start_date=prev_period_date,
        is_credit_card=True,
        linked_card__isnull=True,
        due_day__isnull=False,
    )
    for prev_card in prev_cards:
        next_card = resolve_card_copy(prev_card, new_period_date)
        if next_card is not None:
            moved += move_post_closing_card_transactions(prev_card, next_card=next_card)
    return moved


def ensure_recurring_data_for_period(family, period_start_date):
    """
    Ensures that recurring FlowGroups and fixed transactions exist for the given period.
    If they don't exist, creates them from the IMMEDIATE previous period only.

    This is called when accessing a period to make sure recurring data is up to date.
    Only creates data if it doesn't already exist (idempotent).

    IMPORTANT: Only checks the IMMEDIATE previous period for performance.
    Recurring status must be maintained across periods by unmarking when deletion occurs.

    Args:
        family: Family instance
        period_start_date: date object for the period to check

    Returns:
        dict with counts: {
            'groups_created': int,
            'transactions_created': int,
            'already_existed': bool
        }
    """

    cache_enabled = _recurring_cache_enabled()
    rec_key = None
    if cache_enabled:
        ver = _get_recurring_version(family.id)
        if ver is not None:
            rec_key = _recurring_period_key(family.id, ver, period_start_date)
            try:
                if cache.get(rec_key):
                    return {
                        'groups_created': 0,
                        'transactions_created': 0,
                        'already_existed': True
                    }
            except Exception:
                pass

    # Calculate the IMMEDIATE previous period date
    previous_period_date = _get_previous_period_date(family, period_start_date)

    if not previous_period_date:
        if rec_key:
            try:
                cache.set(rec_key, 1, _RECURRING_CACHE_TTL)
            except Exception:
                pass
        return {
            'groups_created': 0,
            'transactions_created': 0,
            'already_existed': True
        }

    # Check if there are any recurring groups from the IMMEDIATE previous period only
    previous_recurring_groups = list(
        FlowGroup.objects.filter(
            family=family,
            period_start_date=previous_period_date,
            is_recurring=True
        )
    )

    if not previous_recurring_groups:
        if rec_key:
            try:
                cache.set(rec_key, 1, _RECURRING_CACHE_TTL)
            except Exception:
                pass
        return {
            'groups_created': 0,
            'transactions_created': 0,
            'already_existed': True
        }

    # Check which recurring groups already exist in this period
    existing_group_names = set(
        FlowGroup.objects.filter(
            family=family,
            period_start_date=period_start_date
        ).values_list('name', 'currency')
    )

    # Only process groups from the immediate previous period
    # that don't already exist in the current period.
    # Cards (linked_card NULL) are copied first so linked groups can
    # re-point to the card copy of this period.
    groups_to_check = sorted(
        [group for group in previous_recurring_groups if (group.name, group.currency) not in existing_group_names],
        key=lambda g: g.linked_card_id is not None
    )

    if not groups_to_check:
        if rec_key:
            try:
                cache.set(rec_key, 1, _RECURRING_CACHE_TTL)
            except Exception:
                pass
        return {
            'groups_created': 0,
            'transactions_created': 0,
            'already_existed': True
        }

    # Create missing groups and their fixed transactions
    created_groups = 0
    total_transactions = 0

    for source_group in groups_to_check:
        # Get budget amount - handle MoneyField correctly
        from djmoney.money import Money
        budget_amount = source_group.budgeted_amount

        # Ensure we have a Money object with correct currency
        if hasattr(budget_amount, 'amount') and hasattr(budget_amount, 'currency'):
            # It's already a Money object
            budget_money = Money(budget_amount.amount, budget_amount.currency)
        else:
            # Fallback: get currency from family
            from .utils import get_period_currency
            currency = get_period_currency(family, period_start_date)
            budget_money = Money(budget_amount, currency)

        # Create new FlowGroup
        new_group = FlowGroup.objects.create(
            family=family,
            name=source_group.name,
            group_type=source_group.group_type,
            budgeted_amount=budget_money,
            period_start_date=period_start_date,
            is_shared=source_group.is_shared,
            is_kids_group=source_group.is_kids_group,
            is_investment=source_group.is_investment,
            is_credit_card=source_group.is_credit_card,
            due_day=source_group.due_day,
            linked_card=_resolve_linked_card(family, source_group, period_start_date),
            card_last4=source_group.card_last4,
            card_brand=source_group.card_brand,
            is_amazon=source_group.is_amazon,
            is_recurring=True,
            owner=source_group.owner,
            currency=source_group.currency,  # Keep the currency silo (v1.8.0)
            order=source_group.order
        )

        # Copy assigned members for kids groups
        if source_group.is_kids_group:
            new_group.assigned_kids.set(source_group.assigned_kids.all())

        # Copy assigned_members for shared groups (ManyToMany field)
        if source_group.is_shared:
            new_group.assigned_members.set(source_group.assigned_members.all())

            # Also copy shared_with members (FlowGroupAccess relationships)
            # Import FlowGroupAccess model
            from .models import FlowGroupAccess
            # Get all members this group is shared with
            shared_members = source_group.shared_with.all()
            for flow_access in shared_members:
                FlowGroupAccess.objects.create(
                    member=flow_access.member,
                    flow_group=new_group
                )

        created_groups += 1

        # Replicate fixed transactions (exclude post-closing cycle-mode card items;
        # those are moved directly as the same DB row below)
        fixed_transactions = Transaction.objects.filter(
            flow_group=source_group,
            is_fixed=True
        )
        card_to_transfer = None
        if (
            source_group.is_credit_card
            and source_group.linked_card_id is None
            and source_group.due_day is not None
        ):
            from .utils.credit_card_utils import (
                get_bill_closing_date, move_post_closing_card_transactions,
                uses_cycle_model,
            )
            if uses_cycle_model(family, source_group.period_start_date):
                closing_cutoff = get_bill_closing_date(
                    source_group.due_day, source_group.period_start_date)
                if closing_cutoff is not None:
                    fixed_transactions = fixed_transactions.exclude(date__gt=closing_cutoff)
                card_to_transfer = (source_group, new_group, move_post_closing_card_transactions)

        for source_transaction in fixed_transactions:
            rec_total = getattr(source_transaction, 'recurrence_total', 0) or 0
            if rec_total > 0:
                current_idx = getattr(source_transaction, 'recurrence_current', 0) or 1
                if current_idx >= rec_total:
                    continue
                next_rec_total = rec_total
                next_rec_current = current_idx + 1
            else:
                next_rec_total = 0
                next_rec_current = 0

            new_date = _adjust_transaction_date(
                source_transaction.date,
                source_group.period_start_date,
                period_start_date,
                family
            )

            Transaction.objects.create(
                flow_group=new_group,
                description=source_transaction.description,
                amount=source_transaction.amount,
                date=new_date,
                realized=False,
                is_fixed=True,
                recurrence_total=next_rec_total,
                recurrence_current=next_rec_current,
                member=source_transaction.member,
                order=source_transaction.order
            )

            total_transactions += 1

        if card_to_transfer is not None:
            src_card, dst_card, move_fn = card_to_transfer
            move_fn(src_card, next_card=dst_card)

    _move_post_closing_transactions_between_periods(
        family, previous_period_date, period_start_date)
    credit_interest_for_previous_period(family, period_start_date)

    return {
        'groups_created': created_groups,
        'transactions_created': total_transactions,
        'already_existed': False
    }


def replicate_recurring_flowgroups(family, new_period_start_date):
    """
    Replicates recurring FlowGroups from the most recent period to the new period.

    Args:
        family: Family instance
        new_period_start_date: date object for the new period's start date

    Returns:
        dict with counts: {
            'groups_created': int,
            'transactions_created': int,
            'groups': list of created FlowGroup instances
        }
    """

    # Find the most recent period before this one
    previous_groups = FlowGroup.objects.filter(
        family=family,
        period_start_date__lt=new_period_start_date,
        is_recurring=True
    ).order_by('-period_start_date')

    if not previous_groups.exists():
        return {
            'groups_created': 0,
            'transactions_created': 0,
            'groups': []
        }

    # Group by most recent version of each recurring group
    # We only want the most recent version of each group name
    seen_groups = set()
    groups_to_copy = []

    for group in previous_groups:
        # Use a tuple of identifying characteristics to avoid duplicates
        group_key = (group.name, group.group_type, group.currency)
        if group_key not in seen_groups:
            seen_groups.add(group_key)
            groups_to_copy.append(group)

    # Cards (linked_card NULL) first so linked groups re-point to the
    # card copy of the new period.
    groups_to_copy.sort(key=lambda g: g.linked_card_id is not None)

    created_groups = []
    total_transactions = 0

    # Calculate month difference for date adjustments
    for source_group in groups_to_copy:
        # Get budget amount - handle MoneyField correctly
        from djmoney.money import Money
        budget_amount = source_group.budgeted_amount

        # Ensure we have a Money object with correct currency
        if hasattr(budget_amount, 'amount') and hasattr(budget_amount, 'currency'):
            # It's already a Money object
            budget_money = Money(budget_amount.amount, budget_amount.currency)
        else:
            # Fallback: get currency from family
            from .utils import get_period_currency
            currency = get_period_currency(family, new_period_start_date)
            budget_money = Money(budget_amount, currency)

        # Create new FlowGroup with copied properties
        new_group = FlowGroup.objects.create(
            family=family,
            name=source_group.name,
            group_type=source_group.group_type,
            budgeted_amount=budget_money,
            period_start_date=new_period_start_date,
            is_shared=source_group.is_shared,
            is_kids_group=source_group.is_kids_group,
            is_investment=source_group.is_investment,
            is_credit_card=source_group.is_credit_card,
            due_day=source_group.due_day,
            linked_card=_resolve_linked_card(family, source_group, new_period_start_date),
            card_last4=source_group.card_last4,
            card_brand=source_group.card_brand,
            is_amazon=source_group.is_amazon,
            is_recurring=True,  # Maintain recurring status
            owner=source_group.owner,
            currency=source_group.currency,  # Keep the currency silo (v1.8.0)
            order=source_group.order
        )

        # Copy assigned members for kids groups
        if source_group.is_kids_group:
            new_group.assigned_kids.set(source_group.assigned_kids.all())

        # Copy assigned_members for shared groups (ManyToMany field)
        if source_group.is_shared:
            new_group.assigned_members.set(source_group.assigned_members.all())

            # Also copy shared_with members (FlowGroupAccess relationships)
            # Import FlowGroupAccess model
            from .models import FlowGroupAccess
            # Get all members this group is shared with
            shared_members = source_group.shared_with.all()
            for flow_access in shared_members:
                FlowGroupAccess.objects.create(
                    member=flow_access.member,
                    flow_group=new_group
                )

        created_groups.append(new_group)

        # Now replicate fixed transactions from this group (exclude post-closing
        # cycle-mode card items, which are transferred directly as the same DB row)
        fixed_transactions = Transaction.objects.filter(
            flow_group=source_group,
            is_fixed=True
        )
        card_to_transfer = None
        if (
            source_group.is_credit_card
            and source_group.linked_card_id is None
            and source_group.due_day is not None
        ):
            from .utils.credit_card_utils import (
                get_bill_closing_date, move_post_closing_card_transactions,
                uses_cycle_model,
            )
            if uses_cycle_model(family, source_group.period_start_date):
                closing_cutoff = get_bill_closing_date(
                    source_group.due_day, source_group.period_start_date)
                if closing_cutoff is not None:
                    fixed_transactions = fixed_transactions.exclude(date__gt=closing_cutoff)
                card_to_transfer = (source_group, new_group, move_post_closing_card_transactions)

        for source_transaction in fixed_transactions:
            rec_total = getattr(source_transaction, 'recurrence_total', 0) or 0
            if rec_total > 0:
                current_idx = getattr(source_transaction, 'recurrence_current', 0) or 1
                if current_idx >= rec_total:
                    continue
                next_rec_total = rec_total
                next_rec_current = current_idx + 1
            else:
                next_rec_total = 0
                next_rec_current = 0

            # Calculate new date: preserve day, update month/year
            new_date = _adjust_transaction_date(
                source_transaction.date,
                source_group.period_start_date,
                new_period_start_date,
                family
            )

            # Create new transaction with copied properties
            Transaction.objects.create(
                flow_group=new_group,
                description=source_transaction.description,
                amount=source_transaction.amount,
                date=new_date,
                realized=False,  # Reset realized status for new period
                is_fixed=True,  # Maintain fixed status
                recurrence_total=next_rec_total,
                recurrence_current=next_rec_current,
                member=source_transaction.member,
                order=source_transaction.order
            )

            total_transactions += 1

        if card_to_transfer is not None:
            src_card, dst_card, move_fn = card_to_transfer
            move_fn(src_card, next_card=dst_card)

    credit_interest_for_previous_period(family, new_period_start_date)

    return {
        'groups_created': len(created_groups),
        'transactions_created': total_transactions,
        'groups': created_groups
    }


def _adjust_transaction_date(original_date, old_period_start, new_period_start, family):
    """
    Adjusts a transaction date from old period to new period based on period type.

    For Monthly periods:
        - Preserves the day of month, adds months
        - Example: Nov 20 -> Dec 20 (next period)
        - Handles month-end edge cases (Jan 31 -> Feb 28/29)

    For Bi-weekly/Weekly periods:
        - Preserves relative position within period (days offset from period start)
        - Example: If expense was 2 days after period start, new date is 2 days after new period start

    Args:
        original_date: date from the old period
        old_period_start: start date of the old period
        new_period_start: start date of the new period
        family: Family instance to determine period type

    Returns:
        date object for the new period
    """

    # Get period type from family configuration
    try:
        period_type = family.configuration.period_type
    except:
        # Default to Monthly if configuration doesn't exist
        period_type = 'M'

    if period_type == 'M':  # Monthly
        # Calculate how many months to add
        months_diff = (new_period_start.year - old_period_start.year) * 12 + \
                      (new_period_start.month - old_period_start.month)

        # Add months to the original date
        try:
            new_date = original_date + relativedelta(months=months_diff)
        except ValueError:
            # Handle edge case: e.g., Jan 31 -> Feb (no 31st day)
            # Fall back to last day of target month
            temp_date = date(
                year=original_date.year,
                month=original_date.month,
                day=1
            ) + relativedelta(months=months_diff)

            # Get last day of that month
            next_month = temp_date + relativedelta(months=1)
            last_day_of_month = (next_month - relativedelta(days=1)).day

            new_date = date(
                year=temp_date.year,
                month=temp_date.month,
                day=min(original_date.day, last_day_of_month)
            )

    else:  # Bi-weekly ('B') or Weekly ('W')
        # Calculate offset (days from period start)
        days_offset = (original_date - old_period_start).days

        # Add same offset to new period start
        new_date = new_period_start + relativedelta(days=days_offset)

    return new_date
