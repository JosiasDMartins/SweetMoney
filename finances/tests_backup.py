"""Comprehensive tests for Backup Format v3.0 & multi-family ID remapping."""

import json
import tempfile
from datetime import date, datetime, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from moneyed import Money

from finances.context_processors import VERSION
from finances.models import (
    AmazonConnection,
    AmazonPaymentMethodMapping,
    AmazonSyncItem,
    BankBalance,
    CreditCardBillPayment,
    EXPENSE_MAIN,
    FLOW_TYPE_INCOME,
    Family,
    FamilyConfiguration,
    FamilyCurrency,
    FamilyMember,
    FamilyMemberRoleHistory,
    FlowGroup,
    FlowGroupAccess,
    Investment,
    InvestmentAvailableBalance,
    InvestmentEvent,
    Notification,
    Period,
    ShopList,
    ShopListItem,
    Simulation,
    SimulationFlowGroup,
    SimulationTransaction,
    SystemVersion,
    Transaction,
    UpdatePhaseState,
)
from finances.utils.db_utils_common import detect_backup_type
from finances.utils.db_utils_json import (
    EXCLUDED_MODEL_LABELS,
    EXPORTED_MODEL_LABELS,
    EXPORTED_MODEL_SET,
    compute_backup_checksum,
    create_family_json_backup,
    import_family_backup,
    restore_json_backup,
    validate_family_backup,
)
from finances.utils_user import build_admin_username

User = get_user_model()


