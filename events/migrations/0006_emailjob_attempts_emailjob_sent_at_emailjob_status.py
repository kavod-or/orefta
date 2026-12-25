from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0005_emailjob'),
    ]

    operations = [
        migrations.AddField(
            model_name='emailjob',
            name='attempts',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='emailjob',
            name='sent_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='emailjob',
            name='status',
            field=models.CharField(choices=[('pending', 'Pending'), ('sent', 'Sent'), ('failed', 'Failed')], default='pending', max_length=8),
        ),
    ]
