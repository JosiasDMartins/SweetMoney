"""AJAX views for Experimental Amazon Integration & Per-Card Queue (v1.9.0)."""

from decimal import Decimal, InvalidOperation
import json
import logging

from django.conf import settings
from django.db import transaction as db_transaction
from django.http import HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404
from django.contrib.auth.decorators import login_required
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from finances.integrations.amazon.auth import (
    authenticate_with_credentials,
    import_cookies_for_connection,
    submit_otp_challenge,
    test_connection,
)
from finances.integrations.amazon.matcher import (
    _sync_paid_bill_amount,
    build_concise_description,
    create_imported_transaction,
    disable_installment_replication_for_order,
    find_matching_card,
)
from finances.integrations.amazon.sync import (
    process_normalized_transactions,
    rematch_unmatched_items,
    sync_amazon_connection,
)
from finances.models import (
    AmazonConnection,
    AmazonPaymentMethodMapping,
    AmazonSyncItem,
    FamilyConfiguration,
    FamilyMember,
    FlowGroup,
    Transaction,
)
from finances.utils.credit_card_utils import get_card_identity_copies
from finances.websocket_utils import WebSocketBroadcaster
from .views_utils import get_family_context

logger = logging.getLogger(__name__)

DOMAIN_CURRENCY_MAP = {
    'amazon.ca': 'CAD',
    'amazon.com': 'USD',
    'amazon.com.br': 'BRL',
}


def _require_adult_ajax(request, allow_demo=False):
    if request.headers.get('x-requested-with') != 'XMLHttpRequest':
        return None, None, HttpResponseBadRequest(_("Not an AJAX request."))
    if not allow_demo and getattr(settings, 'DEMO_MODE', False):
        return None, None, JsonResponse({'error': _('Amazon integration is disabled in demo mode.')}, status=403)
    family, member, _members = get_family_context(request.user, request=request)
    if not family:
        return None, None, HttpResponseForbidden(_("User is not associated with a family."))
    if member.role not in ('ADMIN', 'PARENT'):
        return None, None, HttpResponseForbidden(_("Only Parents and Admins can manage Amazon integration."))
    return family, member, None


def _serialize_connection(conn):
    return {
        'id': conn.id,
        'label': conn.label,
        'amazon_domain': conn.amazon_domain,
        'currency': conn.currency,
        'member_id': conn.member_id,
        'member_name': conn.member.user.username if conn.member else '',
        'has_cookies': bool(conn.encrypted_cookies),
        'has_credentials': bool(conn.encrypted_email and conn.encrypted_password),
        'has_totp': bool(conn.encrypted_otp_secret),
        'is_active': conn.is_active,
        'auto_sync_enabled': conn.auto_sync_enabled,
        'lookback_days': conn.lookback_days,
        'last_synced_at': conn.last_synced_at.isoformat() if conn.last_synced_at else '',
        'last_sync_status': conn.last_sync_status,
        'last_sync_status_label': conn.get_last_sync_status_display(),
        'last_error_message': conn.last_error_message,
    }


def _serialize_sync_item(item):
    return {
        'id': item.id,
        'connection_id': item.connection_id,
        'order_number': item.order_number,
        'transaction_date': item.transaction_date.isoformat(),
        'amount': str(item.amount),
        'currency': item.currency,
        'is_refund': item.is_refund,
        'installments_total': item.installments_total,
        'installment_amount': str(item.installment_amount) if item.installment_amount is not None else '',
        'raw_payment_method': item.raw_payment_method,
        'parsed_brand': item.parsed_brand,
        'parsed_last4': item.parsed_last4,
        'items_summary': item.items_summary,
        'target_card_name': item.target_card_name,
        'target_card_currency': item.target_card_currency,
        'status': item.status,
        'status_label': item.get_status_display(),
        'conflict_reason': item.conflict_reason,
    }


@login_required
@require_POST
def toggle_experimental_amazon_ajax(request):
    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    try:
        data = json.loads(request.body or '{}')
        config, _created = FamilyConfiguration.objects.get_or_create(family=family)
        enabled = bool(data.get('enabled', not config.experimental_amazon_enabled))
        config.experimental_amazon_enabled = enabled
        config.save(update_fields=['experimental_amazon_enabled'])
        return JsonResponse({'status': 'success', 'enabled': config.experimental_amazon_enabled})
    except Exception as exc:
        return JsonResponse({'error': str(exc) if settings.DEBUG else _('An unexpected server error occurred.')}, status=500)


