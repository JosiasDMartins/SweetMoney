# finances/forms.py

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from .models import (
    Family, FamilyMember, FamilyConfiguration, FlowGroup,
    Transaction, Investment, ShopList, EXPENSE_MAIN
)
from django.utils.formats import get_format
from django.utils.translation import gettext_lazy as _
from django.forms import modelformset_factory
from djmoney.forms.fields import MoneyField as MoneyFormField

from .utils.currency_utils import get_period_currency


# Lista completa de moedas G20 e BRICS
CURRENCY_CHOICES = [
    ('BRL', 'BRL - Brazilian Real (R$)'),
    ('USD', 'USD - US Dollar ($)'),
    ('EUR', 'EUR - Euro (â‚¬)'),
    ('GBP', 'GBP - British Pound (Â£)'),
    ('JPY', 'JPY - Japanese Yen (Â¥)'),
    ('CNY', 'CNY - Chinese Yuan (Â¥)'),
    ('INR', 'INR - Indian Rupee (â‚¹)'),
    ('RUB', 'RUB - Russian Ruble (â‚½)'),
    ('ZAR', 'ZAR - South African Rand (R)'),
    ('CAD', 'CAD - Canadian Dollar ($)'),
    ('AUD', 'AUD - Australian Dollar ($)'),
    ('MXN', 'MXN - Mexican Peso ($)'),
    ('KRW', 'KRW - South Korean Won (â‚©)'),
    ('TRY', 'TRY - Turkish Lira (â‚º)'),
    ('IDR', 'IDR - Indonesian Rupiah (Rp)'),
    ('SAR', 'SAR - Saudi Riyal (ï·¼)'),
    ('ARS', 'ARS - Argentine Peso ($)'),
    ('EGP', 'EGP - Egyptian Pound (Â£)'),
    ('AED', 'AED - UAE Dirham (Ø¯.Ø¥)'),
    ('ETB', 'ETB - Ethiopian Birr (Br)'),
]


# --- Initial Setup Form (First Time User) ---
class InitialSetupForm(forms.Form):
    """
    Form for the first installation: creates one PARENT user (the account
    the user will log in with, strictly by email) plus the family admin
    account, which is generated automatically with username
    admin_<family_slug>_01 and requires no email.
    """
    # The username of the PARENT user created at setup
    username = forms.CharField(
        max_length=150,
        label='Your Username',
        widget=forms.TextInput(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent',
            'placeholder': 'e.g., john'
        })
    )
    
    email = forms.EmailField(
        required=True,
        label='Email',
        widget=forms.EmailInput(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent',
            'placeholder': 'your@email.com'
        })
    )
    
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent',
            'placeholder': 'Create a password'
        }),
        label='Password',
        min_length=6
    )
    
    confirm_password = forms.CharField(
        widget=forms.PasswordInput(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent',
            'placeholder': 'Confirm your password'
        }),
        label='Confirm Password'
    )
    
    # Family fields
    family_name = forms.CharField(
        max_length=100,
        label='Family Name',
        widget=forms.TextInput(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent',
            'placeholder': 'e.g., Smith Family'
        })
    )
    
    # Configuration fields
    period_type = forms.ChoiceField(
        choices=FamilyConfiguration.PERIOD_TYPES,
        initial='M',
        label='Period Type',
        widget=forms.RadioSelect(attrs={'class': 'form-radio'})
    )
    
    starting_day = forms.IntegerField(
        initial=1,
        min_value=1,
        max_value=31,
        label='Starting Day of Month',
        widget=forms.NumberInput(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent',
            'placeholder': '1-31'
        })
    )
    
    base_date = forms.DateField(
        required=False,
        label='Base Date for Bi-weekly/Weekly Cycles',
        widget=forms.DateInput(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent',
            'type': 'date'
        })
    )
    
    # SeleÃ§Ã£o de moeda base
    base_currency = forms.ChoiceField(
        choices=CURRENCY_CHOICES,
        initial='BRL',
        label='Base Currency',
        widget=forms.Select(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent'
        })
    )
    
    def clean_username(self):
        # Setup only runs on an empty database, so the only uniqueness rule
        # that matters is that the PARENT username does not collide with the
        # generated admin username pattern.
        username = self.cleaned_data.get('username', '')
        if username.lower() == 'admin' or username.lower().startswith('admin_'):
            raise forms.ValidationError("This username is reserved for admin accounts.")
        return username
    
    def clean_password(self):
        password = self.cleaned_data.get('password') or ''
        try:
            validate_password(password)
        except DjangoValidationError as exc:
            raise forms.ValidationError(exc.messages)
        return password

    def clean_email(self):
        email = self.cleaned_data.get('email')
        if email:
            UserModel = get_user_model()
            if UserModel.objects.filter(email__iexact=email).exists():
                raise forms.ValidationError("An account with this email already exists.")
        return email
    
    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get('password')
        confirm_password = cleaned_data.get('confirm_password')
        
        if password and confirm_password:
            if password != confirm_password:
                raise forms.ValidationError("Passwords do not match.")
        
        return cleaned_data

    
