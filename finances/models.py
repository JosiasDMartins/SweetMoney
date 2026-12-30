# finances/models.py

from django.db import models
from django.contrib.auth.models import AbstractUser
from django.core import checks
from django.utils.translation import gettext_lazy as _
from django.core.validators import MinValueValidator, MaxValueValidator
from django.utils import timezone
from decimal import Decimal
from djmoney.models.fields import MoneyField
from moneyed import Money

# --- Flow Type Constants (used by views.py for filtering) ---

FLOW_TYPE_INCOME = 'INCOME'
EXPENSE_MAIN = 'EXPENSE_MAIN'
EXPENSE_SECONDARY = 'EXPENSE_SECONDARY'

# Define a constant that groups all expense types for easy filtering in views
FLOW_TYPE_EXPENSE = [EXPENSE_MAIN, EXPENSE_SECONDARY] 

# --- Custom User Model ---
class CustomUser(AbstractUser):
    # Override username to remove unique=True, allowing multiple "admin" users (one per family)
    username = models.CharField(
        max_length=150,
        unique=False,
        db_index=True,
        help_text=_('Required. 150 characters or fewer. Letters, digits and @/./+/-/_ only.'),
        validators=[AbstractUser.username_validator],
        error_messages={
            'max_length': _('Ensure this value has at most 150 characters (it has %(show_value)s).'),
        },
    )
    language = models.CharField(
        max_length=10,
        default='en',
        choices=[
            ('en', 'English'),
            ('pt-br', 'Português (Brasil)'),
        ],
        help_text=_("User's preferred language")
    )
    timezone = models.CharField(
        max_length=50,
        default='UTC',
        help_text=_("User's preferred timezone for displaying dates")
    )

    email_notifications_enabled = models.BooleanField(
        default=False,
        help_text=_("Enable email notifications")
    )
    email_notify_overdue = models.BooleanField(
        default=False,
        help_text=_("Receive email for overdue transactions")
    )
    email_notify_overbudget = models.BooleanField(
        default=False,
        help_text=_("Receive email for over budget alerts")
    )
    email_notify_new_transaction = models.BooleanField(
        default=False,
        help_text=_("Receive email for new transactions")
    )
    last_seen_whats_new_version = models.CharField(
        max_length=50,
        blank=True,
        default='',
        help_text=_("Last SweetMoney version whose What's New tutorial this user saw")
    )

    class Meta(AbstractUser.Meta):
        indexes = [
            models.Index(fields=['email'], name='user_email_idx'),
        ]

# --- Core Finance Models ---

class SystemVersion(models.Model):
    """
    Stores the current system version in the database.
    Used to detect when updates are available.
    """
    version = models.CharField(
        max_length=50,
        help_text=_("Current system version (e.g., 1.0.0, 1.0.0-alpha1, 1.0.0-beta1, 2.0.0)")
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("System Version")
        verbose_name_plural = _("System Versions")

    def __str__(self):
        return f"v{self.version}"

    @classmethod
    def get_current_version(cls):
        """Returns the current version stored in DB, or None if not set.

        Normalizes separator corruption (a stored '1.7,2' reads as '1.7.2'):
        a comma-corrupted version must never keep the update loop running,
        because every comparison against the code version would fail and
        re-advertise the update (issue #44 comment 230).
        """
        version_obj = cls.objects.first()
        if version_obj is None:
            return None
        return (version_obj.version or '').strip().replace(',', '.') or None

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        from .middleware import invalidate_middleware_caches
        invalidate_middleware_caches()

    def delete(self, *args, **kwargs):
        result = super().delete(*args, **kwargs)
        from .middleware import invalidate_middleware_caches
        invalidate_middleware_caches()
        return result

    @classmethod
    def set_version(cls, version):
        """Sets or updates the system version in DB.

        Write-side normalization mirrors get_current_version: the stored
        value is stripped and comma-normalized so corruption never reaches
        the DB row (issue #44 comment 230 — defense in depth; the read side
        stays normalized regardless).
        """
        version_obj, created = cls.objects.get_or_create(id=1)
        version_obj.version = (version or '').strip().replace(',', '.') or None
        version_obj.save()
        return version_obj


class UpdatePhaseState(models.Model):
    """Persistent marker that the post-update automatic phase (migrations +
    update scripts) already ran successfully for a target code version.

    The previous guard was session-scoped, so every fresh browser session
    and every server reboot re-executed the update scripts while the DB
    version lagged behind (issue #44 comment 230). The phase must run ONCE
    per target version, for every session and device.
    """

    target_version = models.CharField(max_length=50, unique=True)
    applied_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("Update Phase State")
        verbose_name_plural = _("Update Phase States")

    def __str__(self):
        return f"phase applied for v{self.target_version}"

    @classmethod
    def has_run_for(cls, target_version):
        return cls.objects.filter(target_version=target_version).exists()

    @classmethod
    def mark_run_for(cls, target_version):
        obj, _created = cls.objects.get_or_create(target_version=target_version)
        return obj

    @classmethod
    def clear_for(cls, target_version):
        cls.objects.filter(target_version=target_version).delete()


class SkippedUpdate(models.Model):
    """
    Tracks GitHub updates that the user chose to skip.
    When a user skips an update, it won't be shown again until a newer version is available.
    """
    version = models.CharField(
        max_length=50,
        unique=True,
        help_text=_("Version that was skipped (e.g., 1.0.0-alpha5)")
    )
    skipped_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Skipped Update")
        verbose_name_plural = _("Skipped Updates")
        ordering = ['-skipped_at']

    def __str__(self):
        return f"Skipped v{self.version}"

    @classmethod
    def is_version_skipped(cls, version):
        """Check if a specific version was skipped."""
        return cls.objects.filter(version=version).exists()

    @classmethod
    def skip_version(cls, version):
        """Mark a version as skipped."""
        obj, created = cls.objects.get_or_create(version=version)
        return obj

    @classmethod
    def clear_skipped_versions(cls):
        """Clear all skipped versions (e.g., when user manually checks for updates)."""
        cls.objects.all().delete()


class Family(models.Model):
    """Represents a shared financial group (the 'umbrella account')."""
    name = models.CharField(max_length=100)
    
    def __str__(self):
        return self.name

class FamilyMember(models.Model):
    """Links a CustomUser to a Family and defines their role."""
    ROLES = [
        ('ADMIN', _('Admin')),
        ('PARENT', _('Parent')),
        ('CHILD', _('Child')),
    ]
    user = models.ForeignKey(CustomUser, on_delete=models.CASCADE, related_name='memberships')
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='members')
    role = models.CharField(max_length=10, choices=ROLES, default='PARENT')

    # Email notification: days before due date to send warning
    # 0 = only when already overdue (current behavior)
    # 1+ = send warning X days before due date
    email_notify_overdue_days_before = models.IntegerField(
        default=0,
        help_text=_("Send overdue warning X days before due date (0 = only when already overdue)")
    )

    class Meta:
        unique_together = ('user', 'family')

    def __str__(self):
        return f"{self.user.username} ({self.get_role_display()}) in {self.family.name}"

