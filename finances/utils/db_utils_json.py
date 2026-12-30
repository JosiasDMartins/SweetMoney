"""
Database-agnostic JSON backup and restore utilities (Format v3.0 + v2.0 adapter).

Implements a single-pass topological ORM importer with full ID remapping so
backups exported from v1.9.x can be imported cleanly into single-family or
multi-family v2.0 servers without overwriting other families or global state.
"""

import hashlib
import hmac
import json
import logging
import re
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import connection, models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time
from django.utils.translation import gettext as _
from djmoney.models.fields import MoneyField
from moneyed import Money

from finances.context_processors import VERSION
from finances.models import (
    AmazonConnection,
    AmazonPaymentMethodMapping,
    AmazonSyncItem,
    BankBalance,
    CreditCardBillPayment,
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
from finances.utils_user import build_admin_username

logger = logging.getLogger(__name__)

# ============================================================
# Declarative Model Registry (all 28 finances models accounted for)
# ============================================================

FORMAT_VERSION = '3.0'

EXCLUDED_MODEL_LABELS = frozenset({
    'finances.systemversion',
    'finances.updatephasestate',
    'finances.skippedupdate',
    'finances.passwordresetcode',
})

# Strict Tier 0-4 topological order (24 family-scoped models)
EXPORTED_MODEL_LABELS = (
    # Tier 0
    'finances.family',
    'finances.customuser',
    # Tier 1
    'finances.familyconfiguration',
    'finances.familycurrency',
    'finances.period',
    'finances.familymember',
    'finances.investment',
    'finances.investmentavailablebalance',
    'finances.creditcardbillpayment',
    'finances.simulation',
    # Tier 2
    'finances.familymemberrolehistory',
    'finances.bankbalance',
    'finances.investmentevent',
    'finances.shoplist',
    'finances.amazonconnection',
    'finances.flowgroup',
    'finances.simulationflowgroup',
    # Tier 3
    'finances.flowgroupaccess',
    'finances.transaction',
    'finances.shoplistitem',
    'finances.amazonpaymentmethodmapping',
    'finances.simulationtransaction',
    # Tier 4
    'finances.notification',
    'finances.amazonsyncitem',
)

EXPORTED_MODEL_SET = frozenset(EXPORTED_MODEL_LABELS)
LEGACY_ALLOWED_MODELS = EXPORTED_MODEL_SET | {'finances.systemversion', 'auth.user'}

SELF_FK_FIELDS = {
    'finances.flowgroup': 'linked_card',
    'finances.simulationflowgroup': 'linked_card',
}

AMAZON_SECRET_FIELDS = (
    'encrypted_cookies',
    'encrypted_email',
    'encrypted_password',
    'encrypted_otp_secret',
)

OMITTED_M2M_FIELDS = frozenset({'groups', 'user_permissions'})
_NOTIFICATION_FLOWGROUP_URL_RE = re.compile(r'(/flow-group/)(\d+)(/edit/)')

# Extensible registry for future schema migrations: [(from_ver, to_ver, fn)]
PAYLOAD_MIGRATORS = []

VALID_RESTORE_MODES = frozenset({
    'auto',
    'FRESH_IMPORT',
    'REPLACE_OWN_FAMILY',
    'IMPORT_NEW_FAMILY',
    'REPLACE_TARGET_FAMILY',
})


# ============================================================
# Helpers
# ============================================================

def compute_backup_checksum(data_dict):
    """Return canonical SHA-256 checksum string for the backup data section."""
    canonical = json.dumps(
        data_dict,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
    ).encode('utf-8')
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def _get_existing_columns(model):
    """Return the set of actual DB column names for a model (schema-safe)."""
    table_name = model._meta.db_table
    with connection.cursor() as cursor:
        try:
            return {
                col.name
                for col in connection.introspection.get_table_description(cursor, table_name)
            }
        except Exception:
            return set()


def _serialize_field_value(obj, field):
    """Serialize a single concrete field value to a JSON-native type."""
    if field.is_relation and (field.many_to_one or field.one_to_one):
        return getattr(obj, field.attname)

    val = getattr(obj, field.name)
    if val is None:
        return None
    if isinstance(field, MoneyField):
        return str(val.amount) if hasattr(val, 'amount') else str(val)
    if hasattr(val, 'amount') and hasattr(val, 'currency'):
        return str(val.amount)
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, (datetime, date, time)):
        return val.isoformat()
    if isinstance(val, UUID):
        return str(val)
    if isinstance(val, (bool, int, float, str, list, dict)):
        return val
    return str(val)


