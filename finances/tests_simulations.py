"""Comprehensive tests for Simulation Mode (strictly isolated sandbox)."""

import json
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from moneyed import Money

from finances.context_processors import VERSION
from finances.models import (
    CreditCardBillPayment,
    CustomUser,
    EXPENSE_MAIN,
    FLOW_TYPE_INCOME,
    Family,
    FamilyConfiguration,
    FamilyCurrency,
    FamilyMember,
    FlowGroup,
    Investment,
    InvestmentAvailableBalance,
    InvestmentEvent,
    Period,
    ShopList,
    ShopListItem,
    Simulation,
    SimulationFlowGroup,
    SimulationTransaction,
    SystemVersion,
    Transaction,
)
from finances.utils.db_utils_json import create_family_json_backup, restore_json_backup
from finances.utils.simulation_utils import (
    get_simulation_clone_options,
    get_simulation_dashboard_data,
)


class SimulationModeTests(TestCase):
    def setUp(self):
        SystemVersion.set_version(VERSION)

        self.family = Family.objects.create(name='Sim Test Family')
        self.config = FamilyConfiguration.objects.create(
            family=self.family,
            period_type='M',
            starting_day=1,
            base_currency='USD',
            card_cycle_start=None,
            card_cycle_migrated=True,
        )
        FamilyCurrency.objects.create(family=self.family, code='BRL', is_default=False)

        self.admin_user = CustomUser.objects.create_user(
            username='sim_admin', password='pw', email='admin@test.com', language='en'
        )
        self.parent_user = CustomUser.objects.create_user(
            username='sim_parent', password='pw', email='parent@test.com', language='en'
        )
        self.child_user = CustomUser.objects.create_user(
            username='sim_child', password='pw', email='child@test.com', language='en'
        )
        self.admin_member = FamilyMember.objects.create(user=self.admin_user, family=self.family, role='ADMIN')
        self.parent_member = FamilyMember.objects.create(user=self.parent_user, family=self.family, role='PARENT')
        self.child_member = FamilyMember.objects.create(user=self.child_user, family=self.family, role='CHILD')

        # Second family for cross-family isolation checks
        self.other_family = Family.objects.create(name='Other Family')
        FamilyConfiguration.objects.create(
            family=self.other_family, period_type='M', starting_day=1, base_currency='USD'
        )
        self.other_user = CustomUser.objects.create_user(
            username='other_admin', password='pw', email='other@test.com', language='en'
        )
        FamilyMember.objects.create(user=self.other_user, family=self.other_family, role='ADMIN')

        # Seed a real period with USD + BRL data
        self.period_start = date(2026, 12, 1)
        self.period_end = date(2026, 12, 31)
        Period.objects.create(
            family=self.family,
            start_date=self.period_start,
            end_date=self.period_end,
            period_type='M',
            currency='USD',
        )

        # Single-currency older period (USD only)
        self.single_period_start = date(2026, 11, 1)
        Period.objects.create(
            family=self.family,
            start_date=self.single_period_start,
            end_date=date(2026, 11, 30),
            period_type='M',
            currency='USD',
        )
        fg_nov = FlowGroup.objects.create(
            family=self.family, owner=self.admin_user, name='Nov Rent',
            group_type=EXPENSE_MAIN, budgeted_amount=Money(1000, 'USD'),
            period_start_date=self.single_period_start, currency='USD',
        )
        Transaction.objects.create(
            flow_group=fg_nov, description='November Rent',
            amount=Money(1000, 'USD'), date=date(2026, 11, 5),
            realized=True, member=self.admin_member,
        )

        # Multi-currency period (2026-12): USD groups + BRL group
        self.inc_usd = FlowGroup.objects.create(
            family=self.family, owner=self.admin_user, name='Income (Default)',
            group_type=FLOW_TYPE_INCOME, budgeted_amount=Money(0, 'USD'),
            period_start_date=self.period_start, currency='USD',
        )
        Transaction.objects.create(
            flow_group=self.inc_usd, description='Salary',
            amount=Money(5000, 'USD'), date=date(2026, 12, 2),
            realized=True, member=self.admin_member,
        )
        Transaction.objects.create(
            flow_group=self.inc_usd, description='Child Allowance Manual',
            amount=Money(200, 'USD'), date=date(2026, 12, 3),
            realized=True, member=self.child_member, is_child_manual_income=True,
        )

        self.rent_usd = FlowGroup.objects.create(
            family=self.family, owner=self.admin_user, name='Rent',
            group_type=EXPENSE_MAIN, budgeted_amount=Money(1500, 'USD'),
            period_start_date=self.period_start, currency='USD',
        )
        Transaction.objects.create(
            flow_group=self.rent_usd, description='Dec Rent',
            amount=Money(1500, 'USD'), date=date(2026, 12, 5),
            realized=True, member=self.admin_member,
        )

        self.inv_group_usd = FlowGroup.objects.create(
            family=self.family, owner=self.admin_user, name='Savings Inv Group',
            group_type=EXPENSE_MAIN, budgeted_amount=Money(500, 'USD'),
            period_start_date=self.period_start, currency='USD', is_investment=True,
        )
        Transaction.objects.create(
            flow_group=self.inv_group_usd, description='Monthly Contribution',
            amount=Money(500, 'USD'), date=date(2026, 12, 10),
            realized=True, member=self.admin_member,
        )

        self.card_usd = FlowGroup.objects.create(
            family=self.family, owner=self.admin_user, name='Visa Gold',
            group_type=EXPENSE_MAIN, budgeted_amount=Money(0, 'USD'),
            period_start_date=self.period_start, currency='USD',
            is_credit_card=True, due_day=20,
        )
        Transaction.objects.create(
            flow_group=self.card_usd, description='Card Direct',
            amount=Money(300, 'USD'), date=date(2026, 12, 12),
            realized=True, member=self.admin_member,
        )
        self.card_linked_usd = FlowGroup.objects.create(
            family=self.family, owner=self.admin_user, name='Groceries Card',
            group_type=EXPENSE_MAIN, budgeted_amount=Money(400, 'USD'),
            period_start_date=self.period_start, currency='USD',
            is_credit_card=True, linked_card=self.card_usd,
        )
        Transaction.objects.create(
            flow_group=self.card_linked_usd, description='Supermarket',
            amount=Money(250, 'USD'), date=date(2026, 12, 13),
            realized=True, member=self.admin_member,
        )
        CreditCardBillPayment.objects.create(
            family=self.family, card_name='Visa Gold', currency='USD',
            bill_month=self.period_start, amount=Decimal('550.00'),
            paid_in_period=self.period_start, paid_by=self.admin_user,
        )

        # BRL group in the same period
        self.brl_expense = FlowGroup.objects.create(
            family=self.family, owner=self.admin_user, name='Aluguel BR',
            group_type=EXPENSE_MAIN, budgeted_amount=Money(2000, 'BRL'),
            period_start_date=self.period_start, currency='BRL',
        )
        Transaction.objects.create(
            flow_group=self.brl_expense, description='Aluguel Dez',
            amount=Money(2000, 'BRL'), date=date(2026, 12, 5),
            realized=True, member=self.admin_member,
        )

        # Real Investments (USD + BRL)
        self.inv_usd = Investment.objects.create(
            family=self.family, name='USD Treasury', plugin_code='cash',
            currency='USD', balance=Money(1000, 'USD'),
        )
        self.inv_brl = Investment.objects.create(
            family=self.family, name='BRL Reserve', plugin_code='cash',
            currency='BRL', balance=Money(5000, 'BRL'),
        )
        InvestmentAvailableBalance.objects.create(
            family=self.family, currency='USD', amount=Decimal('250.00'),
        )

        self.client = Client()
        self.ajax_headers = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}

    def _login(self, user):
        self.client.force_login(user)

    def _post_json(self, url, payload):
        return self.client.post(
            url,
            data=json.dumps(payload),
            content_type='application/json',
            **self.ajax_headers,
        )

    def test_access_control_child_blocked_and_adults_share(self):
        # Child blocked from HTML and AJAX
        self._login(self.child_user)
        resp = self.client.get(reverse('simulations'))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse('dashboard'))

        ajax_resp = self._post_json(reverse('api_simulations_create'), {
            'name': 'Child Attempt', 'source_period': '__blank__', 'currency': 'USD',
        })
        self.assertEqual(ajax_resp.status_code, 403)

        # Admin creates a simulation
        self._login(self.admin_user)
        resp = self._post_json(reverse('api_simulations_create'), {
            'name': 'Shared Family Scenario', 'source_period': '__blank__', 'currency': 'USD',
        })
        self.assertEqual(resp.status_code, 200)
        sim_id = resp.json()['simulation']['id']

        # Parent can view it
        self._login(self.parent_user)
        list_resp = self.client.get(reverse('simulations'))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'Shared Family Scenario')
        dash_resp = self.client.get(reverse('simulation_dashboard', args=[sim_id]))
        self.assertEqual(dash_resp.status_code, 200)

        # Other family gets 404
        self._login(self.other_user)
        other_resp = self.client.get(reverse('simulation_dashboard', args=[sim_id]))
        self.assertEqual(other_resp.status_code, 404)

    def test_clone_options_single_vs_multi_currency(self):
        # Single-currency family (USD only) returns 1 currency
        Period.objects.create(
            family=self.other_family,
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
            period_type='M',
            currency='USD',
        )
        other_options = get_simulation_clone_options(self.other_family)
        self.assertTrue(len(other_options['periods']) >= 1)
        for p in other_options['periods']:
            self.assertEqual([c['code'] for c in p['currencies']], ['USD'])

        # Multi-currency family (USD + BRL) returns BOTH even for periods with only USD data
        options = get_simulation_clone_options(self.family)
        by_val = {p['value']: p for p in options['periods']}

        nov = by_val['2026-11-01']
        self.assertEqual({c['code'] for c in nov['currencies']}, {'USD', 'BRL'})

        dec = by_val['2026-12-01']
        self.assertEqual({c['code'] for c in dec['currencies']}, {'USD', 'BRL'})

        # Historical removed currency (EUR) in a period is also offered alongside active currencies
        FlowGroup.objects.create(
            family=self.family, owner=self.admin_user, name='Old EUR Group',
            group_type=EXPENSE_MAIN, budgeted_amount=Money(100, 'EUR'),
            period_start_date=self.single_period_start, currency='EUR',
        )
        updated_options = get_simulation_clone_options(self.family)
        updated_nov = {p['value']: p for p in updated_options['periods']}['2026-11-01']
        self.assertEqual({c['code'] for c in updated_nov['currencies']}, {'USD', 'BRL', 'EUR'})

    def test_clone_period_matches_currency_and_card_no_double_count(self):
        self._login(self.admin_user)
        resp = self._post_json(reverse('api_simulations_create'), {
            'name': 'Dec USD Clone',
            'source_period': '2026-12-01',
            'currency': 'USD',
        })
        self.assertEqual(resp.status_code, 200)
        sim_id = resp.json()['simulation']['id']
        sim = Simulation.objects.get(id=sim_id)
        self.assertEqual(sim.currency, 'USD')

        # BRL group must NOT be cloned into USD simulation
        self.assertFalse(SimulationFlowGroup.objects.filter(simulation=sim, name='Aluguel BR').exists())
        # Child manual income must NOT be cloned
        self.assertFalse(
            SimulationTransaction.objects.filter(
                flow_group__simulation=sim, description='Child Allowance Manual'
            ).exists()
        )

        # Check credit card bill & linked group preserved + paid flag cloned
        sim_card = SimulationFlowGroup.objects.get(simulation=sim, name='Visa Gold')
        self.assertTrue(sim_card.is_card)
        self.assertTrue(sim_card.bill_paid)
        sim_linked = SimulationFlowGroup.objects.get(simulation=sim, name='Groceries Card')
        self.assertEqual(sim_linked.linked_card_id, sim_card.id)

        # Verify summary totals:
        # Income: 5000 (est & real)
        # Expenses: Rent (1500) + Inv Group (500) + Visa Gold card bill (300 direct + 250 linked = 550) = 2550
        # NO double counting of Groceries Card (linked_card set)
        data = get_simulation_dashboard_data(sim)
        s = data['summary_totals']
        self.assertEqual(s['total_budgeted_income'], Decimal('5000.00'))
        self.assertEqual(s['total_realized_income'], Decimal('5000.00'))
        self.assertEqual(s['total_budgeted_expense'], Decimal('2550.00'))
        self.assertEqual(s['total_realized_expense'], Decimal('2550.00'))
        self.assertEqual(s['total_realized_investment'], Decimal('500.00'))
        self.assertEqual(s['realized_result'], Decimal('2450.00'))

        # Clone BRL only
        resp_brl = self._post_json(reverse('api_simulations_create'), {
            'name': 'Dec BRL Clone',
            'source_period': '2026-12-01',
            'currency': 'BRL',
        })
        self.assertEqual(resp_brl.status_code, 200)
        sim_brl = Simulation.objects.get(id=resp_brl.json()['simulation']['id'])
        self.assertTrue(SimulationFlowGroup.objects.filter(simulation=sim_brl, name='Aluguel BR').exists())
        self.assertFalse(SimulationFlowGroup.objects.filter(simulation=sim_brl, name='Rent').exists())

    def test_strict_isolation_and_readonly_investment_withdrawal(self):
        self._login(self.admin_user)

        real_fg_count = FlowGroup.objects.count()
        real_tx_count = Transaction.objects.count()
        real_cc_pay_count = CreditCardBillPayment.objects.count()
        real_inv_events = InvestmentEvent.objects.count()
        real_inv_balance = self.inv_usd.balance.amount
        real_avail_balance = InvestmentAvailableBalance.objects.get(family=self.family, currency='USD').amount

        # Create simulation cloned from Dec 2026 USD
        create_resp = self._post_json(reverse('api_simulations_create'), {
            'name': 'Isolation Test',
            'source_period': '2026-12-01',
            'currency': 'USD',
        })
        sim_id = create_resp.json()['simulation']['id']

        # Read-only investments endpoint returns USD only (not BRL)
        ro_resp = self.client.get(
            reverse('api_simulations_investments_readonly', args=[sim_id]),
            **self.ajax_headers,
        )
        self.assertEqual(ro_resp.status_code, 200)
        invs = ro_resp.json()['investments']
        self.assertEqual([i['id'] for i in invs], [self.inv_usd.id])
        self.assertEqual(invs[0]['simulated_remaining'], '1000.00')

        # First simulated withdrawal of 600 succeeds
        w1 = self._post_json(
            reverse('api_simulations_investments_withdraw', args=[sim_id]),
            {'investment_id': self.inv_usd.id, 'amount': '600.00'},
        )
        self.assertEqual(w1.status_code, 200)
        self.assertEqual(w1.json()['transaction']['is_investment_withdrawal'], True)
        self.assertEqual(w1.json()['investments'][0]['simulated_remaining'], '400.00')
        self.assertEqual(w1.json()['summary']['total_realized_income'], '5600.00')

        # Second simulated withdrawal exceeding remaining 400 fails
        w2 = self._post_json(
            reverse('api_simulations_investments_withdraw', args=[sim_id]),
            {'investment_id': self.inv_usd.id, 'amount': '500.00'},
        )
        self.assertEqual(w2.status_code, 400)

        # Negative / zero withdrawal fails
        w0 = self._post_json(
            reverse('api_simulations_investments_withdraw', args=[sim_id]),
            {'investment_id': self.inv_usd.id, 'amount': '0.00'},
        )
        self.assertEqual(w0.status_code, 400)

        # Create a simulated investment group + transaction
        add_grp_resp = self.client.post(
            reverse('simulation_add_flow_group', args=[sim_id]),
            {
                'name': 'Sim Crypto Plan',
                'budgeted_amount': '1000.00',
                'is_investment': 'on',
            },
        )
        self.assertEqual(add_grp_resp.status_code, 302)
        sim_inv_grp = SimulationFlowGroup.objects.get(simulation_id=sim_id, name='Sim Crypto Plan')
        self.assertTrue(sim_inv_grp.is_investment)

        save_tx = self._post_json(
            reverse('api_simulations_item_save', args=[sim_id]),
            {
                'flow_group_id': sim_inv_grp.id,
                'transaction_id': 'NEW',
                'description': 'Simulated Buy',
                'amount': '1000.00',
                'date': '2026-12-15',
                'realized': True,
            },
        )
        self.assertEqual(save_tx.status_code, 200)

        # Toggle credit card paid state in simulation
        sim_card = SimulationFlowGroup.objects.get(simulation_id=sim_id, name='Visa Gold')
        toggle_resp = self._post_json(
            reverse('api_simulations_card_toggle_paid', args=[sim_id, sim_card.id]), {}
        )
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertFalse(toggle_resp.json()['bill_paid'])

        # Rename & delete simulation
        rename_resp = self._post_json(
            reverse('api_simulations_rename', args=[sim_id]), {'name': 'Renamed Scenario'}
        )
        self.assertEqual(rename_resp.status_code, 200)
        self.assertEqual(Simulation.objects.get(id=sim_id).name, 'Renamed Scenario')

        # Verify ZERO mutation to real database tables
        self.inv_usd.refresh_from_db()
        self.assertEqual(FlowGroup.objects.count(), real_fg_count)
        self.assertEqual(Transaction.objects.count(), real_tx_count)
        self.assertEqual(CreditCardBillPayment.objects.count(), real_cc_pay_count)
        self.assertEqual(InvestmentEvent.objects.count(), real_inv_events)
        self.assertEqual(self.inv_usd.balance.amount, real_inv_balance)
        self.assertEqual(
            InvestmentAvailableBalance.objects.get(family=self.family, currency='USD').amount,
            real_avail_balance,
        )

        # Delete simulation cascades cleanly without affecting real tables
        del_resp = self._post_json(reverse('api_simulations_delete', args=[sim_id]), {})
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(Simulation.objects.filter(id=sim_id).exists())
        self.assertFalse(SimulationFlowGroup.objects.filter(simulation_id=sim_id).exists())
        self.assertFalse(SimulationTransaction.objects.filter(flow_group__simulation_id=sim_id).exists())
        self.assertEqual(FlowGroup.objects.count(), real_fg_count)
        self.assertEqual(Transaction.objects.count(), real_tx_count)

    def test_pages_render_and_hide_period_header(self):
        self._login(self.admin_user)
        create_resp = self._post_json(reverse('api_simulations_create'), {
            'name': 'UI Render Test', 'source_period': '2026-12-01', 'currency': 'USD',
        })
        sim_id = create_resp.json()['simulation']['id']

        list_page = self.client.get(reverse('simulations'))
        self.assertEqual(list_page.status_code, 200)
        self.assertContains(list_page, 'UI Render Test')
        self.assertNotContains(list_page, 'id="period-dropdown-menu"')
        self.assertContains(list_page, 'science')

        dash_page = self.client.get(reverse('simulation_dashboard', args=[sim_id]))
        self.assertEqual(dash_page.status_code, 200)
        self.assertContains(dash_page, 'simExpensesPieChart')
        self.assertNotContains(dash_page, 'dashboard_realtime.js')
        self.assertNotContains(dash_page, 'credit_cards.js')
        self.assertNotContains(dash_page, 'id="period-dropdown-menu"')

        grp = SimulationFlowGroup.objects.get(simulation_id=sim_id, name='Rent')
        grp_page = self.client.get(reverse('simulation_edit_flow_group', args=[sim_id, grp.id]))
        self.assertEqual(grp_page.status_code, 200)
        self.assertContains(grp_page, 'Dec Rent')
        self.assertNotContains(grp_page, 'id="period-dropdown-menu"')

    def test_json_script_blocks_escape_script_breakout(self):
        """Simulation names with </script> must not break out of JSON data blocks."""
        self._login(self.admin_user)
        payload = '</script><script>alert(1)</script>'
        sim = Simulation.objects.create(
            family=self.family, name=payload, currency='USD', created_by=self.admin_user
        )
        list_page = self.client.get(reverse('simulations'))
        self.assertEqual(list_page.status_code, 200)
        self.assertNotContains(list_page, payload)
        self.assertContains(list_page, 'id="sim-clone-options"')
        dash_page = self.client.get(reverse('simulation_dashboard', args=[sim.id]))
        self.assertEqual(dash_page.status_code, 200)
        self.assertNotContains(dash_page, '<script>alert(1)</script>')
        self.assertContains(dash_page, 'id="sim-top-expenses"')

    def test_json_backup_includes_simulations(self):
        sim = Simulation.objects.create(
            family=self.family, name='Backup Scenario', currency='USD', created_by=self.admin_user
        )
        card = SimulationFlowGroup.objects.create(
            simulation=sim, name='Backup Card', group_type=EXPENSE_MAIN,
            is_credit_card=True, order=1,
        )
        linked = SimulationFlowGroup.objects.create(
            simulation=sim, name='Backup Linked', group_type=EXPENSE_MAIN,
            is_credit_card=True, linked_card=card, order=2,
        )
        SimulationTransaction.objects.create(
            flow_group=linked, description='Backup Tx',
            amount=Decimal('50.00'), date=date(2026, 12, 1), realized=True,
        )

        # Shopping list with M2M assigned_members + item
        shop_list = ShopList.objects.create(
            name='Groceries Backup', family=self.family, owner=self.admin_user,
            is_shared=True, currency='USD', order=1,
        )
        shop_list.assigned_members.add(self.parent_member)
        ShopListItem.objects.create(
            description='Milk', amount=Money(5, 'USD'), shop_list=shop_list,
            realized=True, order=1,
        )

        import tempfile
        from pathlib import Path
        from django.core.files.uploadedfile import SimpleUploadedFile

        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=tmpdir):
                result = create_family_json_backup(self.family.id)
                self.assertTrue(result['success'], result)
                raw_bytes = Path(result['backup_path']).read_bytes()
                data = json.loads(raw_bytes.decode('utf-8'))
                self.assertEqual(data['format_version'], '3.0')
                self.assertTrue(data['checksum'].startswith('sha256:'))
                sections = data['data']
                self.assertTrue(sections['finances.simulation'])
                self.assertTrue(sections['finances.simulationflowgroup'])
                self.assertTrue(sections['finances.simulationtransaction'])
                self.assertTrue(sections['finances.shoplist'])
                self.assertTrue(sections['finances.shoplistitem'])
                self.assertTrue(sections['finances.investmentavailablebalance'])

                # Verify card container appears before linked group for safe self-FK restore (real & simulation)
                real_fg_objs = sections['finances.flowgroup']
                real_card_idx = next(i for i, o in enumerate(real_fg_objs) if o['ref'] == self.card_usd.id)
                real_linked_idx = next(i for i, o in enumerate(real_fg_objs) if o['ref'] == self.card_linked_usd.id)
                self.assertLess(real_card_idx, real_linked_idx)

                fg_objs = sections['finances.simulationflowgroup']
                card_idx = next(i for i, o in enumerate(fg_objs) if o['ref'] == card.id)
                linked_idx = next(i for i, o in enumerate(fg_objs) if o['ref'] == linked.id)
                self.assertLess(card_idx, linked_idx)

                # Round-trip restore check (single-family DB)
                self.other_family.delete()
                upload = SimpleUploadedFile('backup.json', raw_bytes, content_type='application/json')
                restore_res = restore_json_backup(upload)
                self.assertTrue(restore_res['success'], restore_res)

                restored_family = Family.objects.get(name=self.family.name)
                self.assertEqual(Simulation.objects.filter(family=restored_family, name='Backup Scenario').count(), 1)
                self.assertEqual(
                    SimulationFlowGroup.objects.filter(simulation__family=restored_family, name='Backup Linked').first().linked_card.name,
                    'Backup Card',
                )
                self.assertEqual(
                    SimulationTransaction.objects.filter(flow_group__simulation__family=restored_family, description='Backup Tx').count(),
                    1,
                )
                restored_list = ShopList.objects.get(family=restored_family, name='Groceries Backup')
                self.assertEqual(restored_list.items.count(), 1)
                self.assertEqual(restored_list.items.first().description, 'Milk')
                self.assertEqual(restored_list.assigned_members.count(), 1)
                self.assertEqual(
                    InvestmentAvailableBalance.objects.get(family=restored_family, currency='USD').amount,
                    Decimal('250.00'),
                )
                self.assertEqual(
                    FlowGroup.objects.get(family=restored_family, name='Groceries Card').linked_card.name,
                    'Visa Gold',
                )