# --- Configuration Form ---
class FamilyConfigurationForm(forms.ModelForm):
    starting_day = forms.IntegerField(
        min_value=1,
        max_value=31,
        widget=forms.NumberInput(attrs={'class': 'form-input', 'min': '1', 'max': '31'}),
    )

    # Override base_date to make it not required (conditionally required in clean())
    base_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'class': 'form-input', 'type': 'date'})
    )

    base_currency = forms.ChoiceField(
        choices=CURRENCY_CHOICES,
        label='Base Currency',
        widget=forms.Select(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-700 text-gray-900 dark:text-white focus:ring-2 focus:ring-teal-500 focus:border-transparent'
        })
    )

    class Meta:
        model = FamilyConfiguration
        fields = ['starting_day', 'period_type', 'base_date', 'base_currency', 'bank_reconciliation_tolerance']
        widgets = {
            'starting_day': forms.NumberInput(attrs={'class': 'form-input'}),
            'period_type': forms.RadioSelect(choices=FamilyConfiguration.PERIOD_TYPES),
            'bank_reconciliation_tolerance': forms.NumberInput(attrs={
                'class': 'w-full px-4 py-3 border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-700 text-gray-900 dark:text-white focus:ring-2 focus:ring-teal-500 focus:border-transparent',
                'step': '0.01',
                'min': '0.01',
                'max': '100.00',
                'placeholder': '5.00'
            }),
        }

    def clean(self):
        """
        Custom validation to make base_date conditionally required based on period_type.
        - Monthly (M): base_date is NOT required (uses starting_day instead)
        - Weekly (W) and Bi-weekly (B): base_date IS required
        """
        from django.utils import timezone
        cleaned_data = super().clean()
        period_type = cleaned_data.get('period_type')
        base_date = cleaned_data.get('base_date')

        print(f"[DEBUG PERIOD] [FamilyConfigurationForm.clean] period_type={period_type}, base_date={base_date}")

        # For Weekly and Bi-weekly periods, base_date is required
        # If not provided, auto-fill with today's date
        if period_type in ['W', 'B'] and not base_date:
            cleaned_data['base_date'] = timezone.localdate()
            print(f"[DEBUG PERIOD] [FamilyConfigurationForm.clean] Auto-filling base_date with today for W/B period")

        # For Monthly periods, if base_date is empty, set it to today (it won't be used anyway)
        # We need to provide a value because the model field doesn't allow NULL
        if period_type == 'M' and not base_date:
            cleaned_data['base_date'] = timezone.localdate()
            print(f"[DEBUG PERIOD] [FamilyConfigurationForm.clean] Setting base_date to today for Monthly period (not used)")

        return cleaned_data