def _serialize_queryset_v3(model, queryset, model_label):
    """Serialize a queryset into Backup Format v3.0 rows using concrete fields."""
    existing_columns = _get_existing_columns(model)
    if not existing_columns:
        logger.warning(f"[JSON_UTILS] No existing columns found for model {model_label}")
        return []

    concrete_fields = [
        f for f in model._meta.concrete_fields
        if not f.primary_key and f.column in existing_columns
    ]
    m2m_fields = [
        f for f in model._meta.many_to_many
        if f.name not in OMITTED_M2M_FIELDS
    ]

    if m2m_fields:
        queryset = queryset.prefetch_related(*(f.name for f in m2m_fields))

    rows = []
    for obj in queryset:
        fields_dict = {}
        for field in concrete_fields:
            fields_dict[field.name] = _serialize_field_value(obj, field)

        # Enforce privilege stripping on export
        if model_label == 'finances.customuser':
            fields_dict['is_superuser'] = False
            fields_dict['is_staff'] = False

        # Never export encrypted Amazon secrets
        if model_label == 'finances.amazonconnection':
            for secret_field in AMAZON_SECRET_FIELDS:
                if secret_field in fields_dict:
                    fields_dict[secret_field] = ''

        row = {'ref': obj.pk, 'fields': fields_dict}
        if m2m_fields:
            m2m_dict = {}
            for m2m_field in m2m_fields:
                m2m_dict[m2m_field.name] = list(
                    getattr(obj, m2m_field.name).values_list('pk', flat=True)
                )
            row['m2m'] = m2m_dict

        rows.append(row)
    return rows


def _toposort_self_fk(rows, fk_field_name):
    """Iteratively sort rows so self-referencing FK parents are created before children."""
    by_ref = {row['ref']: row for row in rows}
    ordered = []
    visited = set()
    visiting = set()

    for root in rows:
        root_ref = root['ref']
        if root_ref in visited:
            continue
        stack = [(root, False)]
        while stack:
            node, expanded = stack.pop()
            ref = node['ref']
            if expanded:
                visiting.discard(ref)
                if ref not in visited:
                    visited.add(ref)
                    ordered.append(node)
                continue
            if ref in visited or ref in visiting:
                continue
            visiting.add(ref)
            stack.append((node, True))
            parent_ref = (node.get('fields') or {}).get(fk_field_name)
            if parent_ref is not None and parent_ref in by_ref and parent_ref != ref:
                parent_row = by_ref[parent_ref]
                if parent_ref not in visited and parent_ref not in visiting:
                    stack.append((parent_row, False))
    return ordered


def _load_backup_payload(source):
    """Load JSON backup payload from dict, path, or Django UploadedFile."""
    if isinstance(source, dict):
        return source, None
    try:
        if isinstance(source, (str, Path)):
            with open(source, 'r', encoding='utf-8') as f:
                return json.load(f), None
        raw_bytes = source.read()
        if hasattr(source, 'seek'):
            try:
                source.seek(0)
            except Exception:
                pass
        if isinstance(raw_bytes, str):
            return json.loads(raw_bytes), None
        return json.loads(raw_bytes.decode('utf-8')), None
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, _('Invalid JSON backup file.')
    except OSError as exc:
        logger.error(f"[JSON_RESTORE] Failed to read backup source: {exc}")
        return None, _('Could not read backup file.')


def _build_family_querysets(family):
    """Return ordered querysets for all 24 family-scoped models."""
    User = get_user_model()
    members_qs = FamilyMember.objects.filter(family=family)
    user_ids = list(members_qs.values_list('user_id', flat=True))

    flowgroup_containers = list(
        FlowGroup.objects.filter(family=family, linked_card__isnull=True)
        .prefetch_related('assigned_members', 'assigned_children')
    )
    flowgroup_linked = list(
        FlowGroup.objects.filter(family=family, linked_card__isnull=False)
        .prefetch_related('assigned_members', 'assigned_children')
    )

    sim_fg_containers = list(
        SimulationFlowGroup.objects.filter(simulation__family=family, linked_card__isnull=True)
    )
    sim_fg_linked = list(
        SimulationFlowGroup.objects.filter(simulation__family=family, linked_card__isnull=False)
    )

    # Note: lists preserve container-before-linked ordering for self-FKs
    return user_ids, {
        'finances.family': Family.objects.filter(id=family.id),
        'finances.customuser': User.objects.filter(id__in=user_ids),
        'finances.familyconfiguration': FamilyConfiguration.objects.filter(family=family),
        'finances.familycurrency': FamilyCurrency.objects.filter(family=family),
        'finances.period': Period.objects.filter(family=family),
        'finances.familymember': members_qs,
        'finances.investment': Investment.objects.filter(family=family),
        'finances.investmentavailablebalance': InvestmentAvailableBalance.objects.filter(family=family),
        'finances.creditcardbillpayment': CreditCardBillPayment.objects.filter(family=family),
        'finances.simulation': Simulation.objects.filter(family=family),
        'finances.familymemberrolehistory': FamilyMemberRoleHistory.objects.filter(member__family=family),
        'finances.bankbalance': BankBalance.objects.filter(family=family),
        'finances.investmentevent': InvestmentEvent.objects.filter(investment__family=family),
        'finances.shoplist': ShopList.objects.filter(family=family),
        'finances.amazonconnection': AmazonConnection.objects.filter(family=family),
        'finances.flowgroup': flowgroup_containers + flowgroup_linked,
        'finances.simulationflowgroup': sim_fg_containers + sim_fg_linked,
        'finances.flowgroupaccess': FlowGroupAccess.objects.filter(
            Q(member__family=family) | Q(flow_group__family=family)
        ).distinct(),
        'finances.transaction': Transaction.objects.filter(flow_group__family=family),
        'finances.shoplistitem': ShopListItem.objects.filter(shop_list__family=family),
        'finances.amazonpaymentmethodmapping': AmazonPaymentMethodMapping.objects.filter(family=family),
        'finances.simulationtransaction': SimulationTransaction.objects.filter(flow_group__simulation__family=family),
        'finances.notification': Notification.objects.filter(family=family),
        'finances.amazonsyncitem': AmazonSyncItem.objects.filter(family=family),
    }