class FamilyConfiguration(models.Model):
    """Defines the financial cycle settings for the family."""
    PERIOD_TYPES = [
        ('M', _('Monthly')),
        ('B', _('Bi-weekly')),
        ('W', _('Weekly')),
    ]
    
    family = models.OneToOneField(Family, on_delete=models.CASCADE, related_name='configuration')
    # Day of the month for the start of the cycle (1-31)
    starting_day = models.PositiveSmallIntegerField(
        default=5,
        validators=[MinValueValidator(1)],
        help_text=_("Day of the month (1-31) that defines the cycle start.")
    )
    period_type = models.CharField(max_length=1, choices=PERIOD_TYPES, default='M')
    # Base date used for calculating bi-weekly or weekly cycles
    base_date = models.DateField(default=timezone.localdate)

    # Moeda base da família (usada quando período não tem entrada em Period)
    base_currency = models.CharField(
        max_length=3,
        default='USD',
        help_text=_("Base currency for the family (e.g., USD, BRL, EUR)")
    )

    # Bank reconciliation tolerance percentage
    bank_reconciliation_tolerance = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=5.00,
        validators=[MinValueValidator(0.01), MaxValueValidator(100.00)],
        help_text=_("Percentage tolerance for bank reconciliation discrepancy warnings (e.g., 5.00 for 5%)")
    )

    # Bank reconciliation display mode (shared across all family members)
    bank_reconciliation_mode = models.CharField(
        max_length=10,
        choices=[('general', 'General'), ('detailed', 'Detailed')],
        default='general',
        help_text=_("Display mode for bank reconciliation: general (family total) or detailed (per user)")
    )

    # Credit card billing model boundary (v1.8.2). Periods starting on or
    # after this date use the per-cycle model (each period copy of a card is
    # its own bill, settled through the Paid toggle and counted in the
    # period of payment). Earlier periods keep the legacy v1.7.x model
    # (CLOSED button adds the card total to that period's expenses).
    # NULL = every period uses the per-cycle model (families created after
    # the migration).
    card_cycle_start = models.DateField(
        null=True, blank=True,
        help_text=_("First period using the per-cycle credit card model (earlier periods use the legacy CLOSED model)")
    )
    card_cycle_migrated = models.BooleanField(
        default=False,
        help_text=_("Whether the credit card billing model boundary has been finalized for this family")
    )

    experimental_amazon_enabled = models.BooleanField(
        default=False,
        help_text=_("Enable experimental Amazon integration features for this family")
    )

    def __str__(self):
        return f"Config for {self.family.name}"

class FamilyCurrency(models.Model):
    """Secondary currency enabled for a family (multi-currency v1.8.0).

    The default currency is NOT stored here: it is always derived from
    FamilyConfiguration.base_currency, which is an effective family currency
    even with no rows in this table (single source of truth).
    """
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='currencies')
    code = models.CharField(max_length=3)   # ISO code, ex.: 'CAD'
    is_default = models.BooleanField(default=False)

    class Meta:
        unique_together = ('family', 'code')
        verbose_name = _("Family Currency")
        verbose_name_plural = _("Family Currencies")

    def __str__(self):
        return f"{self.family.name} - {self.code}"