@login_required
def list_amazon_connections_ajax(request):
    family, _member, err = _require_adult_ajax(request, allow_demo=True)
    if err:
        return err
    config = getattr(family, 'configuration', None)
    conns = AmazonConnection.objects.filter(family=family).select_related('member__user')
    unmatched = (
        AmazonSyncItem.objects.filter(family=family, status='UNMATCHED_PAYMENT')
        .order_by('-transaction_date', '-id')[:50]
    )
    mappings = AmazonPaymentMethodMapping.objects.filter(family=family).select_related('connection')
    return JsonResponse({
        'status': 'success',
        'experimental_enabled': bool(config and config.experimental_amazon_enabled),
        'connections': [_serialize_connection(c) for c in conns],
        'unmatched_items': [_serialize_sync_item(i) for i in unmatched],
        'mappings': [
            {
                'id': m.id,
                'connection_id': m.connection_id,
                'connection_label': m.connection.label,
                'raw_label': m.raw_label,
                'target_type': m.target_type,
                'card_name': m.card_name,
                'card_currency': m.card_currency,
            }
            for m in mappings
        ],
    })


@login_required
@require_POST
def save_amazon_connection_ajax(request):
    family, member, err = _require_adult_ajax(request)
    if err:
        return err
    try:
        data = json.loads(request.body or '{}')
        conn_id = data.get('id')
        label = (data.get('label') or '').strip()
        amazon_domain = (data.get('amazon_domain') or 'amazon.ca').strip()
        if not label:
            return JsonResponse({'error': _('Connection label is required.')}, status=400)
        if amazon_domain not in DOMAIN_CURRENCY_MAP:
            return JsonResponse({'error': _('Unsupported Amazon domain.')}, status=400)

        currency = DOMAIN_CURRENCY_MAP[amazon_domain]
        lookback_days = max(1, min(365, int(data.get('lookback_days') or 30)))
        auto_sync = bool(data.get('auto_sync_enabled', False))
        is_active = bool(data.get('is_active', True))
        target_member_id = data.get('member_id') or member.id
        target_member = get_object_or_404(FamilyMember, id=target_member_id, family=family)

        if conn_id:
            conn = get_object_or_404(AmazonConnection, id=conn_id, family=family)
            conn.label = label
            conn.amazon_domain = amazon_domain
            conn.currency = currency
            conn.member = target_member
            conn.lookback_days = lookback_days
            conn.auto_sync_enabled = auto_sync
            conn.is_active = is_active
            conn.save()
        else:
            conn = AmazonConnection.objects.create(
                family=family,
                member=target_member,
                label=label,
                amazon_domain=amazon_domain,
                currency=currency,
                lookback_days=lookback_days,
                auto_sync_enabled=auto_sync,
                is_active=is_active,
            )
        return JsonResponse({'status': 'success', 'connection': _serialize_connection(conn)})
    except ValueError:
        return JsonResponse({'error': _('Invalid numeric value.')}, status=400)
    except Exception as exc:
        return JsonResponse({'error': str(exc) if settings.DEBUG else _('An unexpected server error occurred.')}, status=500)


@login_required
@require_POST
def delete_amazon_connection_ajax(request, connection_id):
    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    conn = get_object_or_404(AmazonConnection, id=connection_id, family=family)
    conn.delete()
    return JsonResponse({'status': 'success'})


@login_required
@require_POST
def amazon_import_cookies_ajax(request, connection_id):
    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    conn = get_object_or_404(AmazonConnection, id=connection_id, family=family)
    try:
        data = json.loads(request.body or '{}')
        cookies_raw = data.get('cookies_json', '')
        count = import_cookies_for_connection(conn, cookies_raw)
        return JsonResponse({
            'status': 'success',
            'cookies_count': count,
            'connection': _serialize_connection(conn),
        })
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except Exception as exc:
        return JsonResponse({'error': str(exc) if settings.DEBUG else _('An unexpected server error occurred.')}, status=500)


