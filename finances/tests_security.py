"""Security regression tests covering v1.9.2 (Phase 2A) and v1.9.3 (Phase 2B) fixes."""

import json
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from moneyed import Money

from finances.context_processors import VERSION
from finances.forms import NewUserAndMemberForm
from finances.integrations.amazon.crypto import encrypt_secret
from finances.models import (
    BankBalance,
    EXPENSE_MAIN,
    FLOW_TYPE_INCOME,
    Family,
    FamilyConfiguration,
    FamilyMember,
    FlowGroup,
    Notification,
    PasswordResetCode,
    Period,
    ShopList,
    ShopListItem,
    SystemVersion,
    Transaction,
)
from finances.utils.db_utils_common import validate_pg_sql_backup
from finances.utils.db_utils_json import restore_json_backup
from finances.views.views_updater import execute_update_script
from finances.views.views_utils import can_access_flow_group, can_access_shop_list

User = get_user_model()
AJAX = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'}


class SecurityRegressionTests(TestCase):
    def setUp(self):
        cache.clear()
        SystemVersion.set_version(VERSION)

        self.today = date(2026, 12, 1)
        self.period_end = date(2026, 12, 31)

        # Family A
        self.fam_a = Family.objects.create(name='Alpha Family')
        self.cfg_a = FamilyConfiguration.objects.create(
            family=self.fam_a,
            period_type='M',
            starting_day=1,
            base_currency='USD',
            card_cycle_migrated=True,
        )
        Period.objects.create(
            family=self.fam_a,
            start_date=self.today,
            end_date=self.period_end,
            period_type='M',
            currency='USD',
        )
        self.admin_a_user = User.objects.create_user(
            username='admin_alpha_01', password='StrongPassword99!'
        )
        self.admin_a = FamilyMember.objects.create(
            family=self.fam_a, user=self.admin_a_user, role='ADMIN'
        )
        self.parent_a_user = User.objects.create_user(
            username='parent_a', email='parent_a@alpha.test', password='StrongPassword99!'
        )
        self.parent_a = FamilyMember.objects.create(
            family=self.fam_a, user=self.parent_a_user, role='PARENT'
        )
        self.child_a_user = User.objects.create_user(
            username='child_a', email='child_a@alpha.test', password='StrongPassword99!'
        )
        self.child_a = FamilyMember.objects.create(
            family=self.fam_a, user=self.child_a_user, role='CHILD'
        )

        # Family B
        self.fam_b = Family.objects.create(name='Beta Family')
        FamilyConfiguration.objects.create(
            family=self.fam_b,
            period_type='M',
            starting_day=1,
            base_currency='USD',
            card_cycle_migrated=True,
        )
        Period.objects.create(
            family=self.fam_b,
            start_date=self.today,
            end_date=self.period_end,
            period_type='M',
            currency='USD',
        )
        self.admin_b_user = User.objects.create_user(
            username='admin_beta_01', password='StrongPassword99!'
        )
        self.admin_b = FamilyMember.objects.create(
            family=self.fam_b, user=self.admin_b_user, role='ADMIN'
        )
        self.group_b = FlowGroup.objects.create(
            family=self.fam_b,
            name='Beta Secret',
            owner=self.admin_b_user,
            group_type=EXPENSE_MAIN,
            period_start_date=self.today,
            currency='USD',
            budgeted_amount=Money('100.00', 'USD'),
        )
        self.list_b = ShopList.objects.create(
            family=self.fam_b,
            owner=self.admin_b_user,
            name='Beta List',
            currency='USD',
        )

    def _post_json(self, url, payload, **extra):
        return self.client.post(
            url,
            data=json.dumps(payload),
            content_type='application/json',
            **extra,
        )

    # --- Password Reset (#1, #25) ---

    @override_settings(EMAIL_HOST='smtp.example.test', EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_password_reset_blocks_step2_skip_and_caps_attempts(self):
        code = PasswordResetCode.objects.create(
            user=self.parent_a_user,
            code='654321',
            expires_at=timezone.now() + timedelta(minutes=30),
        )
        session = self.client.session
        session['password_reset_user_id'] = self.parent_a_user.id
        session['password_reset_code_id'] = code.id
        session['password_reset_pending'] = True
        session.save()

        # Skipping verify step must fail and redirect
        resp = self.client.post(reverse('password_reset_confirm'), {
            'new_password': 'AnotherStrongPassword123!',
            'confirm_password': 'AnotherStrongPassword123!',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('password_reset_request'), resp['Location'])
        self.parent_a_user.refresh_from_db()
        self.assertTrue(self.parent_a_user.check_password('StrongPassword99!'))

        # 5 wrong attempts invalidate the code
        session = self.client.session
        session['password_reset_user_id'] = self.parent_a_user.id
        session['password_reset_code_id'] = code.id
        session['password_reset_pending'] = True
        session.save()
        for _ in range(5):
            self.client.post(reverse('password_reset_verify'), {'code': '000000'})
        code.refresh_from_db()
        self.assertTrue(code.is_used)

    @override_settings(DEMO_MODE=True, EMAIL_HOST='smtp.example.test')
    def test_password_reset_blocked_in_demo_mode(self):
        for name in ('password_reset_request', 'password_reset_verify', 'password_reset_confirm'):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302)
            self.assertIn(reverse('login'), resp['Location'])
        resp_resend = self.client.post(reverse('password_reset_resend'))
        self.assertEqual(resp_resend.status_code, 302)
        self.assertIn(reverse('login'), resp_resend['Location'])

    # --- Backup, SQL validator & JSON allowlist (#2, #4, #9, #19) ---

    def test_backup_endpoints_require_admin_and_block_traversal(self):
        self.assertEqual(self.client.post(reverse('create_backup')).status_code, 401)
        self.assertEqual(self.client.get(reverse('download_backup', args=['backup_x.json'])).status_code, 401)
        dummy = SimpleUploadedFile('backup.json', b'{}', content_type='application/json')
        self.assertEqual(self.client.post(reverse('restore_backup'), {'backup_file': dummy}).status_code, 401)

        self.client.force_login(self.parent_a_user)
        self.assertEqual(self.client.post(reverse('create_backup')).status_code, 403)
        self.assertEqual(self.client.get(reverse('download_backup', args=['backup_x.json'])).status_code, 403)

        self.client.force_login(self.admin_a_user)
        self.assertEqual(self.client.get(reverse('download_backup', args=['..secret.json'])).status_code, 403)
        self.assertEqual(self.client.get(reverse('download_backup', args=['backup_Beta_Family_20260101.json'])).status_code, 404)

    def test_sql_backup_validator_blocks_dangerous_commands(self):
        cases = [
            ("\\! id\n", False),
            ("\\i /etc/passwd\n", False),
            ("COPY t FROM PROGRAM 'id';\n", False),
            ("SELECT pg_read_file('/etc/passwd');\n", False),
            ("COPY t (a, b) FROM stdin;\n1\tfoo\n\\.\nSELECT 1;\n", True),
        ]
        for content, expected_ok in cases:
            with tempfile.NamedTemporaryFile('w', suffix='.sql', delete=False, encoding='utf-8') as f:
                f.write(content)
                tmp_path = Path(f.name)
            try:
                ok, _err = validate_pg_sql_backup(tmp_path)
                self.assertEqual(ok, expected_ok, msg=f"Unexpected result for {content!r}")
            finally:
                tmp_path.unlink(missing_ok=True)

    def test_json_restore_rejects_disallowed_models(self):
        bad_payload = {
            'version': '2.0',
            'family': {'id': 1, 'name': 'Evil'},
            'objects': [
                {'model': 'sessions.session', 'pk': 'abc', 'fields': {}},
            ],
        }
        uploaded = SimpleUploadedFile('evil.json', json.dumps(bad_payload).encode(), content_type='application/json')
        result = restore_json_backup(uploaded)
        self.assertFalse(result['success'])

    # --- OTA Updater (#3, #5, #15) ---

    def test_updater_endpoints_require_admin_and_reauth(self):
        self.assertEqual(self.client.get(reverse('check_updates')).status_code, 401)
        self.assertEqual(self.client.get(reverse('manual_check_updates')).status_code, 401)
        self.assertEqual(self._post_json(reverse('apply_local_updates'), {}).status_code, 401)

        self.client.force_login(self.child_a_user)
        self.assertEqual(self._post_json(reverse('verify_admin_password'), {'password': 'StrongPassword99!'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('manual_check_updates')).status_code, 403)

        self.client.force_login(self.admin_a_user)
        self.assertEqual(self._post_json(reverse('apply_local_updates'), {}).status_code, 403)
        self.assertEqual(self._post_json(reverse('download_github_update'), {'zipball_url': 'https://example.com'}).status_code, 403)

        with self.assertRaises(ValueError):
            execute_update_script(__file__)

    # --- Cross-family IDOR & CHILD Restrictions (#8, #11, #16, #17, #22) ---

    def test_cross_family_idor_blocked(self):
        self.assertFalse(can_access_flow_group(self.group_b, self.admin_a))
        self.assertFalse(can_access_shop_list(self.list_b, self.admin_a))

        self.client.force_login(self.admin_a_user)
        resp = self._post_json(
            reverse('toggle_flowgroup_recurring_ajax'),
            {'flow_group_id': self.group_b.id},
            **AJAX,
        )
        self.assertEqual(resp.status_code, 404)

    def test_child_restrictions_and_own_manual_income(self):
        income_fg = FlowGroup.objects.create(
            family=self.fam_a,
            name='Income (Default)',
            owner=self.parent_a_user,
            group_type=FLOW_TYPE_INCOME,
            period_start_date=self.today,
            currency='USD',
        )
        parent_tx = Transaction.objects.create(
            flow_group=income_fg,
            description='Parent Salary',
            amount=Money('5000.00', 'USD'),
            date=self.today,
            member=self.parent_a,
            realized=True,
            is_child_manual_income=False,
        )
        shared_list = ShopList.objects.create(
            family=self.fam_a,
            owner=self.parent_a_user,
            name='Shared Groceries',
            currency='USD',
            is_shared=True,
        )
        shared_list.assigned_members.add(self.child_a)

        self.client.force_login(self.child_a_user)

        # Blocked views & AJAX
        self.assertEqual(self.client.get(reverse('bank_reconciliation')).status_code, 302)
        self.assertEqual(self.client.get(reverse('add_receipt')).status_code, 302)
        self.assertEqual(self.client.get(reverse('list_credit_cards_ajax'), **AJAX).status_code, 403)
        self.assertEqual(self.client.get(reverse('get_reconciliation_summary_ajax'), **AJAX).status_code, 403)
        self.assertEqual(self._post_json(reverse('toggle_reconciliation_mode_ajax'), {'mode': 'detailed'}, **AJAX).status_code, 403)

        # Cannot edit/delete parent income
        self.assertEqual(self._post_json(reverse('save_flow_item_ajax'), {
            'flow_group_id': income_fg.id,
            'transaction_id': parent_tx.id,
            'description': 'Hacked',
            'amount': '1.00',
            'date': self.today.isoformat(),
        }, **AJAX).status_code, 403)
        self.assertEqual(self._post_json(reverse('delete_flow_item_ajax'), {
            'transaction_id': parent_tx.id,
        }, **AJAX).status_code, 403)

        # Can create, edit, and delete own manual income
        create_resp = self._post_json(reverse('save_flow_item_ajax'), {
            'flow_group_id': income_fg.id,
            'transaction_id': 'NEW',
            'description': 'Allowance',
            'amount': '20.00',
            'date': self.today.isoformat(),
            'is_child_manual': True,
        }, **AJAX)
        self.assertEqual(create_resp.status_code, 200)
        child_tx_id = create_resp.json()['transaction_id']
        child_tx = Transaction.objects.get(id=child_tx_id)
        self.assertTrue(child_tx.is_child_manual_income)
        self.assertEqual(child_tx.member_id, self.child_a.id)

        # Cannot edit shared ShopList metadata via POST
        list_post = self.client.post(
            reverse('edit_shop_list', args=[shared_list.id]),
            {'name': 'Renamed By Child', 'currency': 'USD'},
            **AJAX,
        )
        self.assertEqual(list_post.status_code, 403)
        shared_list.refresh_from_db()
        self.assertEqual(shared_list.name, 'Shared Groceries')

        # Dashboard periods_history is empty for CHILD
        dash = self.client.get(reverse('dashboard'))
        self.assertEqual(dash.status_code, 200)
        self.assertEqual(dash.context['periods_history_json'], json.dumps({
            'labels': [], 'values': [], 'expenses_only': [], 'investments': [],
            'colors': [], 'is_current': [], 'avg_savings': 0.0, 'trend': 'stable',
        }))

    def test_bank_reconciliation_get_does_not_mutate_db(self):
        self.client.force_login(self.parent_a_user)
        self.assertEqual(self.cfg_a.bank_reconciliation_mode, 'general')
        resp = self.client.get(reverse('bank_reconciliation') + '?mode=detailed')
        self.assertEqual(resp.status_code, 200)
        self.cfg_a.refresh_from_db()
        self.assertEqual(self.cfg_a.bank_reconciliation_mode, 'general')

    # --- ShopLists URL validation (#14) & Password Validators (#18) ---

    def test_shoplist_rejects_javascript_uri(self):
        sl = ShopList.objects.create(family=self.fam_a, owner=self.parent_a_user, name='Tech', currency='USD')
        self.client.force_login(self.parent_a_user)

        for bad_url in ('javascript:alert(1)', 'data:text/html,<script>alert(1)</script>'):
            resp = self._post_json(reverse('save_shop_list_item_ajax'), {
                'shop_list_id': sl.id,
                'item_id': 'NEW',
                'description': 'Item',
                'amount': '10.00',
                'link': bad_url,
            }, **AJAX)
            self.assertEqual(resp.status_code, 400)

        ok_resp = self._post_json(reverse('save_shop_list_item_ajax'), {
            'shop_list_id': sl.id,
            'item_id': 'NEW',
            'description': 'Cable',
            'amount': '10.00',
            'link': 'https://example.com/item',
        }, **AJAX)
        self.assertEqual(ok_resp.status_code, 200)

        bad_item = ShopListItem(shop_list=sl, description='Legacy', amount=Money('1.00', 'USD'), link='javascript:alert(1)')
        self.assertEqual(bad_item.safe_link, '')

    def test_password_validators_enforced(self):
        form = NewUserAndMemberForm(data={
            'username': 'newkid',
            'email': 'newkid@alpha.test',
            'password': '123',
            'role': 'CHILD',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('password', form.errors)

        self.client.force_login(self.parent_a_user)
        self.client.post(reverse('user_profile'), {
            'action': 'change_password',
            'current_password': 'StrongPassword99!',
            'new_password': 'password',
            'confirm_password': 'password',
        })
        self.parent_a_user.refresh_from_db()
        self.assertTrue(self.parent_a_user.check_password('StrongPassword99!'))

    # --- Rate limiting, Headers & Low fixes (#12, #15, #24, #26, #27, #29) ---

    def test_login_and_elevation_rate_limiting(self):
        for _ in range(5):
            self.client.post(reverse('login'), {'username': 'parent_a@alpha.test', 'password': 'wrong'})
        resp = self.client.post(reverse('login'), {'username': 'parent_a@alpha.test', 'password': 'wrong'})
        self.assertEqual(resp.status_code, 429)

        cache.clear()
        self.client.force_login(self.parent_a_user)
        for _ in range(5):
            self._post_json(reverse('elevate_to_admin'), {'password': 'wrong'})
        elev_resp = self._post_json(reverse('elevate_to_admin'), {'password': 'wrong'})
        self.assertEqual(elev_resp.status_code, 429)

    def test_headers_health_check_setup_and_unsubscribe(self):
        # Minimal unauthenticated health check + Permissions-Policy header
        hc = self.client.get(reverse('health_check_api'))
        self.assertEqual(hc.status_code, 200)
        self.assertEqual(hc.json(), {'status': 'ok'})
        self.assertIn('Permissions-Policy', hc.headers)

        # /setup/ redirects to 'login' (no NoReverseMatch)
        setup_resp = self.client.get(reverse('initial_setup'))
        self.assertEqual(setup_resp.status_code, 302)
        self.assertIn(reverse('login'), setup_resp['Location'])

        # Unsubscribe GET does not mutate; POST with valid token mutates; None token returns False
        notif = Notification.objects.create(
            family=self.fam_a,
            member=self.parent_a,
            notification_type='NEW_TRANSACTION',
            message='Test alert',
        )
        self.assertFalse(notif.verify_unsubscribe_token(None))
        self.client.force_login(self.parent_a_user)
        unsub_url = reverse('unsubscribe_notification_email', args=[notif.id, notif.unsubscribe_token])
        get_resp = self.client.get(unsub_url)
        self.assertEqual(get_resp.status_code, 200)
        notif.refresh_from_db()
        self.assertFalse(notif.email_opted_out)

        post_resp = self.client.post(unsub_url)
        self.assertEqual(post_resp.status_code, 200)
        notif.refresh_from_db()
        self.assertTrue(notif.email_opted_out)

    @override_settings(DEBUG=False, SECRET_KEY='django-insecure-default-test-value')
    def test_amazon_crypto_refuses_insecure_default_secret_key(self):
        with self.assertRaises(ImproperlyConfigured):
            encrypt_secret('sensitive-cookie')

    def test_websocket_sanitizer_strips_html_and_blocks_xss(self):
        from finances.websocket_sanitizer import WebSocketSanitizer

        self.assertEqual(
            WebSocketSanitizer.sanitize_string('Grocery & Pharmacy (Dec 2026)'),
            'Grocery & Pharmacy (Dec 2026)',
        )
        self.assertEqual(
            WebSocketSanitizer.sanitize_string('<b>Rent</b> payment'),
            'Rent payment',
        )
        self.assertEqual(
            WebSocketSanitizer.sanitize_string('<script>alert(1)</script>'),
            '[BLOCKED: Potential XSS]',
        )
        self.assertEqual(
            WebSocketSanitizer.sanitize_string('<scr<script>ipt>alert(1)</scr</script>ipt>'),
            '[BLOCKED: Potential XSS]',
        )
        self.assertEqual(
            WebSocketSanitizer.sanitize_string('javascript:alert(1)'),
            '[BLOCKED: Potential XSS]',
        )
        self.assertEqual(
            WebSocketSanitizer.sanitize_string('&lt;script&gt;alert(1)&lt;/script&gt;'),
            '[BLOCKED: Potential XSS]',
        )

    @override_settings(ALLOW_WEB_UPDATES=False)
    def test_download_github_update_blocked_when_web_updates_disabled(self):
        self.client.force_login(self.admin_a_user)
        session = self.client.session
        session['admin_update_verified_at'] = timezone.now().timestamp()
        session['admin_update_verified_family_id'] = self.fam_a.id
        session.save()

        resp = self.client.post(
            reverse('download_github_update'),
            data=json.dumps({'zipball_url': 'https://api.github.com/repos/x/y/zipball/v9.9.9'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(resp.json()['success'])
        self.assertIn('disabled', resp.json()['error'].lower())

    def test_run_migrations_does_not_call_makemigrations(self):
        from finances.views import views_updater

        with patch.object(views_updater, 'call_command') as mock_cmd:
            ok, _out = views_updater.run_migrations()

        self.assertTrue(ok)
        called_cmds = [call.args[0] for call in mock_cmd.call_args_list]
        self.assertEqual(called_cmds, ['migrate'])
        self.assertNotIn('makemigrations', called_cmds)

    def test_legacy_download_blocks_prefix_collision_and_full_backup(self):
        import tempfile
        from django.conf import settings as dj_settings

        backups_dir = Path(dj_settings.BASE_DIR) / 'db' / 'backups'
        backups_dir.mkdir(parents=True, exist_ok=True)
        fam_full = Family.objects.create(name='full')
        admin_full_user = User.objects.create_user(
            username='admin_full_01', password='StrongPassword99!'
        )
        FamilyMember.objects.create(family=fam_full, user=admin_full_user, role='ADMIN')

        created = []
        try:
            f_other = backups_dir / 'backup_Alpha_Family_Extra_20261201_120000.json'
            f_full = backups_dir / 'backup_full_20261201_120000.sqlite3'
            f_other.write_text('{}', encoding='utf-8')
            f_full.write_bytes(b'SQLite format 3\x00')
            created.extend([f_other, f_full])

            self.client.force_login(self.admin_a_user)
            r1 = self.client.get(reverse('download_backup', args=[f_other.name]))
            self.assertEqual(r1.status_code, 404)

            self.client.force_login(admin_full_user)
            r2 = self.client.get(reverse('download_backup', args=[f_full.name]))
            self.assertEqual(r2.status_code, 404)
        finally:
            for f in created:
                if f.exists():
                    f.unlink()

    def test_non_superuser_admin_cannot_restore_sqlite_or_sql(self):
        import sqlite3

        self.client.force_login(self.admin_a_user)
        sql_file = SimpleUploadedFile('dump.sql', b'CREATE TABLE t (id int);\nCOPY t (id) FROM stdin;\n\\.\n')
        with tempfile.NamedTemporaryFile(suffix='.sqlite3', delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            conn = sqlite3.connect(str(tmp_path))
            conn.execute('CREATE TABLE t (id INTEGER)')
            conn.commit()
            conn.close()
            sqlite_bytes = tmp_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)
        sqlite_file = SimpleUploadedFile('db.sqlite3', sqlite_bytes)

        r_sql = self.client.post(reverse('restore_backup'), {'backup_file': sql_file})
        self.assertEqual(r_sql.status_code, 403)

        r_sqlite = self.client.post(reverse('restore_backup'), {'backup_file': sqlite_file})
        self.assertEqual(r_sqlite.status_code, 403)

    def test_validate_pg_sql_backup_blocks_multiline_and_quoted_bypasses(self):
        payloads = [
            "COPY t (a)\nFROM PROGRAM 'id';\n",
            'SELECT "pg_read_file"(\'/etc/passwd\');\n',
            "SELECT 1; \\! id\n",
            "DO $$ BEGIN EXECUTE 'SELECT 1'; END $$;\n",
            "CREATE EXTENSION plpython3u;\n",
        ]
        for sql in payloads:
            with tempfile.NamedTemporaryFile('w', suffix='.sql', delete=False) as tmp:
                tmp.write(sql)
                tmp_path = Path(tmp.name)
            try:
                ok, err = validate_pg_sql_backup(tmp_path)
                self.assertFalse(ok, f'Expected rejection for: {sql!r}')
                self.assertTrue(err)
            finally:
                tmp_path.unlink(missing_ok=True)

    def test_backup_v3_sanitizes_amazon_domain_target_url_and_admin_email(self):
        from finances.models import AmazonConnection
        from finances.utils.db_utils_json import (
            _rewrite_notification_target_url,
            compute_backup_checksum,
            create_family_json_backup,
            import_family_backup,
        )

        # Target URL sanitization
        self.assertEqual(_rewrite_notification_target_url('https://evil.example/x', {}), '')
        self.assertEqual(_rewrite_notification_target_url('//evil.example/x', {}), '')
        self.assertEqual(_rewrite_notification_target_url('/flow-group/10/edit/\n', {10: 99}), '')
        self.assertEqual(_rewrite_notification_target_url('/flow-group/10/edit/', {10: 99}), '/flow-group/99/edit/')

        created = create_family_json_backup(self.fam_a.id)
        self.assertTrue(created['success'], created)
        backup_path = Path(created['backup_path'])
        try:
            payload = json.loads(backup_path.read_text(encoding='utf-8'))
        finally:
            backup_path.unlink(missing_ok=True)
        for u in payload['data']['finances.customuser']:
            if u['fields']['username'] == 'admin_alpha_01':
                u['fields']['email'] = 'victim@other.test'
        payload['data']['finances.amazonconnection'] = [
            {
                'ref': 1,
                'fields': {
                    'family': 1,
                    'member': 1,
                    'label': 'Malicious Conn',
                    'amazon_domain': '127.0.0.1:8000',
                    'currency': 'CAD',
                    'is_active': True,
                    'auto_sync_enabled': True,
                    'last_sync_status': 'IDLE',
                    'last_error_message': '',
                    'encrypted_email': 'x',
                    'encrypted_password': 'x',
                    'encrypted_otp_secret': 'x',
                    'encrypted_cookies': 'x',
                },
            }
        ]
        # Recompute checksum after tampering fixture
        payload['checksum'] = compute_backup_checksum(payload['data'])

        res = import_family_backup(
            payload,
            mode='IMPORT_NEW_FAMILY',
            target_family_name='Sanitized Family',
            email_overrides={'2': 'p_new@sanitized.test', '3': 'c_new@sanitized.test'},
        )
        self.assertTrue(res['success'], res)
        new_fam_id = res['family']['id']
        new_admin = FamilyMember.objects.get(family_id=new_fam_id, role='ADMIN').user
        self.assertEqual(new_admin.email, '')
        conn = AmazonConnection.objects.get(family_id=new_fam_id)
        self.assertEqual(conn.amazon_domain, 'amazon.ca')
        self.assertFalse(conn.is_active)

    def test_amazon_demo_mode_and_queue_replay_blocked(self):
        from finances.models import AmazonConnection, AmazonSyncItem

        conn = AmazonConnection.objects.create(
            family=self.fam_a,
            member=self.admin_a,
            label='My Amazon',
            amazon_domain='amazon.ca',
            currency='CAD',
        )
        item = AmazonSyncItem.objects.create(
            connection=conn,
            family=self.fam_a,
            external_key='ext-replay-1',
            order_number='ORD-1',
            transaction_date=self.today,
            amount=Decimal('10.00'),
            currency='CAD',
            items_summary='Book',
            status='IMPORTED',
        )

        self.client.force_login(self.admin_a_user)
        with override_settings(DEMO_MODE=True):
            r_demo = self.client.post(
                reverse('toggle_experimental_amazon_ajax'),
                data=json.dumps({'enabled': True}),
                content_type='application/json',
                **AJAX,
            )
            self.assertEqual(r_demo.status_code, 403)

        r_replay = self.client.post(
            reverse('amazon_resolve_queue_item_ajax', args=[item.id]),
            data=json.dumps({'action': 'ignore'}),
            content_type='application/json',
            **AJAX,
        )
        self.assertEqual(r_replay.status_code, 409)

    def test_password_reset_verify_template_accepts_6_digits_and_no_email_oracle(self):
        tpl = (
            Path(__file__).resolve().parent / 'templates' / 'finances' / 'password_reset_verify.html'
        ).read_text(encoding='utf-8')
        self.assertIn('maxlength="6"', tpl)
        self.assertIn('pattern="[0-9]{6}"', tpl)

        with patch('finances.views.views_password_reset.is_email_configured', return_value=True), \
             patch('finances.views.views_password_reset.send_mail') as mock_mail:
            r_req = self.client.post(
                reverse('password_reset_request'),
                {'username_or_email': self.parent_a_user.email},
            )
            self.assertEqual(r_req.status_code, 302)
            mock_mail.assert_called_once()
            r_ver = self.client.get(reverse('password_reset_verify'))
            self.assertEqual(r_ver.status_code, 200)
            self.assertNotIn(b'par***@alpha.test', r_ver.content)
            self.assertIn(b'***@***', r_ver.content)

    def test_parent_cannot_bypass_admin_period_config_via_form_instance(self):
        self.client.force_login(self.parent_a_user)
        resp = self.client.post(
            reverse('configuration'),
            {
                'period_type': 'W',
                'starting_day': 15,
                'base_date': '2026-01-15',
                'base_currency': 'USD',
                'bank_reconciliation_tolerance': '1.00',
            },
        )
        self.assertIn(resp.status_code, (200, 302))
        self.cfg_a.refresh_from_db()
        self.assertEqual(self.cfg_a.period_type, 'M')
        self.assertEqual(self.cfg_a.starting_day, 1)

    def test_private_credit_card_blocked_for_unassigned_parent_and_closed_lock_requires_truthy(self):
        private_card = FlowGroup.objects.create(
            family=self.fam_a,
            owner=self.admin_a_user,
            name='Admin Private Card',
            group_type=EXPENSE_MAIN,
            period_start_date=self.today,
            currency='USD',
            is_credit_card=True,
            due_day=15,
            is_shared=False,
            closed=True,
            budgeted_amount=Money(Decimal('0.00'), 'USD'),
        )
        self.client.force_login(self.parent_a_user)
        r_update = self.client.post(
            reverse('update_credit_card_ajax'),
            data=json.dumps({
                'credit_card_id': private_card.id,
                'name': 'Hijacked',
                'due_day': 10,
                'is_shared': True,
            }),
            content_type='application/json',
            **AJAX,
        )
        self.assertEqual(r_update.status_code, 403)

        r_list = self.client.get(reverse('list_credit_cards_ajax'), **AJAX)
        self.assertEqual(r_list.status_code, 200)
        card_ids = [c['id'] for c in r_list.json().get('credit_cards', [])]
        self.assertNotIn(private_card.id, card_ids)

        # Omitting allow_closed_edit on a locked card bill must fail for owner/admin too
        self.client.force_login(self.admin_a_user)
        r_save = self.client.post(
            reverse('save_flow_item_ajax'),
            data=json.dumps({
                'flow_group_id': private_card.id,
                'description': 'Backdated',
                'amount': '50.00',
                'date': '2026-12-02',
                'realized': False,
            }),
            content_type='application/json',
            **AJAX,
        )
        self.assertEqual(r_save.status_code, 400)

    def test_child_cannot_tamper_kids_group_parent_item_or_unshare_group(self):
        kids_group = FlowGroup.objects.create(
            family=self.fam_a,
            owner=self.parent_a_user,
            name='Kids Allowance',
            group_type=EXPENSE_MAIN,
            period_start_date=self.today,
            currency='USD',
            is_kids_group=True,
            is_shared=True,
            budgeted_amount=Money(Decimal('100.00'), 'USD'),
        )
        kids_group.assigned_children.add(self.child_a)
        parent_tx = Transaction.objects.create(
            flow_group=kids_group,
            member=self.parent_a,
            description='Parent item',
            amount=Money(Decimal('20.00'), 'USD'),
            date=self.today,
            is_child_expense=False,
        )
        self.client.force_login(self.child_a_user)
        r_del = self.client.post(
            reverse('delete_flow_item_ajax'),
            data=json.dumps({'transaction_id': parent_tx.id}),
            content_type='application/json',
            **AJAX,
        )
        self.assertEqual(r_del.status_code, 403)

        child_group = FlowGroup.objects.create(
            family=self.fam_a,
            owner=self.child_a_user,
            name='Child Group',
            group_type=EXPENSE_MAIN,
            period_start_date=self.today,
            currency='USD',
            is_shared=True,
            budgeted_amount=Money(Decimal('50.00'), 'USD'),
        )
        child_group.assigned_members.add(self.parent_a, self.child_a)
        self.client.post(
            reverse('edit_flow_group', args=[child_group.id]),
            {'name': 'Child Group', 'budgeted_amount': '50.00', 'is_shared': ''},
        )
        child_group.refresh_from_db()
        self.assertTrue(child_group.is_shared)
        self.assertTrue(child_group.assigned_members.filter(id=self.parent_a.id).exists())

    def test_notifications_broadcast_only_to_recipient_member(self):
        from finances.websocket_utils import WebSocketBroadcaster

        with patch.object(WebSocketBroadcaster, '_send_to_groups') as mock_send:
            WebSocketBroadcaster.broadcast_to_member(
                family_id=self.fam_a.id,
                member_id=self.parent_a.id,
                message_type='notification_created',
                data={'message': 'Private'},
            )
            mock_send.assert_called_once()
            groups = mock_send.call_args.args[0]
            self.assertEqual(groups, [f'family_{self.fam_a.id}_member_{self.parent_a.id}'])

    def test_atomic_rate_limit_and_shared_admin_bucket(self):
        from finances.utils.rate_limit import consume_rate_limit, is_rate_limited

        for _ in range(5):
            allowed, _ = consume_rate_limit('atomic_test', 'u1', max_attempts=5, window_seconds=60)
            self.assertTrue(allowed)
        allowed, _ = consume_rate_limit('atomic_test', 'u1', max_attempts=5, window_seconds=60)
        self.assertFalse(allowed)

        # Shared admin password bucket across verify_admin_pw & elevate_admin
        self.client.force_login(self.parent_a_user)
        for _ in range(5):
            self.client.post(
                reverse('verify_admin_password'),
                data=json.dumps({'password': 'wrong'}),
                content_type='application/json',
            )
        limited, _ = is_rate_limited('admin_pw_check', str(self.admin_a_user.id), max_attempts=5, window_seconds=900)
        self.assertTrue(limited)

    def test_multi_family_updater_requires_superuser_and_strips_script_paths(self):
        from finances.github_utils import download_and_extract_release

        # Reject non-HTTPS release download URLs
        ok, msg, _ = download_and_extract_release('http://evil.example/release.zip', expected_version='9.9.9')
        self.assertFalse(ok)
        self.assertIn('HTTPS', msg)

        # Non-superuser tenant ADMIN blocked on multi-family server
        self.client.force_login(self.admin_a_user)
        session = self.client.session
        session['admin_update_verified_at'] = timezone.now().timestamp()
        session['admin_update_verified_family_id'] = self.fam_a.id
        session.save()

        r_skip = self.client.post(
            reverse('skip_updates'),
            data=json.dumps({'update_type': 'github', 'version': '9.9.9'}),
            content_type='application/json',
        )
        self.assertEqual(r_skip.status_code, 403)

        r_apply = self.client.post(reverse('apply_local_updates'))
        self.assertEqual(r_apply.status_code, 403)

    def test_starting_day_max_value_and_update_monitor_respects_allow_web_updates(self):
        import importlib.util
        from finances.forms import FamilyConfigurationForm

        form = FamilyConfigurationForm(
            {
                'starting_day': 99,
                'period_type': 'M',
                'base_currency': 'USD',
                'bank_reconciliation_tolerance': '1.00',
            },
            instance=self.cfg_a,
        )
        self.assertFalse(form.is_valid())
        self.assertIn('starting_day', form.errors)

        um_path = (
            Path(__file__).resolve().parent.parent
            / 'extras' / 'docker_build' / 'build_scripts' / 'update_monitor.py'
        )
        spec = importlib.util.spec_from_file_location('um_stage3', um_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with patch.dict('os.environ', {'ALLOW_WEB_UPDATES': 'false'}), \
             patch.object(mod.subprocess, 'run') as mock_run:
            self.assertFalse(mod.install_requirements())
            mock_run.assert_not_called()

    def test_stage4_sanitizer_js_escaping_and_docker_hardening(self):
        from finances.websocket_sanitizer import WebSocketSanitizer

        # Double-encoded, control-char scheme, SVG data URL, and dict key sanitization
        self.assertEqual(
            WebSocketSanitizer.sanitize_string('&amp;lt;script&amp;gt;alert(1)&amp;lt;/script&amp;gt;'),
            '[BLOCKED: Potential XSS]',
        )
        self.assertEqual(
            WebSocketSanitizer.sanitize_string('java\tscript:alert(1)'),
            '[BLOCKED: Potential XSS]',
        )
        self.assertEqual(
            WebSocketSanitizer.sanitize_string('data:image/svg+xml,<svg></svg>'),
            '[BLOCKED: Potential XSS]',
        )
        sanitized_dict = WebSocketSanitizer.sanitize_dict({'<script>x</script>': 'ok'})
        self.assertIn('[BLOCKED: Potential XSS]', sanitized_dict)

        root = Path(__file__).resolve().parent.parent
        # Verify escapeHtml helpers escape quotes in all patched JS modules
        for rel in (
            'finances/static/finances/js/amazon_sync.js',
            'finances/static/finances/js/bank_reconciliation.js',
            'finances/static/finances/js/credit_cards.js',
            'finances/static/finances/js/investments.js',
            'finances/static/finances/js/simulation_dashboard.js',
            'finances/static/finances/js/simulation_flow_group.js',
            'finances/static/finances/js/ShopLists.js',
        ):
            src = (root / rel).read_text(encoding='utf-8')
            self.assertIn('&quot;', src, f'Missing quote escaping in {rel}')

        # Verify Docker symlink guard, scoped nginx limit, and curl -fsSL
        ep = (root / 'extras/docker_build/build_scripts/entrypoint.sh').read_text(encoding='utf-8')
        self.assertIn('[ ! -L /app/config/.secret_key ]', ep)
        self.assertIn('[ ! -L /app/config/local_settings.py ]', ep)

        ng = (root / 'extras/docker_build/build_scripts/nginx.conf').read_text(encoding='utf-8')
        self.assertIn('client_max_body_size 10M;', ng)
        self.assertIn('location = /restore-backup/', ng)

        df = (root / 'extras/docker_build/build_scripts/Dockerfile').read_text(encoding='utf-8')
        self.assertIn('curl -fsSLO', df)
        self.assertIn('curl -fsSL', df)

    def test_m10_l19_amazon_login_cap_otp_limit_and_sql_identifier_quoting(self):
        from finances.integrations.amazon import auth as amz_auth
        from finances.models import AmazonConnection
        from finances.utils.db_sequence_utils import reset_sequence_for_table
        from finances.utils.db_utils_sqlite import _quote_sqlite_ident

        # L19: SQL identifier validation & quoting
        res_bad = reset_sequence_for_table('users; DROP TABLE finances_family')
        self.assertFalse(res_bad['success'])
        self.assertEqual(res_bad['error'], 'Invalid table name')
        self.assertEqual(_quote_sqlite_ident('bad"name'), '"bad""name"')

        # M10: Concurrency cap & OTP attempt limit
        conn = AmazonConnection.objects.create(
            family=self.fam_a,
            member=self.admin_a,
            label='Test Conn',
            amazon_domain='amazon.ca',
            currency='CAD',
        )
        dummy_1 = amz_auth._LiveLoginSession('tok1', 9991, 'amazon.ca', 'a@b.c', 'pw')
        dummy_2 = amz_auth._LiveLoginSession('tok2', 9992, 'amazon.ca', 'a@b.c', 'pw')
        try:
            with amz_auth._PENDING_LOGINS_LOCK:
                amz_auth._PENDING_LOGINS['tok1'] = dummy_1
                amz_auth._PENDING_LOGINS['tok2'] = dummy_2
            r_cap = amz_auth.authenticate_with_credentials(conn, email='x@y.z', password='pw')
            self.assertEqual(r_cap['status'], 'ERROR')
            self.assertIn('already in progress', r_cap['error'].lower())
        finally:
            with amz_auth._PENDING_LOGINS_LOCK:
                amz_auth._PENDING_LOGINS.pop('tok1', None)
                amz_auth._PENDING_LOGINS.pop('tok2', None)

        for _ in range(amz_auth.MAX_OTP_ATTEMPTS):
            amz_auth.submit_otp_challenge(conn, 'tok_otp_cap', '000000')
        r_lock = amz_auth.submit_otp_challenge(conn, 'tok_otp_cap', '000000')
        self.assertEqual(r_lock['status'], 'ERROR')
        self.assertIn('too many', r_lock['error'].lower())

    def test_flowgroup_create_and_edit_all_settings_combinations(self):
        from finances.models import FamilyCurrency

        root = Path(__file__).resolve().parent.parent
        fg_js = (root / 'finances/static/finances/js/FlowGroup.js').read_text(encoding='utf-8')
        fg_html = (root / 'finances/templates/finances/FlowGroup.html').read_text(encoding='utf-8')
        self.assertNotIn('arguments.callee', fg_js)
        self.assertIn('removeEventListener(\'submit\', handleFlowGroupSubmit, true)', fg_js)
        self.assertIn('FlowGroup.js\' %}?v=20261228-004', fg_html)

        self.client.force_login(self.parent_a_user)
        add_url = reverse('add_flow_group')

        # 1. Private FlowGroup
        r_priv = self.client.post(add_url, {'name': 'Private Group', 'budgeted_amount': '100.00'})
        self.assertEqual(r_priv.status_code, 302)
        g_priv = FlowGroup.objects.get(family=self.fam_a, name='Private Group')
        self.assertFalse(g_priv.is_shared)
        self.assertEqual(g_priv.budgeted_amount.amount, Decimal('100.00'))

        # 2. Shared FlowGroup (creator auto-added)
        r_shared = self.client.post(add_url, {
            'name': 'Shared Group', 'budgeted_amount': '200.00', 'is_shared': 'on',
        })
        self.assertEqual(r_shared.status_code, 302)
        g_shared = FlowGroup.objects.get(family=self.fam_a, name='Shared Group')
        self.assertTrue(g_shared.is_shared)
        self.assertTrue(g_shared.assigned_members.filter(id=self.parent_a.id).exists())

        # 3. Kids FlowGroup (forces is_shared=True)
        r_kids = self.client.post(add_url, {
            'name': 'Kids Group', 'budgeted_amount': '50.00', 'is_kids_group': 'on',
            'assigned_children': [self.child_a.id],
        })
        self.assertEqual(r_kids.status_code, 302)
        g_kids = FlowGroup.objects.get(family=self.fam_a, name='Kids Group')
        self.assertTrue(g_kids.is_kids_group)
        self.assertTrue(g_kids.is_shared)
        self.assertTrue(g_kids.assigned_children.filter(id=self.child_a.id).exists())

        # 4. Investment FlowGroup (private & shared)
        r_inv = self.client.post(add_url, {
            'name': 'Invest Private', 'budgeted_amount': '300.00', 'is_investment': 'on',
        })
        self.assertEqual(r_inv.status_code, 302)
        self.assertTrue(FlowGroup.objects.get(family=self.fam_a, name='Invest Private').is_investment)

        r_inv_sh = self.client.post(add_url, {
            'name': 'Invest Shared', 'budgeted_amount': '400.00', 'is_investment': 'on', 'is_shared': 'on',
        })
        self.assertEqual(r_inv_sh.status_code, 302)
        g_inv_sh = FlowGroup.objects.get(family=self.fam_a, name='Invest Shared')
        self.assertTrue(g_inv_sh.is_investment)
        self.assertTrue(g_inv_sh.is_shared)

        # 5. Credit Card container (empty budget defaults to 0.00) + linked group
        r_card = self.client.post(add_url, {
            'name': 'Visa Main', 'budgeted_amount': '', 'is_credit_card': 'on',
            'due_day': '15', 'card_last4': '1234', 'card_brand': 'VISA',
        })
        self.assertEqual(r_card.status_code, 302)
        g_card = FlowGroup.objects.get(family=self.fam_a, name='Visa Main')
        self.assertTrue(g_card.is_credit_card)
        self.assertIsNone(g_card.linked_card_id)
        self.assertEqual(g_card.budgeted_amount.amount, Decimal('0.00'))
        self.assertEqual(g_card.due_day, 15)
        self.assertEqual(g_card.card_last4, '1234')

        r_linked = self.client.post(add_url, {
            'name': 'Groceries on Visa', 'budgeted_amount': '500.00',
            'is_credit_card': 'on', 'linked_card': str(g_card.id),
        })
        self.assertEqual(r_linked.status_code, 302)
        g_linked = FlowGroup.objects.get(family=self.fam_a, name='Groceries on Visa')
        self.assertEqual(g_linked.linked_card_id, g_card.id)
        self.assertIsNone(g_linked.due_day)
        self.assertEqual(g_linked.card_last4, '')

        # 6. Amazon FlowGroup (unique per period+currency, mutually exclusive)
        r_amz = self.client.post(add_url, {
            'name': 'Amazon Orders', 'budgeted_amount': '150.00', 'is_amazon': 'on',
        })
        self.assertEqual(r_amz.status_code, 302)
        self.assertTrue(FlowGroup.objects.get(family=self.fam_a, name='Amazon Orders').is_amazon)

        r_amz_dup = self.client.post(add_url, {
            'name': 'Amazon Two', 'budgeted_amount': '150.00', 'is_amazon': 'on',
        })
        self.assertEqual(r_amz_dup.status_code, 200)
        self.assertFalse(FlowGroup.objects.filter(family=self.fam_a, name='Amazon Two').exists())

        r_amz_combo = self.client.post(add_url, {
            'name': 'Amazon Combo', 'budgeted_amount': '150.00', 'is_amazon': 'on', 'is_credit_card': 'on',
        })
        self.assertEqual(r_amz_combo.status_code, 200)
        self.assertFalse(FlowGroup.objects.filter(family=self.fam_a, name='Amazon Combo').exists())

        # 7. Duplicate name blocked in same currency, allowed in different currency silo
        r_dup = self.client.post(add_url, {'name': 'Private Group', 'budgeted_amount': '10.00'})
        self.assertEqual(r_dup.status_code, 200)
        self.assertEqual(FlowGroup.objects.filter(family=self.fam_a, name='Private Group').count(), 1)

        FamilyCurrency.objects.create(family=self.fam_a, code='CAD')
        r_other_curr = self.client.post(
            f'{add_url}?currency=CAD',
            {'name': 'Private Group', 'budgeted_amount': '10.00'},
        )
        self.assertEqual(r_other_curr.status_code, 302)
        self.assertEqual(FlowGroup.objects.filter(family=self.fam_a, name='Private Group').count(), 2)

        # Cross-currency linked_card rejected
        r_cross_card = self.client.post(
            f'{add_url}?currency=CAD',
            {
                'name': 'Cross Curr Linked', 'budgeted_amount': '10.00',
                'is_credit_card': 'on', 'linked_card': str(g_card.id),
            },
        )
        self.assertEqual(r_cross_card.status_code, 200)
        self.assertFalse(FlowGroup.objects.filter(family=self.fam_a, name='Cross Curr Linked').exists())

        # 8. CHILD creation within manual income budget vs over budget
        income_fg = FlowGroup.objects.create(
            family=self.fam_a, owner=self.parent_a_user, name='Income',
            group_type=FLOW_TYPE_INCOME, period_start_date=self.today, currency='USD',
            budgeted_amount=Money(Decimal('0.00'), 'USD'),
        )
        Transaction.objects.create(
            flow_group=income_fg, member=self.child_a, description='Allowance',
            amount=Money(Decimal('80.00'), 'USD'), date=self.today,
            is_child_manual_income=True, realized=True,
        )
        self.client.force_login(self.child_a_user)
        r_child_over = self.client.post(add_url, {'name': 'Child Too Big', 'budgeted_amount': '90.00'})
        self.assertEqual(r_child_over.status_code, 200)
        self.assertFalse(FlowGroup.objects.filter(family=self.fam_a, name='Child Too Big').exists())

        r_child_ok = self.client.post(add_url, {
            'name': 'Child OK', 'budgeted_amount': '60.00', 'is_credit_card': 'on', 'is_investment': 'on',
        })
        self.assertEqual(r_child_ok.status_code, 302)
        g_child = FlowGroup.objects.get(family=self.fam_a, name='Child OK')
        self.assertTrue(g_child.is_shared)
        self.assertFalse(g_child.is_credit_card)
        self.assertFalse(g_child.is_investment)
