from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0020_registration_email"),
    ]

    operations = [
        migrations.AddField(
            model_name="registration",
            name="cancelled_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