class BackupV3AndMultiFamilyTests(TestCase):
    def setUp(self):
        SystemVersion.set_version(VERSION)

    def _populate_full_family(self, name='Martins', email_prefix='martins', username_shared='joao', currency='CAD', start_day=1):
        """Create a family populating ALL 24 exported models."""
        period_start = date(2026, 12, start_day)
        period_end = date(2026, 12, 31)

        fam = Family.objects.create(name=name)
        FamilyConfiguration.objects.create(
            family=fam,
            period_type='M',
            starting_day=start_day,
            base_currency=currency,
            card_cycle_start=period_start,
            card_cycle_migrated=True,
        )
        FamilyCurrency.objects.create(family=fam, code='EUR')
        Period.objects.create(
            family=fam,
            start_date=period_start,
            end_date=period_end,
            period_type='M',
            currency=currency,
        )

        admin_user = User.objects.create_user(
            username=build_admin_username(name),
            password='AdminStrongPassword123!',
            is_staff=True,
            is_superuser=False,
        )
        admin_member = FamilyMember.objects.create(family=fam, user=admin_user, role='ADMIN')

        parent_user = User.objects.create_user(
            username=username_shared,
            email=f'{email_prefix}_parent@example.test',
            password='ParentStrongPassword123!',
            language='pt-br',
            timezone='America/Toronto',
        )
        parent_member = FamilyMember.objects.create(family=fam, user=parent_user, role='PARENT')

        child_user = User.objects.create_user(
            username=f'{email_prefix}_kid',
            email=f'{email_prefix}_kid@example.test',
            password='ChildStrongPassword123!',
        )
        child_member = FamilyMember.objects.create(family=fam, user=child_user, role='CHILD')

        FamilyMemberRoleHistory.objects.create(
            member=parent_member, period_start_date=period_start, role='PARENT'
        )

        card_fg = FlowGroup.objects.create(
            family=fam,
            name='Main Visa',
            owner=parent_user,
            group_type=EXPENSE_MAIN,
            period_start_date=period_start,
            currency=currency,
            is_credit_card=True,
            due_day=15,
            budgeted_amount=Money('0.00', currency),
        )
        linked_fg = FlowGroup.objects.create(
            family=fam,
            name='Groceries',
            owner=parent_user,
            group_type=EXPENSE_MAIN,
            period_start_date=period_start,
            currency=currency,
            linked_card=card_fg,
            is_shared=True,
            is_kids_group=True,
            budgeted_amount=Money('650.50', currency),
        )
        linked_fg.assigned_members.add(parent_member)
        linked_fg.assigned_children.add(child_member)

        FlowGroupAccess.objects.create(member=parent_member, flow_group=linked_fg)

        tx = Transaction.objects.create(
            flow_group=linked_fg,
            description='Supermarket',
            amount=Money('123.45', currency),
            date=date(2026, 12, 10),
            member=parent_member,
            realized=True,
        )

        inv = Investment.objects.create(
            family=fam,
            name='Emergency Fund',
            balance=Money('2500.75', currency),
            currency=currency,
        )
        inv_created = datetime(2025, 6, 15, 10, 30, tzinfo=dt_timezone.utc)
        Investment.objects.filter(pk=inv.pk).update(created_at=inv_created)

        InvestmentEvent.objects.create(
            investment=inv,
            event_type='DEPOSIT',
            amount=Decimal('500.00'),
            balance_after=Decimal('2500.75'),
            note='Initial deposit',
            created_by=parent_user,
        )
        InvestmentAvailableBalance.objects.create(
            family=fam,
            currency=currency,
            amount=Decimal('400.00'),
            updated_by=parent_user,
        )

        CreditCardBillPayment.objects.create(
            family=fam,
            card_name='Main Visa',
            currency=currency,
            bill_month=period_start,
            amount=Decimal('123.45'),
            paid_in_period=period_start,
            paid_by=parent_user,
        )

        BankBalance.objects.create(
            family=fam,
            member=parent_member,
            description='Checking Account',
            amount=Money('3456.78', currency),
            date=date(2026, 12, 12),
            period_start_date=period_start,
        )

        sl = ShopList.objects.create(
            family=fam,
            owner=parent_user,
            name='Weekend List',
            currency=currency,
            is_shared=True,
        )
        sl.assigned_members.add(child_member)
        ShopListItem.objects.create(
            shop_list=sl,
            description='Coffee',
            amount=Money('19.99', currency),
            link='https://example.com/coffee',
            realized=False,
            order=1,
        )

        amz_conn = AmazonConnection.objects.create(
            family=fam,
            member=parent_member,
            label='Amazon CA',
            amazon_domain='amazon.ca',
            currency=currency,
            auto_sync_enabled=True,
            encrypted_cookies='SUPER-SECRET-COOKIE',
            encrypted_password='SUPER-SECRET-PASSWORD',
            encrypted_email='SUPER-SECRET-EMAIL',
            encrypted_otp_secret='SUPER-SECRET-OTP',
        )
        AmazonPaymentMethodMapping.objects.create(
            connection=amz_conn,
            family=fam,
            raw_label='Visa ending in 1234',
            target_type='CREDIT_CARD',
            card_name='Main Visa',
            card_currency=currency,
        )
        AmazonSyncItem.objects.create(
            connection=amz_conn,
            family=fam,
            external_key=f'{email_prefix}-order-001',
            order_number='ORDER-001',
            transaction_date=date(2026, 12, 9),
            amount=Decimal('55.00'),
            currency=currency,
            items_summary='USB Cable',
            status='IMPORTED',
            matched_flow_group=card_fg,
            linked_transaction=tx,
        )

        sim = Simulation.objects.create(
            family=fam,
            name='2027 Plan',
            currency=currency,
            created_by=parent_user,
        )
        sim_card = SimulationFlowGroup.objects.create(
            simulation=sim,
            name='Sim Card',
            group_type=EXPENSE_MAIN,
            is_credit_card=True,
            order=1,
        )
        sim_linked = SimulationFlowGroup.objects.create(
            simulation=sim,
            name='Sim Travel',
            group_type=EXPENSE_MAIN,
            linked_card=sim_card,
            order=2,
        )
        SimulationTransaction.objects.create(
            flow_group=sim_linked,
            description='Withdraw from EF',
            amount=Decimal('300.00'),
            date=date(2026, 12, 20),
            source_investment_id=inv.id,
        )

        notif = Notification.objects.create(
            family=fam,
            member=parent_member,
            notification_type='OVERDUE',
            message='Bill due soon',
            flow_group=linked_fg,
            transaction=tx,
            target_url=f'/flow-group/{linked_fg.id}/edit/?period=2026-12-01',
        )

        return {
            'family': fam,
            'admin_user': admin_user,
            'parent_user': parent_user,
            'child_user': child_user,
            'card_fg': card_fg,
            'linked_fg': linked_fg,
            'inv': inv,
            'inv_created': inv_created,
            'notif': notif,
            'amz_conn': amz_conn,
        }

    def test_model_coverage_invariant(self):
        """Every finances model must be explicitly classified as exported or excluded."""
        app_models = {m._meta.label_lower for m in apps.get_app_config('finances').get_models()}
        self.assertEqual(len(EXPORTED_MODEL_LABELS), 24)
        self.assertEqual(len(EXCLUDED_MODEL_LABELS), 4)
        self.assertEqual(EXPORTED_MODEL_SET & EXCLUDED_MODEL_LABELS, set())
        self.assertEqual(EXPORTED_MODEL_SET | EXCLUDED_MODEL_LABELS, app_models)

    def test_build_admin_username_gap_safe(self):
        """Deleting _01 while _02 exists must allocate _01, never collide with _02."""
        User.objects.create_user(username='admin_martins_02', password='StrongPassword99!')
        self.assertEqual(build_admin_username('Martins'), 'admin_martins_01')
        User.objects.create_user(username='admin_martins_01', password='StrongPassword99!')
        self.assertEqual(build_admin_username('Martins'), 'admin_martins_03')

    def test_detect_backup_type_v2_and_v3(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            v2_path = Path(tmpdir) / 'v2.json'
            v3_path = Path(tmpdir) / 'v3.json'
            v2_path.write_text(json.dumps({'version': '2.0', 'objects': []}), encoding='utf-8')
            v3_path.write_text(json.dumps({'format_version': '3.0', 'data': {}}), encoding='utf-8')
            self.assertEqual(detect_backup_type(v2_path), 'json')
            self.assertEqual(detect_backup_type(v3_path), 'json')

    def test_full_24_model_roundtrip_fresh_import(self):
        """Export all 24 models in v3.0, wipe DB, re-import with ID remapping & verify integrity."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=tmpdir):
                ctx = self._populate_full_family()
                old_linked_fg_id = ctx['linked_fg'].id
                old_inv_id = ctx['inv'].id
                old_token = ctx['notif'].unsubscribe_token
                old_created = ctx['inv_created']

                export_res = create_family_json_backup(ctx['family'].id)
                self.assertTrue(export_res['success'], export_res)
                raw_text = Path(export_res['backup_path']).read_text(encoding='utf-8')
                payload = json.loads(raw_text)

                # Format, checksum, secret stripping, and privilege stripping checks
                self.assertEqual(payload['format_version'], '3.0')
                self.assertEqual(payload['checksum'], compute_backup_checksum(payload['data']))
                self.assertNotIn('SUPER-SECRET-COOKIE', raw_text)
                self.assertNotIn('SUPER-SECRET-PASSWORD', raw_text)
                self.assertNotIn('SUPER-SECRET-EMAIL', raw_text)
                self.assertNotIn('SUPER-SECRET-OTP', raw_text)
                for u_row in payload['data']['finances.customuser']:
                    self.assertFalse(u_row['fields']['is_superuser'])
                    self.assertFalse(u_row['fields']['is_staff'])
                for label in EXPORTED_MODEL_LABELS:
                    self.assertGreaterEqual(len(payload['data'][label]), 1, f"Missing rows for {label}")

                # Wipe DB completely to test FRESH_IMPORT
                Family.objects.all().delete()
                User.objects.all().delete()
                self.assertEqual(Family.objects.count(), 0)
                self.assertEqual(User.objects.count(), 0)

                upload = SimpleUploadedFile('backup.json', raw_text.encode('utf-8'), content_type='application/json')
                res = import_family_backup(upload, mode='FRESH_IMPORT')
                self.assertTrue(res['success'], res)
                self.assertEqual(len(res['users']), 3)

                # Verify all 24 models restored
                for label in EXPORTED_MODEL_LABELS:
                    model = apps.get_model(label)
                    self.assertEqual(model.objects.count(), len(payload['data'][label]), f"Count mismatch for {label}")

                # Verify self-FKs, M2Ms, MoneyFields, soft-FKs, timestamps, Amazon auto_sync, token regen
                new_fg = FlowGroup.objects.get(name='Groceries')
                self.assertEqual(new_fg.linked_card.name, 'Main Visa')
                self.assertEqual(new_fg.budgeted_amount.amount, Decimal('650.50'))
                self.assertEqual(new_fg.budgeted_amount.currency.code, 'CAD')
                self.assertEqual(new_fg.assigned_members.count(), 1)
                self.assertEqual(new_fg.assigned_children.count(), 1)

                new_sim_linked = SimulationFlowGroup.objects.get(name='Sim Travel')
                self.assertEqual(new_sim_linked.linked_card.name, 'Sim Card')

                new_inv = Investment.objects.get(name='Emergency Fund')
                self.assertEqual(new_inv.created_at, old_created)
                self.assertEqual(new_inv.balance.amount, Decimal('2500.75'))

                sim_tx = SimulationTransaction.objects.get(description='Withdraw from EF')
                self.assertEqual(sim_tx.source_investment_id, new_inv.id)
                self.assertNotEqual(sim_tx.source_investment_id, old_inv_id) if new_inv.id != old_inv_id else None

                new_notif = Notification.objects.get(message='Bill due soon')
                self.assertIn(f'/flow-group/{new_fg.id}/edit/', new_notif.target_url)
                self.assertNotEqual(new_notif.unsubscribe_token, old_token)

                new_amz = AmazonConnection.objects.get(label='Amazon CA')
                self.assertFalse(new_amz.auto_sync_enabled)
                self.assertEqual(new_amz.encrypted_cookies, '')

                self.assertTrue(ShopList.objects.get(name='Weekend List').assigned_members.exists())

    def test_multi_family_import_new_family_preserves_existing_and_global_state(self):
        """Import family into DB with 2 existing families, colliding usernames & admin slug."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=tmpdir):
                src = self._populate_full_family(
                    name='Martins', email_prefix='src', username_shared='joao', currency='CAD'
                )
                export_res = create_family_json_backup(src['family'].id)
                backup_data = json.loads(Path(export_res['backup_path']).read_text(encoding='utf-8'))

                # Clear DB and create 2 existing families (one sharing name 'Martins' & username 'joao')
                Family.objects.all().delete()
                User.objects.all().delete()
                SystemVersion.set_version('9.9.9')
                UpdatePhaseState.mark_run_for('9.9.9')

                existing_1 = self._populate_full_family(
                    name='Martins', email_prefix='ex1', username_shared='joao', currency='USD'
                )
                existing_2 = self._populate_full_family(
                    name='Silva', email_prefix='ex2', username_shared='joao', currency='BRL'
                )

                # Import backup as a brand-new 3rd family
                res = import_family_backup(
                    backup_data,
                    mode='IMPORT_NEW_FAMILY',
                    target_family_name='Martins Restored',
                )
                self.assertTrue(res['success'], res)
                self.assertEqual(Family.objects.count(), 3)

                # Existing families remain 100% untouched
                self.assertTrue(Family.objects.filter(id=existing_1['family'].id, name='Martins').exists())
                self.assertTrue(Family.objects.filter(id=existing_2['family'].id, name='Silva').exists())
                self.assertEqual(User.objects.filter(username='joao').count(), 3)

                # Colliding admin username regenerated cleanly as admin_martins_restored_01
                restored_fam = Family.objects.get(id=res['family']['id'])
                restored_admin = FamilyMember.objects.get(family=restored_fam, role='ADMIN')
                self.assertNotEqual(restored_admin.user.username, existing_1['admin_user'].username)

                # Global SystemVersion and UpdatePhaseState MUST NOT be touched
                self.assertEqual(SystemVersion.get_current_version(), '9.9.9')
                self.assertTrue(UpdatePhaseState.has_run_for('9.9.9'))

    def test_replace_own_family_on_multi_family_server_zero_orphans(self):
        """Replacing Family A while Family B exists leaves zero orphan users and preserves Family B."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=tmpdir):
                fam_a = self._populate_full_family(name='Alpha', email_prefix='alpha', username_shared='pat')
                fam_b = self._populate_full_family(name='Beta', email_prefix='beta', username_shared='pat')
                SystemVersion.set_version('9.9.9')

                export_a = create_family_json_backup(fam_a['family'].id)
                backup_a = json.loads(Path(export_a['backup_path']).read_text(encoding='utf-8'))

                users_before_b = set(
                    FamilyMember.objects.filter(family=fam_b['family']).values_list('user_id', flat=True)
                )
                # Add an extra user to Family A that is NOT in the backup to confirm orphan cleanup
                extra_user = User.objects.create_user(
                    username='old_temp', email='old_temp@alpha.test', password='StrongPassword99!'
                )
                FamilyMember.objects.create(family=fam_a['family'], user=extra_user, role='CHILD')

                res = import_family_backup(
                    backup_a,
                    mode='REPLACE_OWN_FAMILY',
                    target_family_id=fam_a['family'].id,
                )
                self.assertTrue(res['success'], res)
                self.assertEqual(Family.objects.count(), 2)
                self.assertFalse(User.objects.filter(email='old_temp@alpha.test').exists())

                # Family B users and global version untouched
                users_after_b = set(
                    FamilyMember.objects.filter(family=fam_b['family']).values_list('user_id', flat=True)
                )
                self.assertEqual(users_before_b, users_after_b)
                self.assertEqual(SystemVersion.get_current_version(), '9.9.9')

    def test_email_conflict_detection_dry_run_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=tmpdir):
                src = self._populate_full_family(name='ConflictSrc', email_prefix='dup', username_shared='ana')
                export_res = create_family_json_backup(src['family'].id)
                backup_data = json.loads(Path(export_res['backup_path']).read_text(encoding='utf-8'))

                # Pre-flight dry run detects both duplicate emails without touching DB
                dry = import_family_backup(backup_data, mode='IMPORT_NEW_FAMILY', dry_run=True)
                self.assertFalse(dry['success'])
                self.assertEqual(len(dry['email_conflicts']), 2)
                self.assertEqual(Family.objects.count(), 1)

                # Resolve conflicts via email_overrides
                overrides = {
                    str(c['user_ref']): f"resolved_{i}@example.test"
                    for i, c in enumerate(dry['email_conflicts'])
                }
                res = import_family_backup(
                    backup_data,
                    mode='IMPORT_NEW_FAMILY',
                    target_family_name='ConflictCopy',
                    email_overrides=overrides,
                )
                self.assertTrue(res['success'], res)
                self.assertEqual(Family.objects.count(), 2)
                self.assertTrue(User.objects.filter(email='resolved_0@example.test').exists())
                self.assertTrue(User.objects.filter(email='resolved_1@example.test').exists())

    def test_checksum_mismatch_disallowed_model_and_atomic_rollback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=tmpdir):
                ctx = self._populate_full_family(name='IntegrityFam', email_prefix='int')
                export_res = create_family_json_backup(ctx['family'].id)
                backup_data = json.loads(Path(export_res['backup_path']).read_text(encoding='utf-8'))

                # Tampered checksum rejected
                tampered = json.loads(json.dumps(backup_data))
                tampered['data']['finances.family'][0]['fields']['name'] = 'Hacked'
                res_tampered = import_family_backup(tampered, mode='REPLACE_OWN_FAMILY', target_family_id=ctx['family'].id)
                self.assertFalse(res_tampered['success'])
                self.assertIn('checksum', res_tampered['error'].lower())

                # Disallowed model rejected
                evil = json.loads(json.dumps(backup_data))
                evil['data']['sessions.session'] = [{'ref': 1, 'fields': {}}]
                evil['checksum'] = compute_backup_checksum(evil['data'])
                res_evil = import_family_backup(evil, mode='IMPORT_NEW_FAMILY')
                self.assertFalse(res_evil['success'])

                # Simulated mid-import failure rolls back atomically (original family preserved)
                orig_family_id = ctx['family'].id
                with patch.object(Transaction, 'save', side_effect=RuntimeError('Simulated DB crash')):
                    res_fail = import_family_backup(
                        backup_data,
                        mode='REPLACE_OWN_FAMILY',
                        target_family_id=orig_family_id,
                    )
                self.assertFalse(res_fail['success'])
                self.assertTrue(Family.objects.filter(id=orig_family_id).exists())
                self.assertEqual(Transaction.objects.filter(flow_group__family_id=orig_family_id).count(), 1)

    def test_restore_view_preserves_superadmin_session_on_new_family_import(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(BASE_DIR=tmpdir):
                src = self._populate_full_family(name='SrcView', email_prefix='srcv', username_shared='usrv')
                export_res = create_family_json_backup(src['family'].id)
                raw_bytes = Path(export_res['backup_path']).read_bytes()
                backup_data = json.loads(raw_bytes.decode('utf-8'))

                # Prepare a superadmin belonging to a separate family
                other = self._populate_full_family(name='HostFam', email_prefix='host', username_shared='hostp')
                other['admin_user'].is_superuser = True
                other['admin_user'].save(update_fields=['is_superuser'])

                overrides = {}
                for row in backup_data['data']['finances.customuser']:
                    if row['fields'].get('email'):
                        overrides[str(row['ref'])] = f"view_{row['ref']}@example.test"

                self.client.force_login(other['admin_user'])
                upload = SimpleUploadedFile('backup.json', raw_bytes, content_type='application/json')
                resp = self.client.post(reverse('restore_backup'), {
                    'backup_file': upload,
                    'mode': 'IMPORT_NEW_FAMILY',
                    'target_family_name': 'ImportedBySuperadmin',
                    'email_overrides': json.dumps(overrides),
                })
                self.assertEqual(resp.status_code, 200, resp.content)
                self.assertTrue(resp.json()['success'])
                # Session cookie must NOT be cleared for IMPORT_NEW_FAMILY
                self.assertNotIn('sessionid', resp.cookies)
                self.assertTrue(Family.objects.filter(name='ImportedBySuperadmin').exists())
