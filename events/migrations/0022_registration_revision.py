from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0021_registration_cancelled_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="registration",
            name="revision",
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
    ]
