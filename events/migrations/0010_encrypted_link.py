from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0009_registration_personal_link'),
    ]

    operations = [
        migrations.AddField(
            model_name='emailjob',
            name='encrypted_link',
            field=models.BinaryField(null=True),
        ),
    ]
