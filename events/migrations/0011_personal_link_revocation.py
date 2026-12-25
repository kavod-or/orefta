from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0010_encrypted_link'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='personallink',
            options={
                'permissions': [('revoke_personallink', 'Can revoke personal links')],
                'verbose_name': 'Personal link',
                'verbose_name_plural': 'Personal links',
            },
        ),
        migrations.AddField(
            model_name='personallink',
            name='revoked_at',
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