class Period(models.Model):
    """
    Stores period information to maintain historical period boundaries and currency.
    Each period with transactions should have an entry here.
    """
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='periods')
    start_date = models.DateField(help_text=_("Start date of the period"))
    end_date = models.DateField(help_text=_("End date of the period"))
    period_type = models.CharField(max_length=1, choices=FamilyConfiguration.PERIOD_TYPES, help_text=_("Type of period"))
    currency = models.CharField(
        max_length=3,
        default='USD',
        help_text=_("Currency for this period")
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        ordering = ['-start_date']
        unique_together = ('family', 'start_date')
        indexes = [
            models.Index(fields=['family', 'start_date', 'end_date'], name='period_fam_dates_idx'),
        ]
    
    def __str__(self):
        return f"{self.family.name} - {self.start_date} to {self.end_date} ({self.get_period_type_display()}) - {self.currency}"

class FlowGroup(models.Model):
    """
    Groups transactions (Income or Expense) and holds budget information.
    E.g., "Salary", "Groceries", "Rent".

    NEW: FlowGroups are now period-specific using period_start_date.
    Each period can have its own set of FlowGroups.
    """
    FLOW_TYPES = [
        (FLOW_TYPE_INCOME, _('Income')),
        (EXPENSE_MAIN, _('Main Expense (Essential)')),
        (EXPENSE_SECONDARY, _('Secondary Expense (Non-Essential)')),
    ]

    CARD_BRAND_CHOICES = [
        ('', _('Not specified')),
        ('VISA', 'Visa'),
        ('MASTERCARD', 'Mastercard'),
        ('AMEX', 'American Express'),
        ('DISCOVER', 'Discover'),
        ('ELO', 'Elo'),
        ('OTHER', _('Other')),
    ]
    
    name = models.CharField(max_length=100)
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='flow_groups')
    owner = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, related_name='owned_flow_groups')
    
    group_type = models.CharField(max_length=20, choices=FLOW_TYPES, default=EXPENSE_MAIN)
    
    # ATUALIZADO: MoneyField com moeda
    budgeted_amount = MoneyField(
        max_digits=14,
        decimal_places=2,
        default_currency='USD',
        default=Decimal('0.00')
    )
    
    # NEW: Period tracking - stores the start date of the period this group belongs to
    period_start_date = models.DateField(
        default=timezone.localdate,
        help_text=_("Start date of the period this FlowGroup belongs to")
    )

    # NEW: Sharing functionality
    is_shared = models.BooleanField(
        default=False,
        help_text=_("If True, this group is visible and editable by all Parents and Admins")
    )

    # NEW: Assigned members for Shared groups (Admins/Parents who can view/edit)
    assigned_members = models.ManyToManyField(
        FamilyMember,
        blank=True,
        related_name='shared_flow_groups',
        limit_choices_to={'role__in': ['ADMIN', 'PARENT']},
        help_text=_("Parents and Admins who have access to this Shared group")
    )

    # NEW: Kids group functionality
    is_kids_group = models.BooleanField(
        default=False,
        help_text=_("If True, this is a Kids group and budget becomes income for assigned children")
    )

    # NEW: Realized status for Kids groups (parents marking budget as given to child)
    realized = models.BooleanField(
        default=False,
        help_text=_("For Kids groups: marks if the budget has been given to the child (parents only)")
    )

    # NEW: Assigned children for Kids groups
    assigned_children = models.ManyToManyField(
        FamilyMember,
        blank=True,
        related_name='kids_flow_groups',
        limit_choices_to={'role': 'CHILD'},
        help_text=_("Children who have access to this Kids group")
    )

    # NEW: Investment flag - when checked, realized amounts go to investment balance
    is_investment = models.BooleanField(
        default=False,
        help_text=_("If True, realized amounts are added to investment balance and deducted from expense calculations")
    )

    # NEW: Credit Card flag - when checked, group represents credit card expenses
    is_credit_card = models.BooleanField(
        default=False,
        help_text=_("If True, this is a credit card group with special billing cycle handling")
    )

    # NEW: Closed flag - for credit card groups, indicates if the bill cycle
    # was closed by the user. Payment tracking lives in CreditCardBillPayment.
    closed = models.BooleanField(
        default=False,
        help_text=_("For credit card groups: marks the bill cycle as closed (payments are tracked separately)")
    )

    # NEW: Credit card bill fields (v1.7.2 Credit Cards feature)
    # due_day: day of the month the card bill closes (1-31; months without
    # that day use the last day of the month). Cards created by the Credit
    # Cards dashboard box always have due_day set; legacy credit-card groups
    # migrated by the OTA script keep it NULL until the user defines it.
    due_day = models.PositiveSmallIntegerField(
        null=True, blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(31)],
        help_text=_("Day of the month the credit card bill closes (cards only)")
    )
    # linked_card: for a credit-card expense group created in the FlowGroups
    # session, the card (container FlowGroup) its expenses feed. A card
    # itself never has linked_card set.
    linked_card = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='linked_groups',
        limit_choices_to={'is_credit_card': True},
        help_text=_("Card this credit-card FlowGroup is attached to")
    )

    # Credit card identifiers for matching imported transactions (v1.9.0)
    card_last4 = models.CharField(
        max_length=4,
        blank=True,
        default='',
        help_text=_("Last 4 digits of the credit card (cards only)")
    )
    card_brand = models.CharField(
        max_length=20,
        blank=True,
        default='',
        choices=CARD_BRAND_CHOICES,
        help_text=_("Credit card brand/network (cards only)")
    )

    # Experimental Amazon FlowGroup flag (v1.9.0)
    is_amazon = models.BooleanField(
        default=False,
        help_text=_("If True, tracks Amazon debit expenses and displays a conference view of Amazon credit-card expenses")
    )

    # NEW: Recurring flag - when checked, FlowGroup is copied to new periods
    is_recurring = models.BooleanField(
        default=False,
        help_text=_("If True, this group and its fixed transactions will be copied to new periods")
    )

    # For reordering FlowGroups in a list/dashboard
    order = models.PositiveIntegerField(default=0, db_index=True)

    # Currency silo (multi-currency v1.8.0): which family currency this
    # group belongs to. Empty = legacy group (treated as the family's
    # default currency until the OTA backfill runs).
    currency = models.CharField(
        max_length=3,
        default='',
        help_text=_("Currency code this group belongs to (empty = family default)")
    )

    class Meta:
        ordering = ['group_type', 'order', 'name']
        # FlowGroups are unique per family, name, period and currency silo:
        # the same name may exist in different currency silos of the same
        # period (independent instances), but never twice in one silo.
        unique_together = ('family', 'name', 'period_start_date', 'currency')
        indexes = [
            models.Index(fields=['family', 'period_start_date'], name='fg_family_period_idx'),
            models.Index(fields=['family', 'is_credit_card', 'period_start_date'], name='fg_family_cc_period_idx'),
            models.Index(fields=['family', 'currency', 'period_start_date'], name='fg_fam_curr_period_idx'),
            models.Index(fields=['family', 'is_credit_card', 'name', 'currency'], name='fg_fam_cc_name_curr_idx'),
        ]
        
    def __str__(self):
        return f"{self.name} ({self.family.name}) - {self.period_start_date}"

    @property
    def is_card(self):
        """A card (container) is a credit-card FlowGroup not linked to another card."""
        return self.is_credit_card and self.linked_card_id is None
    
    
