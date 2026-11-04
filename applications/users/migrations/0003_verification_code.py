from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0002_secure_payment_references"),
    ]

    operations = [
        # On rollback the legacy column is populated with unusable empty values.
        migrations.AlterField(
            model_name="user", name="validation_code",
            field=models.CharField(max_length=6, default="", blank=True),
        ),
        migrations.RemoveField(model_name="user", name="validation_code"),
        migrations.CreateModel(
            name="VerificationCode",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("purpose", models.CharField(choices=[("activation", "Activación"), ("reset", "Recuperación")], max_length=10)),
                ("request_id", models.UUIDField()),
                ("digest", models.CharField(max_length=64)),
                ("issued_at", models.DateTimeField()),
                ("failures", models.PositiveSmallIntegerField(default=0)),
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to="users.user")),
            ],
        ),
    ]
