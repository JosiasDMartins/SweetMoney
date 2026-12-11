from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('finances', '0047_alter_flowgroup_closed'),
    ]

    operations = [
        migrations.AddField(
            model_name='familyconfiguration',
            name='card_cycle_start',
            field=models.DateField(blank=True, help_text='First period using the per-cycle credit card model (earlier periods use the legacy CLOSED model)', null=True),
        ),
        migrations.AddField(
            model_name='familyconfiguration',
            name='card_cycle_migrated',
            field=models.BooleanField(default=False, help_text='Whether the credit card billing model boundary has been finalized for this family'),
        ),
        migrations.AlterField(
            model_name='creditcardbillpayment',
            name='bill_month',
            field=models.DateField(help_text='Start date of the period whose card bill this payment settles.'),
        ),
    ]