class Transaction(models.Model):
    """Individual financial entry."""
    description = models.CharField(max_length=255)

    # ATUALIZADO: MoneyField com moeda
    amount = MoneyField(
        max_digits=14,
        decimal_places=2,
        default_currency='USD'
    )

    date = models.DateField(default=timezone.localdate)

    # Realized status (consolidated/completed)
    realized = models.BooleanField(default=False, help_text=_("Whether this transaction has been consolidated/completed"))

    # NEW: Flag for manual income added by children (not from budget)
    is_child_manual_income = models.BooleanField(
        default=False,
        help_text=_("True if this is a manual income entry by a CHILD user (not from Kids group budget)")
    )

    is_child_expense = models.BooleanField(
        default=False,
        help_text=_("True if this is an expense added to a FlowGroup by a CHILD user)")
    )

    # NEW: Fixed/recurring flag - when checked, transaction is copied to new periods
    is_fixed = models.BooleanField(
        default=False,
        help_text=_("If True, this transaction will be auto-copied to new periods")
    )

    # Finite recurrence / installment tracking (v1.9.0): 0 = indefinite
    recurrence_total = models.PositiveSmallIntegerField(
        default=0,
        help_text=_("Total number of recurring occurrences including current (0 = indefinite)")
    )
    recurrence_current = models.PositiveSmallIntegerField(
        default=0,
        help_text=_("Current installment/occurrence index when recurrence_total > 0")
    )

    member = models.ForeignKey(FamilyMember, on_delete=models.SET_NULL, null=True, related_name='transactions')
    flow_group = models.ForeignKey(FlowGroup, on_delete=models.CASCADE, related_name='transactions')
    
    order = models.PositiveIntegerField(default=0, db_index=True) 
    
    class Meta:
        # Ordering by order ensures items within a group maintain user-defined order
        ordering = ['order', '-date']
        indexes = [
            models.Index(fields=['flow_group', 'realized'], name='tx_group_realized_idx'),
            models.Index(fields=['date'], name='tx_date_idx'),
        ]

    def __str__(self):
        return f"{self.description}: {self.amount}"

class FamilyMemberRoleHistory(models.Model):
    """
    Tracks role changes for family members across periods.
    Ensures dashboard displays correctly based on historical roles.
    """
    member = models.ForeignKey(FamilyMember, on_delete=models.CASCADE, related_name='role_history')
    period_start_date = models.DateField(help_text=_("Start date of the period this role applies to"))
    role = models.CharField(max_length=10, choices=FamilyMember.ROLES)
    changed_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-period_start_date']
        unique_together = ('member', 'period_start_date')
        indexes = [
            models.Index(fields=['member', 'period_start_date']),
        ]
    
    def __str__(self):
        return f"{self.member.user.username} - {self.get_role_display()} ({self.period_start_date})"

