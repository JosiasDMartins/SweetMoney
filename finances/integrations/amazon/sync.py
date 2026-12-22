"""High-level synchronization orchestrator for Amazon connections (v1.9.0)."""

from decimal import Decimal
import logging

from django.db import transaction as db_transaction
from django.utils import timezone

from finances.models import AmazonConnection, AmazonSyncItem
from finances.utils.credit_card_utils import is_card_bill_locked
from finances.utils.period_utils import get_current_period_dates
from finances.websocket_utils import WebSocketBroadcaster

from .auth import reauthenticate_from_stored_credentials
from .client import (
    AmazonAuthExpiredError,
    AmazonCaptchaRequiredError,
    fetch_amazon_transactions,
)
from .matcher import (
    build_concise_description,
    build_external_key,
    create_imported_transaction,
    disable_installment_replication_for_order,
    find_possible_manual_duplicate,
    get_card_bill_status,
    resolve_payment_target,
)
from .payment_parser import parse_payment_method

logger = logging.getLogger(__name__)


def process_normalized_transactions(connection, raw_txs, actor_user=None):
    """Persist, deduplicate, match, and import a list of normalized Amazon tx dicts.

    Separated from live scraping so unit tests and dry-runs can invoke the exact
    same routing, refund, and conflict logic cleanly.
    """
    family = connection.family
    summary = {
        'imported': 0,
        'queued_last_closed': 0,
        'conflicts': 0,
        'unmatched': 0,
        'refunded': 0,
        'ignored': 0,
        'skipped_existing': 0,
    }

    ordinal_counts = {}
    for tx_data in raw_txs:
        sig = (
            tx_data['order_number'],
            tx_data['transaction_date'].isoformat(),
            f"{Decimal(str(tx_data['amount'])):.2f}",
            bool(tx_data['is_refund']),
            tx_data['raw_payment_method'].strip().lower(),
        )
        ordinal = ordinal_counts.get(sig, 0)
        ordinal_counts[sig] = ordinal + 1

        ext_key = build_external_key(
            connection.id,
            tx_data['order_number'],
            tx_data['transaction_date'],
            tx_data['amount'],
            tx_data['is_refund'],
            tx_data['raw_payment_method'],
            ordinal=ordinal,
        )
        if AmazonSyncItem.objects.filter(connection=connection, external_key=ext_key).exists():
            summary['skipped_existing'] += 1
            continue

        if tx_data['is_refund']:
            outcome = _process_refund(connection, tx_data, ext_key, actor_user=actor_user)
        else:
            outcome = _process_purchase(connection, tx_data, ext_key, actor_user=actor_user)

        summary[outcome] = summary.get(outcome, 0) + 1

    return summary


