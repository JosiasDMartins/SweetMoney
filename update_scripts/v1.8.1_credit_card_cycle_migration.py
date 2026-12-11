#!/usr/bin/env python3
"""
Update script for SweetMoney v1.8.1 - Credit card cycle migration prep

This script:
1. Applies pending Django migrations (including card_cycle_start and
   card_cycle_migrated).
2. Marks families that have NO credit-card groups as card_cycle_migrated=True.
   Families WITH credit-card groups remain card_cycle_migrated=False so the
   post-update screen lets the user choose the last legacy period without
   modifying any existing credit card data.
3. Compiles translation message catalogs.

Do NOT write SystemVersion here: the post-update screen finalizes the DB
version.

Idempotent: running twice changes nothing and duplicates nothing.
"""

import os
import sys
import django

# Setup Django environment
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'wimm_project.settings')
django.setup()

from django.core.management import call_command
from finances.models import FamilyConfiguration


def log(message):
    """Print log message with prefix."""
    print(f"[Update v1.8.1] {message}")


def mark_non_card_families_migrated():
    """Families without any credit-card groups need no post-update prompt."""
    updated = (
        FamilyConfiguration.objects
        .filter(card_cycle_migrated=False)
        .exclude(family__flow_groups__is_credit_card=True)
        .update(card_cycle_migrated=True)
    )
    log(f"Non-card families marked migrated: {updated}")
    return updated


def run():
    """Main update process - called by the update manager."""
    log("Starting update to v1.8.1 (Credit card cycle migration prep)")

    try:
        log("Running Django migrations...")
        call_command('migrate', verbosity=1)
        log("Migrations applied successfully")

        marked = mark_non_card_families_migrated()

        log("Compiling translation message catalogs...")
        try:
            call_command('compilemessages', verbosity=0)
            log("Translation catalogs compiled")
        except Exception as i18n_err:
            log(f"NOTE: Skipped compilemessages ({i18n_err}).")

        return {
            'success': True,
            'message': (
                f"Prepared credit card migration ({marked} non-card "
                f"family(ies) finalized; card families will choose boundary "
                f"in post-update)."
            ),
        }
    except Exception as e:
        log(f"ERROR: {e}")
        import traceback
        traceback.print_exc()
        return {
            'success': False,
            'message': f"Credit card cycle migration prep failed: {e}",
        }


def main():
    """Legacy main function for standalone execution."""
    result = run()
    return result['success']


if __name__ == '__main__':
    success = main()
    sys.exit(0 if success else 1)
