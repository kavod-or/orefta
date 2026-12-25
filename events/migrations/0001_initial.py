from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
    ]

    operations = [
        migrations.CreateModel(
            name='Event',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('title', models.CharField(max_length=200, verbose_name='Title')),
                ('time_zone', models.CharField(default='Europe/Berlin', max_length=64, verbose_name='Time zone')),
                ('registration_deadline', models.DateTimeField(verbose_name='Registration deadline')),
                ('task_deadline', models.DateTimeField(verbose_name='Task deadline')),
                ('announcement_at', models.DateTimeField(verbose_name='Destination announcement')),
                ('starts_at', models.DateTimeField(verbose_name='Start of the celebration')),
            ],
        ),
    ]
