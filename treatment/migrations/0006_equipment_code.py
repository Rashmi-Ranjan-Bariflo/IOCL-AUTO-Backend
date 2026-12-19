from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("treatment", "0005_equipment_last_started_at_equipment_last_stopped_at_and_more"),
    ]

    operations = [
        migrations.RenameField("equipment", "asset_id", "equipment_code"),
        migrations.RenameField("equipmentevent", "asset_id", "equipment_code"),
    ]
