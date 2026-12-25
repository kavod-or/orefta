import events.models
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0001_initial'),
    ]

    operations = [
        migrations.AlterField(
            model_name='event',
            name='time_zone',
            field=models.CharField(default='Europe/Berlin', max_length=64, validators=[events.models.validate_time_zone], verbose_name='Time zone'),
        ),
    ]
