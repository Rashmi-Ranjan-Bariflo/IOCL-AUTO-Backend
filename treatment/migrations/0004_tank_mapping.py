from django.db import migrations


def map_tanks(apps, schema_editor):
    Stage = apps.get_model("treatment", "Stage")
    Stage.objects.filter(name="Screening Tank", controller=None).update(controller="Controller004")
    Stage.objects.filter(name="DAP Tank", controller=None).update(controller="Controller005")


class Migration(migrations.Migration):
    dependencies = [("treatment", "0003_controller_mapping")]
    operations = [migrations.RunPython(map_tanks, migrations.RunPython.noop)]