def _serialize_iterable_v3(model, iterable, model_label):
    """Support both QuerySets and pre-ordered lists (for self-FK models)."""
    if isinstance(iterable, list):
        existing_columns = _get_existing_columns(model)
        if not existing_columns:
            return []
        concrete_fields = [
            f for f in model._meta.concrete_fields
            if not f.primary_key and f.column in existing_columns
        ]
        m2m_fields = [
            f for f in model._meta.many_to_many
            if f.name not in OMITTED_M2M_FIELDS
        ]
        rows = []
        for obj in iterable:
            fields_dict = {f.name: _serialize_field_value(obj, f) for f in concrete_fields}
            row = {'ref': obj.pk, 'fields': fields_dict}
            if m2m_fields:
                row['m2m'] = {
                    mf.name: list(getattr(obj, mf.name).values_list('pk', flat=True))
                    for mf in m2m_fields
                }
            rows.append(row)
        return rows
    return _serialize_queryset_v3(model, iterable, model_label)


# ============================================================
# Export Function (Format v3.0)
# ============================================================

def create_family_json_backup(family_id):
    """Create a family-isolated Backup Format v3.0 JSON file."""
    try:
        try:
            family = Family.objects.get(id=family_id)
        except Family.DoesNotExist:
            return {
                'success': False,
                'error': _('Family with ID %(family_id)s not found') % {'family_id': family_id}
            }

        base_dir = Path(settings.BASE_DIR)
        backups_dir = base_dir / 'db' / 'backups' / f'family_{family_id}'
        backups_dir.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        safe_family_name = "".join(c for c in family.name if c.isalnum() or c in (' ', '-', '_')).strip()
        safe_family_name = safe_family_name.replace(' ', '_')
        backup_filename = f'backup_{safe_family_name}_{timestamp}.json'
        backup_path = backups_dir / backup_filename

        user_ids, querysets = _build_family_querysets(family)
        data_dict = {}
        total_rows = 0

        for label in EXPORTED_MODEL_LABELS:
            model = apps.get_model(label)
            rows = _serialize_iterable_v3(model, querysets[label], label)
            data_dict[label] = rows
            total_rows += len(rows)

        config = getattr(family, 'configuration', None)
        base_currency = config.base_currency if config else 'USD'

        backup_payload = {
            'format_version': FORMAT_VERSION,
            'app_version': SystemVersion.get_current_version() or VERSION,
            'generated_at': timezone.now().isoformat(),
            'checksum': compute_backup_checksum(data_dict),
            'family': {
                'ref': family.id,
                'name': family.name,
                'base_currency': base_currency,
                'users_count': len(user_ids),
            },
            'counts': {label: len(rows) for label, rows in data_dict.items()},
            'data': data_dict,
        }

        with open(backup_path, 'w', encoding='utf-8') as f:
            json.dump(backup_payload, f, indent=2, ensure_ascii=False)

        file_size = backup_path.stat().st_size
        logger.info(f"[JSON_BACKUP] Created v{FORMAT_VERSION} backup for '{family.name}' ({total_rows} rows): {backup_path}")

        return {
            'success': True,
            'backup_path': str(backup_path),
            'filename': backup_filename,
            'size': file_size,
            'family_name': family.name,
            'family_id': family.id,
            'users_count': len(user_ids),
            'rows_copied': total_rows,
            'format_version': FORMAT_VERSION,
        }

    except Exception as e:
        logger.error(f"[JSON_BACKUP] Backup failed: {e}", exc_info=True)
        return {
            'success': False,
            'error': str(e) if settings.DEBUG else _('Failed to create backup.'),
        }


# ============================================================
# Legacy v2.0 -> v3.0 Adapter
# ============================================================

