from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0007_emailjob_next_attempt_at'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='emailjob',
            options={'verbose_name': 'Failed email', 'verbose_name_plural': 'Failed emails'},
        ),
        migrations.AddField(
            model_name='emailjob',
            name='failure_reason',
            field=models.CharField(blank=True, choices=[('recipient_rejected', 'Recipient address rejected'), ('retries_exhausted', 'Four attempts unsuccessful'), ('delivery_failed', 'Delivery failed')], max_length=32),
        ),
        migrations.AddField(
            model_name='emailjob',
            name='last_attempt_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