class FlowGroupAccess(models.Model):
    """Defines explicit detailed access to a FlowGroup for a specific member."""
    member = models.ForeignKey(FamilyMember, on_delete=models.CASCADE, related_name='flow_access')
    flow_group = models.ForeignKey(FlowGroup, on_delete=models.CASCADE, related_name='shared_with')

    class Meta:
        unique_together = ('member', 'flow_group')

# --- Investment Model ---
class Investment(models.Model):
    """Family investment record bound to an add-in plugin (v1.8.0)."""

    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='investments')
    name = models.CharField(max_length=150)
    plugin_code = models.CharField(
        max_length=30,
        default='cash',
        help_text=_('Investment type (add-in plugin code).')
    )
    currency = models.CharField(max_length=3, default='')
    annual_rate = models.DecimalField(
        max_digits=7,
        decimal_places=4,
        null=True,
        blank=True,
        help_text=_('Manual fixed annual interest rate in percent (e.g. 13.1500).')
    )
    balance = MoneyField(
        max_digits=15,
        decimal_places=2,
        default_currency='USD',
        default=Decimal('0.00')
    )
    maturity_date = models.DateField(
        null=True,
        blank=True,
        help_text=_('Optional maturity date (GIC).')
    )
    ir_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal('0'),
        help_text=_('Simplified income-tax rate in percent (RDB).')
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        indexes = [
            models.Index(fields=['family', 'currency'], name='inv_family_curr_idx'),
        ]

    @property
    def plugin(self):
        from .investments.registry import get_plugin
        return get_plugin(self.plugin_code)

    def __str__(self):
        return f"{self.name} ({self.balance})"


class InvestmentEvent(models.Model):
    """Immutable history entry of an investment balance change (v1.8.0)."""

    EVENT_DEPOSIT = 'DEPOSIT'
    EVENT_WITHDRAWAL = 'WITHDRAWAL'
    EVENT_INTEREST = 'INTEREST'
    EVENT_ADJUSTMENT = 'ADJUSTMENT'
    EVENT_DEDUCTED = 'DEDUCTED_FROM_AVAILABLE'

    EVENT_TYPE_CHOICES = [
        (EVENT_DEPOSIT, _('Deposit')),
        (EVENT_WITHDRAWAL, _('Withdrawal')),
        (EVENT_INTEREST, _('Interest')),
        (EVENT_ADJUSTMENT, _('Adjustment')),
        (EVENT_DEDUCTED, _('Deducted from available balance')),
    ]

    investment = models.ForeignKey(Investment, on_delete=models.CASCADE, related_name='events')
    event_type = models.CharField(max_length=30, choices=EVENT_TYPE_CHOICES)
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    balance_after = models.DecimalField(max_digits=15, decimal_places=2)
    note = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='investment_events'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"{self.investment.name} {self.event_type} {self.amount}"


class InvestmentAvailableBalance(models.Model):
    """Money reserved for investing, stored per (family, currency).

    One-way card (v1.8.1): deposits consume the stored amount; withdrawals
    do NOT credit it back (they return the money to the dashboard as
    realized income). Adults edit the stored value on the investments
    screen; there is no backfill from historical transactions.
    """

    family = models.ForeignKey(
        Family,
        on_delete=models.CASCADE,
        related_name='investment_available_balances'
    )
    currency = models.CharField(max_length=3)
    amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )
    updated_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='investment_available_balance_updates'
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['family', 'currency'],
                name='unique_investment_available_balance'
            )
        ]

    def __str__(self):
        return f"{self.family} {self.currency}: {self.amount}"


