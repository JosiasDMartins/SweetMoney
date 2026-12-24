# Generated for v1.9.2: normalize CreditCardBillPayment.paid_in_period to canonical Period.start_date

from django.db import migrations


def normalize_paid_in_period(apps, schema_editor):
    CreditCardBillPayment = apps.get_model('finances', 'CreditCardBillPayment')
    Period = apps.get_model('finances', 'Period')

    for payment in CreditCardBillPayment.objects.all():
        period = Period.objects.filter(
            family_id=payment.family_id,
            start_date__lte=payment.paid_in_period,
            end_date__gte=payment.paid_in_period,
        ).first()
        if period and period.start_date != payment.paid_in_period:
            payment.paid_in_period = period.start_date
            payment.save(update_fields=['paid_in_period'])


class Migration(migrations.Migration):

    dependencies = [
        ('finances', '0052_additional_performance_indexes'),
    ]

    operations = [
        migrations.RunPython(normalize_paid_in_period, migrations.RunPython.noop),
    ]
