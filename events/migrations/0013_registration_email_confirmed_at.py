from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0012_replace_personal_link'),
    ]

    operations = [
        migrations.AddField(
            model_name='registration',
            name='email_confirmed_at',
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