def _process_refund(connection, tx_data, ext_key, actor_user=None):
    family = connection.family
    order_number = tx_data['order_number']
    refund_amount = Decimal(str(tx_data['amount'])).quantize(Decimal('0.01'))

    orig_item = (
        AmazonSyncItem.objects.filter(
            connection=connection,
            order_number=order_number,
            is_refund=False,
            status='IMPORTED',
        )
        .select_related('linked_transaction', 'linked_transaction__flow_group')
        .first()
    )

    if orig_item is None or orig_item.linked_transaction is None:
        AmazonSyncItem.objects.create(
            connection=connection,
            family=family,
            external_key=ext_key,
            order_number=order_number,
            transaction_date=tx_data['transaction_date'],
            amount=refund_amount,
            currency=tx_data['currency'],
            is_refund=True,
            raw_payment_method=tx_data['raw_payment_method'],
            parsed_brand=tx_data['parsed_brand'],
            parsed_last4=tx_data['parsed_last4'],
            items_summary=tx_data['items_summary'],
            status='IGNORED',
            conflict_reason='No matching imported purchase found for this refund.',
        )
        return 'ignored'

    orig_tx = orig_item.linked_transaction
    orig_group = orig_tx.flow_group
    is_full_refund = refund_amount >= orig_item.amount
    is_locked = False
    if orig_group.is_credit_card and is_card_bill_locked(orig_group, family, orig_group.period_start_date):
        from finances.utils.credit_card_utils import get_bill_closing_date
        closing_date = get_bill_closing_date(orig_group.due_day, orig_group.period_start_date) if orig_group.due_day else None
        is_next_bill_tx = bool(closing_date is not None and orig_tx.date > closing_date)
        if not is_next_bill_tx:
            is_locked = True

    # Full refund on open bill or debit FlowGroup -> remove transaction automatically
    if is_full_refund and not is_locked:
        with db_transaction.atomic():
            disable_installment_replication_for_order(family, order_number)
            tx_id = orig_tx.id
            is_inv = orig_group.is_investment
            orig_tx.delete()
            orig_item.linked_transaction = None
            orig_item.status = 'REFUNDED'
            orig_item.conflict_reason = f'Removed by full refund on {tx_data["transaction_date"].isoformat()}.'
            orig_item.save(update_fields=['linked_transaction', 'status', 'conflict_reason', 'updated_at'])
            AmazonSyncItem.objects.create(
                connection=connection,
                family=family,
                external_key=ext_key,
                order_number=order_number,
                transaction_date=tx_data['transaction_date'],
                amount=refund_amount,
                currency=tx_data['currency'],
                is_refund=True,
                raw_payment_method=tx_data['raw_payment_method'],
                parsed_brand=tx_data['parsed_brand'],
                parsed_last4=tx_data['parsed_last4'],
                items_summary=tx_data['items_summary'],
                target_card_name=orig_item.target_card_name,
                target_card_currency=orig_item.target_card_currency,
                target_bill_period=orig_item.target_bill_period,
                matched_flow_group=orig_group,
                status='REFUNDED',
            )
            if actor_user is not None:
                db_transaction.on_commit(
                    lambda: WebSocketBroadcaster.broadcast_transaction_deleted(
                        tx_id, family.id, is_investment=is_inv, is_income=False, actor_user=actor_user
                    )
                )
                db_transaction.on_commit(
                    lambda: WebSocketBroadcaster.broadcast_flowgroup_updated(orig_group, actor_user)
                )
        return 'refunded'

    # Partial refund or refund affecting a locked/paid bill -> stage on card queue
    reason = (
        'Refund affects a closed/paid bill. Confirm removal or ignore.'
        if is_locked
        else f'Partial refund ({refund_amount} of {orig_item.amount}). Confirm adjustment or removal.'
    )
    AmazonSyncItem.objects.create(
        connection=connection,
        family=family,
        external_key=ext_key,
        order_number=order_number,
        transaction_date=tx_data['transaction_date'],
        amount=refund_amount,
        currency=tx_data['currency'],
        is_refund=True,
        raw_payment_method=tx_data['raw_payment_method'],
        parsed_brand=tx_data['parsed_brand'],
        parsed_last4=tx_data['parsed_last4'],
        items_summary=tx_data['items_summary'],
        target_card_name=orig_item.target_card_name,
        target_card_currency=orig_item.target_card_currency,
        target_bill_period=orig_item.target_bill_period,
        matched_flow_group=orig_group,
        possible_duplicate_transaction=orig_tx,
        status='CONFLICT_REFUND',
        conflict_reason=reason,
    )
    return 'conflicts'


