from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("payments", "0007_payment_recovery_state")]

    operations = [
        migrations.AddField(
            model_name="paymentattempt", name="conflicting_transaction_id",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AlterField(
            model_name="paymentattempt", name="buyer_disposition",
            field=models.CharField(
                blank=True, default="", max_length=16, choices=[
                    ("cancelled", "Cancelación solicitada"), ("funding_declined", "Financiación rechazada"),
                    ("resumed", "Continuación solicitada"), ("reapproval", "Enlace de nueva aprobación entregado"),
                    ("finalizing", "Finalización solicitada"), ("legacy_review", "Cierre histórico por comprobar"),
                ],
            ),
        ),
    ]
