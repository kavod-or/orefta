import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0018_guest_travel"),
    ]

    operations = [
        migrations.RenameField(
            model_name="emailjob",
            old_name="registration_id",
            new_name="registration",
        ),
        migrations.AlterField(
            model_name="emailjob",
            name="registration",
            field=models.ForeignKey(
                to="events.registration",
                on_delete=django.db.models.deletion.CASCADE,
                null=True,
                blank=True,
            ),
        ),
    ]