def _process_purchase(connection, tx_data, ext_key, actor_user=None):
    family = connection.family
    target_type, target_obj, _mapping = resolve_payment_target(connection, tx_data)
    amount = Decimal(str(tx_data['amount'])).quantize(Decimal('0.01'))
    installments_total = int(tx_data.get('installments_total') or 0)
    installment_amount = tx_data.get('installment_amount')

    base_kwargs = {
        'connection': connection,
        'family': family,
        'external_key': ext_key,
        'order_number': tx_data['order_number'],
        'transaction_date': tx_data['transaction_date'],
        'amount': amount,
        'currency': tx_data['currency'],
        'is_refund': False,
        'installments_total': installments_total,
        'installment_amount': installment_amount,
        'raw_payment_method': tx_data['raw_payment_method'],
        'parsed_brand': tx_data['parsed_brand'],
        'parsed_last4': tx_data['parsed_last4'],
        'items_summary': tx_data['items_summary'],
    }

    if target_type == 'IGNORE':
        AmazonSyncItem.objects.create(**base_kwargs, status='IGNORED')
        return 'ignored'

    if target_type == 'CURRENCY_MISMATCH':
        AmazonSyncItem.objects.create(
            **base_kwargs,
            status='CONFLICT_CURRENCY',
            conflict_reason=f'Transaction currency ({tx_data["currency"]}) differs from connection ({connection.currency}).',
        )
        return 'conflicts'

    if target_type == 'UNMATCHED':
        AmazonSyncItem.objects.create(
            **base_kwargs,
            status='UNMATCHED_PAYMENT',
            conflict_reason='No matching credit card or debit FlowGroup found for this payment method.',
        )
        return 'unmatched'

    if target_type == 'DEBIT':
        debit_group = target_obj
        dup = find_possible_manual_duplicate(debit_group, tx_data['transaction_date'], amount, is_card=False)
        if dup is not None:
            AmazonSyncItem.objects.create(
                **base_kwargs,
                matched_flow_group=debit_group,
                possible_duplicate_transaction=dup,
                status='CONFLICT_DUPLICATE',
                conflict_reason=f'Matches existing manual transaction "{dup.description}" ({dup.date}).',
            )
            return 'conflicts'

        desc = build_concise_description(tx_data['order_number'], tx_data['items_summary'])
        with db_transaction.atomic():
            tx = create_imported_transaction(
                debit_group,
                connection.member,
                desc,
                tx_data['transaction_date'],
                amount,
                tx_data['currency'],
                actor_user=actor_user,
            )
            AmazonSyncItem.objects.create(
                **base_kwargs,
                target_bill_period=debit_group.period_start_date,
                matched_flow_group=debit_group,
                linked_transaction=tx,
                status='IMPORTED',
            )
        return 'imported'

    # CREDIT_CARD routing
    card = target_obj
    bill_status, target_copy, bill_period = get_card_bill_status(card, family, tx_data['transaction_date'])

    if bill_status == 'older_closed':
        AmazonSyncItem.objects.create(
            **base_kwargs,
            target_card_name=card.name,
            target_card_currency=card.currency,
            target_bill_period=bill_period,
            status='IGNORED',
            conflict_reason='Transaction belongs to a closed bill older than the last closed cycle.',
        )
        return 'ignored'

    check_amount = installment_amount if (installments_total > 1 and installment_amount) else amount
    dup = find_possible_manual_duplicate(target_copy or card, tx_data['transaction_date'], check_amount, is_card=True)
    if dup is not None:
        AmazonSyncItem.objects.create(
            **base_kwargs,
            target_card_name=card.name,
            target_card_currency=card.currency,
            target_bill_period=bill_period,
            matched_flow_group=target_copy or card,
            possible_duplicate_transaction=dup,
            status='CONFLICT_DUPLICATE',
            conflict_reason=f'Matches existing manual transaction "{dup.description}" ({dup.date}).',
        )
        return 'conflicts'

    if bill_status == 'last_closed':
        AmazonSyncItem.objects.create(
            **base_kwargs,
            target_card_name=card.name,
            target_card_currency=card.currency,
            target_bill_period=bill_period,
            matched_flow_group=target_copy or card,
            status='PENDING_LAST_CLOSED',
            conflict_reason='Transaction falls in the last closed/paid bill. Review and approve to import.',
        )
        return 'queued_last_closed'

    # Open bill (current or Next Bill): auto-import immediately
    desc = build_concise_description(tx_data['order_number'], tx_data['items_summary'])
    with db_transaction.atomic():
        tx = create_imported_transaction(
            target_copy or card,
            connection.member,
            desc,
            tx_data['transaction_date'],
            amount,
            tx_data['currency'],
            installments_total=installments_total,
            installment_amount=installment_amount,
            actor_user=actor_user,
        )
        AmazonSyncItem.objects.create(
            **base_kwargs,
            target_card_name=card.name,
            target_card_currency=card.currency,
            target_bill_period=bill_period,
            matched_flow_group=target_copy or card,
            linked_transaction=tx,
            status='IMPORTED',
        )
    return 'imported'