# --- Credit Card Bill Payments ---
class CreditCardBillPayment(models.Model):
    """Registry of a PAID credit-card bill cycle (v1.8.1).

    One record per paid cycle: identifies the card by (family, name,
    currency) - the same identity the billing lineage uses, so the record
    survives period copies - plus the billing month, the server-computed
    amount and the period in which the payment happened. Registry only: a
    payment never creates FlowGroups/transactions nor touches bank balances.
    """

    family = models.ForeignKey(
        Family,
        on_delete=models.CASCADE,
        related_name='credit_card_bill_payments'
    )
    card_name = models.CharField(max_length=255)
    currency = models.CharField(max_length=3)
    # Start date of the period whose card copy (= bill) this payment
    # settles (v1.8.2: one bill per period copy).
    bill_month = models.DateField(
        help_text=_('Start date of the period whose card bill this payment settles.')
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    paid_in_period = models.DateField(
        help_text=_('Period (start date) in which the payment was recorded.')
    )
    paid_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='credit_card_bill_payments'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-bill_month']
        constraints = [
            models.UniqueConstraint(
                fields=['family', 'card_name', 'currency', 'bill_month'],
                name='unique_credit_card_bill_payment'
            )
        ]
        indexes = [
            models.Index(fields=['family', 'paid_in_period'], name='ccbp_family_paid_period_idx'),
        ]

    def __str__(self):
        return f"{self.card_name} {self.bill_month:%Y-%m}: {self.amount} {self.currency}"


# --- Shopping List Models ---
class ShopList(models.Model):
    """A shopping list owned by a family member."""
    name = models.CharField(max_length=100)
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='shop_lists')
    owner = models.ForeignKey(CustomUser, on_delete=models.SET_NULL, null=True, related_name='owned_shop_lists')
    is_shared = models.BooleanField(default=False)
    currency = models.CharField(max_length=3, default='', help_text=_(
        'Currency of this list (per-record; blank means the family base currency).'))
    assigned_members = models.ManyToManyField(
        FamilyMember,
        blank=True,
        related_name='shared_shop_lists',
    )
    order = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'name']
        verbose_name = _("Shopping List")
        verbose_name_plural = _("Shopping Lists")
        indexes = [
            models.Index(fields=['family', 'order'], name='shoplist_fam_order_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.family.name})"


class ShopListItem(models.Model):
    """An item within a shopping list."""
    description = models.CharField(max_length=255)
    amount = MoneyField(
        max_digits=14,
        decimal_places=2,
        default_currency='USD',
        default=Decimal('0.00')
    )
    link = models.URLField(max_length=500, blank=True, default='')
    realized = models.BooleanField(default=False)
    shop_list = models.ForeignKey(ShopList, on_delete=models.CASCADE, related_name='items')
    order = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'description']
        verbose_name = _("Shopping List Item")
        verbose_name_plural = _("Shopping List Items")

    def __str__(self):
        return f"{self.description}: {self.amount}"

    @property
    def safe_link(self):
        """Return link only when it uses http/https with a non-empty host."""
        if not self.link:
            return ''
        from urllib.parse import urlparse
        parsed = urlparse(self.link)
        if parsed.scheme.lower() in ('http', 'https') and parsed.netloc:
            return self.link
        return ''


class BankBalance(models.Model):
    """
    Stores bank balance entries for reconciliation.
    Users input actual bank account values to compare with calculated balance.
    """
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='bank_balances')
    member = models.ForeignKey(FamilyMember, on_delete=models.SET_NULL, null=True, blank=True, related_name='bank_balances')
    description = models.CharField(max_length=255, help_text=_("Description of the bank account"))

    # MoneyField with currency
    amount = MoneyField(
        max_digits=14,
        decimal_places=2,
        default_currency='USD',
        help_text=_("Current bank balance")
    )

    date = models.DateField(default=timezone.localdate, help_text=_("Date of balance check"))
    period_start_date = models.DateField(help_text=_("Period this balance belongs to"))
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-date', 'member']
        indexes = [
            models.Index(fields=['family', 'period_start_date', 'amount_currency'], name='bb_fam_period_curr_idx'),
        ]
    
    def __str__(self):
        member_name = self.member.user.username if self.member else "Family"
        return f"{self.description} - {member_name} - {self.amount} ({self.date})"


class Notification(models.Model):
    """
    Internal notification system.
    Notifies about overdue transactions, overbudget, and new releases.
    """
    NOTIFICATION_TYPES = [
        ('OVERDUE', _('Overdue Transaction')),
        ('OVERDUE_WARNING', _('Upcoming Due Date')),
        ('OVERBUDGET', _('Over Budget')),
        ('NEW_TRANSACTION', _('New Transaction')),
    ]
    
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='notifications')
    member = models.ForeignKey(FamilyMember, on_delete=models.CASCADE, related_name='notifications')
    notification_type = models.CharField(max_length=20, choices=NOTIFICATION_TYPES)
    
    # Optional references to related objects
    transaction = models.ForeignKey(
        'Transaction', 
        on_delete=models.CASCADE, 
        null=True, 
        blank=True,
        related_name='notifications'
    )
    flow_group = models.ForeignKey(
        'FlowGroup', 
        on_delete=models.CASCADE, 
        null=True, 
        blank=True,
        related_name='notifications'
    )
    
    # Notification message
    message = models.TextField()
    
    # URL notification rection
    target_url = models.CharField(max_length=500, blank=True)
    
    # Status control
    is_acknowledged = models.BooleanField(default=False)
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    # Email tracking
    last_email_sent_at = models.DateTimeField(null=True, blank=True)

    # Email unsubscribe tracking
    email_opted_out = models.BooleanField(
        default=False,
        help_text=_("User clicked 'stop receiving emails' for this notification")
    )
    email_opted_out_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("When user opted out of emails for this notification")
    )
    unsubscribe_token = models.CharField(
        max_length=64,
        unique=True,
        blank=True,
        null=True,
        help_text=_("Token for email unsubscribe link")
    )

    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['member', 'is_acknowledged', '-created_at']),
            models.Index(fields=['notification_type', 'is_acknowledged', 'email_opted_out'], name='notif_type_ack_opt_idx'),
            models.Index(fields=['family', 'member', 'notification_type', 'is_acknowledged'], name='notif_fam_mem_type_ack_idx'),
        ]
    
    def __str__(self):
        return f"{self.get_notification_type_display()} - {self.member.user.username} - {'Ack' if self.is_acknowledged else 'New'}"
    
    def acknowledge(self):
        """Marks notification as acknowledged."""
        self.is_acknowledged = True
        self.acknowledged_at = timezone.now()
        self.save()

    def _generate_unsubscribe_token(self):
        """
        Generate a random unsubscribe token for this notification.
        Uses secrets for cryptographically secure random tokens.
        Can be called before save() (doesn't require self.id).
        """
        import secrets

        # Generate 32 bytes (256 bits) of random data, hex encoded = 64 characters
        return secrets.token_hex(32)

    def verify_unsubscribe_token(self, token):
        """
        Verify unsubscribe token using constant-time comparison.
        """
        import hmac

        expected = self.unsubscribe_token
        if not expected or not token or not isinstance(token, str):
            return False
        return hmac.compare_digest(expected, token)

    def save(self, *args, **kwargs):
        # Generate token before first save to avoid second UPDATE inside atomic blocks
        if not self.unsubscribe_token:
            self.unsubscribe_token = self._generate_unsubscribe_token()
        super().save(*args, **kwargs)