@login_required
@require_POST
def amazon_login_credentials_ajax(request, connection_id):
    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    conn = get_object_or_404(AmazonConnection, id=connection_id, family=family)
    try:
        data = json.loads(request.body or '{}')
        result = authenticate_with_credentials(
            conn,
            email=data.get('email', ''),
            password=data.get('password', ''),
            otp_secret=data.get('otp_secret', ''),
            save_credentials=bool(data.get('save_credentials', False)),
        )
        http_status = 200 if result.get('status') in ('OK', 'OTP_REQUIRED', 'CAPTCHA_REQUIRED') else 400
        result['connection'] = _serialize_connection(conn)
        return JsonResponse(result, status=http_status)
    except Exception as exc:
        logger.exception("[AMAZON VIEW] Login endpoint error for connection %s", connection_id)
        return JsonResponse({'error': str(exc) if settings.DEBUG else _('An unexpected server error occurred.')}, status=500)


@login_required
@require_POST
def amazon_submit_otp_ajax(request, connection_id):
    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    conn = get_object_or_404(AmazonConnection, id=connection_id, family=family)
    try:
        data = json.loads(request.body or '{}')
        result = submit_otp_challenge(
            conn,
            challenge_token=data.get('challenge_token', ''),
            otp_code=data.get('otp_code', ''),
        )
        http_status = 200 if result.get('status') == 'OK' else 400
        result['connection'] = _serialize_connection(conn)
        return JsonResponse(result, status=http_status)
    except Exception as exc:
        logger.exception("[AMAZON VIEW] OTP endpoint error for connection %s", connection_id)
        return JsonResponse({'error': str(exc) if settings.DEBUG else _('An unexpected server error occurred.')}, status=500)


@login_required
@require_POST
def amazon_test_connection_ajax(request, connection_id):
    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    conn = get_object_or_404(AmazonConnection, id=connection_id, family=family)
    result = test_connection(conn)
    result['connection'] = _serialize_connection(conn)
    return JsonResponse(result)


@login_required
@require_POST
def amazon_sync_now_ajax(request, connection_id):
    import sys
    from django.conf import settings
    from django.core.cache import cache

    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    conn = get_object_or_404(AmazonConnection, id=connection_id, family=family)

    # Offload slow HTTP/Playwright Amazon scraping to Celery when Redis broker is active
    use_async = (
        getattr(settings, 'REDIS_AVAILABLE', False)
        and not getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False)
        and 'test' not in sys.argv
    )
    if use_async:
        from finances.tasks import sync_amazon_connection_task
        task = sync_amazon_connection_task.delay(conn.id, request.user.id)
        cache.set(f'amazon_sync_task_owner:{task.id}', (family.id, conn.id), timeout=600)
        return JsonResponse({
            'status': 'QUEUED',
            'task_id': task.id,
            'connection': _serialize_connection(conn),
        }, status=202)

    result = sync_amazon_connection(conn, actor_user=request.user)
    result['connection'] = _serialize_connection(conn)
    return JsonResponse(result)


@login_required
def amazon_sync_status_ajax(request, task_id):
    from celery.result import AsyncResult
    from django.core.cache import cache

    family, _member, err = _require_adult_ajax(request, allow_demo=True)
    if err:
        return err

    owner = cache.get(f'amazon_sync_task_owner:{task_id}')
    if not owner or owner[0] != family.id:
        return JsonResponse({'error': _('Sync task not found.')}, status=404)

    conn_id = owner[1]
    res = AsyncResult(task_id)
    if not res.ready():
        return JsonResponse({'status': 'PENDING', 'task_id': task_id})

    conn = AmazonConnection.objects.filter(id=conn_id, family=family).first()
    if res.failed():
        return JsonResponse({
            'status': 'ERROR',
            'error': str(res.result),
            'connection': _serialize_connection(conn) if conn else None,
        }, status=500)

    payload = res.result if isinstance(res.result, dict) else {'status': 'OK'}
    if conn:
        payload['connection'] = _serialize_connection(conn)
    return JsonResponse(payload)