# --- FlowGroup Form ---
class FlowGroupForm(forms.ModelForm):
    # Override budgeted_amount to use text input with money mask
    budgeted_amount = forms.DecimalField(
        max_digits=14,
        decimal_places=2,
        required=True,
        widget=forms.TextInput(attrs={
            'class': 'w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2 text-right',
            'data-field': 'amount',
            'data-raw-decimal': 'true',
            'inputmode': 'decimal',
            'placeholder': '0.00'
        }),
        label='Budgeted Amount'
    )
    
    # Add field for selecting ONLY PARENTS for Shared groups (exclude ADMIN)
    assigned_members = forms.ModelMultipleChoiceField(
        queryset=FamilyMember.objects.none(),  # Will be set in __init__
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'members-checkbox'}),
        label='Assign Members (Parents)'
    )
    
    # Add field for selecting children (will be populated dynamically)
    assigned_children = forms.ModelMultipleChoiceField(
        queryset=FamilyMember.objects.none(),  # Will be set in __init__
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'kids-checkbox'}),
        label='Assign Children'
    )
    
    # Card link for credit-card expense groups (options set in __init__)
    linked_card = forms.ModelChoiceField(
        queryset=FlowGroup.objects.none(),
        required=False,
        empty_label='---------',
        widget=forms.Select(attrs={
            'class': 'w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2',
            'id': 'id_linked_card'
        }),
        label='Credit Card'
    )

    # Day of the month the card bill closes (card containers only)
    due_day = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=28,
        label='Bill closing day',
        widget=forms.NumberInput(attrs={
            'class': 'w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2 text-right',
            'placeholder': '1-28',
        }),
    )

    card_last4 = forms.CharField(
        required=False,
        max_length=4,
        label='Last 4 digits',
        widget=forms.TextInput(attrs={
            'class': 'w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2 text-center tracking-widest',
            'placeholder': '1234',
            'maxlength': '4',
            'inputmode': 'numeric',
            'pattern': '[0-9]{4}',
        }),
    )

    card_brand = forms.ChoiceField(
        required=False,
        choices=FlowGroup.CARD_BRAND_CHOICES,
        label='Card brand',
        widget=forms.Select(attrs={
            'class': 'w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2',
        }),
    )

    class Meta:
        model = FlowGroup
        fields = [
            'name', 'budgeted_amount', 'is_shared', 'is_kids_group', 'is_investment',
            'is_credit_card', 'is_amazon', 'assigned_members', 'assigned_children',
            'linked_card', 'due_day', 'card_last4', 'card_brand',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'w-full border rounded-lg bg-white dark:bg-gray-700 border-slate-300 dark:border-slate-600 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2'}),
            'is_shared': forms.CheckboxInput(attrs={'class': 'shared-checkbox'}),
            'is_kids_group': forms.CheckboxInput(attrs={'class': 'kids-checkbox'}),
            'is_investment': forms.CheckboxInput(attrs={'class': 'investment-checkbox'}),
            'is_credit_card': forms.CheckboxInput(attrs={'class': 'credit-card-checkbox'}),
            'is_amazon': forms.CheckboxInput(attrs={'class': 'amazon-checkbox'}),
        }
    
    def __init__(self, *args, **kwargs):
        self.family = kwargs.pop('family', None)
        self.period = kwargs.pop('period', None)
        # Currency silo used for the duplicate-name validation (v1.8.0):
        # group names only collide inside the same currency silo.
        self.currency = kwargs.pop('currency', None)
        super().__init__(*args, **kwargs)

        # Keep placeholder localized while keeping POST value unlocalized dot-decimal
        decimal_sep = get_format('DECIMAL_SEPARATOR')
        self.fields['budgeted_amount'].widget.attrs['placeholder'] = f'0{decimal_sep}00'
        
        # If editing existing FlowGroup, populate with current amount value (extract from Money)
        # CRITICAL: This must happen AFTER super().__init__ to override Django's automatic population
        if self.instance and self.instance.pk:
            budgeted = self.instance.budgeted_amount
            if budgeted is not None:
                if hasattr(budgeted, 'amount'):
                    # Extract numeric value from Money object
                    amount_value = budgeted.amount
                else:
                    amount_value = budgeted
                
                # Force the value into the field's widget
                self.fields['budgeted_amount'].initial = amount_value
                # Also set it in the form's data if it's bound
                if self.data.get('budgeted_amount') is None and not self.is_bound:
                    self.initial['budgeted_amount'] = amount_value
        
        # Populate members (ONLY PARENTS, exclude ADMIN) queryset if family is provided
        # Admins don't need to be in assigned_members since they have access to everything
        if self.family:
            self.fields['assigned_members'].queryset = FamilyMember.objects.filter(
                family=self.family,
                role='PARENT'  # Only PARENT, not ADMIN
            ).select_related('user').order_by('user__username')

            # Populate children queryset if family is provided
            self.fields['assigned_children'].queryset = FamilyMember.objects.filter(
                family=self.family,
                role='CHILD'
            ).select_related('user').order_by('user__username')

        # Cards available for linking: card containers of the same family/period/currency silo
        linked_qs = FlowGroup.objects.filter(
            is_credit_card=True,
            linked_card__isnull=True
        )
        if self.family:
            linked_qs = linked_qs.filter(family=self.family)
        if self.period:
            linked_qs = linked_qs.filter(period_start_date=self.period)
        silo_curr = self._silo_currency()
        if self.family and silo_curr:
            from .utils.currency_utils import flowgroup_currency_q
            linked_qs = linked_qs.filter(flowgroup_currency_q(self.family, silo_curr))
        if self.instance and self.instance.pk:
            linked_qs = linked_qs.exclude(pk=self.instance.pk)
        self.fields['linked_card'].queryset = linked_qs.order_by('name')

    def clean(self):
        """linked_card only applies to credit-card groups of the same period."""
        cleaned_data = super().clean()
        linked_card = cleaned_data.get('linked_card')
        is_credit_card = cleaned_data.get('is_credit_card')

        if not is_credit_card:
            cleaned_data['linked_card'] = None
        elif linked_card is not None:
            if not linked_card.is_credit_card or linked_card.linked_card_id is not None:
                self.add_error('linked_card', _('Invalid credit card selected.'))
            elif self.family and linked_card.family_id != self.family.id:
                self.add_error('linked_card', _('Credit card must belong to the same family.'))
            elif self.period and linked_card.period_start_date != self.period:
                self.add_error('linked_card', _('Credit card must belong to the same period.'))

        # Only card containers carry a due day and card identifiers
        is_card_container = bool(is_credit_card and cleaned_data.get('linked_card') is None)
        if not is_card_container:
            cleaned_data['due_day'] = None
            cleaned_data['card_last4'] = ''
            cleaned_data['card_brand'] = ''
        else:
            raw_last4 = (cleaned_data.get('card_last4') or '').strip()
            if raw_last4 and (len(raw_last4) != 4 or not raw_last4.isdigit()):
                self.add_error('card_last4', _('Last 4 digits must be exactly 4 numeric digits.'))
            cleaned_data['card_last4'] = raw_last4

        # Amazon FlowGroup validation (v1.9.0)
        is_amazon = bool(cleaned_data.get('is_amazon'))
        if is_amazon:
            if is_credit_card or cleaned_data.get('is_kids_group') or cleaned_data.get('is_investment'):
                self.add_error(
                    'is_amazon',
                    _('Amazon FlowGroup cannot be combined with Credit Card, Kids, or Investment.'),
                )
            elif self.family and self.period:
                from .utils.currency_utils import flowgroup_currency_q
                silo_curr = self._silo_currency()
                dup_amazon = FlowGroup.objects.filter(
                    family=self.family,
                    period_start_date=self.period,
                    is_amazon=True,
                )
                if silo_curr:
                    dup_amazon = dup_amazon.filter(flowgroup_currency_q(self.family, silo_curr))
                if self.instance and self.instance.pk:
                    dup_amazon = dup_amazon.exclude(pk=self.instance.pk)
                if dup_amazon.exists():
                    self.add_error(
                        'is_amazon',
                        _('An Amazon FlowGroup already exists for this period and currency.'),
                    )
        return cleaned_data

    def _silo_currency(self):
        """Currency silo for the duplicate-name check (v1.8.0).

        Explicit ``currency`` kwarg wins; otherwise the edited group's own
        silo (legacy empty rows resolve to their period's currency, matching
        the value the view stamps on save).
        """
        if self.currency:
            return self.currency
        if self.instance and self.instance.pk:
            if self.instance.currency:
                return self.instance.currency
            if self.instance.period_start_date:
                return get_period_currency(self.family, self.instance.period_start_date)
        return ''

    def clean_name(self):
        """Validate that FlowGroup name is unique within silo + period.

        Group names only collide inside the same currency silo (v1.8.0):
        the same name is allowed across different currencies of a period.
        """
        from django.utils.translation import gettext as _
        name = self.cleaned_data.get('name')

        if not name:
            return name

        # Get period_start_date from instance
        if self.instance and self.instance.period_start_date:
            period_start = self.instance.period_start_date
        else:
            # For new FlowGroups, we can't validate here as period is set in view
            # Validation will happen in the view
            return name

        # Check if another FlowGroup with same name exists in the same
        # period AND the same currency silo
        duplicate_check = FlowGroup.objects.filter(
            family=self.family,
            name=name,
            period_start_date=period_start,
            currency=self._silo_currency()
        )

        # Exclude current instance if editing
        if self.instance and self.instance.pk:
            duplicate_check = duplicate_check.exclude(pk=self.instance.pk)

        if duplicate_check.exists():
            raise forms.ValidationError(
                _("A Flow Group with the name '%(name)s' already exists in this period.") % {'name': name}
            )

        return name