def normalize_v2_to_v3(raw_backup):
    """Normalize a v3.0 or legacy v2.0 JSON backup into the v3.0 dict shape.

    Returns (normalized_dict, error_message).
    """
    if not isinstance(raw_backup, dict):
        return None, _('Invalid backup file format.')

    if raw_backup.get('format_version') == FORMAT_VERSION and isinstance(raw_backup.get('data'), dict):
        return raw_backup, None

    if 'version' not in raw_backup or 'objects' not in raw_backup:
        return None, _('Invalid backup file format.')

    raw_objects = raw_backup['objects']
    if not isinstance(raw_objects, list):
        return None, _('Invalid backup file format.')

    data_dict = {label: [] for label in EXPORTED_MODEL_LABELS}
    app_version = None
    username_to_ref = {}
    next_user_ref = 1

    # Validate allowlist and resolve CustomUser refs first (handles pk=null natural keys)
    for obj in raw_objects:
        if not isinstance(obj, dict):
            return None, _('Invalid backup file format.')
        model_label = str(obj.get('model', '')).lower()
        if model_label not in LEGACY_ALLOWED_MODELS:
            logger.warning(f"[JSON_RESTORE] Rejected disallowed model in legacy backup: {model_label}")
            return None, _('Backup contains unsupported or disallowed model types.')

        if model_label == 'finances.systemversion':
            fields = obj.get('fields') or {}
            if fields.get('version'):
                app_version = str(fields['version'])
            continue

        if model_label in ('finances.customuser', 'auth.user'):
            fields = dict(obj.get('fields') or {})
            raw_pk = obj.get('pk')
            if isinstance(raw_pk, int):
                user_ref = raw_pk
                next_user_ref = max(next_user_ref, raw_pk + 1)
            else:
                user_ref = next_user_ref
                next_user_ref += 1

            username = fields.get('username')
            if username:
                username_to_ref[username] = user_ref

            fields['is_superuser'] = False
            fields['is_staff'] = False
            fields.pop('groups', None)
            fields.pop('user_permissions', None)
            data_dict['finances.customuser'].append({'ref': user_ref, 'fields': fields})

    # Pass 2: normalize remaining models, resolving ["username"] FKs & splitting M2Ms
    for obj in raw_objects:
        model_label = str(obj.get('model', '')).lower()
        if model_label in ('finances.systemversion', 'finances.customuser', 'auth.user'):
            continue

        model = apps.get_model(model_label)
        m2m_names = {
            f.name for f in model._meta.many_to_many
            if f.name not in OMITTED_M2M_FIELDS
        }
        user_fk_names = {
            f.name for f in model._meta.concrete_fields
            if f.is_relation and (f.many_to_one or f.one_to_one)
            and f.related_model._meta.label_lower == 'finances.customuser'
        }

        raw_fields = dict(obj.get('fields') or {})
        clean_fields = {}
        m2m_dict = {}

        for fname, fval in raw_fields.items():
            if fname in OMITTED_M2M_FIELDS:
                continue
            if fname in m2m_names:
                m2m_dict[fname] = list(fval) if isinstance(fval, list) else []
                continue
            if fname in user_fk_names and isinstance(fval, list) and len(fval) == 1:
                clean_fields[fname] = username_to_ref.get(fval[0])
                continue
            clean_fields[fname] = fval

        row = {'ref': obj.get('pk'), 'fields': clean_fields}
        if m2m_dict:
            row['m2m'] = m2m_dict
        data_dict[model_label].append(row)

    family_meta = raw_backup.get('family') or {}
    if not family_meta.get('name') and data_dict['finances.family']:
        family_meta = {
            'ref': data_dict['finances.family'][0]['ref'],
            'name': data_dict['finances.family'][0]['fields'].get('name', 'Unknown'),
        }

    return {
        'format_version': '2.0-normalized',
        'app_version': app_version,
        'family': family_meta,
        'counts': {label: len(rows) for label, rows in data_dict.items()},
        'data': data_dict,
    }, None


# ============================================================
# Pre-Flight Validator
# ============================================================

def _apply_payload_migrators(normalized):
    """Apply registered payload migrators for schema evolution (v1.9.x -> v2.0)."""
    for _from_ver, _to_ver, migrator_fn in PAYLOAD_MIGRATORS:
        normalized = migrator_fn(normalized)
    return normalized


