from django.db import migrations, models


CAPTURE_STATES = [
    ("unknown", "Historial de captura sin verificar"), ("ready", "Sin solicitud de captura"),
    ("requested", "Captura solicitada"), ("pending", "Captura pendiente en PayPal"),
]


class Migration(migrations.Migration):
    dependencies = [("payments", "0008_payment_conflict_evidence")]

    operations = [
        migrations.AddField(
            model_name="paymentattempt", name="capture_tracking",
            field=models.CharField(max_length=9, choices=CAPTURE_STATES, default="unknown"),
            preserve_default=False,
        ),
        migrations.AlterField(
            model_name="paymentattempt", name="capture_tracking",
            field=models.CharField(max_length=9, choices=CAPTURE_STATES, default="ready"),
        ),
        migrations.AddField(
            model_name="paymentattempt", name="capture_requested_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
