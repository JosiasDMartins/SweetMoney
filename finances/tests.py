"""
Tests for SweetMoney Application

Includes tests for Celery tasks, notification functionality and the
v1.8.1 credit-card bill-cycle payment registry.
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.core.mail import outbox
from djmoney.money import Money

from finances.models import (
    Family, FamilyConfiguration, FamilyMember, Notification, FlowGroup,
    Transaction, CreditCardBillPayment, Period, SystemVersion,
)
from finances.utils.credit_card_utils import (
    get_card_mode, uses_cycle_model, get_payable_bills,
    set_bill_payments, build_card_cycle_context, get_card_expense_totals,
    get_card_bill_total, migrate_credit_cards_to_cycle_model,
    get_family_card_migration_options, apply_credit_card_cycle_boundary,
)
from finances.tasks import (
    send_daily_notification_emails,
    send_overdue_email_resend,
    debug_celery_task,
    create_overdue_notifications_task,
    create_overbudget_notifications_task,
)


User = get_user_model()


class CeleryTasksTest(TestCase):
    """Test Celery background tasks."""

    def setUp(self):
        """Set up test data."""
        # Create test user and family
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.family = Family.objects.create(name='Test Family')
        self.member = FamilyMember.objects.create(
            family=self.family,
            user=self.user,
            role='ADMIN'
        )

    def test_debug_celery_task(self):
        """Test that the debug Celery task executes successfully."""
        result = debug_celery_task()
        self.assertIn('task_id', result)
        self.assertIn('timestamp', result)
        self.assertIn('message', result)
        self.assertEqual(result['message'], 'Celery is working correctly!')

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_send_daily_notification_emails_empty(self):
        """Test daily notification task with no notifications."""
        result = send_daily_notification_emails()
        self.assertIsInstance(result, dict)
        self.assertIn('families_processed', result)
        self.assertEqual(result['overdue_emails_resent'], 0)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_send_overdue_email_resend_empty(self):
        """Test overdue email resend with no notifications."""
        result = send_overdue_email_resend()
        self.assertIsInstance(result, int)
        self.assertEqual(result, 0)

    def test_create_overdue_notifications_task(self):
        """Test creating overdue notifications via Celery task."""
        result = create_overdue_notifications_task(self.family.id, self.member.id)
        self.assertIsInstance(result, int)
        # Should return count of created notifications (0 with no data)

    def test_create_overbudget_notifications_task(self):
        """Test creating overbudget notifications via Celery task."""
        result = create_overbudget_notifications_task(self.family.id, self.member.id)
        self.assertIsInstance(result, int)
        # Should return count of created notifications (0 with no data)


class CeleryConfigurationTest(TestCase):
    """Test Celery configuration."""

    def test_celery_settings_exist(self):
        """Test that Celery settings are configured."""
        from django.conf import settings

        self.assertTrue(hasattr(settings, 'CELERY_BROKER_URL'))
        self.assertTrue(hasattr(settings, 'CELERY_RESULT_BACKEND'))
        self.assertTrue(hasattr(settings, 'CELERY_BEAT_SCHEDULE'))

    def test_celery_beat_schedule_configured(self):
        """Test that Celery Beat schedule is configured."""
        from django.conf import settings

        schedule = settings.CELERY_BEAT_SCHEDULE
        self.assertIsInstance(schedule, dict)
        self.assertIn('send-daily-notification-emails', schedule)

        task_config = schedule['send-daily-notification-emails']
        self.assertEqual(task_config['task'], 'finances.tasks.send_daily_notification_emails')
        self.assertIn('schedule', task_config)


class NotificationUtilsTest(TestCase):
    """Test notification utility functions."""

    def setUp(self):
        """Set up test data."""
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123',
            email_notifications_enabled=True
        )
        self.family = Family.objects.create(name='Test Family')
        self.member = FamilyMember.objects.create(
            family=self.family,
            user=self.user,
            role='ADMIN'
        )

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_send_notification_email(self):
        """Test sending a notification email."""
        from finances.utils.notifications_utils import send_notification_email

        # Create a test notification
        notification = Notification.objects.create(
            family=self.family,
            member=self.member,
            notification_type='OVERDUE',
            message='Test overdue message'
        )

        # Clear email outbox
        outbox.clear()

        # Send email
        result = send_notification_email(self.member, notification)

        # Check email was sent
        self.assertTrue(result)
        self.assertEqual(len(outbox), 1)
        self.assertIn('SweetMoney', outbox[0].subject)
        self.assertEqual(outbox[0].to, [self.user.email])

    def test_check_member_access_to_flow_group(self):
        """Test FlowGroup access checking."""
        from finances.utils.notifications_utils import check_member_access_to_flow_group
        from finances.models import FlowGroup

        # Create a FlowGroup owned by the user
        flow_group = FlowGroup.objects.create(
            family=self.family,
            name='Test Group',
            owner=self.user,
            group_type='EXPENSE_MAIN'
        )

        # Admin should have access
        self.assertTrue(check_member_access_to_flow_group(self.member, flow_group))


class CreditCardBillPaymentTest(TestCase):
    """v1.8.2 current-cycle-only migration, safe recurrence, and Paid toggle.

    Covers all 5 acceptance criteria:
    1. Only the current cycle is migrated; older periods keep v1.7.X CLOSED mode.
    2. Cycle isolation: each cycle shows only its own items (no carryover).
    3. Migration disables recurrence on previous-period card items and copies
       previously fixed items to the current cycle with adjusted dates and
       is_fixed=False.
    4. Paid toggle alternates transparent/green, supports single/multiple bills
       and reversal, and accounts payments in the period of payment.
    5. Paid bills are identified in the UI and clickable to open directly,
       automatically switching the selected period.
    """

    DUE_DAY = 25

    def setUp(self):
        from django.utils import timezone
        from finances.context_processors import VERSION
        from finances.models import FLOW_TYPE_INCOME

        SystemVersion.objects.create(version=VERSION)

        self.today = timezone.localdate()
        self.user = User.objects.create_user(
            username='paytest', email='pay@example.com', password='testpass123')
        self.family = Family.objects.create(name='Pay Family')
        self.config = FamilyConfiguration.objects.create(
            family=self.family,
            period_type='M',
            starting_day=1,
            base_currency='USD',
            card_cycle_start=None,
        )
        self.member = FamilyMember.objects.create(
            family=self.family, user=self.user, role='PARENT')

        self.child_user = User.objects.create_user(
            username='paychild', email='child@example.com', password='testpass123')
        self.child_member = FamilyMember.objects.create(
            family=self.family, user=self.child_user, role='CHILD')

        self.p0 = date(self.today.year, self.today.month, 1)
        self.p_minus_1 = self._shift_month(self.p0, -1)
        self.p_minus_2 = self._shift_month(self.p0, -2)
        self.p1 = self._shift_month(self.p0, 1)
        self.p2 = self._shift_month(self.p0, 2)

        for p_start in (self.p_minus_2, self.p_minus_1, self.p0, self.p1, self.p2):
            Period.objects.create(
                family=self.family,
                start_date=p_start,
                end_date=self._month_end(p_start),
                period_type='M',
                currency='USD',
            )
            income_grp = FlowGroup.objects.create(
                family=self.family,
                name='Income',
                owner=self.user,
                group_type=FLOW_TYPE_INCOME,
                period_start_date=p_start,
                currency='USD',
            )
            Transaction.objects.create(
                flow_group=income_grp,
                description='Salary',
                amount=Money('2000.00', 'USD'),
                date=p_start,
                realized=True,
                member=self.member,
            )

        # Configure family so p0+ are in cycle mode and p_minus_1/p_minus_2 are legacy
        self.config.card_cycle_start = self.p0
        self.config.save(update_fields=['card_cycle_start'])

        self.card_p0 = FlowGroup.objects.create(
            family=self.family, name='Test Card', owner=self.user,
            is_credit_card=True, due_day=self.DUE_DAY,
            is_recurring=True, period_start_date=self.p0, currency='USD')
        self.card_p1 = FlowGroup.objects.create(
            family=self.family, name='Test Card', owner=self.user,
            is_credit_card=True, due_day=self.DUE_DAY,
            is_recurring=True, period_start_date=self.p1, currency='USD')
        self.card_p2 = FlowGroup.objects.create(
            family=self.family, name='Test Card', owner=self.user,
            is_credit_card=True, due_day=self.DUE_DAY,
            is_recurring=True, period_start_date=self.p2, currency='USD')

    # --- helpers -------------------------------------------------------

    def _shift_month(self, base_date, delta):
        total_months = base_date.year * 12 + (base_date.month - 1) + delta
        year = total_months // 12
        month = (total_months % 12) + 1
        return date(year, month, 1)

    def _month_end(self, month_start):
        import calendar
        last_day = calendar.monthrange(month_start.year, month_start.month)[1]
        return date(month_start.year, month_start.month, last_day)

    def _card_expense(self, group, day, amount, currency='USD', is_fixed=False, realized=False):
        return Transaction.objects.create(
            description=f'Expense {amount}',
            amount=Money(amount, currency),
            date=date(group.period_start_date.year, group.period_start_date.month, day),
            flow_group=group,
            member=self.member,
            is_fixed=is_fixed,
            realized=realized,
        )

    def _set_payments(self, card=None, bill_periods=None, paid_in=None):
        card = card or self.card_p1
        paid_in = paid_in or self.p1
        return self.client.post(
            reverse('mark_credit_card_bill_paid_ajax'),
            data=json.dumps({
                'card_id': card.id,
                'paid_in_period': paid_in.isoformat(),
                'bill_periods': [d.isoformat() for d in (bill_periods or [])],
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )

    def _balance_for(self, period_start, currency='USD'):
        from finances.views.views_utils import get_balance_summary
        members = FamilyMember.objects.filter(family=self.family)
        return get_balance_summary(
            self.family, self.member, members,
            period_start, self._month_end(period_start), currency=currency,
        )['summary_totals']

    # --- 1 & 3. Migration scope, legacy mode & safe recurrence ---------

    def test_migration_only_current_cycle_and_safe_recurrence(self):
        """Migration marks card_cycle_start=current without modifying any existing card data."""
        mig_user = User.objects.create_user(
            username='miguser', email='mig@example.com', password='testpass123')
        mig_family = Family.objects.create(name='Mig Family')
        mig_cfg = FamilyConfiguration.objects.create(
            family=mig_family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_start=None,
        )
        mig_member = FamilyMember.objects.create(
            family=mig_family, user=mig_user, role='PARENT')

        # Create P-2 and P-1 (existing credit card data before migration)
        legacy_p2 = FlowGroup.objects.create(
            family=mig_family, name='LegacyCard', owner=mig_user,
            is_credit_card=True, is_recurring=True, closed=True, due_day=10,
            period_start_date=self.p_minus_2, currency='USD',
        )
        Transaction.objects.create(
            flow_group=legacy_p2, description='Old item',
            amount=Money('50.00', 'USD'), date=self.p_minus_2.replace(day=5),
            realized=True, is_fixed=True, member=mig_member,
        )
        legacy_p1 = FlowGroup.objects.create(
            family=mig_family, name='LegacyCard', owner=mig_user,
            is_credit_card=True, is_recurring=True, closed=False, due_day=10,
            period_start_date=self.p_minus_1, currency='USD',
        )
        tx_fixed = Transaction.objects.create(
            flow_group=legacy_p1, description='Streaming',
            amount=Money('39.90', 'USD'), date=self.p_minus_1.replace(day=15),
            realized=False, is_fixed=True, member=mig_member,
        )
        Transaction.objects.create(
            flow_group=legacy_p1, description='One-off',
            amount=Money('100.00', 'USD'), date=self.p_minus_1.replace(day=18),
            realized=False, is_fixed=False, member=mig_member,
        )

        summary = migrate_credit_cards_to_cycle_model(
            today=self.p0,
            family_qs=Family.objects.filter(id=mig_family.id),
        )
        self.assertEqual(summary['families_migrated'], 1)
        self.assertEqual(summary['items_copied'], 0)
        self.assertEqual(summary['fixed_disabled'], 0)

        mig_cfg.refresh_from_db()
        self.assertTrue(mig_cfg.card_cycle_migrated)
        self.assertEqual(mig_cfg.card_cycle_start, self.p0)
        self.assertEqual(get_card_mode(mig_family, self.p_minus_2), 'legacy')
        self.assertEqual(get_card_mode(mig_family, self.p_minus_1), 'legacy')
        self.assertEqual(get_card_mode(mig_family, self.p0), 'cycle')
        self.assertEqual(get_card_mode(mig_family, self.p1), 'cycle')

        # Existing card groups and transactions remain 100% untouched
        legacy_p1.refresh_from_db()
        legacy_p2.refresh_from_db()
        tx_fixed.refresh_from_db()
        self.assertTrue(tx_fixed.is_fixed)
        self.assertTrue(legacy_p1.is_recurring)
        self.assertEqual(legacy_p1.due_day, 10)
        self.assertEqual(legacy_p2.due_day, 10)
        self.assertFalse(FlowGroup.objects.filter(
            family=mig_family, name='LegacyCard', period_start_date=self.p0).exists())
        self.assertEqual(Transaction.objects.filter(flow_group=legacy_p1).count(), 2)

        # Idempotent re-run skips already-migrated families
        summary2 = migrate_credit_cards_to_cycle_model(
            today=self.p0,
            family_qs=Family.objects.filter(id=mig_family.id),
        )
        self.assertEqual(summary2['families_migrated'], 0)
        self.assertEqual(Transaction.objects.filter(flow_group=legacy_p1).count(), 2)

    def test_migration_deduplicates_preexisting_replicated_fixed_items(self):
        """Migration leaves pre-existing current-period card groups and items untouched."""
        mig_user = User.objects.create_user(
            username='dedupuser', email='dedup@example.com', password='testpass123')
        mig_family = Family.objects.create(name='Dedup Family')
        mig_cfg = FamilyConfiguration.objects.create(
            family=mig_family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_start=None,
        )
        mig_member = FamilyMember.objects.create(
            family=mig_family, user=mig_user, role='PARENT')

        prev_card = FlowGroup.objects.create(
            family=mig_family, name='CardX', owner=mig_user,
            is_credit_card=True, is_recurring=True,
            period_start_date=self.p_minus_1, currency='USD',
        )
        Transaction.objects.create(
            flow_group=prev_card, description='Gym',
            amount=Money('90.00', 'USD'), date=self.p_minus_1.replace(day=10),
            is_fixed=True, member=mig_member,
        )
        curr_card = FlowGroup.objects.create(
            family=mig_family, name='CardX', owner=mig_user,
            is_credit_card=True, is_recurring=True,
            period_start_date=self.p0, currency='USD',
        )
        preexisting = Transaction.objects.create(
            flow_group=curr_card, description='Gym',
            amount=Money('90.00', 'USD'), date=self.p0.replace(day=10),
            is_fixed=True, member=mig_member,
        )

        migrate_credit_cards_to_cycle_model(
            today=self.p0,
            family_qs=Family.objects.filter(id=mig_family.id),
        )
        mig_cfg.refresh_from_db()
        preexisting.refresh_from_db()
        self.assertEqual(mig_cfg.card_cycle_start, self.p0)
        self.assertTrue(preexisting.is_fixed)
        self.assertEqual(Transaction.objects.filter(flow_group=curr_card).count(), 1)

    def test_legacy_period_preserves_v17_closed_behavior_and_ui(self):
        """Legacy periods (< card_cycle_start) use CLOSED button and v1.7.X expenses."""
        legacy_card = FlowGroup.objects.create(
            family=self.family, name='Old Card', owner=self.user,
            is_credit_card=True, closed=False,
            period_start_date=self.p_minus_1, currency='USD',
        )
        tx = self._card_expense(legacy_card, 12, '125.00', realized=False)

        self.client.force_login(self.user)

        # Dashboard in legacy period: hides Credit Cards box, shows card in Expense Flow Groups
        dash_resp = self.client.get(
            reverse('dashboard'), {'period': self.p_minus_1.isoformat()})
        self.assertEqual(dash_resp.status_code, 200)
        self.assertEqual(dash_resp.context['card_mode'], 'legacy')
        self.assertNotContains(dash_resp, 'id="credit-cards-body"')
        self.assertContains(dash_resp, 'Old Card')

        # Card detail view in legacy period: shows Closed button, NOT Paid button
        fg_resp = self.client.get(
            reverse('edit_flow_group', args=[legacy_card.id]),
            {'period': self.p_minus_1.isoformat()})
        self.assertEqual(fg_resp.status_code, 200)
        self.assertContains(fg_resp, 'id="closed-btn"')
        self.assertNotContains(fg_resp, 'id="pay-bill-btn"')

        # Before closing: legacy open card does not count in realized expenses
        self.assertEqual(
            self._balance_for(self.p_minus_1)['total_realized_expense'],
            Decimal('0.00'),
        )

        # Toggle CLOSED on legacy card -> realizes items & adds to that period's expenses
        close_resp = self.client.post(
            reverse('toggle_credit_card_closed_ajax'),
            data=json.dumps({'flow_group_id': legacy_card.id, 'closed': True}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(close_resp.status_code, 200)
        tx.refresh_from_db()
        legacy_card.refresh_from_db()
        self.assertTrue(tx.realized)
        self.assertTrue(legacy_card.closed)
        self.assertEqual(
            self._balance_for(self.p_minus_1)['total_realized_expense'],
            Decimal('125.00'),
        )

        # Cycle-mode cards reject toggle_credit_card_closed_ajax
        cycle_close = self.client.post(
            reverse('toggle_credit_card_closed_ajax'),
            data=json.dumps({'flow_group_id': self.card_p0.id, 'closed': True}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(cycle_close.status_code, 400)

    # --- 2. Cycle isolation --------------------------------------------

    def test_cycle_isolation_no_previous_items_in_current_bill(self):
        """Each cycle's card displays only its own period's items + same-period linked groups."""
        self._card_expense(self.card_p0, 10, '200.00')
        self._card_expense(self.card_p1, 10, '75.00')

        linked_p1 = FlowGroup.objects.create(
            family=self.family, name='Groceries CC', owner=self.user,
            is_credit_card=True, linked_card=self.card_p1,
            period_start_date=self.p1, currency='USD',
        )
        self._card_expense(linked_p1, 15, '25.00')

        self.assertEqual(get_card_bill_total(self.card_p0, self.p0), Decimal('200.00'))
        self.assertEqual(get_card_bill_total(self.card_p1, self.p1), Decimal('100.00'))

        self.client.force_login(self.user)
        resp = self.client.get(
            reverse('edit_flow_group', args=[self.card_p1.id]),
            {'period': self.p1.isoformat()},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'Expense 200.00')
        self.assertNotContains(resp, 'carryover-expense-row')
        self.assertContains(resp, 'Expense 75.00')
        self.assertContains(resp, 'Expense 25.00')

    # --- 4. Paid toggle, single & multi-bill, reversal, accounting -----

    def test_payable_bills_excludes_legacy_and_other_period_paid(self):
        """Modal feed only includes cycle-mode bills payable in paid_in_period."""
        legacy_card = FlowGroup.objects.create(
            family=self.family, name='Test Card', owner=self.user,
            is_credit_card=True, period_start_date=self.p_minus_1, currency='USD',
        )
        self._card_expense(legacy_card, 5, '999.00')
        self._card_expense(self.card_p0, 10, '100.00')
        self._card_expense(self.card_p1, 10, '200.00')

        self.client.force_login(self.user)
        resp = self.client.get(
            reverse('list_credit_card_closed_cycles_ajax'),
            {'card_id': self.card_p1.id, 'period': self.p1.isoformat()},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 200)
        bills = {b['bill_period']: b for b in resp.json()['bills']}
        self.assertNotIn(self.p_minus_1.isoformat(), bills)
        self.assertIn(self.p0.isoformat(), bills)
        self.assertIn(self.p1.isoformat(), bills)
        self.assertEqual(Decimal(bills[self.p0.isoformat()]['total']), Decimal('100.00'))
        self.assertEqual(Decimal(bills[self.p1.isoformat()]['total']), Decimal('200.00'))

        # Paying p0 in p1 hides p0 from p2's payable bills
        self._set_payments(card=self.card_p1, bill_periods=[self.p0], paid_in=self.p1)
        resp_p2 = self.client.get(
            reverse('list_credit_card_closed_cycles_ajax'),
            {'card_id': self.card_p2.id, 'period': self.p2.isoformat()},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        bills_p2 = {b['bill_period']: b for b in resp_p2.json()['bills']}
        self.assertNotIn(self.p0.isoformat(), bills_p2)
        self.assertIn(self.p1.isoformat(), bills_p2)

    def test_single_and_multiple_bill_payment_and_reversal(self):
        """Paid toggle supports single/multi-bill payment, reversal, and period accounting."""
        self._card_expense(self.card_p0, 10, '100.00')
        self._card_expense(self.card_p1, 12, '150.00')

        self.client.force_login(self.user)

        # Initially unpaid: P1 and P2 realized expenses are 0
        self.assertEqual(self._balance_for(self.p0)['total_realized_expense'], Decimal('0.00'))
        self.assertEqual(self._balance_for(self.p1)['total_realized_expense'], Decimal('0.00'))
        self.assertEqual(self._balance_for(self.p2)['total_realized_expense'], Decimal('0.00'))

        # Pay BOTH p0 and p1 in p2
        resp = self._set_payments(
            card=self.card_p2, bill_periods=[self.p0, self.p1], paid_in=self.p2)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['status'], 'success')
        self.assertTrue(data['card_cycle']['paid_toggle_on'])
        self.assertEqual(len(data['card_cycle']['payments_here']), 2)
        self.assertEqual(CreditCardBillPayment.objects.filter(family=self.family).count(), 2)

        # Combined 250.00 enters P2's realized expenses (and NOT P0 or P1)
        self.assertEqual(self._balance_for(self.p0)['total_realized_expense'], Decimal('0.00'))
        self.assertEqual(self._balance_for(self.p1)['total_realized_expense'], Decimal('0.00'))
        self.assertEqual(self._balance_for(self.p2)['total_realized_expense'], Decimal('250.00'))

        # Partial revert: keep only p0 paid in p2
        resp_partial = self._set_payments(
            card=self.card_p2, bill_periods=[self.p0], paid_in=self.p2)
        self.assertEqual(resp_partial.status_code, 200)
        self.assertTrue(resp_partial.json()['card_cycle']['paid_toggle_on'])
        self.assertEqual(self._balance_for(self.p2)['total_realized_expense'], Decimal('100.00'))

        # Full revert: empty list deletes remaining payment and turns toggle OFF
        resp_revert = self._set_payments(
            card=self.card_p2, bill_periods=[], paid_in=self.p2)
        self.assertEqual(resp_revert.status_code, 200)
        self.assertFalse(resp_revert.json()['card_cycle']['paid_toggle_on'])
        self.assertEqual(CreditCardBillPayment.objects.filter(family=self.family).count(), 0)
        self.assertEqual(self._balance_for(self.p2)['total_realized_expense'], Decimal('0.00'))

    def test_payment_validation_and_permissions(self):
        """Enforce CHILD gate, XHR header, legacy boundary, and multi-currency/family isolation."""
        self._card_expense(self.card_p0, 10, '80.00')

        # Non-XHR rejected
        self.client.force_login(self.user)
        resp_no_xhr = self.client.post(
            reverse('mark_credit_card_bill_paid_ajax'),
            data='{}', content_type='application/json',
        )
        self.assertEqual(resp_no_xhr.status_code, 400)

        # CHILD rejected
        self.client.force_login(self.child_user)
        resp_child = self._set_payments(card=self.card_p1, bill_periods=[self.p0], paid_in=self.p1)
        self.assertEqual(resp_child.status_code, 403)

        # Legacy paid_in_period rejected
        self.client.force_login(self.user)
        resp_legacy = self._set_payments(
            card=self.card_p0, bill_periods=[self.p0], paid_in=self.p_minus_1)
        self.assertEqual(resp_legacy.status_code, 400)

        # Future bill rejected in P0
        resp_future = self._set_payments(
            card=self.card_p0, bill_periods=[self.p1], paid_in=self.p0)
        self.assertEqual(resp_future.status_code, 400)

        # Multi-currency silo isolation: CAD payment does not enter USD balance
        cad_card = FlowGroup.objects.create(
            family=self.family, name='CAD Card', owner=self.user,
            is_credit_card=True, due_day=15, is_recurring=True,
            period_start_date=self.p0, currency='CAD',
        )
        self._card_expense(cad_card, 12, '300.00', currency='CAD')
        cad_card_p1 = FlowGroup.objects.create(
            family=self.family, name='CAD Card', owner=self.user,
            is_credit_card=True, due_day=15, is_recurring=True,
            period_start_date=self.p1, currency='CAD',
        )
        resp_cad = self._set_payments(card=cad_card_p1, bill_periods=[self.p0], paid_in=self.p1)
        self.assertEqual(resp_cad.status_code, 200)
        self.assertEqual(self._balance_for(self.p1, currency='USD')['total_realized_expense'], Decimal('0.00'))
        self.assertEqual(self._balance_for(self.p1, currency='CAD')['total_realized_expense'], Decimal('300.00'))

    # --- 5. Paid bill identification & direct clickable navigation -----

    def test_paid_button_visual_and_clickable_paid_bill_navigation(self):
        """Paid button toggles transparent/green; clicking paid bill opens it in its period."""
        self._card_expense(self.card_p0, 10, '180.00')
        self.client.force_login(self.user)

        # Unpaid on dashboard P1 and card detail P1: Pay label & transparent button
        dash_unpaid = self.client.get(reverse('dashboard'), {'period': self.p1.isoformat()})
        self.assertContains(dash_unpaid, 'data-paid-state="false"')
        self.assertContains(dash_unpaid, 'bg-transparent')
        self.assertContains(dash_unpaid, '<span class="pay-bill-label">Pay</span>')

        fg_unpaid = self.client.get(
            reverse('edit_flow_group', args=[self.card_p1.id]),
            {'period': self.p1.isoformat()},
        )
        self.assertContains(fg_unpaid, 'data-paid-state="false"')
        self.assertContains(fg_unpaid, '<span class="pay-bill-label text-sm font-medium">Pay</span>')

        # Mark p0 paid in p1
        self._set_payments(card=self.card_p1, bill_periods=[self.p0], paid_in=self.p1)
        ctx = build_card_cycle_context(self.card_p1, self.family, self.p1)
        self.assertTrue(ctx['paid_toggle_on'])
        self.assertEqual(len(ctx['payments_here']), 1)
        bill_url = ctx['payments_here'][0]['bill_url']
        self.assertIn(f'/flow-group/{self.card_p0.id}/edit/', bill_url)
        self.assertIn(f'period={self.p0.isoformat()}', bill_url)

        # Paid on dashboard P1: 3 stacked indicators, Paid button green, clickable pill only on card page
        dash_paid = self.client.get(reverse('dashboard'), {'period': self.p1.isoformat()})
        self.assertContains(dash_paid, 'data-paid-state="true"')
        self.assertContains(dash_paid, 'bg-green-600')
        self.assertContains(dash_paid, '<span class="pay-bill-label">Paid</span>')
        self.assertContains(dash_paid, 'data-card-paid-total="180.00"')
        self.assertContains(dash_paid, 'text-red-600')
        self.assertContains(dash_paid, 'text-orange-600')
        self.assertNotContains(dash_paid, 'card-paid-badge')

        fg_paid = self.client.get(
            reverse('edit_flow_group', args=[self.card_p1.id]),
            {'period': self.p1.isoformat()},
        )
        self.assertContains(fg_paid, 'data-paid-state="true"')
        self.assertContains(fg_paid, '<span class="pay-bill-label text-sm font-medium">Paid</span>')
        self.assertContains(fg_paid, bill_url)
        self.assertContains(fg_paid, 'card-paid-badge')

        # Clicking/opening the paid bill URL opens card_p0 AND switches selected_period to p0
        open_resp = self.client.get(bill_url)
        self.assertEqual(open_resp.status_code, 200)
        self.assertEqual(open_resp.context['flow_group'].id, self.card_p0.id)
        self.assertEqual(open_resp.context['selected_period'], self.p0.isoformat())

        # Even if navigated directly without ?period=, period auto-syncs to bill's period
        direct_resp = self.client.get(
            reverse('edit_flow_group', args=[self.card_p0.id]),
            {'period': self.p1.isoformat()},
        )
        self.assertEqual(direct_resp.status_code, 200)
        self.assertEqual(direct_resp.context['selected_period'], self.p0.isoformat())

    # --- realtime broadcast --------------------------------------------

    def test_broadcast_payload_contract(self):
        """The credit_card_bill_paid broadcast carries currency, paid_in_period, and card_cycle."""
        from unittest.mock import patch
        from finances.websocket_utils import WebSocketBroadcaster

        self._card_expense(self.card_p0, 15, '80.00')
        self.client.force_login(self.user)
        self._set_payments(card=self.card_p1, bill_periods=[self.p0], paid_in=self.p1)

        with patch.object(WebSocketBroadcaster, 'broadcast_to_adults') as mock_broadcast:
            WebSocketBroadcaster.broadcast_credit_card_bill_paid(
                card=self.card_p1, paid_in_period=self.p1, actor_user=self.user)

        kwargs = mock_broadcast.call_args.kwargs
        self.assertEqual(kwargs['family_id'], self.family.id)
        self.assertEqual(kwargs['message_type'], 'credit_card_bill_paid')
        self.assertEqual(kwargs['data']['card_id'], self.card_p1.id)
        self.assertEqual(kwargs['data']['currency'], 'USD')
        self.assertEqual(kwargs['data']['paid_in_period'], self.p1.isoformat())
        self.assertTrue(kwargs['data']['card_cycle']['paid_toggle_on'])
        self.assertEqual(
            kwargs['data']['card_cycle']['payments_here'][0]['bill_period'],
            self.p0.isoformat(),
        )

    # --- post-update legacy period selection & review warning -----------

    def test_v180_migration_recommendation_and_post_update_step(self):
        """v1.8.0 families recommend the period before last month so current bill is kept."""
        from finances.context_processors import VERSION
        from finances.models import UpdatePhaseState
        from finances.post_update_steps import get_pending_steps

        # Clean default family out of pending post-update checks
        self.config.card_cycle_migrated = True
        self.config.save(update_fields=['card_cycle_migrated'])

        # Simulate a v1.8.0 family with P-2 (Oct, legacy), P-1 (Nov, v1.8.0 due_day=15), P0 (Dec)
        v180_user = User.objects.create_user(
            username='v180user', email='v180@example.com', password='testpass123')
        v180_family = Family.objects.create(name='V180 Family')
        v180_cfg = FamilyConfiguration.objects.create(
            family=v180_family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_start=None, card_cycle_migrated=False,
        )
        v180_member = FamilyMember.objects.create(
            family=v180_family, user=v180_user, role='PARENT')

        for p_s in (self.p_minus_2, self.p_minus_1, self.p0):
            Period.objects.create(
                family=v180_family, start_date=p_s,
                end_date=self._month_end(p_s), period_type='M', currency='USD',
            )

        card_p_m2 = FlowGroup.objects.create(
            family=v180_family, name='Nubank', owner=v180_user,
            is_credit_card=True, is_recurring=True, due_day=None,
            period_start_date=self.p_minus_2, currency='USD',
        )
        Transaction.objects.create(
            flow_group=card_p_m2, description='Internet',
            amount=Money('100.00', 'USD'), date=self.p_minus_2.replace(day=10),
            is_fixed=True, realized=True, member=v180_member,
        )
        card_p_m1 = FlowGroup.objects.create(
            family=v180_family, name='Nubank', owner=v180_user,
            is_credit_card=True, is_recurring=True, due_day=15,
            period_start_date=self.p_minus_1, currency='USD',
        )
        Transaction.objects.create(
            flow_group=card_p_m1, description='Internet',
            amount=Money('100.00', 'USD'), date=self.p_minus_1.replace(day=10),
            is_fixed=True, realized=False, member=v180_member,
        )
        Transaction.objects.create(
            flow_group=card_p_m1, description='November Purchase',
            amount=Money('250.00', 'USD'), date=self.p_minus_1.replace(day=12),
            is_fixed=False, realized=False, member=v180_member,
        )
        card_p0 = FlowGroup.objects.create(
            family=v180_family, name='Nubank', owner=v180_user,
            is_credit_card=True, is_recurring=True, due_day=15,
            period_start_date=self.p0, currency='USD',
        )

        # Family with NO credit cards is not flagged
        nocard_family = Family.objects.create(name='NoCard Family')
        FamilyConfiguration.objects.create(
            family=nocard_family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_migrated=False,
        )

        # Recommendation for v1.8.0 family: P-2 (so P-1 remains payable in P0!)
        opts = get_family_card_migration_options(v180_family, today=self.p0)
        self.assertEqual(opts['recommended_last_legacy'], self.p_minus_2.isoformat())

        # Post-update pending step blocks finalize until boundary is confirmed
        SystemVersion.set_version('1.8.0')
        UpdatePhaseState.mark_run_for(VERSION)

        pending = get_pending_steps()
        self.assertEqual([s['id'] for s in pending], ['credit_card_cycle_boundary'])

        self.client.force_login(v180_user)
        pu_get = self.client.get(reverse('post_update'))
        self.assertEqual(pu_get.status_code, 200)
        self.assertContains(pu_get, 'id="save-card-cycle-form"')
        self.assertContains(pu_get, 'review your credit card bills')

        blocked_fin = self.client.post(
            reverse('post_update_finalize'),
            data='{}', content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(blocked_fin.status_code, 400)

        # User selects P-2 as last legacy period
        save_resp = self.client.post(
            reverse('post_update_save_card_cycle'),
            data=json.dumps({
                'selections': {str(v180_family.id): self.p_minus_2.isoformat()},
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(save_resp.status_code, 200)
        self.assertTrue(save_resp.json()['complete'])

        v180_cfg.refresh_from_db()
        self.assertTrue(v180_cfg.card_cycle_migrated)
        self.assertEqual(v180_cfg.card_cycle_start, self.p_minus_1)
        self.assertEqual(get_card_mode(v180_family, self.p_minus_2), 'legacy')
        self.assertEqual(get_card_mode(v180_family, self.p_minus_1), 'cycle')
        self.assertEqual(get_card_mode(v180_family, self.p0), 'cycle')

        # P-2 stays completely untouched; P-1 existing items preserved without duplication (still 350.00)
        card_p_m2.refresh_from_db()
        self.assertIsNone(card_p_m2.due_day)
        self.assertTrue(card_p_m2.is_recurring)
        self.assertEqual(get_card_bill_total(card_p0, self.p_minus_1), Decimal('350.00'))

        # P-1 bill is available to pay in P0!
        payable_in_p0 = get_payable_bills(card_p0, v180_family, self.p0)
        self.assertIn(self.p_minus_1, [b['bill_period'] for b in payable_in_p0])

        # Post-update shows review reminder before OK finalize
        pu_done = self.client.get(reverse('post_update'))
        self.assertContains(pu_done, 'review your credit card bills')

        fin_resp = self.client.post(
            reverse('post_update_finalize'),
            data='{}', content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(fin_resp.status_code, 200)
        self.assertEqual(SystemVersion.get_current_version(), VERSION)

    def test_v17x_recommendation_and_none_boundary(self):
        """v1.7.X family recommends P-1; selecting 'none' sets card_cycle_start=None."""
        v17_user = User.objects.create_user(
            username='v17user', email='v17@example.com', password='testpass123')
        v17_family = Family.objects.create(name='V17 Family')
        v17_cfg = FamilyConfiguration.objects.create(
            family=v17_family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_start=None, card_cycle_migrated=False,
        )
        FlowGroup.objects.create(
            family=v17_family, name='Card17', owner=v17_user,
            is_credit_card=True, due_day=None,
            period_start_date=self.p_minus_1, currency='USD',
        )
        FlowGroup.objects.create(
            family=v17_family, name='Card17', owner=v17_user,
            is_credit_card=True, due_day=None,
            period_start_date=self.p0, currency='USD',
        )

        opts = get_family_card_migration_options(v17_family, today=self.p0)
        self.assertEqual(opts['recommended_last_legacy'], self.p_minus_1.isoformat())

        apply_credit_card_cycle_boundary(v17_family, None, today=self.p0)
        v17_cfg.refresh_from_db()
        self.assertTrue(v17_cfg.card_cycle_migrated)
        self.assertIsNone(v17_cfg.card_cycle_start)
        self.assertEqual(get_card_mode(v17_family, self.p_minus_1), 'cycle')

    # --- Edit Closed / Paid Bill for corrections ------------------------

    def test_edit_closed_and_paid_bills_unlock_button_and_sync(self):
        """Closed legacy bills and paid cycle bills expose Edit Bill and sync totals on item edits."""
        # 1. Legacy closed card
        legacy_card = FlowGroup.objects.create(
            family=self.family, name='Legacy Closed', owner=self.user,
            is_credit_card=True, closed=True,
            budgeted_amount=Money('100.00', 'USD'),
            period_start_date=self.p_minus_1, currency='USD',
        )
        legacy_tx = self._card_expense(legacy_card, 10, '100.00', realized=True)

        self.client.force_login(self.user)
        fg_legacy = self.client.get(
            reverse('edit_flow_group', args=[legacy_card.id]),
            {'period': self.p_minus_1.isoformat()},
        )
        self.assertTrue(fg_legacy.context['is_bill_locked'])
        self.assertContains(fg_legacy, 'id="edit-closed-bill-btn"')

        # Edit item amount from 100.00 -> 140.00: closed legacy budget & expenses update
        save_resp = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': legacy_card.id,
                'transaction_id': legacy_tx.id,
                'description': legacy_tx.description,
                'amount': '140.00',
                'date': legacy_tx.date.isoformat(),
                'member_id': self.member.id,
                'realized': True,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(save_resp.status_code, 200)
        legacy_card.refresh_from_db()
        self.assertEqual(legacy_card.budgeted_amount.amount, Decimal('140.00'))
        self.assertEqual(
            self._balance_for(self.p_minus_1)['total_realized_expense'],
            Decimal('140.00'),
        )

        # 2. Cycle-mode paid bill
        tx_p0 = self._card_expense(self.card_p0, 10, '180.00')
        self._set_payments(card=self.card_p1, bill_periods=[self.p0], paid_in=self.p1)

        fg_paid = self.client.get(
            reverse('edit_flow_group', args=[self.card_p0.id]),
            {'period': self.p0.isoformat()},
        )
        self.assertTrue(fg_paid.context['is_bill_locked'])
        self.assertContains(fg_paid, 'id="edit-closed-bill-btn"')

        # CHILD cannot access or see Edit Bill on a credit card group
        self.card_p0.is_shared = True
        self.card_p0.save(update_fields=['is_shared'])
        self.client.force_login(self.child_user)
        fg_child = self.client.get(
            reverse('edit_flow_group', args=[self.card_p0.id]),
            {'period': self.p0.isoformat()},
        )
        self.assertEqual(fg_child.status_code, 302)

        # Correction on paid bill item (180 -> 220) updates payment & P1 realized expense
        self.client.force_login(self.user)
        save_paid_resp = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': self.card_p0.id,
                'transaction_id': tx_p0.id,
                'description': tx_p0.description,
                'amount': '220.00',
                'date': tx_p0.date.isoformat(),
                'member_id': self.member.id,
                'realized': False,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(save_paid_resp.status_code, 200)
        payment = CreditCardBillPayment.objects.get(
            family=self.family, card_name='Test Card', bill_month=self.p0)
        self.assertEqual(payment.amount, Decimal('220.00'))
        self.assertEqual(
            self._balance_for(self.p1)['total_realized_expense'],
            Decimal('220.00'),
        )

        # Adding and then deleting an item on a paid bill keeps payment synced
        add_paid_resp = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': self.card_p0.id,
                'description': 'Extra fee',
                'amount': '30.00',
                'date': tx_p0.date.isoformat(),
                'member_id': self.member.id,
                'realized': False,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(add_paid_resp.status_code, 200)
        extra_id = add_paid_resp.json()['transaction_id']
        payment.refresh_from_db()
        self.assertEqual(payment.amount, Decimal('250.00'))

        del_paid_resp = self.client.post(
            reverse('delete_flow_item_ajax'),
            data=json.dumps({'transaction_id': extra_id}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(del_paid_resp.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.amount, Decimal('220.00'))
        self.assertEqual(
            self._balance_for(self.p1)['total_realized_expense'],
            Decimal('220.00'),
        )

    def test_edit_bill_button_only_for_closed_bills_and_pt_br_translations(self):
        """Edit Bill button only renders for closed/paid bills; open bills stay editable."""
        from unittest.mock import patch
        from django.utils.translation import gettext, override as lang_override

        self.client.force_login(self.user)

        # 1. Legacy open vs closed cards
        legacy_open = FlowGroup.objects.create(
            family=self.family, name='Legacy Open', owner=self.user,
            is_credit_card=True, closed=False,
            period_start_date=self.p_minus_1, currency='USD',
        )
        fg_legacy_open = self.client.get(
            reverse('edit_flow_group', args=[legacy_open.id]),
            {'period': self.p_minus_1.isoformat()},
        )
        self.assertFalse(fg_legacy_open.context['is_bill_locked'])
        self.assertNotContains(fg_legacy_open, 'id="edit-closed-bill-btn"')

        legacy_closed = FlowGroup.objects.create(
            family=self.family, name='Legacy Closed 2', owner=self.user,
            is_credit_card=True, closed=True,
            period_start_date=self.p_minus_1, currency='USD',
        )
        fg_legacy_closed = self.client.get(
            reverse('edit_flow_group', args=[legacy_closed.id]),
            {'period': self.p_minus_1.isoformat()},
        )
        self.assertTrue(fg_legacy_closed.context['is_bill_locked'])
        self.assertContains(fg_legacy_closed, 'id="edit-closed-bill-btn"')

        # 2. Cycle-mode open card (even with stale closed=True from v1.8.0!) -> directly editable
        self.card_p0.closed = True
        self.card_p0.save(update_fields=['closed'])
        with patch('django.utils.timezone.localdate', return_value=self.p0.replace(day=20)):
            fg_cycle_open = self.client.get(
                reverse('edit_flow_group', args=[self.card_p0.id]),
                {'period': self.p0.isoformat()},
            )
        self.assertFalse(fg_cycle_open.context['is_bill_locked'])
        self.assertNotContains(fg_cycle_open, 'id="edit-closed-bill-btn"')
        self.assertContains(fg_cycle_open, 'id="closed-bill-locked-banner" class="hidden')

        # 3. Cycle-mode card closed by due_day -> locked with Edit Bill button & visible lock banner
        with patch('django.utils.timezone.localdate', return_value=self.p0.replace(day=26)):
            fg_cycle_due = self.client.get(
                reverse('edit_flow_group', args=[self.card_p0.id]),
                {'period': self.p0.isoformat()},
            )
        self.assertTrue(fg_cycle_due.context['is_bill_locked'])
        self.assertContains(fg_cycle_due, 'id="edit-closed-bill-btn"')
        self.assertNotContains(fg_cycle_due, 'id="closed-bill-locked-banner" class="hidden')

        # 4. Cycle-mode card paid early -> locked with Edit Bill button
        self._card_expense(self.card_p1, 10, '90.00')
        self._set_payments(card=self.card_p1, bill_periods=[self.p1], paid_in=self.p1)
        fg_cycle_paid = self.client.get(
            reverse('edit_flow_group', args=[self.card_p1.id]),
            {'period': self.p1.isoformat()},
        )
        self.assertTrue(fg_cycle_paid.context['is_bill_locked'])
        self.assertContains(fg_cycle_paid, 'id="edit-closed-bill-btn"')

        # 5. Regular non-card FlowGroup -> not locked, no Edit Bill button
        regular_group = FlowGroup.objects.create(
            family=self.family, name='Groceries', owner=self.user,
            is_credit_card=False, period_start_date=self.p0, currency='USD',
        )
        fg_regular = self.client.get(
            reverse('edit_flow_group', args=[regular_group.id]),
            {'period': self.p0.isoformat()},
        )
        self.assertFalse(fg_regular.context['is_bill_locked'])
        self.assertNotContains(fg_regular, 'id="edit-closed-bill-btn"')

        # 6. pt-BR compiled translations for Pay / Paid / Edit Bill / Lock Bill & indicators
        with lang_override('pt-br'):
            self.assertEqual(gettext('Pay'), 'Pagar')
            self.assertEqual(gettext('Paid'), 'Pago')
            self.assertEqual(gettext('Edit Bill'), 'Editar Fatura')
            self.assertEqual(gettext('Lock Bill'), 'Travar Fatura')
            self.assertEqual(gettext('Paid bill'), 'Fatura paga')
            self.assertEqual(gettext('Open bill'), 'Fatura aberta')
            self.assertEqual(gettext('Closed bill'), 'Fatura fechada')
            self.assertEqual(gettext('Locked'), 'Travado')

    def test_next_bill_post_closing_single_db_row_and_period_rollover(self):
        """Post-closing items go to Next Bill and move as a single DB row when next period opens."""
        from unittest.mock import patch
        from finances.recurring_utils import ensure_recurring_data_for_period
        from finances.utils.credit_card_utils import get_card_next_bill_total

        nb_user = User.objects.create_user(
            username='nbuser', email='nb@example.com', password='testpass123')
        nb_family = Family.objects.create(name='NextBill Family')
        dec_start = date(2026, 12, 1)
        jan_start = date(2027, 1, 1)
        FamilyConfiguration.objects.create(
            family=nb_family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_start=dec_start, card_cycle_migrated=True,
        )
        nb_member = FamilyMember.objects.create(
            family=nb_family, user=nb_user, role='PARENT')
        Period.objects.create(
            family=nb_family, start_date=dec_start,
            end_date=date(2026, 12, 31), period_type='M', currency='USD',
        )
        card_dec = FlowGroup.objects.create(
            family=nb_family, name='Patricia Card', owner=nb_user,
            is_credit_card=True, is_recurring=True, due_day=25,
            period_start_date=dec_start, currency='USD',
        )

        self.client.force_login(nb_user)

        # 1. Add pre-closing (Dec 10) and post-closing (Dec 30, is_fixed=True) items on Dec card
        pre_resp = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': card_dec.id,
                'description': 'Pre-closing',
                'amount': '100.00',
                'date': '2026-12-10',
                'member_id': nb_member.id,
                'realized': True,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(pre_resp.status_code, 200)
        self.assertEqual(pre_resp.json()['bill_bucket'], 'current')

        post_resp = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': card_dec.id,
                'description': 'Dec 30 Purchase',
                'amount': '50.00',
                'date': '2026-12-30',
                'member_id': nb_member.id,
                'realized': False,
                'is_fixed': True,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(post_resp.status_code, 200)
        self.assertEqual(post_resp.json()['bill_bucket'], 'next')
        self.assertFalse(post_resp.json()['moved_to_next_bill'])
        post_tx_id = post_resp.json()['transaction_id']

        # Before Jan opens: Current bill = 100.00, Next bill = 50.00
        self.assertEqual(get_card_bill_total(card_dec, dec_start), Decimal('100.00'))
        self.assertEqual(get_card_next_bill_total(card_dec, dec_start), Decimal('50.00'))

        with patch('django.utils.timezone.localdate', return_value=date(2026, 12, 20)):
            dash_dec_open = self.client.get(
                reverse('dashboard'), {'period': dec_start.isoformat()})
            self.assertContains(dash_dec_open, 'Open bill:')
            self.assertContains(dash_dec_open, 'Paid bill:')
            self.assertContains(dash_dec_open, 'Next bill:')
            self.assertContains(dash_dec_open, 'text-red-600')
            self.assertContains(dash_dec_open, 'text-orange-600')
            self.assertContains(dash_dec_open, 'text-blue-600')
            self.assertContains(dash_dec_open, 'data-card-total="100.00"')
            self.assertContains(dash_dec_open, 'data-card-next-total="50.00"')

        with patch('django.utils.timezone.localdate', return_value=date(2026, 12, 28)):
            fg_dec = self.client.get(
                reverse('edit_flow_group', args=[card_dec.id]),
                {'period': dec_start.isoformat()},
            )
            self.assertEqual(fg_dec.status_code, 200)
            self.assertTrue(fg_dec.context['is_bill_locked'])
            self.assertTrue(fg_dec.context['can_add_next_bill'])
            self.assertTrue(fg_dec.context['card_has_next_bill'])
            self.assertEqual(fg_dec.context['total_estimated'], Decimal('100.00'))
            self.assertEqual(fg_dec.context['card_bill_next'], Decimal('50.00'))
            self.assertContains(fg_dec, 'data-bill-bucket="next"')
            self.assertContains(fg_dec, 'data-bill-bucket="current"')
            self.assertContains(fg_dec, 'next-bill-expense-row')
            self.assertNotContains(fg_dec, 'next-bill-badge')
            self.assertContains(fg_dec, 'Next bill:')

            dash_dec = self.client.get(
                reverse('dashboard'), {'period': dec_start.isoformat()})
            self.assertContains(dash_dec, 'Closed bill:')
            self.assertContains(dash_dec, 'data-card-total="100.00"')
            self.assertContains(dash_dec, 'data-card-next-total="50.00"')

        # 2. Open Jan 2027 period -> same single DB Transaction moves from card_dec to card_jan
        Period.objects.create(
            family=nb_family, start_date=jan_start,
            end_date=date(2027, 1, 31), period_type='M', currency='USD',
        )
        ensure_recurring_data_for_period(nb_family, jan_start)

        card_jan = FlowGroup.objects.get(
            family=nb_family, name='Patricia Card',
            period_start_date=jan_start, is_credit_card=True, linked_card__isnull=True,
        )
        post_matches = Transaction.objects.filter(
            flow_group__family=nb_family, description='Dec 30 Purchase')
        self.assertEqual(post_matches.count(), 1)
        tx_post = post_matches.first()
        self.assertEqual(tx_post.id, post_tx_id)
        self.assertEqual(tx_post.flow_group_id, card_jan.id)

        self.assertEqual(get_card_bill_total(card_dec, dec_start), Decimal('100.00'))
        self.assertIsNone(get_card_next_bill_total(card_dec, dec_start))
        self.assertEqual(get_card_bill_total(card_jan, jan_start), Decimal('50.00'))

        # Historical Dec card no longer displays the moved item; Dec dashboard hides Next bill
        with patch('django.utils.timezone.localdate', return_value=date(2027, 1, 5)):
            dash_dec_after = self.client.get(
                reverse('dashboard'), {'period': dec_start.isoformat()})
            self.assertContains(dash_dec_after, 'Closed bill:')
            self.assertContains(dash_dec_after, 'Paid bill:')
            self.assertNotContains(dash_dec_after, 'data-card-next-total')

            fg_dec_after = self.client.get(
                reverse('edit_flow_group', args=[card_dec.id]),
                {'period': dec_start.isoformat()},
            )
            self.assertNotContains(fg_dec_after, 'Dec 30 Purchase')
            self.assertNotContains(fg_dec_after, f'id="item-{post_tx_id}"')

            # Jan card is open -> directly editable and contains the moved item
            fg_jan = self.client.get(
                reverse('edit_flow_group', args=[card_jan.id]),
                {'period': jan_start.isoformat()},
            )
            self.assertFalse(fg_jan.context['is_bill_locked'])
            self.assertContains(fg_jan, 'Dec 30 Purchase')

        # 3. Editing the moved item from Jan updates that exact same DB row
        edit_jan_resp = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': card_jan.id,
                'transaction_id': post_tx_id,
                'description': 'Post-closing edited',
                'amount': '60.00',
                'date': '2026-12-30',
                'member_id': nb_member.id,
                'realized': False,
                'is_fixed': True,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(edit_jan_resp.status_code, 200)
        self.assertEqual(edit_jan_resp.json()['transaction_id'], post_tx_id)
        self.assertEqual(get_card_bill_total(card_jan, jan_start), Decimal('60.00'))

        # 4. Adding a post-closing item on card_dec AFTER Jan opened routes directly to card_jan
        late_resp = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': card_dec.id,
                'description': 'Late Dec Purchase',
                'amount': '75.00',
                'date': '2026-12-29',
                'member_id': nb_member.id,
                'realized': False,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(late_resp.status_code, 200)
        late_data = late_resp.json()
        self.assertTrue(late_data['moved_to_next_bill'])
        self.assertEqual(late_data['target_flow_group_id'], card_jan.id)
        self.assertEqual(get_card_bill_total(card_jan, jan_start), Decimal('135.00'))
        self.assertEqual(get_card_bill_total(card_dec, dec_start), Decimal('100.00'))

    def test_cycle_card_has_no_budget_while_legacy_card_keeps_budget(self):
        """Cycle-mode cards omit Budget UI/warnings/notifications; legacy cards keep Budget."""
        from finances.utils.notifications_utils import create_overbudget_notifications
        from finances.websocket_utils import WebSocketBroadcaster

        self.client.force_login(self.user)

        # Give cycle card a legacy-carried budget in DB and transactions exceeding it
        self.card_p0.budgeted_amount = Money('50.00', 'USD')
        self.card_p0.save(update_fields=['budgeted_amount'])
        self._card_expense(self.card_p0, 10, '120.00')

        # 1. Detail page in cycle mode hides budgeted_amount field and budget warning
        fg_cycle = self.client.get(
            reverse('edit_flow_group', args=[self.card_p0.id]),
            {'period': self.p0.isoformat()},
        )
        self.assertEqual(fg_cycle.status_code, 200)
        self.assertTrue(fg_cycle.context['is_card_view'])
        self.assertFalse(fg_cycle.context['budget_warning'])
        self.assertNotContains(fg_cycle, 'name="budgeted_amount"')
        self.assertNotContains(fg_cycle, 'id="budget-warning-container"')

        # 2. Saving card detail form without budgeted_amount in POST succeeds and stores 0.00
        post_resp = self.client.post(
            reverse('edit_flow_group', args=[self.card_p0.id]) + f'?period={self.p0.isoformat()}',
            data={
                'name': 'Test Card Renamed',
                'due_day': str(self.DUE_DAY),
                'is_credit_card': 'on',
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        self.card_p0.refresh_from_db()
        self.assertEqual(self.card_p0.name, 'Test Card Renamed')
        self.assertEqual(self.card_p0.budgeted_amount.amount, Decimal('0.00'))

        # Restore a high DB budget on card_p1 (> 700.00 bill total) to verify budget is ignored
        self.card_p1.budgeted_amount = Money('1000.00', 'USD')
        self.card_p1.save(update_fields=['budgeted_amount'])
        self._card_expense(self.card_p1, 10, '700.00')

        # 3. Dashboard Credit Cards box has no overbudget warning
        dash_cycle = self.client.get(reverse('dashboard'), {'period': self.p1.isoformat()})
        self.assertEqual(dash_cycle.status_code, 200)
        self.assertNotContains(dash_cycle, 'overbudget-warning')
        self.assertNotContains(dash_cycle, 'data-card-over-budget')

        # 4. get_card_expense_totals ignores card.budgeted_amount (1000.00) -> uses unpaid_prev (120.00 on 'Test Card Renamed') + open current bill (700.00 on 'Test Card')
        paid_total, expected_total = get_card_expense_totals(self.family, self.p1, currency='USD')
        self.assertEqual(paid_total, Decimal('0.00'))
        self.assertEqual(expected_total, Decimal('820.00'))

        # 5. Overbudget notifications skip cycle-mode cards and remove any stale ones
        stale = Notification.objects.create(
            family=self.family,
            member=self.member,
            notification_type='OVERBUDGET',
            flow_group=self.card_p1,
            message='Stale warning',
            target_url='/',
        )
        create_overbudget_notifications(self.family, self.member, flow_group_to_check=self.card_p1)
        self.assertFalse(Notification.objects.filter(id=stale.id).exists())
        self.assertFalse(Notification.objects.filter(
            family=self.family, member=self.member,
            flow_group=self.card_p1, notification_type='OVERBUDGET',
        ).exists())

        # 6. WebSocket flowgroup payload sets budget_warning=False for cycle cards
        summary = WebSocketBroadcaster._flowgroup_payload(self.card_p1)
        self.assertFalse(summary['budget_warning'])

        # 7. Legacy credit card STILL keeps budgeted_amount, budget warning, and notifications
        legacy_card = FlowGroup.objects.create(
            family=self.family, name='Legacy Card Budget', owner=self.user,
            is_credit_card=True, closed=False,
            budgeted_amount=Money('100.00', 'USD'),
            period_start_date=self.p_minus_1, currency='USD',
        )
        self._card_expense(legacy_card, 10, '150.00')
        fg_legacy = self.client.get(
            reverse('edit_flow_group', args=[legacy_card.id]),
            {'period': self.p_minus_1.isoformat()},
        )
        self.assertEqual(fg_legacy.status_code, 200)
        self.assertFalse(fg_legacy.context['is_card_view'])
        self.assertTrue(fg_legacy.context['budget_warning'])
        self.assertContains(fg_legacy, 'name="budgeted_amount"')
        self.assertContains(fg_legacy, 'id="budget-warning-container"')

        create_overbudget_notifications(self.family, self.member, flow_group_to_check=legacy_card)
        self.assertTrue(Notification.objects.filter(
            family=self.family, member=self.member,
            flow_group=legacy_card, notification_type='OVERBUDGET',
        ).exists())

        # 8. Update script v1.8.1 leaves existing card data untouched and is idempotent
        import importlib.util
        import os
        from unittest.mock import patch
        from django.conf import settings
        self.config.card_cycle_migrated = True
        self.config.save(update_fields=['card_cycle_migrated'])
        self.card_p1.budgeted_amount = Money('500.00', 'USD')
        self.card_p1.save(update_fields=['budgeted_amount'])
        script_path = os.path.join(
            settings.BASE_DIR, 'update_scripts', 'v1.8.1_credit_card_cycle_migration.py'
        )
        spec = importlib.util.spec_from_file_location('v1_8_1_migration', script_path)
        script_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script_mod)
        with patch.object(script_mod, 'call_command'):
            res1 = script_mod.run()
            res2 = script_mod.run()
        self.assertTrue(res1['success'])
        self.assertTrue(res2['success'])
        self.card_p1.refresh_from_db()
        legacy_card.refresh_from_db()
        self.assertEqual(self.card_p1.budgeted_amount.amount, Decimal('500.00'))
        self.assertEqual(legacy_card.budgeted_amount.amount, Decimal('100.00'))

    def test_flowgroup_payload_uses_cycle_bill_totals_for_cards(self):
        """Cycle card WebSocket payload excludes prior-bill and next-bill items stored on the same FlowGroup."""
        from finances.websocket_utils import WebSocketBroadcaster

        self._card_expense(self.card_p2, 10, '100.00', realized=True)
        self._card_expense(self.card_p2, 15, '50.00', realized=False)
        # Prior-bill legacy-shifted realized item stored directly on card_p2
        Transaction.objects.create(
            description='Legacy Prior Bill Item',
            amount=Money('922.36', 'USD'),
            date=date(self.p1.year, self.p1.month, 10),
            flow_group=self.card_p2,
            member=self.member,
            realized=True,
        )
        # Post-closing next-bill item stored directly on card_p2 (DUE_DAY = 25)
        self._card_expense(self.card_p2, 28, '40.00', realized=True)

        payload = WebSocketBroadcaster._flowgroup_payload(self.card_p2)
        self.assertEqual(payload['total_estimated'], '150.00')
        self.assertEqual(payload['total_realized'], '100.00')
        self.assertEqual(payload['next_bill_total'], '40.00')

    def test_json_restore_clears_update_phase_state_and_shows_card_boundary(self):
        """Restoring a v1.8.0 JSON backup clears UpdatePhaseState so /post-update/ runs migration and card boundary."""
        from unittest.mock import patch
        from django.core import serializers
        from django.core.files.uploadedfile import SimpleUploadedFile
        from finances.context_processors import VERSION
        from finances.models import UpdatePhaseState
        from finances.utils.db_utils_json import restore_json_backup

        # Build a v1.8.0-like JSON backup (without v1.8.1 fields on FamilyConfiguration)
        SystemVersion.set_version('1.8.0')
        sv_obj = SystemVersion.objects.get(version='1.8.0')
        serialized = json.loads(serializers.serialize(
            'json',
            [
                sv_obj,
                self.family,
                self.config,
                self.user,
                self.member,
                Period.objects.filter(family=self.family, start_date=self.p0).first(),
                self.card_p0,
            ],
            use_natural_foreign_keys=True,
            use_natural_primary_keys=True,
        ))
        for item in serialized:
            if item['model'] == 'finances.familyconfiguration':
                item['fields'].pop('card_cycle_start', None)
                item['fields'].pop('card_cycle_migrated', None)
            elif item['model'] == 'finances.flowgroup':
                item['fields']['assigned_members'] = []
                item['fields']['assigned_children'] = []

        backup_bytes = json.dumps({
            'version': '2.0',
            'family': {'id': self.family.id, 'name': self.family.name},
            'objects': serialized,
        }).encode('utf-8')

        # Simulate a server already upgraded to 1.8.1 before restoring the older backup
        SystemVersion.set_version(VERSION)
        UpdatePhaseState.mark_run_for(VERSION)
        self.assertTrue(UpdatePhaseState.has_run_for(VERSION))

        uploaded = SimpleUploadedFile('v180_backup.json', backup_bytes, content_type='application/json')
        with patch('finances.utils.db_sequence_utils.reset_postgres_sequences', return_value={'success': True, 'sequences_reset': 0}):
            res = restore_json_backup(uploaded)
        self.assertTrue(res['success'], msg=res)
        self.assertFalse(UpdatePhaseState.has_run_for(VERSION))
        self.assertEqual(SystemVersion.get_current_version(), '1.8.0')

        restored_cfg = FamilyConfiguration.objects.get(family__name=self.family.name)
        self.assertFalse(restored_cfg.card_cycle_migrated)

        # GET /post-update/ runs scripts/migrations and renders the card cycle boundary step
        with patch('finances.views.views_post_update.run_migrations', return_value=(True, 'OK')) as mock_mig, \
             patch('finances.views.views_post_update.execute_update_script', return_value='OK') as mock_scr:
            resp = self.client.get(reverse('post_update'))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(mock_mig.called)
        self.assertTrue(mock_scr.called)
        # Anonymous visitors only get the admin identification gate
        self.assertContains(resp, 'id="identify-form"')
        self.assertNotContains(resp, 'id="step-credit-card-cycle-boundary"')
        self.assertTrue(UpdatePhaseState.has_run_for(VERSION))

        # Subsequent fresh authenticated (PARENT) session (UpdatePhaseState
        # already set) displays non-blank message
        self.client.session.flush()
        self.user = User.objects.get(email=self.user.email)
        self.client.force_login(self.user)
        resp2 = self.client.get(reverse('post_update'))
        self.assertEqual(resp2.status_code, 200)
        self.assertContains(resp2, 'Update steps already applied for this version.')
        self.assertContains(resp2, 'id="step-credit-card-cycle-boundary"')

    def test_cycle_bills_routed_by_closing_date_and_legacy_migration_section(self):
        """Cycle bills route transactions by closing month and isolate pre-cycle items on first cycle period."""
        from unittest.mock import patch
        from django.utils.translation import gettext, override as lang_override
        from finances.utils.credit_card_utils import (
            get_card_bill_total, get_card_expense_totals,
            get_card_legacy_migration_sections, get_card_next_bill_total,
            get_payable_bills, is_card_bill_locked, serialize_bill,
        )

        off_user = User.objects.create_user(
            username='offuser', email='off@example.com', password='testpass123')
        off_family = Family.objects.create(name='Offset Statement Family')
        oct_start = date(2026, 10, 1)
        nov_start = date(2026, 11, 1)
        dec_start = date(2026, 12, 1)
        jan_start = date(2027, 1, 1)
        FamilyConfiguration.objects.create(
            family=off_family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_start=nov_start, card_cycle_migrated=True,
        )
        off_member = FamilyMember.objects.create(
            family=off_family, user=off_user, role='PARENT')
        Period.objects.create(
            family=off_family, start_date=oct_start,
            end_date=date(2026, 10, 31), period_type='M', currency='USD',
        )
        Period.objects.create(
            family=off_family, start_date=nov_start,
            end_date=date(2026, 11, 30), period_type='M', currency='USD',
        )
        Period.objects.create(
            family=off_family, start_date=dec_start,
            end_date=date(2026, 12, 31), period_type='M', currency='USD',
        )

        # Historical October legacy copy whose total (999.00) must NOT be confused with Nov's 10/2026 section
        oct_legacy_card = FlowGroup.objects.create(
            family=off_family, name='Patricia Card', owner=off_user,
            is_credit_card=True, is_recurring=True, closed=True, due_day=None,
            period_start_date=oct_start, currency='USD',
        )
        Transaction.objects.create(
            flow_group=oct_legacy_card, description='Old Sep/Oct Legacy',
            amount=Money('999.00', 'USD'), date=date(2026, 10, 10),
            realized=True, member=off_member,
        )

        nov_card = FlowGroup.objects.create(
            family=off_family, name='Patricia Card', owner=off_user,
            is_credit_card=True, is_recurring=True, due_day=25,
            period_start_date=nov_start, currency='USD',
        )
        for desc, amt, dt in (
            ('Oct A', '100.00', date(2026, 9, 27)),
            ('Oct B', '50.00', date(2026, 10, 17)),
            ('Oct Post', '25.00', date(2026, 10, 29)),
        ):
            Transaction.objects.create(
                flow_group=nov_card, description=desc,
                amount=Money(amt, 'USD'), date=dt, realized=True, member=off_member,
            )

        dec_card = FlowGroup.objects.create(
            family=off_family, name='Patricia Card', owner=off_user,
            is_credit_card=True, is_recurring=True, due_day=25,
            period_start_date=dec_start, currency='USD',
        )
        nov_a_tx = Transaction.objects.create(
            flow_group=dec_card, description='Nov A',
            amount=Money('200.00', 'USD'), date=date(2026, 10, 27),
            realized=True, member=off_member,
        )
        for desc, amt, dt in (
            ('Nov B', '150.00', date(2026, 11, 17)),
            ('Nov C', '50.00', date(2026, 11, 24)),
        ):
            Transaction.objects.create(
                flow_group=dec_card, description=desc,
                amount=Money(amt, 'USD'), date=dt, realized=True, member=off_member,
            )

        self.client.force_login(off_user)

        with patch('django.utils.timezone.localdate', return_value=date(2026, 12, 10)):
            # 1. November (first cycle period): includes all 11/2026 cycle items across copies, excludes 10/2026
            self.assertEqual(get_card_bill_total(nov_card, nov_start), Decimal('425.00'))
            self.assertTrue(is_card_bill_locked(nov_card, off_family, nov_start))

            legacy_secs = get_card_legacy_migration_sections(nov_card, nov_start)
            self.assertEqual(len(legacy_secs), 1)
            self.assertEqual(legacy_secs[0]['bill_label'], '10/2026')
            self.assertEqual(legacy_secs[0]['total'], Decimal('150.00'))

            fg_nov = self.client.get(
                reverse('edit_flow_group', args=[nov_card.id]),
                {'period': nov_start.isoformat()},
            )
            self.assertEqual(fg_nov.status_code, 200)
            self.assertContains(fg_nov, 'Legacy migration')
            self.assertContains(fg_nov, '10/2026')
            self.assertContains(fg_nov, '11/2026')
            self.assertContains(fg_nov, 'id="edit-closed-bill-btn"')
            self.assertEqual(fg_nov.context['total_estimated'], Decimal('425.00'))
            # All Nov bill rows are editable (even Nov A stored on dec_card), not readonly linked rows
            html_nov = fg_nov.content.decode('utf-8')
            self.assertNotIn('class="linked-expense-row', html_nov)
            self.assertIn('Nov A', html_nov)
            self.assertIn('Nov B', html_nov)
            self.assertIn('Oct A', html_nov)

            # Editing cross-copy item (Nov A stored on dec_card) from nov_card succeeds & syncs
            edit_resp = self.client.post(
                reverse('save_flow_item_ajax'),
                data=json.dumps({
                    'flow_group_id': nov_card.id,
                    'transaction_id': nov_a_tx.id,
                    'description': 'Nov A',
                    'amount': '210.00',
                    'date': '2026-10-27',
                    'member_id': off_member.id,
                    'realized': True,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(edit_resp.status_code, 200)
            nov_a_tx.refresh_from_db()
            self.assertEqual(nov_a_tx.flow_group_id, nov_card.id)
            self.assertEqual(get_card_bill_total(nov_card, nov_start), Decimal('435.00'))

            # Legacy migration bill (10/2026) is payable in Nov alongside 11/2026
            nov_payable = [serialize_bill(off_family, b) for b in get_payable_bills(nov_card, off_family, nov_start)]
            nov_by_period = {
                b['bill_period']: (b['bill_label'], Decimal(b['total']), b['is_legacy_migration'])
                for b in nov_payable
            }
            self.assertEqual(nov_by_period['2026-11-01'], ('11/2026', Decimal('435.00'), False))
            self.assertEqual(nov_by_period['2026-10-01'], ('10/2026', Decimal('150.00'), True))

            self.assertEqual(get_card_expense_totals(off_family, nov_start), (Decimal('0.00'), Decimal('150.00')))

            pay_leg_resp = self.client.post(
                reverse('mark_credit_card_bill_paid_ajax'),
                data=json.dumps({
                    'card_id': nov_card.id,
                    'paid_in_period': nov_start.isoformat(),
                    'bill_periods': [oct_start.isoformat()],
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(pay_leg_resp.status_code, 200)
            pay_leg_data = pay_leg_resp.json()
            payments_here = pay_leg_data['card_cycle']['payments_here']
            self.assertEqual(len(payments_here), 1)
            self.assertEqual(payments_here[0]['bill_label'], '10/2026')
            self.assertEqual(Decimal(payments_here[0]['amount']), Decimal('150.00'))
            self.assertIn(f'/flow-group/{nov_card.id}/edit/?period=2026-11-01', payments_here[0]['bill_url'])
            self.assertEqual(get_card_expense_totals(off_family, nov_start), (Decimal('150.00'), Decimal('150.00')))

            # 2. December: excludes Nov items, no Legacy migration section, bill is Open
            self.assertEqual(get_card_bill_total(dec_card, dec_start), Decimal('0.00'))
            self.assertEqual(get_card_legacy_migration_sections(dec_card, dec_start), [])
            self.assertFalse(is_card_bill_locked(dec_card, off_family, dec_start))

            dash_dec = self.client.get(
                reverse('dashboard'), {'period': dec_start.isoformat()})
            self.assertContains(dash_dec, 'Open bill:')

            serialized = [serialize_bill(off_family, b) for b in get_payable_bills(dec_card, off_family, dec_start)]
            by_period = {b['bill_period']: (b['bill_label'], Decimal(b['total'])) for b in serialized}
            self.assertNotIn('2026-10-01', by_period)
            self.assertEqual(by_period['2026-11-01'], ('11/2026', Decimal('435.00')))
            self.assertEqual(by_period['2026-12-01'], ('12/2026', Decimal('0.00')))

            paid_tot, exp_tot = get_card_expense_totals(off_family, dec_start)
            self.assertEqual((paid_tot, exp_tot), (Decimal('0.00'), Decimal('435.00')))

            # 3. Post-closing item added on Dec 30 appears as Next Bill on Dec, then moves to Jan once Jan opens
            nb_resp = self.client.post(
                reverse('save_flow_item_ajax'),
                data=json.dumps({
                    'flow_group_id': dec_card.id,
                    'description': 'Dec 30 Next Bill',
                    'amount': '90.00',
                    'date': '2026-12-30',
                    'member_id': off_member.id,
                    'realized': False,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(nb_resp.status_code, 200)
            self.assertEqual(nb_resp.json()['bill_bucket'], 'next')
            self.assertEqual(get_card_next_bill_total(dec_card, dec_start), Decimal('90.00'))

            jan_card = FlowGroup.objects.create(
                family=off_family, name='Patricia Card', owner=off_user,
                is_credit_card=True, is_recurring=True, due_day=25,
                period_start_date=jan_start, currency='USD',
            )
            self.assertIsNone(get_card_next_bill_total(dec_card, dec_start))
            self.assertEqual(get_card_bill_total(jan_card, jan_start), Decimal('90.00'))

        with lang_override('pt-br'):
            self.assertEqual(gettext('Legacy migration'), 'Migração legada')

    def test_dashboard_estimated_expenses_open_and_paid_bills(self):
        """Estimated expenses include open bill closing in period unless a bill was already paid."""
        from finances.views.views_utils import get_default_income_flow_group

        # 1. Open bill closing in current period (realized + unrealized + linked, excluding Next Bill)
        open_card = FlowGroup.objects.create(
            family=self.family, name='Josias Card', owner=self.user,
            is_credit_card=True, due_day=14, is_recurring=True,
            period_start_date=self.p0, currency='USD',
        )
        linked_grp = FlowGroup.objects.create(
            family=self.family, name='Fuel CC', owner=self.user,
            is_credit_card=True, linked_card=open_card,
            period_start_date=self.p0, currency='USD',
        )
        self._card_expense(open_card, 5, '200.00', realized=True)
        self._card_expense(open_card, 10, '153.16', realized=False)
        self._card_expense(linked_grp, 12, '200.00', realized=False)
        # Post-closing item belongs to Next Bill and must NOT enter P0 estimate
        self._card_expense(open_card, 20, '90.00', realized=False)

        income_grp = get_default_income_flow_group(self.family, self.user, self.p0, currency='USD')
        Transaction.objects.create(
            flow_group=income_grp, description='Paycheck',
            amount=Money('1000.00', 'USD'), date=self.p0, realized=True, member=self.member,
        )

        self.assertEqual(
            get_card_expense_totals(self.family, self.p0, currency='USD'),
            (Decimal('0.00'), Decimal('553.16')),
        )
        summary_p0 = self._balance_for(self.p0, currency='USD')
        self.assertEqual(summary_p0['total_budgeted_expense'], Decimal('553.16'))
        self.assertEqual(summary_p0['total_realized_expense'], Decimal('0.00'))
        self.assertEqual(summary_p0['estimated_result'], Decimal('446.84'))

        # Multi-currency isolation: CAD open bill must not leak into USD estimate
        cad_open = FlowGroup.objects.create(
            family=self.family, name='CAD Open', owner=self.user,
            is_credit_card=True, due_day=14, is_recurring=True,
            period_start_date=self.p0, currency='CAD',
        )
        self._card_expense(cad_open, 6, '333.00', currency='CAD', realized=False)
        self.assertEqual(
            self._balance_for(self.p0, currency='USD')['total_budgeted_expense'],
            Decimal('553.16'),
        )
        self.assertEqual(
            self._balance_for(self.p0, currency='CAD')['total_budgeted_expense'],
            Decimal('333.00'),
        )

        # 2. Paid bill in period overrides open bill estimate (single & multiple paid bills + reversal)
        self._card_expense(self.card_p0, 10, '922.36', realized=False)
        self._card_expense(self.card_p1, 10, '200.00', realized=False)
        self._card_expense(self.card_p2, 10, '80.00', realized=False)

        self.client.force_login(self.user)
        # Before paying in P1: card_p0 (922.36) is unpaid previous bill for Test Card
        self.assertEqual(
            get_card_expense_totals(self.family, self.p1, currency='USD'),
            (Decimal('0.00'), Decimal('922.36')),
        )

        # Pay P0 (922.36) in P1: both Estimated and Realized for Test Card equal 922.36 (not 922.36 + 200.00)
        self._set_payments(card=self.card_p1, bill_periods=[self.p0], paid_in=self.p1)
        self.assertEqual(
            get_card_expense_totals(self.family, self.p1, currency='USD'),
            (Decimal('922.36'), Decimal('922.36')),
        )
        summary_p1 = self._balance_for(self.p1, currency='USD')
        self.assertEqual(summary_p1['total_budgeted_expense'], Decimal('922.36'))
        self.assertEqual(summary_p1['total_realized_expense'], Decimal('922.36'))

        # Historical P0 whose bill was settled in P1 has 0.00 paid & 0.00 expected in P0 for Test Card
        self.assertEqual(
            get_card_expense_totals(self.family, self.p0, currency='USD'),
            (Decimal('0.00'), Decimal('553.16')),
        )

        # Pay TWO bills (P0=922.36 + P1=200.00) in P2 while P2 has open bill 80.00 -> both equal 1122.36
        self._set_payments(card=self.card_p1, bill_periods=[], paid_in=self.p1)
        self._set_payments(card=self.card_p2, bill_periods=[self.p0, self.p1], paid_in=self.p2)
        self.assertEqual(
            get_card_expense_totals(self.family, self.p2, currency='USD'),
            (Decimal('1122.36'), Decimal('1122.36')),
        )
        summary_p2 = self._balance_for(self.p2, currency='USD')
        self.assertEqual(summary_p2['total_budgeted_expense'], Decimal('1122.36'))
        self.assertEqual(summary_p2['total_realized_expense'], Decimal('1122.36'))

        # Reverting payment in P2 restores Realized=0.00 and Estimated=unpaid_prev (200.00)
        self._set_payments(card=self.card_p2, bill_periods=[], paid_in=self.p2)
        self.assertEqual(
            get_card_expense_totals(self.family, self.p2, currency='USD'),
            (Decimal('0.00'), Decimal('200.00')),
        )

        # 3. Bi-weekly periods: open bill only counts in the period where closing_date falls
        bw_user = User.objects.create_user(
            username='bwuser', email='bw@example.com', password='testpass123')
        bw_family = Family.objects.create(name='Biweekly Family')
        bw_p0 = date(2026, 11, 17)
        bw_p1 = date(2026, 12, 1)
        bw_p2 = date(2026, 12, 15)
        FamilyConfiguration.objects.create(
            family=bw_family, period_type='B', base_date=bw_p1,
            base_currency='USD', card_cycle_start=bw_p0, card_cycle_migrated=True,
        )
        bw_member = FamilyMember.objects.create(
            family=bw_family, user=bw_user, role='PARENT')
        for ps, pe in (
            (bw_p0, date(2026, 11, 30)),
            (bw_p1, date(2026, 12, 14)),
            (bw_p2, date(2026, 12, 28)),
        ):
            Period.objects.create(
                family=bw_family, start_date=ps, end_date=pe,
                period_type='B', currency='USD',
            )
        bw_card_p0 = FlowGroup.objects.create(
            family=bw_family, name='BW Card', owner=bw_user,
            is_credit_card=True, due_day=25, is_recurring=True,
            period_start_date=bw_p0, currency='USD',
        )
        Transaction.objects.create(
            flow_group=bw_card_p0, description='Old Bill',
            amount=Money('400.00', 'USD'), date=date(2026, 11, 20),
            realized=False, member=bw_member,
        )
        bw_card_p1 = FlowGroup.objects.create(
            family=bw_family, name='BW Card', owner=bw_user,
            is_credit_card=True, due_day=25, is_recurring=True,
            period_start_date=bw_p1, currency='USD',
        )
        Transaction.objects.create(
            flow_group=bw_card_p1, description='Dec 5',
            amount=Money('300.00', 'USD'), date=date(2026, 12, 5),
            realized=False, member=bw_member,
        )
        bw_card_p2 = FlowGroup.objects.create(
            family=bw_family, name='BW Card', owner=bw_user,
            is_credit_card=True, due_day=25, is_recurring=True,
            period_start_date=bw_p2, currency='USD',
        )

        # In bw_p1 (Dec 1..Dec 14): closing_date is Dec 25 (outside period), nothing paid -> 0.00
        self.assertEqual(
            get_card_expense_totals(bw_family, bw_p1, currency='USD', period_end_date=date(2026, 12, 14)),
            (Decimal('0.00'), Decimal('0.00')),
        )
        # If bw_p0 (400.00) is paid in bw_p1, paid total counts even though closing date is outside bw_p1
        CreditCardBillPayment.objects.create(
            family=bw_family, card_name='BW Card', currency='USD',
            bill_month=bw_p0, amount=Decimal('400.00'),
            paid_in_period=bw_p1, paid_by=bw_user,
        )
        self.assertEqual(
            get_card_expense_totals(bw_family, bw_p1, currency='USD', period_end_date=date(2026, 12, 14)),
            (Decimal('400.00'), Decimal('400.00')),
        )
        # In bw_p2 (Dec 15..Dec 28): closing_date is Dec 25 (inside period), bw_p1 (Dec) is unpaid -> 300.00
        self.assertEqual(
            get_card_expense_totals(bw_family, bw_p2, currency='USD', period_end_date=date(2026, 12, 28)),
            (Decimal('0.00'), Decimal('300.00')),
        )

    def test_edit_closed_bill_allows_all_modifications_and_enforces_lock(self):
        """Closed/paid bills expose edit defaults, support full edits when unlocked, and enforce lock."""
        from unittest.mock import patch
        from django.utils.translation import gettext, override as lang_override

        self.client.force_login(self.user)

        # 1. Detail view of a closed cycle bill exposes card_edit_default_date inside the closed cycle
        #    and uses lg:hidden for tablet/mobile Edit Bill button container.
        closing_p0 = self.p0.replace(day=self.DUE_DAY)
        with patch('django.utils.timezone.localdate', return_value=self.p0.replace(day=self.DUE_DAY + 3)):
            fg_p0 = self.client.get(
                reverse('edit_flow_group', args=[self.card_p0.id]),
                {'period': self.p0.isoformat()},
            )
        self.assertEqual(fg_p0.status_code, 200)
        self.assertTrue(fg_p0.context['is_bill_locked'])
        self.assertEqual(fg_p0.context['card_edit_default_date'], closing_p0.isoformat())
        self.assertContains(fg_p0, f'data-card-edit-default-date="{closing_p0.isoformat()}"')
        self.assertContains(fg_p0, f'data-default-date="{fg_p0.context["today_date"]}"')
        self.assertContains(fg_p0, 'class="lg:hidden flex flex-wrap items-center gap-3"')
        self.assertContains(fg_p0, 'data-action="toggle-new-item-realized"')
        self.assertContains(fg_p0, 'data-i18n-moved-to-bill=')

        # 2. Closed cycle bill with paid payment: add, edit, move previous/next, toggle fixed, delete
        base_tx = self._card_expense(self.card_p0, 10, '100.00')
        self._set_payments(card=self.card_p1, bill_periods=[self.p0], paid_in=self.p1)
        payment = CreditCardBillPayment.objects.get(
            family=self.family, card_name='Test Card', bill_month=self.p0)

        with patch('django.utils.timezone.localdate', return_value=self.p0.replace(day=self.DUE_DAY + 3)):
            # Explicit allow_closed_edit=False on locked closed bill is rejected (400)
            blocked_add = self.client.post(
                reverse('save_flow_item_ajax'),
                data=json.dumps({
                    'flow_group_id': self.card_p0.id,
                    'description': 'Blocked Closed Item',
                    'amount': '10.00',
                    'date': self.p0.replace(day=12).isoformat(),
                    'member_id': self.member.id,
                    'realized': False,
                    'allow_closed_edit': False,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(blocked_add.status_code, 400)

            blocked_edit = self.client.post(
                reverse('save_flow_item_ajax'),
                data=json.dumps({
                    'flow_group_id': self.card_p0.id,
                    'transaction_id': base_tx.id,
                    'description': 'Blocked Edit',
                    'amount': '150.00',
                    'date': base_tx.date.isoformat(),
                    'member_id': self.member.id,
                    'realized': True,
                    'allow_closed_edit': False,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(blocked_edit.status_code, 400)

            blocked_fixed = self.client.post(
                reverse('toggle_transaction_fixed_ajax'),
                data=json.dumps({
                    'transaction_id': base_tx.id,
                    'allow_closed_edit': False,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(blocked_fixed.status_code, 400)

            blocked_del = self.client.post(
                reverse('delete_flow_item_ajax'),
                data=json.dumps({
                    'transaction_id': base_tx.id,
                    'allow_closed_edit': False,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(blocked_del.status_code, 400)

            # With allow_closed_edit=True: add inside closed bill succeeds and syncs payment
            add_resp = self.client.post(
                reverse('save_flow_item_ajax'),
                data=json.dumps({
                    'flow_group_id': self.card_p0.id,
                    'description': 'Forgotten Dinner',
                    'amount': '50.00',
                    'date': closing_p0.isoformat(),
                    'member_id': self.member.id,
                    'realized': True,
                    'is_fixed': True,
                    'allow_closed_edit': True,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(add_resp.status_code, 200)
            added_id = add_resp.json()['transaction_id']
            self.assertEqual(add_resp.json()['bill_bucket'], 'current')
            payment.refresh_from_db()
            self.assertEqual(payment.amount, Decimal('150.00'))

            # Toggle fixed with allow_closed_edit=True succeeds
            fixed_resp = self.client.post(
                reverse('toggle_transaction_fixed_ajax'),
                data=json.dumps({
                    'transaction_id': added_id,
                    'allow_closed_edit': True,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(fixed_resp.status_code, 200)
            self.assertFalse(fixed_resp.json()['is_fixed'])

            # Move item to next bill (p1) reports moved_direction == 'next'
            move_next_resp = self.client.post(
                reverse('save_flow_item_ajax'),
                data=json.dumps({
                    'flow_group_id': self.card_p0.id,
                    'transaction_id': added_id,
                    'description': 'Moved To Next',
                    'amount': '50.00',
                    'date': self.p0.replace(day=self.DUE_DAY + 2).isoformat(),
                    'member_id': self.member.id,
                    'realized': True,
                    'allow_closed_edit': True,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(move_next_resp.status_code, 200)
            move_next_data = move_next_resp.json()
            self.assertTrue(move_next_data['moved_to_next_bill'])
            self.assertEqual(move_next_data['moved_direction'], 'next')
            self.assertEqual(move_next_data['target_flow_group_id'], self.card_p1.id)
            payment.refresh_from_db()
            self.assertEqual(payment.amount, Decimal('100.00'))

            # Move item back to previous bill (p0) from p1 reports moved_direction == 'previous'
            move_prev_resp = self.client.post(
                reverse('save_flow_item_ajax'),
                data=json.dumps({
                    'flow_group_id': self.card_p1.id,
                    'transaction_id': added_id,
                    'description': 'Moved Back To Prev',
                    'amount': '40.00',
                    'date': self.p0.replace(day=15).isoformat(),
                    'member_id': self.member.id,
                    'realized': True,
                    'allow_closed_edit': True,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(move_prev_resp.status_code, 200)
            move_prev_data = move_prev_resp.json()
            self.assertTrue(move_prev_data['moved_to_next_bill'])
            self.assertEqual(move_prev_data['moved_direction'], 'previous')
            self.assertEqual(move_prev_data['target_flow_group_id'], self.card_p0.id)
            payment.refresh_from_db()
            self.assertEqual(payment.amount, Decimal('140.00'))

            # Delete added item with allow_closed_edit=True syncs payment back to 100.00
            del_resp = self.client.post(
                reverse('delete_flow_item_ajax'),
                data=json.dumps({
                    'transaction_id': added_id,
                    'allow_closed_edit': True,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(del_resp.status_code, 200)
            payment.refresh_from_db()
            self.assertEqual(payment.amount, Decimal('100.00'))

            # Adding a post-closing item on card_p2 (no next period copy) with allow_closed_edit=False succeeds
            next_bill_add = self.client.post(
                reverse('save_flow_item_ajax'),
                data=json.dumps({
                    'flow_group_id': self.card_p2.id,
                    'description': 'Post Closing Item',
                    'amount': '25.00',
                    'date': self.p2.replace(day=self.DUE_DAY + 2).isoformat(),
                    'member_id': self.member.id,
                    'realized': False,
                    'allow_closed_edit': False,
                }),
                content_type='application/json',
                HTTP_X_REQUESTED_WITH='XMLHttpRequest',
            )
            self.assertEqual(next_bill_add.status_code, 200)
            self.assertEqual(next_bill_add.json()['bill_bucket'], 'next')

        # 3. Legacy closed card: add + delete with allow_closed_edit=True keeps budgeted_amount synced
        legacy_card = FlowGroup.objects.create(
            family=self.family, name='Legacy Edit Card', owner=self.user,
            is_credit_card=True, closed=True,
            budgeted_amount=Money('100.00', 'USD'),
            period_start_date=self.p_minus_1, currency='USD',
        )
        Transaction.objects.create(
            flow_group=legacy_card, description='Initial Legacy',
            amount=Money('100.00', 'USD'), date=self.p_minus_1.replace(day=10),
            realized=True, member=self.member,
        )
        legacy_add = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': legacy_card.id,
                'description': 'Added Legacy Item',
                'amount': '35.00',
                'date': self.p_minus_1.replace(day=12).isoformat(),
                'member_id': self.member.id,
                'realized': True,
                'allow_closed_edit': True,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(legacy_add.status_code, 200)
        legacy_card.refresh_from_db()
        self.assertEqual(legacy_card.budgeted_amount.amount, Decimal('135.00'))

        legacy_del = self.client.post(
            reverse('delete_flow_item_ajax'),
            data=json.dumps({
                'transaction_id': legacy_add.json()['transaction_id'],
                'allow_closed_edit': True,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(legacy_del.status_code, 200)
        legacy_card.refresh_from_db()
        self.assertEqual(legacy_card.budgeted_amount.amount, Decimal('100.00'))

        # 4. CHILD member cannot add, edit, or delete on a locked closed bill (403)
        child_user = User.objects.create_user(
            username='billchild', email='billchild@example.com', password='testpass123')
        child_member = FamilyMember.objects.create(
            family=self.family, user=child_user, role='CHILD')
        self.card_p0.is_shared = True
        self.card_p0.save(update_fields=['is_shared'])
        self.card_p0.assigned_children.add(child_member)
        self.client.force_login(child_user)

        child_add = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': self.card_p0.id,
                'description': 'Child Attempt',
                'amount': '10.00',
                'date': self.p0.replace(day=10).isoformat(),
                'member_id': child_member.id,
                'realized': False,
                'allow_closed_edit': True,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(child_add.status_code, 403)

        child_del = self.client.post(
            reverse('delete_flow_item_ajax'),
            data=json.dumps({
                'transaction_id': base_tx.id,
                'allow_closed_edit': True,
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(child_del.status_code, 403)

        # 5. PT-BR compiled translations for new closed-bill strings
        with lang_override('pt-br'):
            self.assertEqual(
                gettext('Item moved to Bill (%(period)s).'),
                'Item movido para a Fatura (%(period)s).',
            )
            self.assertEqual(
                gettext('Only Parents and Admins can edit a closed credit card bill.'),
                'Apenas Pais e Administradores podem editar uma fatura fechada.',
            )
            self.assertEqual(
                gettext('This bill is closed. Click Edit Bill to make corrections.'),
                'Esta fatura está fechada. Clique em Editar Fatura para fazer correções.',
            )

    def test_mid_period_query_normalizes_selected_period_and_card_payment(self):
        from finances.models import EXPENSE_MAIN
        from finances.utils.credit_card_utils import build_card_cycle_context

        mid_date = self.p0.replace(day=24)
        self.client.force_login(self.user)

        # Visiting /lists/ must emit canonical period start in sidebar links (never mid-month)
        lists_resp = self.client.get(reverse('shop_lists_dashboard'))
        self.assertEqual(lists_resp.status_code, 200)
        lists_html = lists_resp.content.decode('utf-8')
        self.assertIn(f'?period={self.p0.isoformat()}', lists_html)
        self.assertNotIn(f'?period={mid_date.isoformat()}', lists_html)

        # Even if a client sends a mid-month date, both endpoints normalize to canonical start
        card = FlowGroup.objects.create(
            family=self.family,
            owner=self.user,
            name='Norm Card',
            group_type=EXPENSE_MAIN,
            budgeted_amount=Money(0, 'USD'),
            period_start_date=self.p0,
            currency='USD',
            is_credit_card=True,
            due_day=14,
        )
        Transaction.objects.create(
            flow_group=card,
            description='Charge',
            amount=Money(100, 'USD'),
            date=self.p0.replace(day=5),
            realized=True,
            member=self.member,
        )

        cycles_resp = self.client.get(
            reverse('list_credit_card_closed_cycles_ajax'),
            {'card_id': card.id, 'period': mid_date.isoformat()},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(cycles_resp.status_code, 200)
        self.assertEqual(cycles_resp.json()['paid_in_period'], self.p0.isoformat())

        pay_resp = self.client.post(
            reverse('mark_credit_card_bill_paid_ajax'),
            data=json.dumps({
                'card_id': card.id,
                'paid_in_period': mid_date.isoformat(),
                'bill_periods': [self.p0.isoformat()],
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(pay_resp.status_code, 200)
        self.assertEqual(pay_resp.json()['paid_in_period'], self.p0.isoformat())

        payment = CreditCardBillPayment.objects.get(family=self.family, card_name='Norm Card')
        self.assertEqual(payment.paid_in_period, self.p0)

        cycle_ctx = build_card_cycle_context(card, self.family, self.p0)
        self.assertTrue(cycle_ctx['paid_toggle_on'])

    def test_due_day_limited_to_1_28_and_pending_bills_context_and_ui(self):
        """due_day validates 1-28; card_cycle exposes pending_bills; card UI renders picker & panel."""
        from finances.forms import FlowGroupForm
        from finances.utils.credit_card_utils import build_card_cycle_context, set_bill_payments

        self.client.force_login(self.user)

        # 1. FlowGroupForm validation accepts 1 and 28, rejects 0 and 29
        for valid_day in (1, 28):
            form = FlowGroupForm(
                data={
                    'name': f'Form Card {valid_day}',
                    'budgeted_amount': '0.00',
                    'is_credit_card': True,
                    'due_day': valid_day,
                },
                family=self.family,
                period=self.p0,
            )
            self.assertTrue(form.is_valid(), f'Expected due_day={valid_day} to be valid: {form.errors}')

        for invalid_day in (0, 29, 31):
            form = FlowGroupForm(
                data={
                    'name': f'Form Card {invalid_day}',
                    'budgeted_amount': '0.00',
                    'is_credit_card': True,
                    'due_day': invalid_day,
                },
                family=self.family,
                period=self.p0,
            )
            self.assertFalse(form.is_valid())
            self.assertIn('due_day', form.errors)

        # 2. AJAX create/update endpoints reject 29 and 0, accept 28
        create_bad = self.client.post(
            reverse('create_credit_card_ajax'),
            data=json.dumps({'name': 'Bad Day Card', 'due_day': 29}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(create_bad.status_code, 400)

        create_zero = self.client.post(
            reverse('create_credit_card_ajax'),
            data=json.dumps({'name': 'Zero Day Card', 'due_day': 0}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(create_zero.status_code, 400)

        create_ok = self.client.post(
            reverse('create_credit_card_ajax'),
            data=json.dumps({'name': 'Valid 28 Card', 'due_day': 28}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(create_ok.status_code, 200)
        new_card_id = create_ok.json()['credit_card']['id']

        update_bad = self.client.post(
            reverse('update_credit_card_ajax'),
            data=json.dumps({'credit_card_id': new_card_id, 'name': 'Valid 28 Card', 'due_day': 29}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(update_bad.status_code, 400)

        # 3. build_card_cycle_context exposes pending_bills (unpaid & > 0) and updates after payment
        self._card_expense(self.card_p0, 10, '100.00')
        self._card_expense(self.card_p1, 10, '250.00')
        # card_p2 intentionally left at 0.00 to verify zero-value bills are excluded

        ctx_before = build_card_cycle_context(self.card_p1, self.family, self.p1)
        pending_periods = [b['bill_period'] for b in ctx_before['pending_bills']]
        self.assertEqual(pending_periods, [self.p1.isoformat(), self.p0.isoformat()])
        self.assertEqual(ctx_before['pending_bills_total'], '350.00')
        by_period = {b['bill_period']: b for b in ctx_before['pending_bills']}
        self.assertTrue(by_period[self.p1.isoformat()]['is_current_period'])
        self.assertFalse(by_period[self.p0.isoformat()]['is_current_period'])
        self.assertIn('bill_url', by_period[self.p0.isoformat()])

        # Card detail page renders compact closing picker, pending bills panel & mobile overflow menu
        fg_resp = self.client.get(
            reverse('edit_flow_group', args=[self.card_p1.id]),
            {'period': self.p1.isoformat()},
        )
        self.assertEqual(fg_resp.status_code, 200)
        self.assertContains(fg_resp, 'id="closing-day-picker-btn"')
        self.assertContains(fg_resp, 'id="card-pending-bills-panel"')
        self.assertContains(fg_resp, 'id="fg-mobile-more-btn"')

        # After paying p0 in p1, p0 leaves pending_bills
        set_bill_payments(self.card_p1, self.family, self.p1, [self.p0], user=self.user)
        ctx_after = build_card_cycle_context(self.card_p1, self.family, self.p1)
        self.assertEqual([b['bill_period'] for b in ctx_after['pending_bills']], [self.p1.isoformat()])
        self.assertEqual(ctx_after['pending_bills_total'], '250.00')


class PostUpdateAuthorizationTest(TestCase):
    """Post-update screen authorization: retry, the credit-card boundary and
    finalize are admin duties, so they require an admin identification on the
    screen or an authenticated ADMIN/PARENT session, scoped to that family."""

    AJAX = {'content_type': 'application/json', 'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}
    ADMIN_PASS = 'Admin123!'

    def setUp(self):
        from finances.context_processors import VERSION
        from finances.models import UpdatePhaseState

        self.version = VERSION
        self.family = Family.objects.create(name='Auth Family')
        self.config = FamilyConfiguration.objects.create(
            family=self.family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_start=None, card_cycle_migrated=True,
        )
        self.admin_user = User.objects.create_user(username='auth_admin', password=self.ADMIN_PASS)
        self.admin = FamilyMember.objects.create(
            family=self.family, user=self.admin_user, role='ADMIN')
        self.parent_user = User.objects.create_user(
            username='auth_parent', email='parent@auth.test', password='Parent123!')
        self.parent = FamilyMember.objects.create(
            family=self.family, user=self.parent_user, role='PARENT')
        self.child_user = User.objects.create_user(
            username='auth_child', email='child@auth.test', password='Child123!')
        self.child = FamilyMember.objects.create(
            family=self.family, user=self.child_user, role='CHILD')

        # Update applied, automatic phase already completed, nothing pending
        SystemVersion.set_version('1.9.0')
        UpdatePhaseState.mark_run_for(VERSION)

    def _add_card(self, family):
        """Give the family a credit card whose billing boundary is unconfirmed."""
        FamilyConfiguration.objects.filter(family=family).update(card_cycle_migrated=False)
        FlowGroup.objects.create(
            family=family, name='Auth Card', owner=self.admin_user,
            is_credit_card=True, due_day=None,
            period_start_date=timezone.localdate().replace(day=1), currency='USD',
        )

    def _add_family(self, name, with_card=False, child_without_email=False):
        """Second family with its own admin; returns its admin and child members."""
        slug = name.lower().replace(' ', '')
        admin_user = User.objects.create_user(username=f'admin_{slug}', password=self.ADMIN_PASS)
        family = Family.objects.create(name=name)
        FamilyConfiguration.objects.create(
            family=family, period_type='M', starting_day=1,
            base_currency='USD', card_cycle_start=None, card_cycle_migrated=not with_card,
        )
        admin = FamilyMember.objects.create(family=family, user=admin_user, role='ADMIN')
        child = None
        if child_without_email:
            child_user = User.objects.create_user(username=f'kid_{slug}', password='Kid12345!')
            child = FamilyMember.objects.create(family=family, user=child_user, role='CHILD')
        if with_card:
            self._add_card(family)
        return {'family': family, 'admin': admin, 'child': child}

    def _identify(self, admin, password=None):
        return self.client.post(
            reverse('post_update_identify'),
            data=json.dumps({'admin_id': admin.id, 'password': password or self.ADMIN_PASS}),
            **self.AJAX,
        )

    def _save_card_cycle(self, selections):
        return self.client.post(
            reverse('post_update_save_card_cycle'),
            data=json.dumps({'selections': selections}), **self.AJAX,
        )

    def _assert_identification_gate(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="identify-form"')
        self.assertNotContains(response, reverse('post_update_finalize'))
        self.assertNotContains(response, reverse('post_update_retry'))

    def test_anonymous_and_child_only_see_identification_gate(self):
        """Without admin identification the screen discloses nothing and offers no action."""
        self._add_family('Family B', with_card=True)

        resp = self.client.get(reverse('post_update'))
        self._assert_identification_gate(resp)
        self.assertNotContains(resp, reverse('post_update_save_card_cycle'))

        self.client.force_login(self.child_user)
        self._assert_identification_gate(self.client.get(reverse('post_update')))

    def test_actions_require_admin_identification(self):
        """Anonymous and CHILD callers get 403 on retry, card boundary and finalize."""
        other = self._add_family('Family B', with_card=True)
        self._add_card(self.family)
        selections = {str(self.family.id): 'none', str(other['family'].id): 'none'}

        self.client.force_login(self.child_user)
        child_resp = self.client.post(reverse('post_update_finalize'))
        self.client.logout()

        for resp in (self.client.post(reverse('post_update_finalize')), child_resp):
            self.assertEqual(resp.status_code, 403)
            self.assertContains(resp, 'Authorization required.', status_code=403)

        denied = self.client.post(reverse('post_update_finalize'), data='{}', **self.AJAX)
        self.assertEqual(denied.status_code, 403)
        self.assertFalse(denied.json()['success'])

        self.assertEqual(self._save_card_cycle(selections).status_code, 403)
        for config in FamilyConfiguration.objects.filter(family_id__in=(self.family.id, other['family'].id)):
            self.assertFalse(config.card_cycle_migrated)

        from finances.models import UpdatePhaseState
        self.assertEqual(self.client.post(reverse('post_update_retry')).status_code, 403)
        self.assertTrue(UpdatePhaseState.has_run_for(self.version))
        self.assertEqual(SystemVersion.get_current_version(), '1.9.0')

    def test_identification_unlocks_finalize(self):
        """Wrong password is rejected; the right one authorizes the final OK and is then cleared."""
        self.assertEqual(self._identify(self.admin, password='Wrong123!').status_code, 400)
        self._assert_identification_gate(self.client.get(reverse('post_update')))

        resp = self._identify(self.admin)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([a['member_id'] for a in resp.json()['admins']], [self.admin.id])

        screen = self.client.get(reverse('post_update'))
        self.assertNotContains(screen, 'id="identify-form"')
        self.assertContains(screen, reverse('post_update_finalize'))

        self.assertEqual(self.client.post(reverse('post_update_finalize')).status_code, 302)
        self.assertEqual(SystemVersion.get_current_version(), self.version)
        for key in ('post_update_authed', 'post_update_admin_family_id', 'post_update_family_id'):
            self.assertNotIn(key, self.client.session)

        # Update finished: the endpoint stays closed afterwards
        self.assertEqual(self.client.post(reverse('post_update_finalize')).status_code, 403)

    def test_authenticated_parent_finalizes_without_identification(self):
        """An authenticated ADMIN/PARENT session is already authorized."""
        self.client.force_login(self.parent_user)
        screen = self.client.get(reverse('post_update'))
        self.assertNotContains(screen, 'id="identify-form"')
        self.assertContains(screen, reverse('post_update_finalize'))
        self.assertEqual(self.client.post(reverse('post_update_finalize')).status_code, 302)
        self.assertEqual(SystemVersion.get_current_version(), self.version)

    def test_authenticated_parent_must_identify_for_assign_emails(self):
        """The assign-emails step resets the admin password, so adults identify too."""
        kid_user = User.objects.create_user(username='auth_kid', password='Kid12345!')
        FamilyMember.objects.create(family=self.family, user=kid_user, role='CHILD')

        self.client.force_login(self.parent_user)
        screen = self.client.get(reverse('post_update'))
        self.assertContains(screen, 'id="identify-form"')
        self.assertNotContains(screen, 'id="choose-admin-form"')

        self.assertEqual(self._identify(self.admin).status_code, 200)
        screen = self.client.get(reverse('post_update'))
        self.assertNotContains(screen, 'id="identify-form"')
        self.assertContains(screen, 'id="choose-admin-form"')

    def test_retry_requires_identification_when_phase_failed(self):
        """A failed automatic phase can only be retried after identification."""
        from unittest.mock import patch
        from finances.models import UpdatePhaseState
        UpdatePhaseState.clear_for(self.version)

        with patch('finances.views.views_post_update.run_migrations', return_value=(False, 'boom')), \
             patch('finances.views.views_post_update.execute_update_script', return_value='OK'):
            self.assertEqual(self.client.post(reverse('post_update_retry')).status_code, 403)
            self._assert_identification_gate(self.client.get(reverse('post_update')))

            self.assertEqual(self._identify(self.admin).status_code, 200)
            screen = self.client.get(reverse('post_update'))
            self.assertNotContains(screen, 'id="identify-form"')
            self.assertContains(screen, reverse('post_update_retry'))

            resp = self.client.post(reverse('post_update_retry'))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], reverse('post_update'))
        self.assertEqual(SystemVersion.get_current_version(), '1.9.0')

    def test_card_boundary_is_scoped_and_handed_over(self):
        """Each family boundary is applied by its own admin; the last one finalizes."""
        other = self._add_family('Family B', with_card=True)
        self._add_card(self.family)
        own_id, other_id = str(self.family.id), str(other['family'].id)

        self.assertEqual(self._save_card_cycle({own_id: 'none', other_id: 'none'}).status_code, 403)

        self.assertEqual(self._identify(self.admin).status_code, 200)
        screen = self.client.get(reverse('post_update'))
        self.assertContains(screen, f'id="card-cycle-select-{own_id}"')
        self.assertNotContains(screen, f'id="card-cycle-select-{other_id}"')

        resp = self._save_card_cycle({own_id: 'none', other_id: 'none'})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()['complete'])
        self.config.refresh_from_db()
        self.assertTrue(self.config.card_cycle_migrated)
        other_config = FamilyConfiguration.objects.get(family_id=other_id)
        self.assertFalse(other_config.card_cycle_migrated)

        # Own family done, another one pending: back to the gate for the other admin
        stage = self.client.get(reverse('post_update_step_data')).json()['stage']
        self.assertEqual(stage, 'identify')
        gate = self.client.get(reverse('post_update'))
        self.assertContains(gate, other['admin'].user.username)
        self.assertNotContains(gate, self.admin_user.username)

        self.assertEqual(self._identify(other['admin']).status_code, 200)
        resp = self._save_card_cycle({other_id: 'none'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['complete'])

        screen = self.client.get(reverse('post_update'))
        self.assertNotContains(screen, 'id="identify-form"')
        self.assertContains(screen, reverse('post_update_finalize'))
        self.assertEqual(self.client.post(reverse('post_update_finalize')).status_code, 302)
        self.assertEqual(SystemVersion.get_current_version(), self.version)

    def test_identify_rejects_admin_of_idle_family(self):
        """While another family has pending work, only its admins may identify."""
        other = self._add_family('Family B', with_card=True)

        gate = self.client.get(reverse('post_update'))
        self.assertContains(gate, other['admin'].user.username)
        self.assertNotContains(gate, self.admin_user.username)

        resp = self._identify(self.admin)
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.json()['success'])
        self.assertNotIn('post_update_authed', self.client.session)

        # Nothing pending anywhere: any admin may identify to finalize
        FamilyConfiguration.objects.filter(family=other['family']).update(card_cycle_migrated=True)
        self.assertEqual(self._identify(self.admin).status_code, 200)
        self.assertContains(self.client.get(reverse('post_update')), reverse('post_update_finalize'))

    def test_assign_emails_hands_over_to_next_family(self):
        """Emails of one family are saved per admin; the screen moves on to the next family."""
        own_kid_user = User.objects.create_user(username='auth_kid', password='Kid12345!')
        own_kid = FamilyMember.objects.create(
            family=self.family, user=own_kid_user, role='CHILD')
        other = self._add_family('Family B', child_without_email=True)

        def choose_admin(admin):
            return self.client.post(
                reverse('post_update_choose_admin'),
                data=json.dumps({'choice': str(admin.id), 'password': 'NewAdmin123!',
                                 'confirm': 'NewAdmin123!'}),
                **self.AJAX,
            )

        def save_emails(member_id, email):
            return self.client.post(
                reverse('post_update_save_emails'),
                data=json.dumps({'emails': {str(member_id): email}}), **self.AJAX,
            )

        # Emails cannot be saved without going through identify + choose-admin
        self.assertEqual(save_emails(own_kid.id, 'kid@auth.test').status_code, 403)

        self.assertEqual(self._identify(self.admin).status_code, 200)
        self.assertEqual(choose_admin(self.admin).status_code, 200)
        listed = self.client.get(reverse('post_update_step_data')).json()['members']
        self.assertEqual(
            sorted(m['username'] for m in listed), ['auth_child', 'auth_kid', 'auth_parent'])

        resp = save_emails(own_kid.id, 'kid@auth.test')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['success'])
        self.assertFalse(resp.json()['complete'])

        self.assertEqual(self.client.get(reverse('post_update_step_data')).json()['stage'], 'identify')
        self.assertEqual(self._identify(other['admin']).status_code, 200)
        self.assertEqual(choose_admin(other['admin']).status_code, 200)
        resp = save_emails(other['child'].id, 'kid.b@auth.test')
        self.assertTrue(resp.json()['complete'])

        self.assertContains(self.client.get(reverse('post_update')), reverse('post_update_finalize'))
        self.assertEqual(self.client.post(reverse('post_update_finalize')).status_code, 302)
        self.assertEqual(SystemVersion.get_current_version(), self.version)


class PerformanceFixesTest(TestCase):
    """Tests covering Redis timeout config, GitHub cache, healthcheck, and query optimizations."""

    def tearDown(self):
        from finances.github_utils import clear_github_release_cache
        clear_github_release_cache()

    def test_redis_channel_layer_disables_socket_timeout(self):
        """settings.py must configure socket_timeout=None for Redis channel layers."""
        from pathlib import Path
        settings_text = (Path(__file__).resolve().parent.parent / 'wimm_project' / 'settings.py').read_text(encoding='utf-8')
        self.assertIn("if 'CHANNEL_LAYERS' not in globals():", settings_text)
        self.assertIn("'socket_timeout': None", settings_text.replace('"', "'"))
        self.assertIn("'socket_connect_timeout': 5", settings_text.replace('"', "'"))

    def test_github_release_cache_hit_force_refresh_and_error(self):
        """get_latest_github_release caches successes and errors and honors force_refresh."""
        from unittest import mock
        from finances.github_utils import get_latest_github_release, clear_github_release_cache

        clear_github_release_cache()

        ok_resp = mock.MagicMock(status_code=200)
        ok_resp.json.return_value = [{'tag_name': 'v9.9.9'}]

        with mock.patch('finances.github_utils.requests.get', return_value=ok_resp) as mock_get:
            first = get_latest_github_release()
            second = get_latest_github_release()
            self.assertEqual(first, {'tag_name': 'v9.9.9'})
            self.assertEqual(second, {'tag_name': 'v9.9.9'})
            self.assertEqual(mock_get.call_count, 1)

            third = get_latest_github_release(force_refresh=True)
            self.assertEqual(third, {'tag_name': 'v9.9.9'})
            self.assertEqual(mock_get.call_count, 2)

        clear_github_release_cache()
        err_resp = mock.MagicMock(status_code=503)
        with mock.patch('finances.github_utils.requests.get', return_value=err_resp) as mock_get:
            self.assertIsNone(get_latest_github_release())
            self.assertIsNone(get_latest_github_release())
            self.assertEqual(mock_get.call_count, 1)

    def test_available_periods_and_history_query_efficiency_and_values(self):
        """get_available_periods and get_periods_history compute accurate results with bulk queries."""
        import calendar
        from finances.models import FLOW_TYPE_INCOME
        from finances.utils.period_utils import get_available_periods
        from finances.views.views_utils import get_periods_history

        user = User.objects.create_user(username='perfuser', email='perf@example.com', password='pw')
        family = Family.objects.create(name='Perf Family')
        FamilyConfiguration.objects.create(
            family=family,
            period_type='M',
            starting_day=1,
            base_currency='USD',
            card_cycle_start=None,
        )
        member = FamilyMember.objects.create(family=family, user=user, role='PARENT')

        starts = [date(2026, m, 1) for m in (1, 2, 3, 4, 5)]
        for ps in starts:
            last_day = calendar.monthrange(ps.year, ps.month)[1]
            Period.objects.create(
                family=family,
                start_date=ps,
                end_date=date(ps.year, ps.month, last_day),
                period_type='M',
                currency='USD',
            )
            inc = FlowGroup.objects.create(
                family=family, name='Income', owner=user,
                group_type=FLOW_TYPE_INCOME, period_start_date=ps, currency='USD',
            )
            exp = FlowGroup.objects.create(
                family=family, name='Bills', owner=user,
                group_type='EXPENSE_MAIN', period_start_date=ps, currency='USD',
            )
            Transaction.objects.create(
                flow_group=inc, description='Salary', amount=Money('1000.00', 'USD'),
                date=ps, realized=True, member=member,
            )
            Transaction.objects.create(
                flow_group=exp, description='Rent', amount=Money('400.00', 'USD'),
                date=ps, realized=True, member=member,
            )

        # Down from 3 to 2 queries after reusing period_entries in get_current_period_dates
        with self.assertNumQueries(2):
            periods = get_available_periods(family)
        self.assertEqual(len(periods), 5)
        self.assertTrue(all(p['has_data'] for p in periods))

        # Bulk history query count stays flat regardless of period count
        # (down from 7 to 6 after reading prefetched family.configuration, and 6 to 5 reusing period_entries)
        with self.assertNumQueries(5):
            history = get_periods_history(family, starts[-1], currency='USD')
        self.assertEqual(len(history['labels']), 5)
        self.assertEqual(history['values'], [400.0, 400.0, 400.0, 400.0, 400.0])
        self.assertEqual(history['expenses_only'], [400.0, 400.0, 400.0, 400.0, 400.0])
        self.assertEqual(history['avg_savings'], 600.0)

    def test_lightweight_healthcheck_tcp(self):
        """healthcheck.py succeeds when a local TCP listener accepts connections."""
        import importlib.util
        import socket
        from pathlib import Path
        from unittest import mock

        hc_path = Path(__file__).resolve().parent.parent / 'extras' / 'docker_build' / 'build_scripts' / 'healthcheck.py'
        spec = importlib.util.spec_from_file_location('healthcheck_under_test', hc_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(('127.0.0.1', 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            with mock.patch.dict('os.environ', {'DAPHNE_PORT': str(port)}):
                self.assertEqual(mod.check_health(), 0)
        finally:
            srv.close()

        with mock.patch.dict('os.environ', {'DAPHNE_PORT': str(port)}):
            self.assertEqual(mod.check_health(), 1)

    def test_gzip_whitenoise_and_favicon_size(self):
        """GZipMiddleware, CompressedStaticFilesStorage, WHITENOISE_MAX_AGE, and compact favicon.svg."""
        from pathlib import Path
        from django.conf import settings

        self.assertIn('django.middleware.gzip.GZipMiddleware', settings.MIDDLEWARE)
        wn_idx = settings.MIDDLEWARE.index('whitenoise.middleware.WhiteNoiseMiddleware')
        gz_idx = settings.MIDDLEWARE.index('django.middleware.gzip.GZipMiddleware')
        self.assertEqual(gz_idx, wn_idx + 1)
        self.assertEqual(
            settings.STORAGES['staticfiles']['BACKEND'],
            'whitenoise.storage.CompressedStaticFilesStorage',
        )
        self.assertEqual(settings.WHITENOISE_MAX_AGE, 604800)

        favicon_path = (
            Path(__file__).resolve().parent
            / 'static' / 'finances' / 'images' / 'favicons' / 'favicon.svg'
        )
        self.assertTrue(favicon_path.exists())
        self.assertLess(favicon_path.stat().st_size, 20 * 1024)
        content = favicon_path.read_text(encoding='utf-8')
        self.assertTrue(content.startswith('<svg'))
        self.assertIn('data:image/png;base64,', content)

    def test_performance_indexes_registered(self):
        """Composite performance indexes are declared on FlowGroup, Transaction, and CreditCardBillPayment."""
        fg_indexes = {idx.name for idx in FlowGroup._meta.indexes}
        tx_indexes = {idx.name for idx in Transaction._meta.indexes}
        ccbp_indexes = {idx.name for idx in CreditCardBillPayment._meta.indexes}
        self.assertIn('fg_family_period_idx', fg_indexes)
        self.assertIn('fg_family_cc_period_idx', fg_indexes)
        self.assertIn('tx_group_realized_idx', tx_indexes)
        self.assertIn('tx_date_idx', tx_indexes)
        self.assertIn('ccbp_family_paid_period_idx', ccbp_indexes)

    @override_settings(DISABLE_MIDDLEWARE_CACHE=False)
    def test_middleware_cache_and_invalidation(self):
        """Middleware caches users_exist=True and db_version==VERSION, invalidated by SystemVersion writes."""
        from django.http import HttpResponse
        from django.test import RequestFactory
        from finances.context_processors import VERSION
        from finances.middleware import (
            PostUpdateRequiredMiddleware,
            SetupRequiredMiddleware,
            invalidate_middleware_caches,
        )

        invalidate_middleware_caches()
        User.objects.create_user(username='mwuser', email='mw@example.com', password='pw')
        SystemVersion.set_version(VERSION)

        rf = RequestFactory()
        setup_mw = SetupRequiredMiddleware(lambda r: HttpResponse('ok'))
        post_mw = PostUpdateRequiredMiddleware(lambda r: HttpResponse('ok'))

        # Warm caches
        self.assertEqual(setup_mw(rf.get('/')).status_code, 200)
        self.assertEqual(post_mw(rf.get('/')).status_code, 200)

        # Cached hits execute zero DB queries
        with self.assertNumQueries(0):
            self.assertEqual(setup_mw(rf.get('/')).status_code, 200)
            req = rf.get('/')
            self.assertEqual(post_mw(req).status_code, 200)
            self.assertEqual(req._cached_db_version, VERSION)

        # Changing SystemVersion invalidates cache immediately
        SystemVersion.set_version('0.0.1')
        resp = post_mw(rf.get('/'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/post-update/', resp['Location'])
        invalidate_middleware_caches()

    def test_ytd_and_dashboard_queries_and_accuracy(self):
        """get_year_to_date_metrics collapses aggregates and dashboard_view renders accurately."""
        import calendar
        from finances.models import FLOW_TYPE_INCOME
        from finances.context_processors import VERSION
        from finances.views.views_utils import get_year_to_date_metrics

        SystemVersion.set_version(VERSION)
        user = User.objects.create_user(username='dashperf', email='dp@example.com', password='pw')
        family = Family.objects.create(name='DashPerf Family')
        FamilyConfiguration.objects.create(
            family=family,
            period_type='M',
            starting_day=1,
            base_currency='USD',
            card_cycle_start=None,
        )
        member = FamilyMember.objects.create(family=family, user=user, role='PARENT')

        from django.utils import timezone
        today = timezone.localdate()
        ps = date(today.year, today.month, 1)
        last_day = calendar.monthrange(ps.year, ps.month)[1]
        pe = date(ps.year, ps.month, last_day)
        Period.objects.create(family=family, start_date=ps, end_date=pe, period_type='M', currency='USD')
        inc = FlowGroup.objects.create(
            family=family, name='Income (Default)', owner=user,
            group_type=FLOW_TYPE_INCOME, period_start_date=ps, currency='USD',
        )
        exp = FlowGroup.objects.create(
            family=family, name='Rent', owner=user,
            group_type='EXPENSE_MAIN', period_start_date=ps, currency='USD',
        )
        inv = FlowGroup.objects.create(
            family=family, name='Savings', owner=user,
            group_type='EXPENSE_MAIN', is_investment=True, period_start_date=ps, currency='USD',
        )
        Transaction.objects.create(
            flow_group=inc, description='Salary', amount=Money('3000.00', 'USD'),
            date=ps, realized=True, member=member,
        )
        Transaction.objects.create(
            flow_group=exp, description='Apt', amount=Money('1200.00', 'USD'),
            date=ps, realized=True, member=member,
        )
        Transaction.objects.create(
            flow_group=inv, description='Deposit', amount=Money('500.00', 'USD'),
            date=ps, realized=True, member=member,
        )

        # 1 Transaction agg + 1 CC payment scan + 1 FlowGroup agg = 3 queries
        # (down from 4 after reading prefetched family.configuration)
        with self.assertNumQueries(3):
            ytd = get_year_to_date_metrics(family, pe, member, currency='USD')
        self.assertEqual(ytd['ytd_income'], '3000.00')
        self.assertEqual(ytd['ytd_investments'], '500.00')
        self.assertEqual(ytd['ytd_savings'], '1800.00')

        self.client.force_login(user)
        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '3,000.00')
        self.assertContains(resp, '1,200.00')


class PtBrNumericLocalizationTest(TestCase):
    """Ensure PT-BR and EN numeric inputs never misparse decimal/thousand separators."""

    def setUp(self):
        import calendar
        from finances.context_processors import VERSION
        from finances.models import ShopList, ShopListItem

        SystemVersion.set_version(VERSION)
        self.user = User.objects.create_user(
            username='ptbruser', email='ptbr@example.com', password='pw', language='pt-br'
        )
        self.family = Family.objects.create(name='PTBR Family')
        FamilyConfiguration.objects.create(
            family=self.family,
            period_type='M',
            starting_day=1,
            base_currency='BRL',
        )
        self.member = FamilyMember.objects.create(family=self.family, user=self.user, role='ADMIN')

        from django.utils import timezone
        today = timezone.localdate()
        self.ps = date(today.year, today.month, 1)
        last_day = calendar.monthrange(self.ps.year, self.ps.month)[1]
        self.pe = date(self.ps.year, self.ps.month, last_day)
        Period.objects.create(family=self.family, start_date=self.ps, end_date=self.pe, period_type='M', currency='BRL')

        self.group = FlowGroup.objects.create(
            family=self.family,
            name='Fixo',
            owner=self.user,
            group_type='EXPENSE_MAIN',
            period_start_date=self.ps,
            currency='BRL',
            budgeted_amount=Money('2224.00', 'BRL'),
        )
        Transaction.objects.create(
            flow_group=self.group,
            description='Mercado',
            amount=Money('2224.50', 'BRL'),
            date=self.ps,
            realized=False,
            member=self.member,
        )

        self.shop_list = ShopList.objects.create(
            name='Compras',
            family=self.family,
            owner=self.user,
            currency='BRL',
        )
        ShopListItem.objects.create(
            description='Cafe',
            amount=Money('2224.50', 'BRL'),
            shop_list=self.shop_list,
        )
        self.client.force_login(self.user)

    def test_edit_flow_group_ptbr_renders_raw_budget_and_localized_items(self):
        from django.utils import translation

        with translation.override('pt-br'):
            resp = self.client.get(reverse('edit_flow_group', args=[self.group.id]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('data-raw-decimal="true"', html)
        self.assertIn('value="2224.00"', html)
        self.assertIn('placeholder="0,00"', html)
        self.assertIn('value="2.224,50"', html)
        self.assertNotIn('222.400,00', html)

    def test_edit_flow_group_en_renders_raw_budget_and_en_items(self):
        from django.utils import translation

        self.user.language = 'en'
        self.user.save(update_fields=['language'])
        with translation.override('en'):
            resp = self.client.get(reverse('edit_flow_group', args=[self.group.id]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('data-raw-decimal="true"', html)
        self.assertIn('value="2224.00"', html)
        self.assertIn('placeholder="0.00"', html)
        self.assertIn('value="2,224.50"', html)

    def test_edit_flow_group_post_roundtrip_ptbr(self):
        from django.utils import translation

        with translation.override('pt-br'):
            resp = self.client.post(
                reverse('edit_flow_group', args=[self.group.id]),
                {
                    'name': 'Fixo',
                    'budgeted_amount': '2224.00',
                    'is_shared': 'on',
                },
            )
        self.assertEqual(resp.status_code, 302)
        self.group.refresh_from_db()
        self.assertEqual(self.group.budgeted_amount.amount, Decimal('2224.00'))

    def test_edit_shop_list_ptbr_preserves_cents(self):
        from django.utils import translation

        with translation.override('pt-br'):
            resp = self.client.get(reverse('edit_shop_list', args=[self.shop_list.id]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        self.assertIn('value="2.224,50"', html)


class FiniteRecurrenceAndCardIdTest(TestCase):
    """Tests for v1.9.0 finite recurrences and credit card identifiers."""

    def setUp(self):
        from finances.context_processors import VERSION
        from finances.models import SystemVersion
        SystemVersion.set_version(VERSION)
        self.user = User.objects.create_user(username='recuser', email='rec@example.com', password='pw')
        self.family = Family.objects.create(name='Rec Family')
        FamilyConfiguration.objects.create(
            family=self.family, period_type='M', starting_day=1, base_currency='CAD', card_cycle_start=None
        )
        self.member = FamilyMember.objects.create(family=self.family, user=self.user, role='PARENT')
        self.client.force_login(self.user)

    def test_finite_recurrence_stops_at_total(self):
        """recurrence_total=3 replicates 1/3 -> 2/3 -> 3/3 and stops before period 4; 0 stays indefinite."""
        from finances.recurring_utils import ensure_recurring_data_for_period, invalidate_recurring_cache

        p1, p2, p3, p4 = date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1), date(2026, 4, 1)
        card = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Main Visa',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=p1, currency='CAD', is_credit_card=True, is_recurring=True,
            due_day=20, card_last4='4321', card_brand='VISA',
        )
        Transaction.objects.create(
            flow_group=card, member=self.member, description='Laptop 1/3',
            amount=Money('200.00', 'CAD'), date=date(2026, 1, 10),
            is_fixed=True, recurrence_total=3, recurrence_current=1,
        )
        Transaction.objects.create(
            flow_group=card, member=self.member, description='Netflix',
            amount=Money('20.00', 'CAD'), date=date(2026, 1, 10),
            is_fixed=True, recurrence_total=0, recurrence_current=0,
        )

        invalidate_recurring_cache(self.family.id)
        ensure_recurring_data_for_period(self.family, p2)
        c2 = FlowGroup.objects.get(family=self.family, name='Main Visa', period_start_date=p2)
        self.assertEqual(c2.card_last4, '4321')
        self.assertEqual(c2.card_brand, 'VISA')
        t2 = c2.transactions.get(description='Laptop 1/3')
        self.assertEqual((t2.recurrence_current, t2.recurrence_total), (2, 3))

        invalidate_recurring_cache(self.family.id)
        ensure_recurring_data_for_period(self.family, p3)
        c3 = FlowGroup.objects.get(family=self.family, name='Main Visa', period_start_date=p3)
        t3 = c3.transactions.get(description='Laptop 1/3')
        self.assertEqual((t3.recurrence_current, t3.recurrence_total), (3, 3))

        invalidate_recurring_cache(self.family.id)
        ensure_recurring_data_for_period(self.family, p4)
        c4 = FlowGroup.objects.get(family=self.family, name='Main Visa', period_start_date=p4)
        self.assertFalse(c4.transactions.filter(description='Laptop 1/3').exists())
        self.assertTrue(c4.transactions.filter(description='Netflix').exists())

    def test_next_bill_rollover_preserves_installment_one(self):
        """Post-closing 1/10 moves in-place as 1/10 to the next period instead of becoming 2/10."""
        from finances.recurring_utils import ensure_recurring_data_for_period, invalidate_recurring_cache

        p1, p2 = date(2026, 1, 1), date(2026, 2, 1)
        card = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Scotia',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=p1, currency='CAD', is_credit_card=True, is_recurring=True,
            due_day=15,
        )
        tx = Transaction.objects.create(
            flow_group=card, member=self.member, description='Phone',
            amount=Money('100.00', 'CAD'), date=date(2026, 1, 20),
            is_fixed=True, recurrence_total=10, recurrence_current=1,
        )
        invalidate_recurring_cache(self.family.id)
        ensure_recurring_data_for_period(self.family, p2)
        tx.refresh_from_db()
        c2 = FlowGroup.objects.get(family=self.family, name='Scotia', period_start_date=p2)
        self.assertEqual(tx.flow_group_id, c2.id)
        self.assertEqual((tx.recurrence_current, tx.recurrence_total), (1, 10))
        self.assertEqual(c2.transactions.filter(description='Phone').count(), 1)

    def test_card_identifier_ajax_validation_and_propagation(self):
        """create/update credit card validates 4 digits and propagates identifiers across periods."""
        import json
        from finances.utils.period_utils import get_current_period_dates

        cur_start, _, _ = get_current_period_dates(self.family)
        bad_resp = self.client.post(
            reverse('create_credit_card_ajax'),
            data=json.dumps({'name': 'Bad Card', 'due_day': 15, 'card_last4': '12a'}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(bad_resp.status_code, 400)

        ok_resp = self.client.post(
            reverse('create_credit_card_ajax'),
            data=json.dumps({'name': 'Good Card', 'due_day': 15, 'card_last4': '9876', 'card_brand': 'MASTERCARD'}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(ok_resp.status_code, 200)
        card_data = ok_resp.json()['credit_card']
        self.assertEqual(card_data['card_last4'], '9876')
        self.assertEqual(card_data['card_brand'], 'MASTERCARD')

        next_start = date(cur_start.year + (1 if cur_start.month == 12 else 0), 1 if cur_start.month == 12 else cur_start.month + 1, 1)
        future_card = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Good Card',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=next_start, currency='CAD', is_credit_card=True, is_recurring=True, due_day=15,
        )
        upd_resp = self.client.post(
            reverse('update_credit_card_ajax'),
            data=json.dumps({
                'credit_card_id': card_data['id'],
                'name': 'Good Card',
                'due_day': 15,
                'card_last4': '1111',
                'card_brand': 'VISA',
                'source': 'bill_edit',
            }),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(upd_resp.status_code, 200)
        future_card.refresh_from_db()
        self.assertEqual(future_card.card_last4, '1111')
        self.assertEqual(future_card.card_brand, 'VISA')


class AmazonFlowGroupConferenceTest(TestCase):
    """Tests for v1.9.0 Amazon FlowGroup validation and credit-card conference aggregation."""

    def setUp(self):
        from finances.context_processors import VERSION
        from finances.models import SystemVersion
        SystemVersion.set_version(VERSION)
        self.user = User.objects.create_user(username='amzfg', email='amzfg@example.com', password='pw')
        self.family = Family.objects.create(name='Amazon FG Family')
        FamilyConfiguration.objects.create(
            family=self.family, period_type='M', starting_day=1, base_currency='CAD',
            card_cycle_start=None, experimental_amazon_enabled=True,
        )
        self.member = FamilyMember.objects.create(family=self.family, user=self.user, role='PARENT')
        self.client.force_login(self.user)

    def test_amazon_flowgroup_uniqueness_and_mutual_exclusion(self):
        from finances.forms import FlowGroupForm

        p1 = date(2026, 3, 1)
        f_bad = FlowGroupForm(
            data={'name': 'Bad', 'budgeted_amount': '0.00', 'is_amazon': True, 'is_credit_card': True},
            family=self.family, period=p1, currency='CAD',
        )
        self.assertFalse(f_bad.is_valid())
        self.assertIn('is_amazon', f_bad.errors)

        FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Amazon Debit',
            group_type='EXPENSE_MAIN', budgeted_amount=Money('100.00', 'CAD'),
            period_start_date=p1, currency='CAD', is_amazon=True,
        )
        f_dup = FlowGroupForm(
            data={'name': 'Amazon 2', 'budgeted_amount': '0.00', 'is_amazon': True},
            family=self.family, period=p1, currency='CAD',
        )
        self.assertFalse(f_dup.is_valid())
        self.assertIn('is_amazon', f_dup.errors)

        # Different currency silo is allowed
        f_usd = FlowGroupForm(
            data={'name': 'Amazon USD', 'budgeted_amount': '0.00', 'is_amazon': True},
            family=self.family, period=p1, currency='USD',
        )
        self.assertTrue(f_usd.is_valid(), f_usd.errors)

    def test_conference_splits_paid_current_and_next_bill_without_double_counting(self):
        from finances.models import AmazonConnection, AmazonSyncItem, CreditCardBillPayment
        from finances.utils.amazon_conference_utils import build_amazon_flowgroup_credit_summary

        p_prev = date(2026, 2, 1)
        p_curr = date(2026, 3, 1)
        conn = AmazonConnection.objects.create(
            family=self.family, member=self.member, label='Amazon CA',
            amazon_domain='amazon.ca', currency='CAD',
        )
        amz_group = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Amazon',
            group_type='EXPENSE_MAIN', budgeted_amount=Money('300.00', 'CAD'),
            period_start_date=p_curr, currency='CAD', is_amazon=True,
        )
        Transaction.objects.create(
            flow_group=amz_group, member=self.member, description='Amazon Debit Item',
            amount=Money('50.00', 'CAD'), date=date(2026, 3, 5), realized=True,
        )

        card_prev = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Visa CAD',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=p_prev, currency='CAD', is_credit_card=True, is_recurring=True, due_day=15,
        )
        card_curr = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Visa CAD',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=p_curr, currency='CAD', is_credit_card=True, is_recurring=True, due_day=15,
        )

        tx_paid = Transaction.objects.create(
            flow_group=card_prev, member=self.member, description='Amazon: Book',
            amount=Money('30.00', 'CAD'), date=date(2026, 2, 10), realized=True,
        )
        tx_open = Transaction.objects.create(
            flow_group=card_curr, member=self.member, description='Amazon: Mouse',
            amount=Money('70.00', 'CAD'), date=date(2026, 3, 10), realized=True,
        )
        tx_next = Transaction.objects.create(
            flow_group=card_curr, member=self.member, description='Amazon: Keyboard',
            amount=Money('120.00', 'CAD'), date=date(2026, 3, 20), realized=True,
        )
        CreditCardBillPayment.objects.create(
            family=self.family, card_name='Visa CAD', currency='CAD',
            bill_month=p_prev, amount=Decimal('30.00'), paid_in_period=p_curr, paid_by=self.user,
        )

        for idx, (tx, ord_no) in enumerate([(tx_paid, '111'), (tx_open, '222'), (tx_next, '333')]):
            AmazonSyncItem.objects.create(
                connection=conn, family=self.family, external_key=f'k-{idx}',
                order_number=ord_no, transaction_date=tx.date, amount=tx.amount.amount,
                currency='CAD', target_card_name='Visa CAD', target_card_currency='CAD',
                matched_flow_group=tx.flow_group, linked_transaction=tx, status='IMPORTED',
            )

        summary = build_amazon_flowgroup_credit_summary(self.family, p_curr, 'CAD')
        self.assertEqual(summary['paid_in_period_total'], Decimal('30.00'))
        self.assertEqual(summary['current_bill_total'], Decimal('70.00'))
        self.assertEqual(summary['this_period_credit_total'], Decimal('100.00'))
        self.assertEqual(summary['next_period_total'], Decimal('120.00'))
        self.assertEqual(summary['credit_payable_total'], Decimal('190.00'))

        # FlowGroup page renders disclaimer banner and totals without adding credit items to debit total
        resp = self.client.get(reverse('edit_flow_group', args=[amz_group.id]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['amazon_grand_conference_total'], Decimal('270.00'))
        html = resp.content.decode('utf-8')
        self.assertIn('amazon-credit-conference-panel', html)
        self.assertIn('Does NOT affect balance twice', html)
        self.assertIn('Informational only', html)
        self.assertIn('Amazon Credit Payable', html)
        self.assertIn('Total Amazon', html)
        self.assertEqual(amz_group.transactions.count(), 1)


@override_settings(SECRET_KEY='test-sweetmoney-secret-key-for-amazon-crypto')
class AmazonIntegrationEngineTest(TestCase):
    """Tests for Phase 4 Amazon parsers, crypto, matcher, refund handling, and backup secret stripping."""

    def setUp(self):
        from finances.context_processors import VERSION
        from finances.models import SystemVersion, AmazonConnection
        SystemVersion.set_version(VERSION)
        self.user = User.objects.create_user(username='amzeng', email='amzeng@example.com', password='pw')
        self.family = Family.objects.create(name='Amazon Engine Family')
        FamilyConfiguration.objects.create(
            family=self.family, period_type='M', starting_day=1, base_currency='CAD',
            card_cycle_start=None, experimental_amazon_enabled=True,
        )
        self.member = FamilyMember.objects.create(family=self.family, user=self.user, role='PARENT')
        self.conn_ca = AmazonConnection.objects.create(
            family=self.family, member=self.member, label='Amazon CA',
            amazon_domain='amazon.ca', currency='CAD',
        )
        self.conn_br = AmazonConnection.objects.create(
            family=self.family, member=self.member, label='Amazon BR',
            amazon_domain='amazon.com.br', currency='BRL',
        )

    def test_pt_br_parsers_and_installments(self):
        from finances.integrations.amazon.locales.pt_br import (
            extract_installments, parse_brl_amount, parse_pt_br_date,
        )
        self.assertEqual(parse_brl_amount('R$ 1.234,56'), Decimal('1234.56'))
        self.assertEqual(parse_pt_br_date('20 de dezembro de 2026'), date(2026, 12, 20))
        self.assertEqual(extract_installments('em 10x de R$ 50,00 sem juros'), (10, Decimal('50.00')))
        self.assertEqual(extract_installments('Parcelado em 3x', total_amount=Decimal('300.00')), (3, Decimal('100.00')))
        self.assertEqual(extract_installments('À vista no Pix'), (0, None))

    def test_payment_parser_multi_region(self):
        from finances.integrations.amazon.payment_parser import parse_payment_method

        ca = parse_payment_method('Visa ending in 4321', 'amazon.ca')
        self.assertEqual((ca['brand'], ca['last4']), ('VISA', '4321'))
        br = parse_payment_method('Mastercard terminando em 9876', 'amazon.com.br')
        self.assertEqual((br['brand'], br['last4']), ('MASTERCARD', '9876'))
        pix = parse_payment_method('Pix', 'amazon.com.br')
        self.assertEqual(pix['hint_type'], 'DEBIT')
        gc = parse_payment_method('Gift Card Balance', 'amazon.com')
        self.assertEqual(gc['hint_type'], 'GIFT_CARD')

    def test_crypto_roundtrip_or_graceful_error(self):
        from finances.integrations.amazon.crypto import CRYPTO_AVAILABLE, decrypt_secret, encrypt_secret

        if CRYPTO_AVAILABLE:
            token = encrypt_secret('super-secret-cookie')
            self.assertNotEqual(token, 'super-secret-cookie')
            self.assertEqual(decrypt_secret(token), 'super-secret-cookie')
        else:
            with self.assertRaises(RuntimeError):
                encrypt_secret('super-secret-cookie')

    def test_sync_routing_installments_conflicts_and_refund_removal(self):
        from finances.integrations.amazon.sync import process_normalized_transactions
        from finances.models import AmazonSyncItem, CreditCardBillPayment
        from finances.utils.period_utils import get_current_period_dates
        from datetime import timedelta

        cur_start, _, _ = get_current_period_dates(self.family)
        prev_start, _, _ = get_current_period_dates(self.family, (cur_start - timedelta(days=1)).isoformat())

        card_prev = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Main Visa',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=prev_start, currency='CAD', is_credit_card=True,
            is_recurring=True, due_day=15, card_last4='4321', card_brand='VISA',
        )
        card_curr = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Main Visa',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=cur_start, currency='CAD', is_credit_card=True,
            is_recurring=True, due_day=15, card_last4='4321', card_brand='VISA',
        )
        CreditCardBillPayment.objects.create(
            family=self.family, card_name='Main Visa', currency='CAD',
            bill_month=prev_start, amount=Decimal('0.00'), paid_in_period=cur_start, paid_by=self.user,
        )
        amz_debit = FlowGroup.objects.create(
            family=self.family, owner=self.user, name='Amazon',
            group_type='EXPENSE_MAIN', budgeted_amount=Money('200.00', 'CAD'),
            period_start_date=cur_start, currency='CAD', is_amazon=True,
        )
        # Existing manual transaction for duplicate detection
        Transaction.objects.create(
            flow_group=card_curr, member=self.member, description='Manual Amz',
            amount=Money('45.00', 'CAD'), date=cur_start + timedelta(days=3), realized=True,
        )

        # Open bill date (past closing day if today > 15, otherwise within current cycle)
        open_tx_date = cur_start + timedelta(days=16)

        raw_txs = [
            # 1. Open bill purchase -> IMPORTED as 3x installment
            {
                'order_number': 'ORD-OPEN-1',
                'transaction_date': open_tx_date,
                'amount': Decimal('300.00'),
                'currency': 'CAD',
                'is_refund': False,
                'raw_payment_method': 'Visa ending in 4321',
                'parsed_brand': 'VISA',
                'parsed_last4': '4321',
                'hint_type': 'CREDIT',
                'items_summary': 'Monitor Stand',
                'installments_total': 3,
                'installment_amount': Decimal('100.00'),
            },
            # 2. Last closed bill purchase -> PENDING_LAST_CLOSED
            {
                'order_number': 'ORD-CLOSED-1',
                'transaction_date': prev_start + timedelta(days=5),
                'amount': Decimal('25.00'),
                'currency': 'CAD',
                'is_refund': False,
                'raw_payment_method': 'Visa ending in 4321',
                'parsed_brand': 'VISA',
                'parsed_last4': '4321',
                'hint_type': 'CREDIT',
                'items_summary': 'USB Cable',
                'installments_total': 0,
                'installment_amount': None,
            },
            # 3. Manual duplicate -> CONFLICT_DUPLICATE
            {
                'order_number': 'ORD-DUP-1',
                'transaction_date': cur_start + timedelta(days=4),
                'amount': Decimal('45.00'),
                'currency': 'CAD',
                'is_refund': False,
                'raw_payment_method': 'Visa ending in 4321',
                'parsed_brand': 'VISA',
                'parsed_last4': '4321',
                'hint_type': 'CREDIT',
                'items_summary': 'Duplicate Item',
                'installments_total': 0,
                'installment_amount': None,
            },
            # 4. Debit purchase -> IMPORTED into Amazon debit FlowGroup
            {
                'order_number': 'ORD-DEBIT-1',
                'transaction_date': cur_start + timedelta(days=2),
                'amount': Decimal('19.99'),
                'currency': 'CAD',
                'is_refund': False,
                'raw_payment_method': 'Interac Debit',
                'parsed_brand': '',
                'parsed_last4': '',
                'hint_type': 'DEBIT',
                'items_summary': 'Book',
                'installments_total': 0,
                'installment_amount': None,
            },
            # 5. Currency mismatch -> CONFLICT_CURRENCY
            {
                'order_number': 'ORD-USD-1',
                'transaction_date': cur_start + timedelta(days=2),
                'amount': Decimal('10.00'),
                'currency': 'USD',
                'is_refund': False,
                'raw_payment_method': 'Visa ending in 4321',
                'parsed_brand': 'VISA',
                'parsed_last4': '4321',
                'hint_type': 'CREDIT',
                'items_summary': 'Foreign',
                'installments_total': 0,
                'installment_amount': None,
            },
        ]
        summary = process_normalized_transactions(self.conn_ca, raw_txs, actor_user=self.user)
        self.assertEqual(summary['imported'], 2)
        self.assertEqual(summary['queued_last_closed'], 1)
        self.assertEqual(summary['conflicts'], 2)

        open_item = AmazonSyncItem.objects.get(order_number='ORD-OPEN-1')
        self.assertEqual(open_item.status, 'IMPORTED')
        self.assertEqual(open_item.linked_transaction.amount.amount, Decimal('100.00'))
        self.assertEqual((open_item.linked_transaction.recurrence_current, open_item.linked_transaction.recurrence_total), (1, 3))
        self.assertTrue(open_item.linked_transaction.is_fixed)
        self.assertEqual(amz_debit.transactions.count(), 1)

        # Full refund on open bill removes transaction automatically
        refund_summary = process_normalized_transactions(self.conn_ca, [{
            'order_number': 'ORD-OPEN-1',
            'transaction_date': open_tx_date + timedelta(days=1),
            'amount': Decimal('300.00'),
            'currency': 'CAD',
            'is_refund': True,
            'raw_payment_method': 'Visa ending in 4321',
            'parsed_brand': 'VISA',
            'parsed_last4': '4321',
            'hint_type': 'CREDIT',
            'items_summary': 'Monitor Stand',
        }], actor_user=self.user)
        self.assertEqual(refund_summary['refunded'], 1)
        open_item.refresh_from_db()
        self.assertEqual(open_item.status, 'REFUNDED')
        self.assertIsNone(open_item.linked_transaction)

    def test_json_backup_strips_amazon_secrets(self):
        import json
        from pathlib import Path
        from finances.utils.db_utils_json import create_family_json_backup

        self.conn_ca.encrypted_cookies = 'SECRET-COOKIE-TOKEN'
        self.conn_ca.encrypted_password = 'SECRET-PASSWORD-TOKEN'
        self.conn_ca.save()

        result = create_family_json_backup(self.family.id)
        self.assertTrue(result['success'], result)
        backup_path = Path(result['backup_path'])
        try:
            content = backup_path.read_text(encoding='utf-8')
            self.assertNotIn('SECRET-COOKIE-TOKEN', content)
            self.assertNotIn('SECRET-PASSWORD-TOKEN', content)
            parsed = json.loads(content)
            self.assertEqual(parsed['format_version'], '3.0')
            self.assertTrue(parsed['checksum'].startswith('sha256:'))
            conn_objs = parsed['data']['finances.amazonconnection']
            self.assertEqual(len(conn_objs), 2)
            self.assertEqual(conn_objs[0]['fields']['encrypted_cookies'], '')
        finally:
            if backup_path.exists():
                backup_path.unlink()

    def test_amazon_io_adapter_and_challenge_handling(self):
        """_SweetMoneyAmazonIO supplies OTP once and auth/client handle challenges cleanly."""
        from unittest.mock import MagicMock, patch
        from django.core.cache import cache
        from finances.integrations.amazon import auth as amz_auth

        io_adapter = amz_auth._SweetMoneyAmazonIO(otp_code='123456')
        self.assertEqual(
            io_adapter.prompt('Choose where you would like your one-time passcode sent', type=int, choices=['1: Email', '2: SMS']),
            1,
        )
        self.assertEqual(io_adapter.prompt('Enter OTP'), '123456')
        with self.assertRaises(amz_auth._InteractiveChallengeError) as otp_exc:
            io_adapter.prompt('Enter OTP again')
        self.assertEqual(otp_exc.exception.challenge_type, 'OTP_REQUIRED')

        with self.assertRaises(amz_auth._InteractiveChallengeError) as cap_exc:
            io_adapter.prompt('Please solve the CAPTCHA puzzle')
        self.assertEqual(cap_exc.exception.challenge_type, 'CAPTCHA_REQUIRED')

        # test_connection handles _InteractiveChallengeError cleanly without NameError
        self.conn_ca.encrypted_cookies = amz_auth.encrypt_secret(
            '[{"name": "session-id", "value": "abc", "domain": ".amazon.ca"}]'
        )
        self.conn_ca.save(update_fields=['encrypted_cookies'])
        fake_session = MagicMock()
        fake_session.check_session.side_effect = amz_auth._InteractiveChallengeError('OTP_REQUIRED', 'OTP')
        with patch.object(amz_auth, '_try_import_amazonorders', return_value=(object, object, object)), \
             patch.object(amz_auth, 'build_amazon_session', return_value=(fake_session, object())):
            res_otp = amz_auth.test_connection(self.conn_ca)
        self.assertEqual(res_otp['status'], 'AUTH_EXPIRED')

        fake_session.check_session.side_effect = amz_auth._InteractiveChallengeError('CAPTCHA_REQUIRED', 'CAPTCHA')
        with patch.object(amz_auth, '_try_import_amazonorders', return_value=(object, object, object)), \
             patch.object(amz_auth, 'build_amazon_session', return_value=(fake_session, object())):
            res_cap = amz_auth.test_connection(self.conn_ca)
        self.assertEqual(res_cap['status'], 'CAPTCHA_REQUIRED')

        # submit_otp_challenge handles _InteractiveChallengeError cleanly without NameError
        token = 'test-otp-token'
        cache.set(
            f'{amz_auth.OTP_CACHE_PREFIX}{token}',
            {
                'connection_id': self.conn_ca.id,
                'email_enc': amz_auth.encrypt_secret('a@b.com'),
                'password_enc': amz_auth.encrypt_secret('pw'),
                'save_credentials': False,
            },
            timeout=60,
        )
        fake_otp_session = MagicMock()
        fake_otp_session.login.side_effect = amz_auth._InteractiveChallengeError('OTP_REQUIRED', 'Bad OTP')
        with patch.object(amz_auth, 'build_amazon_session', return_value=(fake_otp_session, object())):
            otp_res = amz_auth.submit_otp_challenge(self.conn_ca, token, '000000')
        self.assertEqual(otp_res['status'], 'OTP_REQUIRED')
        self.assertEqual(otp_res['challenge_token'], token)

        fake_otp_session.login.side_effect = amz_auth._InteractiveChallengeError('CAPTCHA_REQUIRED', 'CAPTCHA')
        with patch.object(amz_auth, 'build_amazon_session', return_value=(fake_otp_session, object())):
            otp_cap_res = amz_auth.submit_otp_challenge(self.conn_ca, token, '000000')
        self.assertEqual(otp_cap_res['status'], 'CAPTCHA_REQUIRED')

    def test_server_side_auto_relogin_and_cookie_refresh(self):
        """Expired sessions auto-relogin via stored credentials/TOTP and persist refreshed cookies."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from finances.integrations.amazon import auth as amz_auth
        from finances.integrations.amazon import sync as amz_sync
        from finances.integrations.amazon.client import AmazonAuthExpiredError

        amz_auth.save_encrypted_credentials(
            self.conn_ca,
            email='user@example.com',
            password='secret-password',
            otp_secret='JBSWY3DPEHPK3PXP',
        )

        # Cookie refresh writes extracted cookies back to encrypted_cookies
        fake_cookie = SimpleNamespace(name='session-id', value='fresh-123', domain='.amazon.ca', path='/', secure=True)
        fake_session = SimpleNamespace(session=SimpleNamespace(cookies=[fake_cookie]))
        count = amz_auth.refresh_connection_cookies(self.conn_ca, fake_session)
        self.assertEqual(count, 1)
        self.conn_ca.refresh_from_db()
        self.assertEqual(amz_auth.get_decrypted_cookies(self.conn_ca)[0]['value'], 'fresh-123')

        # Auto-relogin succeeds and retries fetch once
        with patch.object(
            amz_sync,
            'fetch_amazon_transactions',
            side_effect=[AmazonAuthExpiredError('expired'), []],
        ) as mock_fetch, patch.object(
            amz_sync,
            'reauthenticate_from_stored_credentials',
            return_value={'status': 'OK', 'cookies_count': 3},
        ):
            res = amz_sync.sync_amazon_connection(self.conn_ca)
        self.assertEqual(res['status'], 'OK')
        self.assertTrue(res.get('reauthenticated'))
        self.assertEqual(mock_fetch.call_count, 2)

        # OTP challenge during auto-relogin sets OTP_REQUIRED clearly
        with patch.object(
            amz_sync,
            'fetch_amazon_transactions',
            side_effect=AmazonAuthExpiredError('expired'),
        ), patch.object(
            amz_sync,
            'reauthenticate_from_stored_credentials',
            return_value={'status': 'OTP_REQUIRED', 'error': 'OTP needed'},
        ):
            res_otp = amz_sync.sync_amazon_connection(self.conn_ca)
        self.assertEqual(res_otp['status'], 'OTP_REQUIRED')
        self.conn_ca.refresh_from_db()
        self.assertEqual(self.conn_ca.last_sync_status, 'OTP_REQUIRED')

    def test_build_amazon_session_registers_playwright_forms(self):
        """build_amazon_session registers headless Playwright JS challenge forms when installed."""
        from finances.integrations.amazon import auth as amz_auth

        self.conn_ca.encrypted_cookies = amz_auth.encrypt_secret(
            '[{"name": "stale", "value": "1", "domain": ".amazon.ca"}]'
        )
        self.conn_ca.save(update_fields=['encrypted_cookies'])
        session, config = amz_auth.build_amazon_session(self.conn_ca, load_existing_cookies=False)
        self.assertEqual(config.browser, 'chromium')
        self.assertEqual(config.request_timeout, 30)
        self.assertEqual(len(list(session.session.cookies)), 0)
        self.assertIn(
            'amazonauth.contrib.browser.playwright.PlaywrightAcicForm',
            config.auth_forms_classes,
        )
        self.assertIn(
            'amazonauth.contrib.browser.playwright.PlaywrightJSAuthForm',
            config.auth_forms_classes,
        )
        form_names = [type(f).__name__ for f in session.auth_forms]
        self.assertIn('PlaywrightAcicForm', form_names)
        self.assertIn('PlaywrightJSAuthForm', form_names)
        self.assertLess(form_names.index('PlaywrightAcicForm'), form_names.index('AcicAuthBlocker'))
        self.assertLess(form_names.index('PlaywrightJSAuthForm'), form_names.index('JSAuthBlocker'))
        self.assertEqual(
            amz_auth._detect_challenge_type('Timed out waiting for the JavaScript challenge'),
            'CAPTCHA_REQUIRED',
        )

        # Stored auth cookies (amazon.ca requires x-acbca) must set is_authenticated=True so get_transactions() doesn't re-login
        self.conn_ca.encrypted_cookies = amz_auth.encrypt_secret(
            '[{"name": "x-acbca", "value": "tok", "domain": ".amazon.ca"}, '
            '{"name": "at-acbca", "value": "at", "domain": ".amazon.ca"}, '
            '{"name": "session-id", "value": "sid", "domain": ".amazon.ca"}]'
        )
        self.conn_ca.save(update_fields=['encrypted_cookies'])
        session_with_cookies, _ = amz_auth.build_amazon_session(self.conn_ca, load_existing_cookies=True)
        self.assertTrue(session_with_cookies.auth_cookies_stored())
        self.assertTrue(session_with_cookies.is_authenticated)

    def test_normalize_cookies_universal_formats(self):
        """normalize_cookies_payload accepts JSON, bash/cmd cURL, cookies.txt, and raw Cookie header."""
        from finances.integrations.amazon.auth import normalize_cookies_payload

        # 1. Cookie-Editor JSON array
        j = normalize_cookies_payload('[{"name": "session-id", "value": "000", "domain": ".amazon.ca"}]', 'amazon.ca')
        self.assertEqual((j[0]['name'], j[0]['value']), ('session-id', '000'))

        # 2. Bash Copy as cURL
        bash_curl = "curl 'https://www.amazon.ca/' -H 'cookie: session-id=111; at-acbca=222'"
        b = normalize_cookies_payload(bash_curl, 'amazon.ca')
        self.assertEqual({c['name']: c['value'] for c in b}, {'session-id': '111', 'at-acbca': '222'})

        # 3. Windows cmd Copy as cURL
        cmd_curl = 'curl "https://www.amazon.ca/" -b ^"session-id=333; ubid-acbca=444^"'
        w = normalize_cookies_payload(cmd_curl, 'amazon.ca')
        self.assertEqual({c['name']: c['value'] for c in w}, {'session-id': '333', 'ubid-acbca': '444'})

        # 4. Netscape cookies.txt (filters out unrelated domains)
        txt = (
            "# Netscape HTTP Cookie File\n"
            ".google.com\tTRUE\t/\tTRUE\t0\tNID\tignoreme\n"
            ".amazon.ca\tTRUE\t/\tTRUE\t0\tsession-id\t555\n"
        )
        n = normalize_cookies_payload(txt, 'amazon.ca')
        self.assertEqual(len(n), 1)
        self.assertEqual((n[0]['name'], n[0]['value'], n[0]['domain']), ('session-id', '555', '.amazon.ca'))

        # 5. Raw Cookie header
        h = normalize_cookies_payload('Cookie: session-id=666; x-acbca=777', 'amazon.ca')
        self.assertEqual({c['name']: c['value'] for c in h}, {'session-id': '666', 'x-acbca': '777'})

        # 6. Invalid input still rejected
        with self.assertRaises(ValueError):
            normalize_cookies_payload('not-json', 'amazon.ca')

    def test_validate_totp_secret_and_live_interactive_otp(self):
        """Base32 TOTP validation rejects 6-digit codes and live OTP resumes the exact same session."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from finances.integrations.amazon import auth as amz_auth

        # Reject 6-digit temporary codes clearly
        with self.assertRaises(ValueError) as ctx_digits:
            amz_auth.validate_totp_secret('482910')
        self.assertIn('6-digit', str(ctx_digits.exception))

        # Reject non-Base32 strings
        with self.assertRaises(ValueError):
            amz_auth.validate_totp_secret('not-valid-b32!')

        # Normalize valid Base32 secret
        self.assertEqual(amz_auth.validate_totp_secret('jbsw y3dp ehpk 3pxp'), 'JBSWY3DPEHPK3PXP')

        # Live-session interactive OTP roundtrip on the exact same session object
        login_calls = []
        received_otps = []

        class FakeSession:
            def __init__(self, otp_callback):
                self._otp_callback = otp_callback
                fake_cookie = SimpleNamespace(
                    name='session-id', value='live-cookie-999', domain='.amazon.ca', path='/', secure=True
                )
                self.session = SimpleNamespace(cookies=[fake_cookie])

            def login(self):
                login_calls.append(1)
                otp = self._otp_callback('Enter the one-time passcode from your preferred 2FA method')
                received_otps.append(otp)

        def fake_build_worker(amazon_domain, temp_dir, email, password, otp_secret=None, otp_callback=None):
            return FakeSession(otp_callback), object()

        with patch.object(amz_auth, '_build_session_for_worker', side_effect=fake_build_worker):
            step1 = amz_auth.authenticate_with_credentials(
                self.conn_ca, email='a@b.com', password='pw', otp_secret='', save_credentials=True
            )
            self.assertEqual(step1['status'], 'OTP_REQUIRED')
            token = step1['challenge_token']

            step2 = amz_auth.submit_otp_challenge(self.conn_ca, token, '654321')

        self.assertEqual(step2['status'], 'OK')
        self.assertEqual(len(login_calls), 1)
        self.assertEqual(received_otps, ['654321'])
        self.conn_ca.refresh_from_db()
        self.assertEqual(amz_auth.get_decrypted_cookies(self.conn_ca)[0]['value'], 'live-cookie-999')
        self.assertTrue(bool(self.conn_ca.encrypted_email and self.conn_ca.encrypted_password))


class AmazonViewsAndQueueTest(TestCase):
    """Tests for Phase 5 Amazon AJAX endpoints, permissions, mapping, and per-card queue resolution."""

    def setUp(self):
        import json
        from finances.context_processors import VERSION
        from finances.models import SystemVersion
        SystemVersion.set_version(VERSION)
        self.json = json
        self.parent = User.objects.create_user(username='amzparent', email='amzp@example.com', password='pw')
        self.child = User.objects.create_user(username='amzchild', email='amzc@example.com', password='pw')
        self.family = Family.objects.create(name='Amazon UI Family')
        FamilyConfiguration.objects.create(
            family=self.family, period_type='M', starting_day=1, base_currency='CAD',
            card_cycle_start=None, experimental_amazon_enabled=False,
        )
        self.parent_member = FamilyMember.objects.create(family=self.family, user=self.parent, role='PARENT')
        self.child_member = FamilyMember.objects.create(family=self.family, user=self.child, role='CHILD')

    def test_child_forbidden_and_parent_can_manage_connections(self):
        self.client.force_login(self.child)
        r = self.client.get(reverse('list_amazon_connections_ajax'), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(r.status_code, 403)

        self.client.force_login(self.parent)
        t = self.client.post(
            reverse('toggle_experimental_amazon_ajax'),
            data=self.json.dumps({'enabled': True}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(t.status_code, 200)
        self.assertTrue(t.json()['enabled'])

        c = self.client.post(
            reverse('save_amazon_connection_ajax'),
            data=self.json.dumps({'label': 'My CA', 'amazon_domain': 'amazon.ca', 'lookback_days': 45}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(c.status_code, 200)
        conn_id = c.json()['connection']['id']
        self.assertEqual(c.json()['connection']['currency'], 'CAD')

        # Cookie import rejects empty/bad JSON
        bad_ck = self.client.post(
            reverse('amazon_import_cookies_ajax', args=[conn_id]),
            data=self.json.dumps({'cookies_json': 'not-json'}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(bad_ck.status_code, 400)

    def test_queue_approve_syncs_paid_bill_and_ignore_works(self):
        from finances.models import AmazonConnection, AmazonSyncItem, CreditCardBillPayment

        self.client.force_login(self.parent)
        conn = AmazonConnection.objects.create(
            family=self.family, member=self.parent_member, label='CA',
            amazon_domain='amazon.ca', currency='CAD',
        )
        p_prev = date(2026, 11, 1)
        card = FlowGroup.objects.create(
            family=self.family, owner=self.parent, name='Scotia Visa',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=p_prev, currency='CAD', is_credit_card=True, is_recurring=True, due_day=15,
        )
        payment = CreditCardBillPayment.objects.create(
            family=self.family, card_name='Scotia Visa', currency='CAD',
            bill_month=p_prev, amount=Decimal('0.00'), paid_in_period=date(2026, 12, 1), paid_by=self.parent,
        )
        item = AmazonSyncItem.objects.create(
            connection=conn, family=self.family, external_key='q-approve-1',
            order_number='ORD-Q1', transaction_date=date(2026, 11, 10),
            amount=Decimal('80.00'), currency='CAD', target_card_name='Scotia Visa',
            target_card_currency='CAD', matched_flow_group=card,
            items_summary='Coffee Maker', status='PENDING_LAST_CLOSED',
        )
        resp = self.client.post(
            reverse('amazon_resolve_queue_item_ajax', args=[item.id]),
            data=self.json.dumps({'action': 'approve_import', 'installments_total': 2}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 200)
        item.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(item.status, 'IMPORTED')
        self.assertEqual(item.linked_transaction.amount.amount, Decimal('40.00'))
        self.assertEqual((item.linked_transaction.recurrence_current, item.linked_transaction.recurrence_total), (1, 2))
        self.assertEqual(payment.amount, Decimal('40.00'))

        # Ignore item
        item2 = AmazonSyncItem.objects.create(
            connection=conn, family=self.family, external_key='q-ignore-1',
            order_number='ORD-Q2', transaction_date=date(2026, 11, 12),
            amount=Decimal('12.00'), currency='CAD', target_card_name='Scotia Visa',
            target_card_currency='CAD', matched_flow_group=card, status='PENDING_LAST_CLOSED',
        )
        r_ign = self.client.post(
            reverse('amazon_resolve_queue_item_ajax', args=[item2.id]),
            data=self.json.dumps({'action': 'ignore'}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_ign.status_code, 200)
        item2.refresh_from_db()
        self.assertEqual(item2.status, 'IGNORED')

    def test_locked_card_can_save_last4_and_rematch_unmatched_items(self):
        """Saving brand/last4 on a locked bill preserves name/due_day and rematch auto-imports unmatched items."""
        from finances.models import AmazonConnection, AmazonSyncItem, CreditCardBillPayment, Period
        from finances.utils.period_utils import get_current_period_dates

        self.client.force_login(self.parent)
        cur_start, cur_end, _ = get_current_period_dates(self.family)
        prev_start = (cur_start - timedelta(days=1)).replace(day=1)
        prev_end = cur_start - timedelta(days=1)
        Period.objects.get_or_create(
            family=self.family, start_date=prev_start, end_date=prev_end, period_type='M', currency='CAD'
        )
        Period.objects.get_or_create(
            family=self.family, start_date=cur_start, end_date=cur_end, period_type='M', currency='CAD'
        )

        locked_card = FlowGroup.objects.create(
            family=self.family, owner=self.parent, name='TD Aeroplan',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=prev_start, currency='CAD', is_credit_card=True, is_recurring=True,
            due_day=10, closed=True,
        )
        CreditCardBillPayment.objects.create(
            family=self.family, card_name='TD Aeroplan', currency='CAD',
            bill_month=prev_start, amount=Decimal('0.00'), paid_in_period=cur_start, paid_by=self.parent,
        )
        open_card = FlowGroup.objects.create(
            family=self.family, owner=self.parent, name='TD Aeroplan',
            group_type='EXPENSE_SECONDARY', budgeted_amount=Money('0.00', 'CAD'),
            period_start_date=cur_start, currency='CAD', is_credit_card=True, is_recurring=True,
            due_day=10,
        )

        # Simulate browser POST with disabled name and due_day omitted (is_credit_card checkbox is checked & enabled)
        resp = self.client.post(
            reverse('edit_flow_group', args=[locked_card.id]),
            data={
                'group_type': 'EXPENSE_SECONDARY',
                'is_credit_card': 'on',
                'card_brand': 'VISA',
                'card_last4': '4321',
            },
        )
        self.assertEqual(resp.status_code, 302)
        locked_card.refresh_from_db()
        open_card.refresh_from_db()
        self.assertEqual(locked_card.name, 'TD Aeroplan')
        self.assertEqual(locked_card.due_day, 10)
        self.assertEqual((locked_card.card_brand, locked_card.card_last4), ('VISA', '4321'))
        self.assertEqual((open_card.card_brand, open_card.card_last4), ('VISA', '4321'))

        # Now rematch an UNMATCHED_PAYMENT Amazon item created before last4 was configured
        conn = AmazonConnection.objects.create(
            family=self.family, member=self.parent_member, label='CA',
            amazon_domain='amazon.ca', currency='CAD',
        )
        unmatched = AmazonSyncItem.objects.create(
            connection=conn, family=self.family, external_key='rematch-test-1',
            order_number='ORD-RM1', transaction_date=cur_start + timedelta(days=12),
            amount=Decimal('55.00'), currency='CAD',
            raw_payment_method='Visa ending in 4321', parsed_brand='VISA', parsed_last4='4321',
            items_summary='USB Hub', status='UNMATCHED_PAYMENT',
        )
        rematch_resp = self.client.post(
            reverse('amazon_rematch_unmatched_ajax'),
            data='{}',
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(rematch_resp.status_code, 200)
        summary = rematch_resp.json()['summary']
        self.assertEqual(summary['rematched'], 1)
        self.assertEqual(summary['imported'], 1)
        self.assertEqual(summary['still_unmatched'], 0)
        self.assertFalse(AmazonSyncItem.objects.filter(id=unmatched.id).exists())
        new_item = AmazonSyncItem.objects.get(external_key='rematch-test-1')
        self.assertEqual(new_item.status, 'IMPORTED')
        self.assertEqual(new_item.matched_flow_group_id, open_card.id)
        self.assertIsNotNone(new_item.linked_transaction_id)


class WhatsNewTest(TestCase):
    """Tests for Phase 6 mobile-first What's New feature and per-user tracking."""

    def setUp(self):
        from finances.context_processors import VERSION
        from finances.models import SystemVersion
        SystemVersion.set_version(VERSION)
        self.family = Family.objects.create(name='WN Family')
        FamilyConfiguration.objects.create(
            family=self.family, period_type='M', starting_day=1, base_currency='CAD', card_cycle_start=None
        )
        self.parent = User.objects.create_user(username='wnparent', email='wnp@example.com', password='pw')
        self.child = User.objects.create_user(username='wnchild', email='wnc@example.com', password='pw')
        FamilyMember.objects.create(family=self.family, user=self.parent, role='PARENT')
        FamilyMember.objects.create(family=self.family, user=self.child, role='CHILD')

    def test_role_filtering_and_per_user_dismiss(self):
        from finances.whats_new_content import get_release_for_user, user_has_unseen_whats_new

        parent_rel = get_release_for_user('1.9.0', 'PARENT')
        child_rel = get_release_for_user('1.9.0', 'CHILD')
        self.assertEqual(len(parent_rel['slides']), 5)
        self.assertEqual(len(child_rel['slides']), 1)
        self.assertEqual(child_rel['slides'][0]['id'], 'finite-recurrences')
        for slide in parent_rel['slides']:
            self.assertTrue(slide.get('visual_path'), f"Missing visual_path on {slide['id']}")
        amz_slide = next(s for s in parent_rel['slides'] if s['id'] == 'amazon-experimental')
        self.assertEqual(amz_slide['cta_url'], '')
        self.assertEqual(amz_slide['actions'], [])
        self.assertTrue(amz_slide.get('visual_cards'))
        for slide in parent_rel['slides'][:-1]:
            self.assertEqual(slide['cta_url'], '', slide['id'])
            self.assertEqual(slide['actions'], [], slide['id'])
        last_slide = parent_rel['slides'][-1]
        self.assertTrue(last_slide['actions'])
        self.assertTrue(any(a['url'].endswith('/settings/?tab=amazon') for a in last_slide['actions']))

        self.assertTrue(user_has_unseen_whats_new(self.parent))
        self.assertTrue(user_has_unseen_whats_new(self.child))

        self.client.force_login(self.parent)
        page = self.client.get(reverse('whats_new'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'SweetMoney 1.9.0')
        self.assertContains(page, 'Installments &amp; Limited Recurring Expenses')
        self.assertContains(page, 'Where to find it')
        self.assertContains(page, 'Amazon (Exp) Tab')
        self.assertContains(page, 'Enable Experimental Amazon')
        self.assertContains(page, 'Runs Inside SweetMoney')

        # Dismissing marks ONLY the parent user, leaving child unseen
        resp = self.client.post(
            reverse('dismiss_whats_new_ajax'),
            data='{}',
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 200)
        self.parent.refresh_from_db()
        self.child.refresh_from_db()
        self.assertEqual(self.parent.last_seen_whats_new_version, '1.9.0')
        self.assertFalse(user_has_unseen_whats_new(self.parent))
        self.assertTrue(user_has_unseen_whats_new(self.child))
        self.assertEqual(self.child.last_seen_whats_new_version, '')

    def test_header_stacking_sidebar_version_link_and_mobile_carousel(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        transitions_css = (root / 'finances' / 'static' / 'finances' / 'css' / 'transitions.css').read_text(encoding='utf-8')
        self.assertIn('z-index: 20;', transitions_css)
        self.assertIn('z-index: 0;', transitions_css)

        self.client.force_login(self.parent)
        page = self.client.get(reverse('whats_new'))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode('utf-8')
        self.assertIn('id="app-header"', html)
        self.assertIn('relative z-20 flex items-center justify-between', html)
        self.assertIn('id="app-main" class="relative z-0', html)
        self.assertIn('id="wn-page-modal"', html)
        self.assertIn('role="dialog"', html)
        self.assertIn('id="wn-page-close-btn"', html)
        self.assertIn('id="wn-page-done-btn"', html)
        self.assertIn('id="wn-page-carousel"', html)
        self.assertIn('data-wn-page-slide="0"', html)
        self.assertIn('id="wn-page-next-btn"', html)
        self.assertIn('data-wn-page-dot="0"', html)
        self.assertIn('.wn-page-slide:not(.is-active)', html)
        self.assertIn('max-width: 540px;', html)
        self.assertIn('z-index: 9990;', html)
        self.assertNotIn('@media (max-width: 767px)', html)
        # Modal renders inside #app-extra-js (outside #app-main) so sidebar never overlaps it
        extra_pos = html.find('id="app-extra-js"')
        modal_pos = html.find('id="wn-page-modal"')
        self.assertNotEqual(extra_pos, -1)
        self.assertGreater(modal_pos, extra_pos)
        self.assertNotIn('Go to Dashboard', html)
        self.assertNotIn('Review My Cards', html)

        # Sidebar footer renders version and What's New inside one clickable link without auto_awesome icon
        sidebar_start = html.find('<!-- Version & What\'s New')
        sidebar_end = html.find('id="sidebar-update-indicator"')
        self.assertNotEqual(sidebar_start, -1)
        self.assertNotEqual(sidebar_end, -1)
        sidebar_block = html[sidebar_start:sidebar_end]
        link_start = sidebar_block.find('href="/whats-new/"')
        self.assertNotEqual(link_start, -1)
        link_block = sidebar_block[link_start:]
        self.assertIn('id="sidebar-version"', link_block)
        self.assertNotIn('auto_awesome', sidebar_block)
        self.assertLess(link_block.find('id="sidebar-version"'), link_block.find("What&#x27;s New") if "What&#x27;s New" in link_block else link_block.find("What's New"))









class PerformanceImprovementsTests(TestCase):
    """Tests for v1.9.1 performance optimizations."""

    def setUp(self):
        from django.core.cache import cache
        from finances.context_processors import VERSION
        from finances.models import EXPENSE_MAIN, SystemVersion
        cache.clear()
        SystemVersion.set_version(VERSION)
        self.family = Family.objects.create(name='Perf Family')
        FamilyConfiguration.objects.create(
            family=self.family,
            period_type='M',
            starting_day=1,
            base_currency='USD',
            card_cycle_start=None,
        )
        self.user = User.objects.create_user(username='perfadmin', email='perf@example.com', password='pw')
        self.member = FamilyMember.objects.create(family=self.family, user=self.user, role='ADMIN')
        self.period_start = date(2026, 12, 1)
        self.group = FlowGroup.objects.create(
            name='Perf Group',
            family=self.family,
            owner=self.user,
            group_type=EXPENSE_MAIN,
            period_start_date=self.period_start,
            budgeted_amount=Money(Decimal('500.00'), 'USD'),
            currency='USD',
            order=0,
        )
        self.group2 = FlowGroup.objects.create(
            name='Perf Group 2',
            family=self.family,
            owner=self.user,
            group_type=EXPENSE_MAIN,
            period_start_date=self.period_start,
            budgeted_amount=Money(Decimal('300.00'), 'USD'),
            currency='USD',
            order=1,
        )

    def test_notifications_processor_is_count_only(self):
        from django.test import RequestFactory
        from finances.context_processors import notifications_processor
        from finances.models import Notification

        Notification.objects.create(
            family=self.family,
            member=self.member,
            notification_type='OVERDUE',
            flow_group=self.group,
            message='Unread 1',
        )
        Notification.objects.create(
            family=self.family,
            member=self.member,
            notification_type='OVERBUDGET',
            flow_group=self.group,
            message='Unread 2',
        )
        Notification.objects.create(
            family=self.family,
            member=self.member,
            notification_type='NEW_TRANSACTION',
            flow_group=self.group,
            message='Acked',
            is_acknowledged=True,
        )

        req = RequestFactory().get('/')
        req.user = self.user
        ctx = notifications_processor(req)
        self.assertEqual(ctx['unread_notifications_count'], 2)
        self.assertEqual(ctx['unread_notifications'], [])

    def test_metrics_cache_version_bump_and_signal(self):
        from django.test import override_settings
        from finances.utils.metrics_cache import (
            bump_family_version,
            get_family_cache_version,
        )

        v1 = get_family_cache_version(self.family.id)
        self.assertEqual(v1, 1)
        bump_family_version(self.family.id)
        v2 = get_family_cache_version(self.family.id)
        self.assertEqual(v2, 2)

        with override_settings(DISABLE_METRICS_CACHE=False):
            with self.captureOnCommitCallbacks(execute=True):
                tx = Transaction.objects.create(
                    description='Signal Item',
                    amount=Money(Decimal('25.00'), 'USD'),
                    date=self.period_start,
                    flow_group=self.group,
                    member=self.member,
                )
            v3 = get_family_cache_version(self.family.id)
            self.assertGreater(v3, v2)

            with self.captureOnCommitCallbacks(execute=True):
                tx.delete()
            v4 = get_family_cache_version(self.family.id)
            self.assertGreater(v4, v3)

    def test_setup_middleware_does_not_sleep_without_restore_marker(self):
        from unittest.mock import patch
        from django.http import HttpResponse
        from django.test import RequestFactory
        from finances import middleware as mw_mod

        mw_mod._sqlite_restore_pending = False
        mw = mw_mod.SetupRequiredMiddleware(lambda req: HttpResponse('OK'))
        req = RequestFactory().get('/login/')

        with patch.object(mw_mod.time, 'sleep') as mock_sleep:
            resp = mw(req)
        self.assertEqual(resp.status_code, 200)
        mock_sleep.assert_not_called()

        mw_mod.mark_sqlite_restored()
        self.assertTrue(mw_mod._sqlite_restore_pending)
        with patch.object(mw_mod.time, 'sleep'):
            with patch.object(mw_mod.connection, 'close'):
                resp = mw(req)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(mw_mod._sqlite_restore_pending)

    def test_async_websocket_rate_limiter_and_monitor(self):
        from asgiref.sync import async_to_sync
        from finances.websocket_security import WebSocketConnectionMonitor, WebSocketRateLimiter

        allowed, retry_after = async_to_sync(WebSocketRateLimiter.acheck_connection_rate)(
            self.user.id, max_attempts=2, window_seconds=60
        )
        self.assertTrue(allowed)
        self.assertIsNone(retry_after)

        allowed2, retry_after2 = async_to_sync(WebSocketRateLimiter.acheck_connection_rate)(
            self.user.id, max_attempts=2, window_seconds=60
        )
        self.assertTrue(allowed2)
        self.assertIsNone(retry_after2)

        allowed3, retry_after3 = async_to_sync(WebSocketRateLimiter.acheck_connection_rate)(
            self.user.id, max_attempts=2, window_seconds=60
        )
        self.assertFalse(allowed3)
        self.assertIsInstance(retry_after3, int)

        async_to_sync(WebSocketRateLimiter.areset_user_limit)(self.user.id)

        async_to_sync(WebSocketConnectionMonitor.aregister_connection)(self.user.id, 'chan-1')
        info = async_to_sync(WebSocketConnectionMonitor.aget_connection_info)(self.user.id, 'chan-1')
        self.assertIsNotNone(info)
        healthy, _reason = async_to_sync(WebSocketConnectionMonitor.acheck_connection_health)(self.user.id, 'chan-1')
        self.assertTrue(healthy)
        async_to_sync(WebSocketConnectionMonitor.aunregister_connection)(self.user.id, 'chan-1')
        self.assertIsNone(async_to_sync(WebSocketConnectionMonitor.aget_connection_info)(self.user.id, 'chan-1'))

    def test_bulk_update_reorder_endpoints(self):
        import json

        tx1 = Transaction.objects.create(
            description='Item 1',
            amount=Money(Decimal('10.00'), 'USD'),
            date=self.period_start,
            flow_group=self.group,
            member=self.member,
            order=0,
        )
        tx2 = Transaction.objects.create(
            description='Item 2',
            amount=Money(Decimal('20.00'), 'USD'),
            date=self.period_start,
            flow_group=self.group,
            member=self.member,
            order=1,
        )

        self.client.force_login(self.user)
        resp = self.client.post(
            reverse('reorder_flow_items_ajax'),
            data=json.dumps({'items': [{'id': tx1.id, 'order': 1}, {'id': tx2.id, 'order': 0}]}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp.status_code, 200)
        tx1.refresh_from_db()
        tx2.refresh_from_db()
        self.assertEqual(tx1.order, 1)
        self.assertEqual(tx2.order, 0)

        resp_g = self.client.post(
            reverse('reorder_flow_groups_ajax'),
            data=json.dumps({'groups': [{'id': self.group.id, 'order': 1}, {'id': self.group2.id, 'order': 0}]}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(resp_g.status_code, 200)
        self.group.refresh_from_db()
        self.group2.refresh_from_db()
        self.assertEqual(self.group.order, 1)
        self.assertEqual(self.group2.order, 0)

    def test_need_container_update_v193(self):
        from pathlib import Path
        from unittest.mock import patch
        from finances.github_utils import requires_container_update

        ncu_path = Path(__file__).resolve().parent.parent / 'need_container_update.txt'
        content = ncu_path.read_text(encoding='utf-8').strip()
        self.assertEqual(content, 'v1.9.3')

        with patch('finances.github_utils.get_min_container_version_from_github', return_value='1.9.3'):
            self.assertTrue(requires_container_update('1.9.2', '1.9.3'))
            self.assertFalse(requires_container_update('1.9.3', '1.9.3'))

    def test_non_root_container_hardening(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        build_scripts = root / 'extras' / 'docker_build' / 'build_scripts'

        for rel in [
            root / 'need_container_update.txt',
            root / '.dockerignore',
            build_scripts / 'entrypoint.sh',
            build_scripts / 'nginx.conf',
            build_scripts / 'supervisord.conf',
            build_scripts / 'Dockerfile',
            build_scripts / 'update_monitor.py',
            build_scripts / 'healthcheck.py',
            build_scripts / 'requirements.txt',
            build_scripts / 'docker-compose.yml',
            root / 'extras' / 'docker_build' / 'docker-compose.example.yml',
            root / 'extras' / 'docker_build' / 'docker-compose.postgres.example.yml',
        ]:
            raw = rel.read_bytes()
            self.assertNotIn(b'\r\n', raw, f'CRLF found in {rel.name}')

        dockerfile = (build_scripts / 'Dockerfile').read_text(encoding='utf-8')
        self.assertIn('sweetuser', dockerfile)
        self.assertIn('PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright', dockerfile)
        self.assertIn('/opt/venv', dockerfile)
        self.assertIn('rm -rf /tmp/nginx.pid /tmp/nginx_*_temp /tmp/daphne_upstream.conf', dockerfile)

        entrypoint = (build_scripts / 'entrypoint.sh').read_text(encoding='utf-8')
        self.assertIn('setpriv', entrypoint)
        self.assertIn('PUID', entrypoint)
        self.assertIn('PGID', entrypoint)
        self.assertIn('os.environ.get', entrypoint)
        self.assertIn('/app/config/.secret_key', entrypoint)
        self.assertIn('rm -rf /tmp/nginx.pid /tmp/nginx_*_temp', entrypoint)
        self.assertIn('rm -f "$UPSTREAM_CONF"', entrypoint)
        self.assertNotIn("password='${POSTGRES_PASSWORD", entrypoint)

        sup_conf = (build_scripts / 'supervisord.conf').read_text(encoding='utf-8')
        self.assertNotIn('user=root', sup_conf)
        self.assertNotIn('stderr_logfile=', sup_conf)
        self.assertNotIn('/dev/stdout', sup_conf)
        self.assertIn('-e stderr', sup_conf)
        self.assertIn('--schedule=/tmp/celerybeat-schedule', sup_conf)

        nginx_conf = (build_scripts / 'nginx.conf').read_text(encoding='utf-8')
        self.assertIn('client_body_temp_path /tmp/nginx_client_temp;', nginx_conf)
        self.assertIn('error_log stderr warn;', nginx_conf)

        compose = (build_scripts / 'docker-compose.yml').read_text(encoding='utf-8')
        self.assertNotIn('6379:6379', compose)
        self.assertIn('no-new-privileges:true', compose)

        reqs = (build_scripts / 'requirements.txt').read_text(encoding='utf-8').lower()
        self.assertNotIn('supervisor', reqs)
        self.assertNotIn('bleach', reqs)

    def test_multi_worker_daphne_nginx_config_and_update_monitor(self):
        import importlib.util
        import subprocess
        from pathlib import Path
        from unittest.mock import MagicMock, patch

        root = Path(__file__).resolve().parent.parent
        build_scripts = root / 'extras' / 'docker_build' / 'build_scripts'

        # Verify LF line endings (no CRLF) on container scripts and configs
        for rel in [
            root / 'need_container_update.txt',
            build_scripts / 'entrypoint.sh',
            build_scripts / 'nginx.conf',
            build_scripts / 'supervisord.conf',
            build_scripts / 'Dockerfile',
            build_scripts / 'update_monitor.py',
            root / 'extras' / 'docker_build' / 'build_docker.sh',
        ]:
            raw = rel.read_bytes()
            self.assertNotIn(b'\r\n', raw, f'CRLF found in {rel.name}')

        nginx_conf = (build_scripts / 'nginx.conf').read_text(encoding='utf-8')
        self.assertIn('listen 8000;', nginx_conf)
        self.assertIn('include /etc/nginx/conf.d/daphne_upstream.conf;', nginx_conf)
        self.assertIn('gzip_static on;', nginx_conf)
        self.assertIn('location /ws/', nginx_conf)
        self.assertIn('proxy_set_header X-Forwarded-Proto $forwarded_proto;', nginx_conf)
        self.assertIn('client_max_body_size 100M;', nginx_conf)

        sup_conf = (build_scripts / 'supervisord.conf').read_text(encoding='utf-8')
        self.assertIn('numprocs=%(ENV_DAPHNE_WORKERS)s', sup_conf)
        self.assertIn('--bind 127.0.0.1 --port 80%(process_num)02d', sup_conf)
        self.assertIn('[program:nginx]', sup_conf)
        self.assertIn('[program:celery]', sup_conf)

        dockerfile = (build_scripts / 'Dockerfile').read_text(encoding='utf-8')
        self.assertIn('DAPHNE_WORKERS=2', dockerfile)
        self.assertIn('nginx', dockerfile)
        self.assertIn('nginx -e stderr -t', dockerfile)

        entrypoint = (build_scripts / 'entrypoint.sh').read_text(encoding='utf-8')
        self.assertIn('DAPHNE_WORKERS="${DAPHNE_WORKERS:-2}"', entrypoint)
        self.assertIn('daphne_upstream.conf', entrypoint)
        self.assertIn('export DAPHNE_WORKERS', entrypoint)

        build_sh = (root / 'extras' / 'docker_build' / 'build_docker.sh').read_text(encoding='utf-8')
        self.assertIn('nginx.conf', build_sh)

        # Verify update_monitor runs collectstatic, restarts daphne:* and celery
        um_path = build_scripts / 'update_monitor.py'
        spec = importlib.util.spec_from_file_location('update_monitor_under_test', um_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        ok_proc = MagicMock(returncode=0, stdout='ok', stderr='')
        with patch.object(mod.subprocess, 'run', return_value=ok_proc) as mock_run:
            restarted = mod.process_flags(['reload.flag'])
        self.assertTrue(restarted)
        cmds = [call.args[0] for call in mock_run.call_args_list]
        self.assertEqual(
            cmds,
            [
                ['python', 'manage.py', 'collectstatic', '--noinput'],
                ['supervisorctl', 'restart', 'daphne:*'],
                ['supervisorctl', 'restart', 'celery'],
            ],
        )

    def test_v192_unread_notif_count_cache_and_invalidation(self):
        from django.test import override_settings
        from finances.models import Notification
        from finances.utils.metrics_cache import get_unread_notif_count_cached

        with override_settings(DISABLE_METRICS_CACHE=False):
            c0 = get_unread_notif_count_cached(self.member)
            self.assertEqual(c0, 0)

            with self.assertNumQueries(0):
                self.assertEqual(get_unread_notif_count_cached(self.member), 0)

            with self.captureOnCommitCallbacks(execute=True):
                notif = Notification.objects.create(
                    family=self.family,
                    member=self.member,
                    notification_type='OVERDUE',
                    flow_group=self.group,
                    message='Cache invalidation check',
                )
            self.assertEqual(get_unread_notif_count_cached(self.member), 1)

            with self.captureOnCommitCallbacks(execute=True):
                notif.delete()
            self.assertEqual(get_unread_notif_count_cached(self.member), 0)

    def test_v192_partial_navigation_omits_hidden_modals(self):
        self.client.force_login(self.user)
        full_resp = self.client.get(reverse('dashboard'))
        self.assertEqual(full_resp.status_code, 200)
        self.assertContains(full_resp, 'id="createPeriodModal"')
        self.assertContains(full_resp, 'id="deletePeriodModal"')
        self.assertContains(full_resp, 'id="generic-modal"')

        partial_resp = self.client.get(
            reverse('dashboard'),
            HTTP_X_SM_PARTIAL='1',
        )
        self.assertEqual(partial_resp.status_code, 200)
        self.assertContains(partial_resp, 'id="app-main"')
        self.assertContains(partial_resp, 'id="app-header"')
        self.assertContains(partial_resp, 'id="base-config"')
        self.assertNotContains(partial_resp, 'id="createPeriodModal"')
        self.assertNotContains(partial_resp, 'id="deletePeriodModal"')
        self.assertNotContains(partial_resp, 'id="generic-modal"')
        self.assertNotContains(partial_resp, 'id="update-modal"')
        self.assertLess(len(partial_resp.content), len(full_resp.content))

    def test_v192_sw_nginx_dockerfile_assets(self):
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        sw = (root / 'finances' / 'templates' / 'finances' / 'serviceworker.js').read_text(encoding='utf-8')
        self.assertIn('navigationPreload.disable()', sw)
        self.assertIn("request.mode === 'navigate'", sw)
        self.assertNotIn('preloadResponse', sw)

        sw_resp = self.client.get(reverse('service_worker'))
        self.assertEqual(sw_resp.status_code, 200)
        etag = sw_resp.get('ETag', '')
        self.assertTrue(etag.startswith('W/"sw-'), etag)
        sw_304 = self.client.get(reverse('service_worker'), HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(sw_304.status_code, 304)

        nginx_raw = (root / 'extras' / 'docker_build' / 'build_scripts' / 'nginx.conf').read_bytes()
        self.assertNotIn(b'\r\n', nginx_raw)
        nginx = nginx_raw.decode('utf-8')
        self.assertIn('immutable', nginx)
        self.assertIn('$static_cache_control', nginx)

        dockerfile_raw = (root / 'extras' / 'docker_build' / 'build_scripts' / 'Dockerfile').read_bytes()
        self.assertNotIn(b'\r\n', dockerfile_raw)
        dockerfile = dockerfile_raw.decode('utf-8')
        self.assertIn('esbuild', dockerfile)
        self.assertIn('--pure:console.log', dockerfile)
        self.assertIn('fonttools', dockerfile)
        self.assertIn('woff2', dockerfile)
        self.assertIn('build_fonts.py', dockerfile)
        self.assertNotIn('python -c "\n', dockerfile)
        self.assertIn('asset-builder', dockerfile)

        build_fonts_raw = (root / 'extras' / 'docker_build' / 'build_scripts' / 'build_fonts.py').read_bytes()
        self.assertNotIn(b'\r\n', build_fonts_raw)
        build_fonts = build_fonts_raw.decode('utf-8')
        compile(build_fonts, 'build_fonts.py', 'exec')
        self.assertIn('MaterialSymbolsOutlined.woff2', build_fonts)
        self.assertIn('Subsetter', build_fonts)

    def test_v192_script_load_order_and_boot_guards(self):
        from pathlib import Path

        self.client.force_login(self.user)
        resp = self.client.get(reverse('dashboard'))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8')
        utils_pos = html.find('finances/js/utils.js')
        dash_pos = html.find('finances/js/dashboard.js')
        notif_pos = html.find('finances/js/notifications.js')
        self.assertNotEqual(utils_pos, -1)
        self.assertNotEqual(dash_pos, -1)
        self.assertNotEqual(notif_pos, -1)
        self.assertLess(utils_pos, dash_pos)
        self.assertLess(utils_pos, notif_pos)
        self.assertIn('id="header-period-controls"', html)
        self.assertIn('id="app-extra-js"', html)

        js_dir = Path(__file__).resolve().parent / 'static' / 'finances' / 'js'
        nav_src = (js_dir / 'nav_transitions.js').read_text(encoding='utf-8')
        for page_id in (
            'dashboard',
            'flowgroup',
            'investments',
            'shoplist_dashboard',
            'shoplist',
            'bank_reconciliation',
            'simulations',
            'simulation_dashboard',
            'simulation_flow_group',
        ):
            self.assertIn(f"pageId: '{page_id}'", nav_src)

        for name in (
            'dashboard.js',
            'FlowGroup.js',
            'credit_cards.js',
            'investments.js',
            'ShopListDashboard.js',
            'ShopLists.js',
            'bank_reconciliation.js',
            'simulations.js',
            'simulation_dashboard.js',
            'simulation_flow_group.js',
        ):
            src = (js_dir / name).read_text(encoding='utf-8')
            self.assertIn("document.readyState !== 'complete'", src, name)
            self.assertNotIn("document.readyState === 'loading'", src, name)

    def test_v192_family_currencies_and_card_context_redis_cache(self):
        from datetime import date
        from django.test import override_settings
        from finances.models import FamilyCurrency
        from finances.utils.credit_card_utils import get_card_expense_totals
        from finances.utils.currency_utils import (
            ensure_period_exists_cached,
            get_family_currencies,
        )
        from finances.views.views_pages import build_credit_cards_context

        start = date(2026, 12, 1)
        end = date(2026, 12, 31)
        with override_settings(DISABLE_METRICS_CACHE=False):
            c1 = get_family_currencies(self.family)
            with self.assertNumQueries(0):
                self.assertEqual(get_family_currencies(self.family), c1)

            ensure_period_exists_cached(self.family, start, end, 'M')
            with self.assertNumQueries(0):
                self.assertFalse(ensure_period_exists_cached(self.family, start, end, 'M'))

            t1 = get_card_expense_totals(self.family, start, currency=c1[0], period_end_date=end)
            with self.assertNumQueries(0):
                self.assertEqual(
                    get_card_expense_totals(self.family, start, currency=c1[0], period_end_date=end),
                    t1,
                )

            ctx1 = build_credit_cards_context(self.family, start, 'ADMIN', currency=c1[0])
            with self.assertNumQueries(0):
                self.assertEqual(
                    build_credit_cards_context(self.family, start, 'ADMIN', currency=c1[0]),
                    ctx1,
                )

            # Adding a FamilyCurrency bumps the epoch via signal and invalidates cached currencies
            new_code = 'EUR' if 'EUR' not in c1 else 'GBP'
            with self.captureOnCommitCallbacks(execute=True):
                FamilyCurrency.objects.create(family=self.family, code=new_code, is_default=False)
            c2 = get_family_currencies(self.family)
            self.assertIn(new_code, c2)


class TimezoneSupportTest(TestCase):
    """Tests covering UserTimezoneMiddleware, notifications localization, Celery per-user midnight, and JS date-only safety."""

    def setUp(self):
        from finances.context_processors import VERSION
        SystemVersion.set_version(VERSION)
        self.family = Family.objects.create(name='TZ Family')
        FamilyConfiguration.objects.create(
            family=self.family, period_type='M', starting_day=1, base_currency='USD', card_cycle_start=None
        )
        self.user_sp = User.objects.create_user(
            username='tz_sp', email='tzsp@example.com', password='pw', timezone='America/Sao_Paulo'
        )
        self.member_sp = FamilyMember.objects.create(family=self.family, user=self.user_sp, role='PARENT')
        self.user_utc = User.objects.create_user(
            username='tz_utc', email='tzutc@example.com', password='pw', timezone='UTC'
        )
        self.member_utc = FamilyMember.objects.create(family=self.family, user=self.user_utc, role='PARENT')

    def test_middleware_activates_and_deactivates_without_leak(self):
        from django.contrib.auth.models import AnonymousUser
        from django.http import HttpResponse
        from django.test import RequestFactory
        from django.utils import timezone
        from finances.middleware import UserTimezoneMiddleware

        rf = RequestFactory()
        seen_tz = []

        def view(request):
            seen_tz.append(timezone.get_current_timezone_name())
            return HttpResponse('ok')

        mw = UserTimezoneMiddleware(view)

        req = rf.get('/')
        req.user = self.user_sp
        mw(req)
        self.assertEqual(seen_tz[-1], 'America/Sao_Paulo')
        # Must deactivate after response returns (no thread-local leak)
        self.assertEqual(timezone.get_current_timezone_name(), 'UTC')

        # Invalid timezone falls back to UTC
        self.user_sp.timezone = 'Invalid/Zone'
        req = rf.get('/')
        req.user = self.user_sp
        mw(req)
        self.assertEqual(seen_tz[-1], 'UTC')

        # Anonymous request deactivates any pre-existing thread-local zone
        timezone.activate('America/Sao_Paulo')
        req = rf.get('/')
        req.user = AnonymousUser()
        mw(req)
        self.assertEqual(seen_tz[-1], 'UTC')

    def test_context_processor_and_profile_validation(self):
        from django.test import RequestFactory
        from finances.context_processors import user_timezone_processor

        rf = RequestFactory()
        req = rf.get('/')
        req.user = self.user_sp
        self.assertEqual(user_timezone_processor(req)['user_timezone'], 'America/Sao_Paulo')

        self.client.force_login(self.user_sp)
        ok_resp = self.client.post(
            reverse('user_profile'),
            {'action': 'update_timezone', 'timezone': 'America/Regina'},
        )
        self.assertEqual(ok_resp.status_code, 302)
        self.user_sp.refresh_from_db()
        self.assertEqual(self.user_sp.timezone, 'America/Regina')

        self.client.post(
            reverse('user_profile'),
            {'action': 'update_timezone', 'timezone': 'Not/A_Zone'},
        )
        self.user_sp.refresh_from_db()
        self.assertEqual(self.user_sp.timezone, 'America/Regina')

    def test_notifications_ajax_localizes_created_at(self):
        from datetime import datetime, timezone as dt_tz
        from finances.models import Notification

        fg = FlowGroup.objects.create(
            family=self.family, owner=self.user_sp, name='Rent',
            group_type='EXPENSE_MAIN', budgeted_amount=Money(100, 'USD'),
            period_start_date=date(2026, 12, 1), currency='USD',
        )
        notif = Notification.objects.create(
            family=self.family, member=self.member_sp,
            notification_type='OVERDUE', flow_group=fg, message='TZ check',
        )
        fixed_utc = datetime(2026, 12, 24, 15, 30, tzinfo=dt_tz.utc)
        Notification.objects.filter(id=notif.id).update(created_at=fixed_utc)

        self.client.force_login(self.user_sp)
        resp = self.client.get(reverse('get_notifications_ajax'))
        self.assertEqual(resp.status_code, 200)
        # 15:30 UTC in America/Sao_Paulo (UTC-3) is 12:30
        self.assertEqual(resp.json()['notifications'][0]['created_at'], '2026-12-24 12:30')

    def test_celery_daily_task_respects_per_user_local_midnight(self):
        from datetime import datetime, timezone as dt_tz
        from unittest.mock import patch
        from finances.tasks import send_daily_notification_emails

        # 03:05 UTC == 00:05 in America/Sao_Paulo (UTC-3), 03:05 in UTC
        fixed_now = datetime(2026, 12, 24, 3, 5, tzinfo=dt_tz.utc)
        processed = []

        def fake_overdue(family, member):
            from django.utils import timezone
            processed.append((member.user.username, timezone.get_current_timezone_name()))
            return 0

        with patch('finances.tasks.timezone.now', return_value=fixed_now), \
             patch('finances.utils.notifications_utils.create_overdue_notifications', side_effect=fake_overdue), \
             patch('finances.utils.notifications_utils.create_overbudget_notifications', return_value=0):
            send_daily_notification_emails(only_local_midnight=True)

        self.assertEqual(processed, [('tz_sp', 'America/Sao_Paulo')])

    def test_js_has_no_naive_date_only_parsing(self):
        from pathlib import Path

        js_dir = Path(__file__).resolve().parent / 'static' / 'finances' / 'js'
        for path in js_dir.glob('*.js'):
            src = path.read_text(encoding='utf-8')
            self.assertNotIn("T00:00:00')", src, path.name)
            self.assertNotIn("T00:00:00' +", src, path.name)


class FlowGroupInvestmentAvailableBalanceTest(TestCase):
    """Ensure realized items in investment FlowGroups sync InvestmentAvailableBalance."""

    def setUp(self):
        import calendar
        from finances.context_processors import VERSION
        from finances.models import FamilyCurrency, InvestmentAvailableBalance

        SystemVersion.set_version(VERSION)
        self.InvestmentAvailableBalance = InvestmentAvailableBalance
        User = get_user_model()
        self.user = User.objects.create_user(
            username='inv_sync_user', email='inv_sync@example.com', password='pw',
        )
        self.family = Family.objects.create(name='InvSync Family')
        FamilyConfiguration.objects.create(
            family=self.family,
            period_type='M',
            starting_day=1,
            base_currency='CAD',
            base_date=date(2026, 1, 1),
        )
        FamilyCurrency.objects.get_or_create(
            family=self.family, code='CAD', defaults={'is_default': True},
        )
        FamilyCurrency.objects.get_or_create(
            family=self.family, code='BRL', defaults={'is_default': False},
        )
        self.member = FamilyMember.objects.create(
            family=self.family, user=self.user, role='ADMIN',
        )
        today = timezone.localdate()
        self.period_start = date(today.year, today.month, 1)
        last_day = calendar.monthrange(self.period_start.year, self.period_start.month)[1]
        self.period_end = date(self.period_start.year, self.period_start.month, last_day)
        Period.objects.create(
            family=self.family,
            start_date=self.period_start,
            end_date=self.period_end,
            period_type='M',
            currency='CAD',
        )
        self.prev_start = (self.period_start - timedelta(days=1)).replace(day=1)
        prev_last_day = calendar.monthrange(self.prev_start.year, self.prev_start.month)[1]
        self.prev_end = date(self.prev_start.year, self.prev_start.month, prev_last_day)
        Period.objects.create(
            family=self.family,
            start_date=self.prev_start,
            end_date=self.prev_end,
            period_type='M',
            currency='CAD',
        )
        self.inv_group = FlowGroup.objects.create(
            family=self.family,
            owner=self.user,
            name='Teste',
            group_type='EXPENSE_MAIN',
            budgeted_amount=Money('20.00', 'CAD'),
            period_start_date=self.period_start,
            currency='CAD',
            is_shared=True,
            is_investment=True,
        )
        self.client.force_login(self.user)
        self.ajax_headers = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}

    def _balance(self, currency='CAD'):
        rec = self.InvestmentAvailableBalance.objects.filter(
            family=self.family, currency=currency,
        ).first()
        return rec.amount if rec else Decimal('0.00')

    def _save_item(self, group, description, amount, realized, tx_id=None):
        payload = {
            'flow_group_id': group.id,
            'transaction_id': tx_id or 'NEW',
            'description': description,
            'amount': str(amount),
            'date': self.period_start.isoformat(),
            'member_id': self.member.id,
            'realized': realized,
            'is_fixed': False,
        }
        return self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps(payload),
            content_type='application/json',
            **self.ajax_headers,
        )

    def test_unrealized_item_does_not_credit_balance(self):
        resp = self._save_item(self.inv_group, 'FHSA Josias', '10.00', realized=False)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

    def test_toggle_realized_and_currency_isolation(self):
        r1 = self._save_item(self.inv_group, 'FHSA Josias', '10.00', realized=False)
        r2 = self._save_item(self.inv_group, 'FHSA Patricia', '10.00', realized=False)
        tx1 = r1.json()['transaction_id']
        tx2 = r2.json()['transaction_id']
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

        self.assertEqual(
            self._save_item(self.inv_group, 'FHSA Josias', '10.00', realized=True, tx_id=tx1).status_code,
            200,
        )
        self.assertEqual(
            self._save_item(self.inv_group, 'FHSA Patricia', '10.00', realized=True, tx_id=tx2).status_code,
            200,
        )
        self.assertEqual(self._balance('CAD'), Decimal('20.00'))
        self.assertEqual(self._balance('BRL'), Decimal('0.00'))

        # Toggle one back off
        self._save_item(self.inv_group, 'FHSA Josias', '10.00', realized=False, tx_id=tx1)
        self.assertEqual(self._balance('CAD'), Decimal('10.00'))

    def test_edit_realized_amount_applies_exact_delta(self):
        r = self._save_item(self.inv_group, 'FHSA', '10.00', realized=True)
        tx_id = r.json()['transaction_id']
        self.assertEqual(self._balance('CAD'), Decimal('10.00'))

        self._save_item(self.inv_group, 'FHSA', '25.00', realized=True, tx_id=tx_id)
        self.assertEqual(self._balance('CAD'), Decimal('25.00'))

        self._save_item(self.inv_group, 'FHSA', '15.00', realized=True, tx_id=tx_id)
        self.assertEqual(self._balance('CAD'), Decimal('15.00'))

    def test_delete_flow_item_deducts_only_realized(self):
        r_real = self._save_item(self.inv_group, 'Real', '12.50', realized=True)
        r_unreal = self._save_item(self.inv_group, 'Unreal', '7.50', realized=False)
        self.assertEqual(self._balance('CAD'), Decimal('12.50'))

        resp = self.client.post(
            reverse('delete_flow_item_ajax'),
            data=json.dumps({'transaction_id': r_unreal.json()['transaction_id']}),
            content_type='application/json',
            **self.ajax_headers,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._balance('CAD'), Decimal('12.50'))

        resp = self.client.post(
            reverse('delete_flow_item_ajax'),
            data=json.dumps({'transaction_id': r_real.json()['transaction_id']}),
            content_type='application/json',
            **self.ajax_headers,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

    def test_toggle_flowgroup_is_investment_syncs_existing_realized_items(self):
        regular = FlowGroup.objects.create(
            family=self.family,
            owner=self.user,
            name='Converted',
            group_type='EXPENSE_MAIN',
            budgeted_amount=Money('50.00', 'CAD'),
            period_start_date=self.period_start,
            currency='CAD',
            is_shared=True,
            is_investment=False,
        )
        Transaction.objects.create(
            flow_group=regular,
            description='Existing Realized',
            amount=Money('30.00', 'CAD'),
            date=self.period_start,
            realized=True,
            member=self.member,
        )
        Transaction.objects.create(
            flow_group=regular,
            description='Existing Unrealized',
            amount=Money('15.00', 'CAD'),
            date=self.period_start,
            realized=False,
            member=self.member,
        )
        # Legacy negative pass-through transaction must be ignored
        Transaction.objects.create(
            flow_group=regular,
            description='Legacy negative',
            amount=Money('-10.00', 'CAD'),
            date=self.period_start,
            realized=True,
            member=self.member,
        )

        # False -> True credits positive realized items only
        resp = self.client.post(
            reverse('edit_flow_group', args=[regular.id]),
            {
                'name': 'Converted',
                'budgeted_amount': '50.00',
                'is_shared': 'on',
                'is_investment': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._balance('CAD'), Decimal('30.00'))

        # True -> False deducts them
        resp = self.client.post(
            reverse('edit_flow_group', args=[regular.id]),
            {
                'name': 'Converted',
                'budgeted_amount': '50.00',
                'is_shared': 'on',
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

    def test_delete_flow_group_deducts_realized_items(self):
        self._save_item(self.inv_group, 'FHSA Josias', '10.00', realized=True)
        self._save_item(self.inv_group, 'FHSA Patricia', '10.00', realized=True)
        self._save_item(self.inv_group, 'Pending', '5.00', realized=False)
        self.assertEqual(self._balance('CAD'), Decimal('20.00'))

        resp = self.client.post(
            reverse('delete_flow_group', args=[self.inv_group.id]),
            **self.ajax_headers,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

    def test_delete_period_deducts_only_for_current_period(self):
        self._save_item(self.inv_group, 'Current Inv', '20.00', realized=True)
        past_inv_group = FlowGroup.objects.create(
            family=self.family,
            owner=self.user,
            name='Past Inv',
            group_type='EXPENSE_MAIN',
            budgeted_amount=Money('40.00', 'CAD'),
            period_start_date=self.prev_start,
            currency='CAD',
            is_investment=True,
        )
        Transaction.objects.create(
            flow_group=past_inv_group,
            description='Past realized',
            amount=Money('40.00', 'CAD'),
            date=self.prev_start,
            realized=True,
            member=self.member,
        )
        self.assertEqual(self._balance('CAD'), Decimal('20.00'))

        # Deleting a past period must NOT deduct available balance
        resp = self.client.post(
            reverse('delete_period_ajax'),
            data=json.dumps({'period_start': self.prev_start.isoformat()}),
            content_type='application/json',
            **self.ajax_headers,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._balance('CAD'), Decimal('20.00'))

        # Clearing the current period DOES deduct realized investment items
        resp = self.client.post(
            reverse('delete_period_ajax'),
            data=json.dumps({'period_start': self.period_start.isoformat()}),
            content_type='application/json',
            **self.ajax_headers,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

    def test_balance_floored_at_zero_after_deposit(self):
        from finances.models import Investment
        from finances.utils.investment_utils import deposit

        r = self._save_item(self.inv_group, 'FHSA', '20.00', realized=True)
        tx_id = r.json()['transaction_id']
        self.assertEqual(self._balance('CAD'), Decimal('20.00'))

        inv = Investment.objects.create(
            family=self.family, name='My HISA', plugin_code='hisa',
            currency='CAD', balance=Money('0.00', 'CAD'),
        )
        deposit(inv, Decimal('20.00'), user=self.user)
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

        # Un-realizing or deleting after deposit must never go negative
        self._save_item(self.inv_group, 'FHSA', '20.00', realized=False, tx_id=tx_id)
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

        self._save_item(self.inv_group, 'FHSA', '20.00', realized=True, tx_id=tx_id)
        self.assertEqual(self._balance('CAD'), Decimal('20.00'))
        deposit(inv, Decimal('20.00'), user=self.user)
        self.client.post(
            reverse('delete_flow_item_ajax'),
            data=json.dumps({'transaction_id': tx_id}),
            content_type='application/json',
            **self.ajax_headers,
        )
        self.assertEqual(self._balance('CAD'), Decimal('0.00'))

    def test_investments_view_shows_card_for_positive_balance_without_investment_record(self):
        # BRL has positive available balance, zero Investment records
        self.InvestmentAvailableBalance.objects.create(
            family=self.family, currency='BRL', amount=Decimal('50.00'),
        )
        # EUR has zero available balance and zero Investment records
        self.InvestmentAvailableBalance.objects.create(
            family=self.family, currency='EUR', amount=Decimal('0.00'),
        )
        resp = self.client.get(reverse('investments') + '?currency=CAD')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="available-balance-CAD"')
        self.assertContains(resp, 'id="available-balance-BRL"')
        self.assertNotContains(resp, 'id="available-balance-EUR"')

        # Validate silo currency endpoint allows BRL (positive available) and rejects XYZ
        ok_resp = self.client.get(
            reverse('get_investment_balance_ajax') + '?currency=BRL',
            **self.ajax_headers,
        )
        self.assertEqual(ok_resp.status_code, 200)
        self.assertEqual(ok_resp.json()['available_balance'], '50.00')
        bad_resp = self.client.get(
            reverse('get_investment_balance_ajax') + '?currency=XYZ',
            **self.ajax_headers,
        )
        self.assertEqual(bad_resp.status_code, 400)

    def test_deposit_and_withdraw_ajax_return_updated_balance(self):
        """Deposit and withdraw AJAX responses must serialize the updated DB row, not stale pre-op instance."""
        from finances.models import Investment

        self._save_item(self.inv_group, 'Reserve', '300.00', realized=True)
        inv = Investment.objects.create(
            family=self.family, name='Cash Box', plugin_code='hisa',
            currency='CAD', balance=Money('100.00', 'CAD'),
        )

        dep_resp = self.client.post(
            reverse('api_investments_deposit', args=[inv.id]),
            data=json.dumps({'amount': '125.50'}),
            content_type='application/json',
            **self.ajax_headers,
        )
        self.assertEqual(dep_resp.status_code, 200)
        dep_data = dep_resp.json()
        self.assertEqual(dep_data['investment']['balance'], '225.50')
        self.assertEqual(dep_data['available_balance'], '174.50')
        self.assertEqual(dep_data['total_invested'], '225.50')

        wd_resp = self.client.post(
            reverse('api_investments_withdraw', args=[inv.id]),
            data=json.dumps({'amount': '50.00', 'period': self.period_start.isoformat()}),
            content_type='application/json',
            **self.ajax_headers,
        )
        self.assertEqual(wd_resp.status_code, 200)
        wd_data = wd_resp.json()
        self.assertEqual(wd_data['investment']['balance'], '175.50')
        self.assertEqual(wd_data['available_balance'], '174.50')
        self.assertEqual(wd_data['total_invested'], '175.50')