def validate_family_backup(
    raw_backup,
    mode='auto',
    target_family_id=None,
    email_overrides=None,
    allow_name_mismatch=False,
):
    """Validate backup structure, integrity, mode, and email collisions."""
    errors = []
    warnings = []
    email_conflicts = []
    missing_email_users = []
    users_preview = []
    email_overrides = {str(k): str(v).strip() for k, v in (email_overrides or {}).items()}

    if mode not in VALID_RESTORE_MODES:
        return {
            'valid': False,
            'errors': [_('Invalid restore mode.')],
            'warnings': [],
            'email_conflicts': [],
            'missing_email_users': [],
            'users_preview': [],
            'counts': {},
        }

    normalized, norm_error = normalize_v2_to_v3(raw_backup)
    if norm_error:
        return {
            'valid': False,
            'errors': [norm_error],
            'warnings': [],
            'email_conflicts': [],
            'missing_email_users': [],
            'users_preview': [],
            'counts': {},
        }

    normalized = _apply_payload_migrators(normalized)
    data = normalized.get('data') or {}

    # Checksum check for v3.0 backups
    if normalized.get('format_version') == FORMAT_VERSION:
        expected_checksum = normalized.get('checksum')
        if expected_checksum:
            actual_checksum = compute_backup_checksum(data)
            if not hmac.compare_digest(str(expected_checksum), actual_checksum):
                return {
                    'valid': False,
                    'errors': [_('Backup integrity check failed (checksum mismatch).')],
                    'warnings': [],
                    'email_conflicts': [],
                    'missing_email_users': [],
                    'users_preview': [],
                    'counts': {},
                }

    # Strict allowlist check on all data keys
    for model_label in data.keys():
        if model_label not in EXPORTED_MODEL_SET:
            logger.warning(f"[JSON_RESTORE] Rejected disallowed model key: {model_label}")
            return {
                'valid': False,
                'errors': [_('Backup contains unsupported or disallowed model types.')],
                'warnings': [],
                'email_conflicts': [],
                'missing_email_users': [],
                'users_preview': [],
                'counts': {},
            }

    family_rows = data.get('finances.family') or []
    if len(family_rows) != 1:
        return {
            'valid': False,
            'errors': [_('Backup must contain exactly one family record.')],
            'warnings': [],
            'email_conflicts': [],
            'missing_email_users': [],
            'users_preview': [],
            'counts': {},
        }

    backup_family_name = (family_rows[0].get('fields') or {}).get('name', 'Unknown')
    User = get_user_model()
    existing_families_count = Family.objects.count()
    existing_users_count = User.objects.count()

    effective_mode = mode
    resolved_target_id = target_family_id

    if mode == 'auto':
        if existing_families_count == 0 and existing_users_count == 0:
            effective_mode = 'FRESH_IMPORT'
            resolved_target_id = None
        elif resolved_target_id is not None:
            effective_mode = 'REPLACE_OWN_FAMILY'
        elif existing_families_count == 1:
            only_family = Family.objects.first()
            if only_family.name.strip().lower() != backup_family_name.strip().lower() and not allow_name_mismatch:
                errors.append(_('Cannot restore backup: database already contains data for a different family.'))
            effective_mode = 'REPLACE_OWN_FAMILY'
            resolved_target_id = only_family.id
        else:
            matching = list(Family.objects.filter(name__iexact=backup_family_name.strip()))
            if len(matching) == 1:
                effective_mode = 'REPLACE_OWN_FAMILY'
                resolved_target_id = matching[0].id
            else:
                errors.append(_('Multiple families exist. Specify target family or import mode explicitly.'))

    if effective_mode in ('REPLACE_OWN_FAMILY', 'REPLACE_TARGET_FAMILY'):
        if not resolved_target_id or not Family.objects.filter(id=resolved_target_id).exists():
            errors.append(_('Target family for replacement not found.'))
        elif not allow_name_mismatch and mode == 'REPLACE_OWN_FAMILY':
            target_fam = Family.objects.filter(id=resolved_target_id).first()
            if target_fam and target_fam.name.strip().lower() != backup_family_name.strip().lower():
                warnings.append(_('Backup family name differs from the current family and will replace it.'))

    # Determine user role mapping inside backup
    user_roles = {}
    for mem_row in (data.get('finances.familymember') or []):
        mf = mem_row.get('fields') or {}
        if mf.get('user') is not None:
            user_roles[mf['user']] = mf.get('role', 'PARENT')

    # Users excluded from collision check (exclusive users of the family being replaced)
    excluded_user_ids = set()
    if effective_mode in ('REPLACE_OWN_FAMILY', 'REPLACE_TARGET_FAMILY') and resolved_target_id:
        target_user_ids = set(
            FamilyMember.objects.filter(family_id=resolved_target_id).values_list('user_id', flat=True)
        )
        other_user_ids = set(
            FamilyMember.objects.exclude(family_id=resolved_target_id).values_list('user_id', flat=True)
        )
        excluded_user_ids = target_user_ids - other_user_ids

    # Existing non-admin emails in DB (including orphaned users with no FamilyMember)
    admin_db_user_ids = set(
        FamilyMember.objects.filter(role='ADMIN').values_list('user_id', flat=True)
    )
    existing_email_map = {}
    for u in User.objects.exclude(id__in=excluded_user_ids | admin_db_user_ids):
        if u.email:
            existing_email_map[u.email.strip().lower()] = u

    seen_backup_emails = {}
    for u_row in (data.get('finances.customuser') or []):
        u_ref = u_row['ref']
        uf = u_row.get('fields') or {}
        role = user_roles.get(u_ref, 'PARENT')
        username = uf.get('username', '')
        email = (email_overrides.get(str(u_ref)) if str(u_ref) in email_overrides else uf.get('email') or '').strip()

        users_preview.append({
            'ref': u_ref,
            'username': username,
            'role': role,
            'email': email,
        })

        if role == 'ADMIN':
            continue

        if not email:
            missing_email_users.append({'user_ref': u_ref, 'username': username, 'role': role})
            warnings.append(_('User %(username)s has no email address.') % {'username': username})
            continue

        try:
            validate_email(email)
        except ValidationError:
            errors.append(_('Invalid email override for %(username)s.') % {'username': username})
            continue

        email_lc = email.lower()
        if email_lc in seen_backup_emails:
            email_conflicts.append({
                'user_ref': u_ref,
                'username': username,
                'email': email,
                'reason': 'duplicate_in_backup',
            })
        elif email_lc in existing_email_map:
            email_conflicts.append({
                'user_ref': u_ref,
                'username': username,
                'email': email,
                'reason': 'exists_in_database',
            })
        seen_backup_emails[email_lc] = u_ref

    if email_conflicts:
        errors.append(_('Email conflicts detected. Provide email overrides for conflicting accounts.'))

    counts = {label: len(data.get(label) or []) for label in EXPORTED_MODEL_LABELS if data.get(label)}

    return {
        'valid': len(errors) == 0,
        'mode': effective_mode,
        'target_family_id': resolved_target_id,
        'backup_family_name': backup_family_name,
        'app_version': normalized.get('app_version'),
        'format_version': normalized.get('format_version'),
        'errors': errors,
        'warnings': warnings,
        'email_conflicts': email_conflicts,
        'missing_email_users': missing_email_users,
        'users_preview': users_preview,
        'counts': counts,
        'normalized': normalized,
    }


