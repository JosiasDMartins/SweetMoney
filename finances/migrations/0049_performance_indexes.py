from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('finances', '0048_card_cycle_start'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='flowgroup',
            index=models.Index(fields=['family', 'period_start_date'], name='fg_family_period_idx'),
        ),
        migrations.AddIndex(
            model_name='flowgroup',
            index=models.Index(fields=['family', 'is_credit_card', 'period_start_date'], name='fg_family_cc_period_idx'),
        ),
        migrations.AddIndex(
            model_name='transaction',
            index=models.Index(fields=['flow_group', 'realized'], name='tx_group_realized_idx'),
        ),
        migrations.AddIndex(
            model_name='transaction',
            index=models.Index(fields=['date'], name='tx_date_idx'),
        ),
        migrations.AddIndex(
            model_name='creditcardbillpayment',
            index=models.Index(fields=['family', 'paid_in_period'], name='ccbp_family_paid_period_idx'),
        ),
    ]
