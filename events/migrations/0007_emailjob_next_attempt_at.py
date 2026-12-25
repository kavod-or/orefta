from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0006_emailjob_attempts_emailjob_sent_at_emailjob_status'),
    ]

    operations = [
        migrations.AddField(
            model_name='emailjob',
            name='next_attempt_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
