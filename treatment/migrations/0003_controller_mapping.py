from django.db import migrations


def map_controllers(apps, schema_editor):
    Stage = apps.get_model("treatment", "Stage")
    Stage.objects.filter(name="Waste Water", controller=None).update(controller="Controller001")
    Stage.objects.filter(name="Clean Water", controller=None).update(controller="Controller002")
    Stage.objects.filter(name="Mixing", controller=None).update(name="Mixing Tank", controller="Controller003")


class Migration(migrations.Migration):
    dependencies = [("treatment", "0002_stages")]
    operations = [migrations.RunPython(map_controllers, migrations.RunPython.noop)]