# ============================================================
# Single-Pass Topological ORM Importer
# ============================================================

def _parse_field_value(field, raw_val, raw_fields, default_currency='USD'):
    """Convert a serialized JSON value into the Python value expected by Django ORM."""
    if raw_val is None:
        return None

    if isinstance(field, MoneyField):
        currency = raw_fields.get(f'{field.name}_currency') or str(field.default_currency) or default_currency
        try:
            amount = Decimal(str(raw_val))
        except (InvalidOperation, TypeError, ValueError):
            amount = Decimal('0.00')
        return Money(amount, currency)

    if isinstance(field, models.DateTimeField):
        if isinstance(raw_val, datetime):
            return raw_val
        parsed = parse_datetime(str(raw_val))
        if parsed is not None:
            return parsed
        return field.to_python(raw_val)

    if isinstance(field, models.DateField):
        if isinstance(raw_val, date):
            return raw_val
        parsed = parse_date(str(raw_val))
        if parsed is not None:
            return parsed
        return field.to_python(raw_val)

    if isinstance(field, models.TimeField):
        if isinstance(raw_val, time):
            return raw_val
        parsed = parse_time(str(raw_val))
        if parsed is not None:
            return parsed
        return field.to_python(raw_val)

    if isinstance(field, models.DecimalField):
        return Decimal(str(raw_val))

    return field.to_python(raw_val)


ALLOWED_AMAZON_DOMAINS = frozenset({'amazon.ca', 'amazon.com', 'amazon.com.br'})


def _sanitize_notification_target_url(target_url):
    """Allow only single-slash same-origin relative URLs without control chars or whitespace."""
    if not target_url or not isinstance(target_url, str):
        return ''
    if not target_url.startswith('/') or target_url.startswith('//'):
        return ''
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in target_url):
        return ''
    return target_url


def _rewrite_notification_target_url(target_url, flowgroup_id_map):
    safe_url = _sanitize_notification_target_url(target_url)
    if not safe_url or not flowgroup_id_map:
        return safe_url

    def _replace(match):
        old_id_str = match.group(2)
        try:
            new_id = flowgroup_id_map.get(int(old_id_str))
        except ValueError:
            return match.group(0)
        if new_id is None:
            return match.group(0)
        return f"{match.group(1)}{new_id}{match.group(3)}"

    return _NOTIFICATION_FLOWGROUP_URL_RE.sub(_replace, safe_url)


