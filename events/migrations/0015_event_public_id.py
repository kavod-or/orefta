import uuid

from django.db import migrations, models


def assign_public_ids(apps, schema_editor):
    Event = apps.get_model("events", "Event")
    events = Event.objects.using(schema_editor.connection.alias)
    for event in events.filter(public_id__isnull=True).iterator():
        event.public_id = uuid.uuid4()
        event.save(update_fields=["public_id"])


class Migration(migrations.Migration):
    dependencies = [
        ("events", "0014_hostregistration"),
    ]

    operations = [
        migrations.AddField(
            model_name="event",
            name="public_id",
            field=models.UUIDField(editable=False, null=True),
        ),
        migrations.RunPython(assign_public_ids, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="event",
            name="public_id",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
