"""
Bank reconciliation discrepancy helpers.

Single source of truth for the error percentage so the page view and the
AJAX view never diverge (BUG 2, v1.8.1).
"""

from decimal import Decimal, ROUND_DOWN

TWO_PLACES = Decimal('0.01')


def compute_discrepancy_percentage(discrepancy, calculated_balance, tolerance):
    """Error percentage as the ratio between bank and calculated balances.

    percentage = (discrepancy / calculated_balance) * 100, kept SIGNED so a
    negative discrepancy also triggers the warning when above tolerance.

    Returns a (percentage, has_warning) tuple:
    - calculated_balance != 0 -> percentage quantized to 2 dp (ROUND_DOWN),
      has_warning = abs(raw percentage) > tolerance.
    - calculated_balance == 0 and discrepancy == 0 -> (Decimal('0.00'), False).
    - calculated_balance == 0 and discrepancy != 0 -> (None, True): the
      percentage is undefined (division by zero) but the discrepancy itself
      still deserves a warning.
    """
    discrepancy = Decimal(str(discrepancy))
    calculated_balance = Decimal(str(calculated_balance))
    tolerance = Decimal(str(tolerance))

    if calculated_balance != 0:
        percentage = (discrepancy / calculated_balance) * 100
        has_warning = abs(percentage) > tolerance
        percentage = percentage.quantize(TWO_PLACES, rounding=ROUND_DOWN)
    elif discrepancy == 0:
        percentage = Decimal('0.00')
        has_warning = False
    else:
        percentage = None
        has_warning = True

    return percentage, has_warning