# --- Transaction Form (for spreadsheet-like editing) ---
class TransactionForm(forms.ModelForm):
    class Meta:
        model = Transaction
        fields = ['description', 'amount', 'date']
        widgets = {
            'description': forms.TextInput(attrs={'class': 'editable-cell', 'placeholder': 'Description'}),
            # amount Ã© MoneyField - widget automÃ¡tico
            'amount': forms.NumberInput(attrs={'class': 'editable-cell', 'placeholder': 'Amount'}),
            'date': forms.DateInput(attrs={'class': 'editable-cell', 'type': 'date'}),
        }

TransactionFormSet = modelformset_factory(
    Transaction, 
    form=TransactionForm, 
    extra=1, # Always show one empty row for adding new
    can_delete=True
)

# --- Investment Form ---
class InvestmentForm(forms.ModelForm):
    class Meta:
        model = Investment
        fields = ['name', 'balance']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-input', 'placeholder': 'e.g., Stocks, Savings Account'}),
            # balance is a MoneyField - automatic widget
            'balance': forms.NumberInput(attrs={'class': 'form-input', 'placeholder': '0.00'}),
        }


# --- ShopList Form ---
class ShopListForm(forms.ModelForm):
    assigned_members = forms.ModelMultipleChoiceField(
        queryset=FamilyMember.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'members-checkbox'}),
        label=_('Share with')
    )
    # Per-record currency (v1.8.0): choices restricted to the family's
    # enabled currencies in __init__; server-side validated in clean_currency.
    currency = forms.ChoiceField(
        choices=[],
        required=True,
        label=_('Currency'),
        widget=forms.Select(attrs={
            'class': 'w-full border rounded-lg bg-white dark:bg-gray-700 '
                     'border-slate-300 dark:border-slate-600 focus:ring-primary '
                     'focus:border-primary text-slate-800 dark:text-slate-200 p-2'
        })
    )

    class Meta:
        model = ShopList
        fields = ['name', 'is_shared', 'assigned_members', 'currency']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'w-full border rounded-lg bg-white dark:bg-gray-700 '
                         'border-slate-300 dark:border-slate-600 focus:ring-primary '
                         'focus:border-primary text-slate-800 dark:text-slate-200 p-2'
            }),
            'is_shared': forms.CheckboxInput(attrs={'class': 'shared-checkbox'}),
        }

    def __init__(self, *args, **kwargs):
        self.family = kwargs.pop('family', None)
        self.current_member = kwargs.pop('current_member', None)
        default_currency = kwargs.pop('default_currency', None)
        super().__init__(*args, **kwargs)
        if self.family:
            from .utils.currency_utils import get_family_currencies
            codes = list(get_family_currencies(self.family))
            self.fields['currency'].choices = [(code, code) for code in codes]
            if default_currency:
                self.fields['currency'].initial = default_currency
            self.fields['assigned_members'].queryset = FamilyMember.objects.filter(
                family=self.family
            ).exclude(
                user=self.current_member.user
            ).select_related('user').order_by('user__username')
        else:
            from .utils.currency_utils import _all_currency_codes
            self.fields['currency'].choices = [(c, c) for c in _all_currency_codes()]

    def clean_currency(self):
        code = self.cleaned_data.get('currency') or ''
        if self.family:
            from .utils.currency_utils import is_valid_family_currency
            if not is_valid_family_currency(self.family, code):
                raise forms.ValidationError(_('Invalid currency for this family.'))
        return code

    def clean_name(self):
        name = self.cleaned_data.get('name')
        if not name:
            return name
        duplicate_check = ShopList.objects.filter(
            family=self.family,
            name=name
        )
        if self.instance and self.instance.pk:
            duplicate_check = duplicate_check.exclude(pk=self.instance.pk)
        if duplicate_check.exists():
            raise forms.ValidationError(
                _("A list with the name '%(name)s' already exists.") % {'name': name}
            )
        return name


