from django.db import migrations


def create_stages(apps, schema_editor):
    Stage = apps.get_model("treatment", "Stage")
    names = ["Waste Water", "Clean Water", "Mixing", "Coagulation",
             "Flocculation", "DAP Tank", "Screening Tank"]
    for position, name in enumerate(names, start=1):
        Stage.objects.create(position=position, name=name)


class Migration(migrations.Migration):
    dependencies = [("treatment", "0001_initial")]
    operations = [migrations.RunPython(create_stages, migrations.RunPython.noop)]