class PasswordResetCode(models.Model):
    """
    Stores password reset verification codes.
    Each code is valid for a limited time and can only be used once.
    """
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name='password_reset_codes'
    )
    code = models.CharField(
        max_length=10,
        help_text=_("5-digit verification code sent to user's email")
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    is_used = models.BooleanField(default=False)
    used_at = models.DateTimeField(null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'code', 'is_used']),
            models.Index(fields=['expires_at']),
        ]

    def __str__(self):
        return f"Reset code for {self.user.username} - {'Used' if self.is_used else 'Active'}"

    def is_valid(self):
        """Check if the code is still valid (not expired and not used)."""
        return not self.is_used and timezone.now() < self.expires_at

    def mark_as_used(self, ip_address=None):
        """Mark the code as used."""
        self.is_used = True
        self.used_at = timezone.now()
        if ip_address:
            self.ip_address = ip_address
        self.save()

    @classmethod
    def cleanup_expired(cls):
        """Remove expired codes older than 24 hours."""
        cutoff = timezone.now() - timezone.timedelta(hours=24)
        cls.objects.filter(expires_at__lt=cutoff).delete()


# --- Experimental Amazon Integration Models (v1.9.0) ---

class AmazonConnection(models.Model):
    """Stores an Amazon account connection for a family (experimental v1.9.0)."""

    DOMAIN_CHOICES = [
        ('amazon.ca', 'Amazon Canada (amazon.ca — CAD)'),
        ('amazon.com', 'Amazon US (amazon.com — USD)'),
        ('amazon.com.br', 'Amazon Brasil (amazon.com.br — BRL)'),
    ]

    STATUS_CHOICES = [
        ('NEVER', _('Never synced')),
        ('OK', _('OK')),
        ('AUTH_EXPIRED', _('Session expired')),
        ('OTP_REQUIRED', _('OTP verification required')),
        ('CAPTCHA_REQUIRED', _('CAPTCHA required — import cookies')),
        ('ERROR', _('Error')),
    ]

    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='amazon_connections')
    member = models.ForeignKey(
        FamilyMember,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='amazon_connections',
        help_text=_("Default family member assigned to imported transactions"),
    )
    label = models.CharField(max_length=100, help_text=_("Friendly label for this Amazon account"))
    amazon_domain = models.CharField(max_length=30, choices=DOMAIN_CHOICES, default='amazon.ca')
    currency = models.CharField(max_length=3, default='CAD')

    # Secrets are Fernet-encrypted at rest and NEVER exported in JSON backups
    encrypted_cookies = models.TextField(blank=True, default='')
    encrypted_email = models.TextField(blank=True, default='')
    encrypted_password = models.TextField(blank=True, default='')
    encrypted_otp_secret = models.TextField(blank=True, default='')

    is_active = models.BooleanField(default=True)
    auto_sync_enabled = models.BooleanField(default=False)
    lookback_days = models.PositiveSmallIntegerField(
        default=30,
        validators=[MinValueValidator(1), MaxValueValidator(365)],
    )
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_sync_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='NEVER')
    last_error_message = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['label']

    def __str__(self):
        return f"{self.label} ({self.amazon_domain} - {self.currency})"


class AmazonPaymentMethodMapping(models.Model):
    """Maps an Amazon payment label to a credit card, debit FlowGroup, or ignore."""

    TARGET_CHOICES = [
        ('CREDIT_CARD', _('Credit Card')),
        ('DEBIT', _('Amazon Debit FlowGroup')),
        ('IGNORE', _('Ignore')),
    ]

    connection = models.ForeignKey(
        AmazonConnection,
        on_delete=models.CASCADE,
        related_name='payment_mappings',
    )
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='amazon_payment_mappings')
    raw_label = models.CharField(max_length=150)
    card_brand = models.CharField(max_length=20, blank=True, default='')
    card_last4 = models.CharField(max_length=4, blank=True, default='')
    target_type = models.CharField(max_length=20, choices=TARGET_CHOICES)
    card_name = models.CharField(max_length=100, blank=True, default='')
    card_currency = models.CharField(max_length=3, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['connection', 'raw_label'],
                name='unique_amazon_payment_mapping',
            )
        ]

    def __str__(self):
        return f"{self.raw_label} -> {self.target_type}"


