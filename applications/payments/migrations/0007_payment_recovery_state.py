from django.db import migrations, models
from django.db.models import F


def preserve_prior_payment_decisions(apps, schema_editor):
    attempts = apps.get_model("payments", "PaymentAttempt").objects.using(schema_editor.connection.alias)
    attempts.filter(provider="paypal", status="open", return_cycles__gt=0, return_started_at__isnull=True).update(
        buyer_disposition="cancelled", cancellation_checked_at=F("created_at"),
    )
    # F-08G usaba los mismos motivos tanto para un rechazo de captura como para una orden terminal.
    attempts.filter(
        provider="paypal", status="closed", provider_order__isnull=False,
        return_outcome__in=["invalid_method", "expired_card", "rejected"],
    ).update(buyer_disposition="legacy_review")


class Migration(migrations.Migration):
    dependencies = [("payments", "0006_payment_return_budget")]

    operations = [
        migrations.AddField(
            model_name="paymentattempt", name="buyer_disposition",
            field=models.CharField(
                blank=True, default="", max_length=16, choices=[
                    ("cancelled", "Cancelación solicitada"), ("funding_declined", "Financiación rechazada"),
                    ("resumed", "Continuación solicitada"), ("legacy_review", "Cierre histórico por comprobar"),
                ],
            ),
        ),
        migrations.AddField(
            model_name="paymentattempt", name="cancellation_checked_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="paymentattempt", name="recovery_checked_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(preserve_prior_payment_decisions, migrations.RunPython.noop),
    ]