# --- Member Management Form ---
class FamilyMemberForm(forms.ModelForm):
    # This form is for updating an existing member's role
    class Meta:
        model = FamilyMember
        fields = ['role']
        widgets = {
            'role': forms.Select(attrs={'class': 'form-select'}),
        }

# Simplified form to link an existing user by email
class AddMemberForm(forms.Form):
    email = forms.EmailField(
        label='Email Address',
        widget=forms.EmailInput(attrs={'class': 'form-input'})
    )
    role = forms.ChoiceField(
        choices=FamilyMember.ROLES,
        widget=forms.Select(attrs={'class': 'form-select'})
    )

# Form to create a new User and FamilyMember in one go
class NewUserAndMemberForm(forms.Form):
    """
    Form for an administrator to create a new user and family member, 
    allowing username, password, and an optional email.
    """
    ROLES = FamilyMember.ROLES
    
    username = forms.CharField(
        label=_('Username (User ID)'),
        max_length=150,
        widget=forms.TextInput(attrs={'class': 'w-full border rounded-lg bg-background-light dark:bg-background-dark border-slate-300 dark:border-slate-700 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2', 'required': True})
    )
    email = forms.EmailField(
        label=_('Email'),
        required=True,
        widget=forms.EmailInput(attrs={'class': 'w-full border rounded-lg bg-background-light dark:bg-background-dark border-slate-300 dark:border-slate-700 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2', 'required': True})
    )
    password = forms.CharField(
        label=_('Password'),
        widget=forms.PasswordInput(attrs={'class': 'w-full border rounded-lg bg-background-light dark:bg-background-dark border-slate-300 dark:border-slate-700 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2', 'required': True})
    )
    role = forms.ChoiceField(
        label=_('Role'),
        choices=ROLES,
        initial='PARENT',
        widget=forms.Select(attrs={'class': 'w-full border rounded-lg bg-background-light dark:bg-background-dark border-slate-300 dark:border-slate-700 focus:ring-primary focus:border-primary text-slate-800 dark:text-slate-200 p-2', 'required': True})
    )
    
    def clean_username(self):
        username = self.cleaned_data['username']
        # Usernames may repeat across families; only the technical admin
        # pattern (admin / admin_<family_slug>_<NN>) is reserved globally.
        lowered = username.lower()
        if lowered == 'admin' or lowered.startswith('admin_'):
            raise forms.ValidationError("This username is reserved for admin accounts.")
        return username

    def clean_password(self):
        password = self.cleaned_data.get('password') or ''
        try:
            validate_password(password)
        except DjangoValidationError as exc:
            raise forms.ValidationError(exc.messages)
        return password

    def clean_email(self):
        from .utils_user import email_taken_by_non_admin
        email = self.cleaned_data.get('email')
        if not email:
            raise forms.ValidationError("Email is required.")
        if email_taken_by_non_admin(email):
            raise forms.ValidationError("An account with this email address already exists.")
        return email


# --- Email Authentication Form (login is strictly by email) ---
class EmailAuthenticationForm(AuthenticationForm):
    """
    Login form that identifies the account by email instead of username.
    Usernames may repeat across families and therefore cannot uniquely
    identify an account.
    """
    username = forms.EmailField(
        label=_('Email'),
        widget=forms.EmailInput(attrs={
            'class': 'w-full px-4 py-3 border border-gray-300 rounded-lg focus:ring-2 focus:ring-teal-500 focus:border-transparent',
            'placeholder': 'your@email.com',
            'autofocus': True,
        })
    )

    error_messages = {
        'invalid_login': _(
            "Please enter a correct email and password. Note that the admin "
            "account cannot log in directly."
        ),
        'inactive': _("This account is inactive."),
    }