def import_family_backup(
    source,
    mode='auto',
    target_family_id=None,
    email_overrides=None,
    target_family_name=None,
    dry_run=False,
    allow_name_mismatch=False,
):
    """Import a v3.0 (or legacy v2.0) family JSON backup using ID remapping."""
    raw_backup, load_error = _load_backup_payload(source)
    if load_error:
        return {'success': False, 'error': load_error}

    email_overrides = {str(k): str(v).strip() for k, v in (email_overrides or {}).items()}
    report = validate_family_backup(
        raw_backup,
        mode=mode,
        target_family_id=target_family_id,
        email_overrides=email_overrides,
        allow_name_mismatch=allow_name_mismatch,
    )

    if dry_run or not report['valid']:
        response = {
            'success': report['valid'],
            'dry_run': bool(dry_run),
            'mode': report.get('mode'),
            'family': {'name': report.get('backup_family_name')},
            'users': report.get('users_preview', []),
            'counts': report.get('counts', {}),
            'warnings': report.get('warnings', []),
            'email_conflicts': report.get('email_conflicts', []),
            'missing_email_users': report.get('missing_email_users', []),
        }
        if not report['valid']:
            response['error'] = report['errors'][0] if report['errors'] else _('Backup validation failed.')
            response['errors'] = report['errors']
        return response

    normalized = report['normalized']
    data = normalized['data']
    effective_mode = report['mode']
    resolved_target_id = report['target_family_id']
    backup_app_version = report.get('app_version')

    user_roles = {}
    for mem_row in (data.get('finances.familymember') or []):
        mf = mem_row.get('fields') or {}
        if mf.get('user') is not None:
            user_roles[mf['user']] = mf.get('role', 'PARENT')

    User = get_user_model()
    id_map = {label: {} for label in EXPORTED_MODEL_LABELS}
    imported_counts = {}
    new_family_name = (target_family_name or report['backup_family_name'] or 'Family').strip()
    default_currency = (normalized.get('family') or {}).get('base_currency') or 'USD'

    try:
        with transaction.atomic():
            # 1. Replace cleanup (only target family + its exclusive CustomUsers)
            if effective_mode in ('REPLACE_OWN_FAMILY', 'REPLACE_TARGET_FAMILY'):
                target_family = Family.objects.get(id=resolved_target_id)
                candidate_user_ids = set(
                    FamilyMember.objects.filter(family=target_family).values_list('user_id', flat=True)
                )
                other_user_ids = set(
                    FamilyMember.objects.exclude(family=target_family).values_list('user_id', flat=True)
                )
                exclusive_user_ids = candidate_user_ids - other_user_ids
                target_family.delete()
                if exclusive_user_ids:
                    User.objects.filter(id__in=exclusive_user_ids, is_superuser=False).delete()

            # 2. Single-pass topological creation with fresh DB-assigned PKs
            for label in EXPORTED_MODEL_LABELS:
                rows = data.get(label) or []
                if not rows:
                    continue

                if label in SELF_FK_FIELDS:
                    rows = _toposort_self_fk(rows, SELF_FK_FIELDS[label])

                model = apps.get_model(label)
                field_by_name = {
                    f.name: f for f in model._meta.concrete_fields if not f.primary_key
                }
                field_by_attname = {
                    f.attname: f for f in model._meta.concrete_fields if not f.primary_key
                }
                money_currency_fields = {
                    f'{f.name}_currency'
                    for f in model._meta.concrete_fields
                    if isinstance(f, MoneyField)
                }
                auto_ts_fields = {
                    f.name for f in model._meta.concrete_fields
                    if getattr(f, 'auto_now', False) or getattr(f, 'auto_now_add', False)
                }
                m2m_by_name = {
                    f.name: f for f in model._meta.many_to_many
                    if f.name not in OMITTED_M2M_FIELDS
                }

                count = 0
                for row in rows:
                    old_ref = row.get('ref')
                    raw_fields = row.get('fields') or {}
                    raw_m2m = row.get('m2m') or {}

                    create_kwargs = {}
                    preserved_ts = {}

                    for fname, raw_val in raw_fields.items():
                        # Handled together with its parent MoneyField
                        if fname in money_currency_fields:
                            continue

                        field = field_by_name.get(fname) or field_by_attname.get(fname)
                        if field is None:
                            # Unknown/removed field — skip gracefully for schema evolution
                            continue

                        if label == 'finances.notification' and field.name == 'unsubscribe_token':
                            # Always regenerate globally unique unsubscribe tokens
                            continue

                        if field.is_relation and (field.many_to_one or field.one_to_one):
                            target_label = field.related_model._meta.label_lower
                            if raw_val is None:
                                create_kwargs[field.attname] = None
                            else:
                                mapped_pk = id_map.get(target_label, {}).get(raw_val)
                                if mapped_pk is None and not field.null:
                                    raise ValueError(
                                        f"Missing FK mapping for {label}.{field.name}: {raw_val}"
                                    )
                                create_kwargs[field.attname] = mapped_pk
                            continue

                        parsed_val = _parse_field_value(field, raw_val, raw_fields, default_currency=default_currency)
                        if field.name in auto_ts_fields and parsed_val is not None:
                            preserved_ts[field.name] = parsed_val
                        create_kwargs[field.name] = parsed_val

                    # Model-specific hardening & soft-FK remapping
                    if label == 'finances.family':
                        create_kwargs['name'] = new_family_name
                    elif label == 'finances.customuser':
                        create_kwargs['is_superuser'] = False
                        create_kwargs['is_staff'] = False
                        if user_roles.get(old_ref) == 'ADMIN':
                            create_kwargs['email'] = ''
                            desired = (create_kwargs.get('username') or '').strip()
                            if (
                                not desired
                                or desired.lower() == 'admin'
                                or User.objects.filter(username=desired).exists()
                            ):
                                create_kwargs['username'] = build_admin_username(new_family_name)
                        elif str(old_ref) in email_overrides:
                            create_kwargs['email'] = email_overrides[str(old_ref)]
                    elif label == 'finances.amazonconnection':
                        create_kwargs['auto_sync_enabled'] = False
                        if create_kwargs.get('amazon_domain') not in ALLOWED_AMAZON_DOMAINS:
                            create_kwargs['amazon_domain'] = 'amazon.ca'
                            create_kwargs['is_active'] = False
                        for secret_field in AMAZON_SECRET_FIELDS:
                            if secret_field in field_by_name:
                                create_kwargs[secret_field] = ''
                    elif label == 'finances.simulationtransaction':
                        old_inv_id = create_kwargs.get('source_investment_id')
                        if old_inv_id is not None:
                            create_kwargs['source_investment_id'] = id_map['finances.investment'].get(old_inv_id)
                    elif label == 'finances.notification':
                        if create_kwargs.get('target_url'):
                            create_kwargs['target_url'] = _rewrite_notification_target_url(
                                create_kwargs['target_url'],
                                id_map['finances.flowgroup'],
                            )

                    obj = model(**create_kwargs)
                    obj.save()

                    if preserved_ts:
                        model.objects.filter(pk=obj.pk).update(**preserved_ts)

                    if old_ref is not None:
                        id_map[label][old_ref] = obj.pk

                    for m2m_name, old_ids in raw_m2m.items():
                        m2m_field = m2m_by_name.get(m2m_name)
                        if m2m_field is None or not isinstance(old_ids, list):
                            continue
                        target_label = m2m_field.related_model._meta.label_lower
                        target_map = id_map.get(target_label, {})
                        new_ids = [target_map[oid] for oid in old_ids if oid in target_map]
                        if new_ids:
                            getattr(obj, m2m_name).set(new_ids)

                    count += 1

                imported_counts[label] = count

            # 3. Family-scoped idempotent normalizers
            new_family_id = next(iter(id_map['finances.family'].values()))
            new_family = Family.objects.get(id=new_family_id)
            fam_cfg = FamilyConfiguration.objects.filter(family=new_family).first()
            if fam_cfg and fam_cfg.base_currency:
                FlowGroup.objects.filter(family=new_family).filter(
                    Q(currency__isnull=True) | Q(currency='')
                ).update(currency=fam_cfg.base_currency)

            # 4. Global SystemVersion / UpdatePhaseState: ONLY on fresh or single-family restore
            is_single_family_server = Family.objects.count() == 1
            if effective_mode == 'FRESH_IMPORT' or (
                effective_mode == 'REPLACE_OWN_FAMILY' and is_single_family_server
            ):
                safe_app_version = VERSION
                if backup_app_version:
                    try:
                        from finances.version_utils import Version
                        Version(str(backup_app_version))
                        safe_app_version = str(backup_app_version)
                    except (ValueError, TypeError):
                        logger.warning("[JSON_BACKUP] Ignoring invalid app_version %r; using %s", backup_app_version, VERSION)
                if safe_app_version != VERSION:
                    UpdatePhaseState.objects.all().delete()
                    SystemVersion.objects.all().delete()
                    SystemVersion.set_version(safe_app_version)
                elif effective_mode == 'FRESH_IMPORT':
                    UpdatePhaseState.objects.all().delete()
                    SystemVersion.set_version(safe_app_version)

        # Post-commit cache invalidation scoped to restored family
        try:
            from finances.recurring_utils import invalidate_recurring_cache
            invalidate_recurring_cache(new_family.id)
        except Exception:
            pass
        try:
            from finances.utils.metrics_cache import bump_family_version
            bump_family_version(new_family.id)
        except Exception:
            pass

        users_list = [
            {
                'username': m.user.username,
                'role': m.role,
                'email': m.user.email or '',
            }
            for m in FamilyMember.objects.filter(family=new_family).select_related('user').order_by('user__username')
        ]

        return {
            'success': True,
            'mode': effective_mode,
            'family': {'name': new_family.name, 'id': new_family.id},
            'users': users_list,
            'counts': imported_counts,
            'warnings': report['warnings'],
            'message': _('Restore successful'),
        }

    except Exception as e:
        logger.error(f"[JSON_RESTORE] Import failed (rolled back): {e}", exc_info=True)
        return {
            'success': False,
            'error': str(e) if settings.DEBUG else _('Failed to restore backup.'),
        }


def restore_json_backup(uploaded_file, **kwargs):
    """Backwards-compatible entry point delegating to import_family_backup."""
    return import_family_backup(uploaded_file, **kwargs)