@login_required
@require_POST
@db_transaction.atomic
def amazon_map_payment_ajax(request):
    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    try:
        data = json.loads(request.body or '{}')
        conn = get_object_or_404(AmazonConnection, id=data.get('connection_id'), family=family)
        raw_label = (data.get('raw_label') or '').strip()
        target_type = (data.get('target_type') or '').strip()
        if not raw_label or target_type not in ('CREDIT_CARD', 'DEBIT', 'IGNORE'):
            return JsonResponse({'error': _('Invalid mapping parameters.')}, status=400)

        card_name = ''
        card_currency = conn.currency
        card_brand = (data.get('card_brand') or '').strip().upper()
        card_last4 = (data.get('card_last4') or '').strip()

        if target_type == 'CREDIT_CARD':
            card = get_object_or_404(
                FlowGroup,
                id=data.get('card_id'),
                family=family,
                is_credit_card=True,
                linked_card__isnull=True,
            )
            card_name = card.name
            card_currency = card.currency
            if data.get('update_card_identifier') and card_last4 and len(card_last4) == 4 and card_last4.isdigit():
                copies = get_card_identity_copies(card)
                update_kwargs = {'card_last4': card_last4}
                if card_brand:
                    update_kwargs['card_brand'] = card_brand
                copies.update(**update_kwargs)

        mapping, _created = AmazonPaymentMethodMapping.objects.update_or_create(
            connection=conn,
            raw_label=raw_label,
            defaults={
                'family': family,
                'card_brand': card_brand,
                'card_last4': card_last4,
                'target_type': target_type,
                'card_name': card_name,
                'card_currency': card_currency,
            },
        )

        # Re-process UNMATCHED_PAYMENT items sharing this exact label
        pending_items = list(
            AmazonSyncItem.objects.filter(
                connection=conn,
                raw_payment_method=raw_label,
                status='UNMATCHED_PAYMENT',
            )
        )
        reprocess_payload = []
        for p in pending_items:
            reprocess_payload.append({
                'order_number': p.order_number,
                'transaction_date': p.transaction_date,
                'amount': p.amount,
                'currency': p.currency,
                'is_refund': p.is_refund,
                'raw_payment_method': p.raw_payment_method,
                'parsed_brand': p.parsed_brand,
                'parsed_last4': p.parsed_last4,
                'hint_type': 'CREDIT' if target_type == 'CREDIT_CARD' else ('DEBIT' if target_type == 'DEBIT' else 'UNKNOWN'),
                'items_summary': p.items_summary,
                'installments_total': p.installments_total,
                'installment_amount': p.installment_amount,
            })
            p.delete()

        summary = process_normalized_transactions(conn, reprocess_payload, actor_user=request.user) if reprocess_payload else {}
        return JsonResponse({
            'status': 'success',
            'mapping_id': mapping.id,
            'reprocessed_summary': summary,
        })
    except Exception as exc:
        return JsonResponse({'error': str(exc) if settings.DEBUG else _('An unexpected server error occurred.')}, status=500)


