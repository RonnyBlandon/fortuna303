from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("users", "0003_verification_code")]

    operations = [
        migrations.AddField(
            model_name="user", name="sandbox_buyer",
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
