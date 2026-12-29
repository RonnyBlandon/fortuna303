from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("vps", "0003_job_history_and_mt5_actions")]

    operations = [
        migrations.AddField(
            model_name="mt5action", name="simulated_resource",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
    ]
