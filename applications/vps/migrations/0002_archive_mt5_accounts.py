from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("vps", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="accountmt5", name="status",
            field=models.CharField(
                choices=[("0", "Desconectado"), ("1", "Conectado"), ("2", "Error"), ("3", "Archivado")],
                max_length=1, verbose_name="Estado",
            ),
        ),
        migrations.AlterField(
            model_name="accountmt5", name="password",
            field=models.CharField(max_length=800, verbose_name="Password"),
        ),
    ]
