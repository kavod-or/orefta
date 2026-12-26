from django.db import migrations, models
from django.db.models.functions import Upper


def move_email_to_registration(apps, schema_editor):
    registration = apps.get_model("events", "Registration")
    for role in ("HostRegistration", "GuestRegistration"):
        contacts = apps.get_model("events", role).objects.filter(
            registration_id=models.OuterRef("pk")
        )
        registration.objects.filter(models.Exists(contacts)).update(
            email=models.Subquery(contacts.values("email"))
        )


def restore_contact_email(apps, schema_editor):
    registrations = apps.get_model("events", "Registration").objects.filter(
        pk=models.OuterRef("registration_id")
    )
    for role in ("HostRegistration", "GuestRegistration"):
        apps.get_model("events", role).objects.update(
            email=models.Subquery(registrations.values("email"))
        )


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0019_emailjob_registration"),
    ]

    operations = [
        migrations.AddField(
            model_name="registration",
            name="email",
            field=models.EmailField(null=True),
        ),
        # Allow the reverse migration to restore the values before enforcing NOT NULL.
        migrations.AlterField(
            model_name="hostregistration", name="email", field=models.EmailField(null=True)
        ),
        migrations.AlterField(
            model_name="guestregistration", name="email", field=models.EmailField(null=True)
        ),
        migrations.RunPython(move_email_to_registration, restore_contact_email),
        migrations.AddConstraint(
            model_name="registration",
            constraint=models.UniqueConstraint(
                Upper("email"), "event", name="unique_registration_email_per_event"
            ),
        ),
        migrations.RemoveField(model_name="hostregistration", name="email"),
        migrations.RemoveField(model_name="guestregistration", name="email"),
    ]