class AmazonSyncItem(models.Model):
    """Staging, audit, and deduplication record for an imported Amazon transaction."""

    STATUS_CHOICES = [
        ('IMPORTED', _('Imported')),
        ('PENDING_LAST_CLOSED', _('Pending (last closed bill)')),
        ('CONFLICT_DUPLICATE', _('Possible duplicate')),
        ('CONFLICT_CURRENCY', _('Currency mismatch')),
        ('CONFLICT_REFUND', _('Refund review required')),
        ('UNMATCHED_PAYMENT', _('Unmapped payment method')),
        ('REFUNDED', _('Refunded / Removed')),
        ('IGNORED', _('Ignored')),
    ]

    connection = models.ForeignKey(
        AmazonConnection,
        on_delete=models.CASCADE,
        related_name='sync_items',
    )
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='amazon_sync_items')
    external_key = models.CharField(max_length=128)
    order_number = models.CharField(max_length=64, db_index=True)
    transaction_date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3)
    is_refund = models.BooleanField(default=False)
    installments_total = models.PositiveSmallIntegerField(default=0)
    installment_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    raw_payment_method = models.CharField(max_length=150, blank=True, default='')
    parsed_brand = models.CharField(max_length=20, blank=True, default='')
    parsed_last4 = models.CharField(max_length=4, blank=True, default='')
    items_summary = models.TextField(blank=True, default='')
    target_card_name = models.CharField(max_length=100, blank=True, default='')
    target_card_currency = models.CharField(max_length=3, blank=True, default='')
    target_bill_period = models.DateField(null=True, blank=True)
    matched_flow_group = models.ForeignKey(
        FlowGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='amazon_sync_items',
    )
    linked_transaction = models.OneToOneField(
        Transaction,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='amazon_sync_item',
    )
    possible_duplicate_transaction = models.ForeignKey(
        Transaction,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='amazon_duplicate_candidates',
    )
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, db_index=True)
    conflict_reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-transaction_date', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['connection', 'external_key'],
                name='unique_amazon_sync_item_key',
            )
        ]
        indexes = [
            models.Index(fields=['family', 'status'], name='amz_family_status_idx'),
            models.Index(
                fields=['family', 'target_card_name', 'target_card_currency', 'status'],
                name='amz_card_queue_idx',
            ),
        ]

    def __str__(self):
        return f"{self.order_number} ({self.status}): {self.amount} {self.currency}"


# --- Simulation Mode Models (strictly isolated sandbox) ---

class Simulation(models.Model):
    """Isolated financial simulation scenario for a family.

    Never referenced by real dashboard, period, recurring, credit-card,
    reconciliation, notification, WebSocket, or investment logic.
    """
    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name='simulations')
    name = models.CharField(max_length=150)
    currency = models.CharField(max_length=3, default='USD')
    source_period_start = models.DateField(null=True, blank=True)
    source_period_label = models.CharField(max_length=100, blank=True, default='')
    created_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_simulations',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-id']
        verbose_name = _("Simulation")
        verbose_name_plural = _("Simulations")

    def __str__(self):
        return f"{self.name} ({self.currency})"


class SimulationFlowGroup(models.Model):
    """Flow group inside a Simulation sandbox (completely decoupled from FlowGroup)."""
    simulation = models.ForeignKey(Simulation, on_delete=models.CASCADE, related_name='flow_groups')
    name = models.CharField(max_length=100)
    group_type = models.CharField(max_length=20, choices=FlowGroup.FLOW_TYPES, default=EXPENSE_MAIN)
    budgeted_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    is_investment = models.BooleanField(default=False)
    is_kids_group = models.BooleanField(default=False)
    realized = models.BooleanField(default=False)
    is_credit_card = models.BooleanField(default=False)
    closed = models.BooleanField(default=False)
    bill_paid = models.BooleanField(default=False)
    due_day = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(31)],
    )
    linked_card = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='linked_groups',
        limit_choices_to={'is_credit_card': True},
    )
    order = models.PositiveIntegerField(default=0, db_index=True)

    class Meta:
        ordering = ['group_type', 'order', 'name']
        unique_together = ('simulation', 'name')
        indexes = [
            models.Index(fields=['simulation', 'group_type'], name='sim_fg_sim_type_idx'),
        ]
        verbose_name = _("Simulation Flow Group")
        verbose_name_plural = _("Simulation Flow Groups")

    @property
    def is_card(self):
        return self.is_credit_card and self.linked_card_id is None

    def __str__(self):
        return f"{self.name} ({self.simulation.name})"


class SimulationTransaction(models.Model):
    """Transaction inside a SimulationFlowGroup (zero FK coupling to real models)."""
    flow_group = models.ForeignKey(
        SimulationFlowGroup,
        on_delete=models.CASCADE,
        related_name='transactions',
    )
    description = models.CharField(max_length=255)
    amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    date = models.DateField(default=timezone.localdate)
    realized = models.BooleanField(default=False)
    member_name = models.CharField(max_length=150, blank=True, default='')
    is_investment_withdrawal = models.BooleanField(default=False)
    source_investment_id = models.PositiveIntegerField(null=True, blank=True)
    order = models.PositiveIntegerField(default=0, db_index=True)

    class Meta:
        ordering = ['order', '-date', 'id']
        indexes = [
            models.Index(fields=['flow_group', 'realized'], name='sim_tx_group_realized_idx'),
        ]
        verbose_name = _("Simulation Transaction")
        verbose_name_plural = _("Simulation Transactions")

    def __str__(self):
        return f"{self.description}: {self.amount}"
