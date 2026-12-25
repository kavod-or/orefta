from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('events', '0011_personal_link_revocation'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='personallink',
            options={
                'permissions': [
                    ('revoke_personallink', 'Can revoke personal links'),
                    ('replace_personallink', 'Can replace personal links'),
                ],
                'verbose_name': 'Personal link',
                'verbose_name_plural': 'Personal links',
            },
        ),
    ]