@login_required
@require_POST
@db_transaction.atomic
def amazon_resolve_queue_item_ajax(request, item_id):
    family, member, err = _require_adult_ajax(request)
    if err:
        return err
    item = get_object_or_404(
        AmazonSyncItem.objects.select_for_update().select_related(
            'connection', 'matched_flow_group', 'possible_duplicate_transaction'
        ),
        id=item_id,
        family=family,
    )
    if item.status in ('IMPORTED', 'IGNORED'):
        return JsonResponse({'error': _('This item has already been resolved.')}, status=409)
    try:
        data = json.loads(request.body or '{}')
        action = (data.get('action') or '').strip()

        if action == 'ignore':
            item.status = 'IGNORED'
            item.conflict_reason = _('Ignored by user.')
            item.save(update_fields=['status', 'conflict_reason', 'updated_at'])
            return JsonResponse({'status': 'success', 'item_status': item.status})

        if action == 'link_duplicate':
            dup_tx = item.possible_duplicate_transaction
            if not dup_tx:
                return JsonResponse({'error': _('No matching manual transaction found to link.')}, status=400)
            item.linked_transaction = dup_tx
            item.matched_flow_group = dup_tx.flow_group
            item.status = 'IMPORTED'
            item.conflict_reason = _('Linked to existing manual transaction.')
            item.save(update_fields=['linked_transaction', 'matched_flow_group', 'status', 'conflict_reason', 'updated_at'])
            return JsonResponse({'status': 'success', 'item_status': item.status})

        if action == 'approve_import':
            target_group = item.matched_flow_group
            if target_group is None and item.target_card_name:
                target_group = find_matching_card(
                    family, item.target_card_currency or item.currency, card_name=item.target_card_name
                )
            if target_group is None:
                return JsonResponse({'error': _('No target card or FlowGroup found for this item.')}, status=400)

            installments_total = item.installments_total
            installment_amount = item.installment_amount
            if 'installments_total' in data and data.get('installments_total') not in (None, ''):
                installments_total = max(0, min(120, int(data['installments_total'])))
                if installments_total > 1:
                    installment_amount = (Decimal(item.amount) / Decimal(installments_total)).quantize(Decimal('0.01'))
                else:
                    installment_amount = None

            desc = build_concise_description(item.order_number, item.items_summary)
            tx = create_imported_transaction(
                target_group,
                item.connection.member or member,
                desc,
                item.transaction_date,
                item.amount,
                item.currency,
                installments_total=installments_total,
                installment_amount=installment_amount,
                actor_user=request.user,
            )
            if target_group.is_credit_card and target_group.linked_card_id is None:
                _sync_paid_bill_amount(family, target_group, target_group.period_start_date)

            item.installments_total = installments_total
            item.installment_amount = installment_amount
            item.matched_flow_group = target_group
            item.linked_transaction = tx
            item.status = 'IMPORTED'
            item.conflict_reason = ''
            item.save()
            return JsonResponse({'status': 'success', 'item_status': item.status, 'transaction_id': tx.id})

        if action == 'apply_refund_remove':
            orig_tx = item.possible_duplicate_transaction
            if orig_tx is None:
                orig_item = AmazonSyncItem.objects.filter(
                    connection=item.connection, order_number=item.order_number, is_refund=False
                ).first()
                orig_tx = orig_item.linked_transaction if orig_item else None
            if orig_tx is None:
                return JsonResponse({'error': _('Original transaction not found.')}, status=400)

            orig_group = orig_tx.flow_group
            tx_id = orig_tx.id
            disable_installment_replication_for_order(family, item.order_number)
            orig_tx.delete()
            if orig_group.is_credit_card and orig_group.linked_card_id is None:
                _sync_paid_bill_amount(family, orig_group, orig_group.period_start_date)

            AmazonSyncItem.objects.filter(
                connection=item.connection, order_number=item.order_number, is_refund=False
            ).update(status='REFUNDED', linked_transaction=None)
            item.status = 'REFUNDED'
            item.conflict_reason = _('Original transaction removed by refund confirmation.')
            item.save(update_fields=['status', 'conflict_reason', 'updated_at'])
            db_transaction.on_commit(
                lambda: WebSocketBroadcaster.broadcast_transaction_deleted(
                    tx_id, family.id, is_investment=orig_group.is_investment, is_income=False, actor_user=request.user
                )
            )
            db_transaction.on_commit(
                lambda: WebSocketBroadcaster.broadcast_flowgroup_updated(orig_group, request.user)
            )
            return JsonResponse({'status': 'success', 'item_status': item.status})

        if action == 'apply_refund_partial':
            from djmoney.money import Money
            orig_tx = item.possible_duplicate_transaction
            if orig_tx is None:
                return JsonResponse({'error': _('Original transaction not found.')}, status=400)
            new_val = max(Decimal('0.00'), Decimal(orig_tx.amount.amount) - Decimal(item.amount)).quantize(Decimal('0.01'))
            orig_tx.amount = Money(new_val, orig_tx.amount.currency.code)
            orig_tx.save(update_fields=['amount'])
            orig_group = orig_tx.flow_group
            if orig_group.is_credit_card and orig_group.linked_card_id is None:
                _sync_paid_bill_amount(family, orig_group, orig_group.period_start_date)
            item.status = 'REFUNDED'
            item.conflict_reason = f'Partial refund applied; original adjusted to {new_val}.'
            item.save(update_fields=['status', 'conflict_reason', 'updated_at'])
            db_transaction.on_commit(
                lambda: WebSocketBroadcaster.broadcast_transaction_updated(orig_tx, request.user)
            )
            return JsonResponse({'status': 'success', 'item_status': item.status, 'adjusted_amount': str(new_val)})

        return JsonResponse({'error': _('Unknown resolution action.')}, status=400)
    except (ValueError, InvalidOperation) as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    except Exception as exc:
        return JsonResponse({'error': str(exc) if settings.DEBUG else _('An unexpected server error occurred.')}, status=500)


@login_required
@require_POST
def amazon_rematch_unmatched_ajax(request):
    family, _member, err = _require_adult_ajax(request)
    if err:
        return err
    try:
        summary = rematch_unmatched_items(family, actor_user=request.user)
        return JsonResponse({'status': 'OK', 'summary': summary})
    except Exception as exc:
        logger.exception("[AMAZON VIEW] Rematch unmatched failed for family %s", family.id)
        return JsonResponse({'error': str(exc) if settings.DEBUG else _('An unexpected server error occurred.')}, status=500)
