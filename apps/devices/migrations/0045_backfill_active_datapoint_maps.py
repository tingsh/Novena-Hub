from django.db import migrations


def backfill(apps, schema_editor):
    Mapping = apps.get_model("devices", "DeviceDatapointMap")
    for mapping in Mapping.objects.select_related("device").iterator():
        points = mapping.datapoints or []
        if mapping.status == "confirmed":
            mapping.selected_keys = [point.get("key") for point in points if point.get("key")]
            revision = mapping.revisions.order_by("-revision_number").first()
            if revision:
                mapping.active_revision_id = revision.pk
        elif len(points) <= 5:
            mapping.selected_keys = [point.get("key") for point in points if point.get("key")]
        else:
            mapping.selected_keys = []
        mapping.save(update_fields=["selected_keys", "active_revision"])


class Migration(migrations.Migration):
    dependencies = [("devices", "0044_devicetemplate_optional_register_map")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