def rematch_unmatched_items(family, connection=None, actor_user=None):
    """Re-run matching/routing on UNMATCHED_PAYMENT items after cards or mappings are updated."""
    qs = AmazonSyncItem.objects.filter(
        family=family,
        status='UNMATCHED_PAYMENT',
    ).select_related('connection', 'connection__member').order_by('transaction_date', 'id')
    if connection is not None:
        qs = qs.filter(connection=connection)

    summary = {
        'checked': 0,
        'rematched': 0,
        'imported': 0,
        'queued_last_closed': 0,
        'conflicts': 0,
        'ignored': 0,
        'refunded': 0,
        'still_unmatched': 0,
    }

    for item in list(qs):
        summary['checked'] += 1
        conn = item.connection
        parsed_pm = parse_payment_method(item.raw_payment_method, amazon_domain=conn.amazon_domain)
        tx_data = {
            'order_number': item.order_number,
            'transaction_date': item.transaction_date,
            'amount': item.amount,
            'currency': item.currency,
            'is_refund': item.is_refund,
            'raw_payment_method': item.raw_payment_method,
            'parsed_brand': item.parsed_brand or parsed_pm['brand'],
            'parsed_last4': item.parsed_last4 or parsed_pm['last4'],
            'hint_type': parsed_pm['hint_type'],
            'items_summary': item.items_summary,
            'installments_total': item.installments_total,
            'installment_amount': item.installment_amount,
        }
        target_type, _target_obj, _mapping = resolve_payment_target(conn, tx_data)
        if target_type == 'UNMATCHED':
            summary['still_unmatched'] += 1
            continue

        ext_key = item.external_key
        with db_transaction.atomic():
            item.delete()
            if tx_data['is_refund']:
                outcome = _process_refund(conn, tx_data, ext_key, actor_user=actor_user)
            else:
                outcome = _process_purchase(conn, tx_data, ext_key, actor_user=actor_user)
        summary['rematched'] += 1
        summary[outcome] = summary.get(outcome, 0) + 1

    return summary


def sync_amazon_connection(connection, actor_user=None):
    """Fetch live Amazon transactions for connection and import/queue them."""
    reauthenticated = False
    try:
        try:
            raw_txs = fetch_amazon_transactions(connection)
        except AmazonAuthExpiredError as exc:
            if not (connection.encrypted_email and connection.encrypted_password):
                raise
            logger.info(
                "[AMAZON SYNC] Session expired for connection %s; attempting server-side auto-relogin",
                connection.id,
            )
            reauth = reauthenticate_from_stored_credentials(connection)
            status = reauth.get('status')
            if status == 'OK':
                reauthenticated = True
                raw_txs = fetch_amazon_transactions(connection)
            elif status == 'CAPTCHA_REQUIRED':
                return {'status': 'CAPTCHA_REQUIRED', 'error': reauth.get('error', str(exc))}
            elif status == 'OTP_REQUIRED':
                connection.last_sync_status = 'OTP_REQUIRED'
                connection.last_error_message = (
                    'Amazon requested a 2FA code during automatic re-login. '
                    'Save your TOTP Secret Key in Settings → Amazon for unattended login.'
                )
                connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
                return {'status': 'OTP_REQUIRED', 'error': connection.last_error_message}
            else:
                connection.last_sync_status = 'AUTH_EXPIRED'
                connection.last_error_message = (reauth.get('error') or str(exc))[:500]
                connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
                return {'status': 'AUTH_EXPIRED', 'error': connection.last_error_message}

        summary = process_normalized_transactions(connection, raw_txs, actor_user=actor_user)
        rematch = rematch_unmatched_items(connection.family, connection=connection, actor_user=actor_user)
        if rematch['rematched']:
            summary['rematched'] = rematch['rematched']
            for key in ('imported', 'queued_last_closed', 'conflicts', 'ignored', 'refunded'):
                summary[key] = summary.get(key, 0) + rematch.get(key, 0)
        connection.last_synced_at = timezone.now()
        connection.last_sync_status = 'OK'
        connection.last_error_message = ''
        connection.save(update_fields=['last_synced_at', 'last_sync_status', 'last_error_message', 'updated_at'])
        res = {'status': 'OK', 'summary': summary}
        if reauthenticated:
            res['reauthenticated'] = True
        return res
    except AmazonAuthExpiredError as exc:
        connection.last_sync_status = 'AUTH_EXPIRED'
        connection.last_error_message = str(exc)[:500]
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': 'AUTH_EXPIRED', 'error': str(exc)}
    except AmazonCaptchaRequiredError as exc:
        connection.last_sync_status = 'CAPTCHA_REQUIRED'
        connection.last_error_message = str(exc)[:500]
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': 'CAPTCHA_REQUIRED', 'error': str(exc)}
    except Exception as exc:
        logger.exception("[AMAZON SYNC] Failed for connection %s", connection.id)
        connection.last_sync_status = 'ERROR'
        connection.last_error_message = str(exc)[:500]
        connection.save(update_fields=['last_sync_status', 'last_error_message', 'updated_at'])
        return {'status': 'ERROR', 'error': str(exc)}
