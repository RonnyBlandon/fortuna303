from django.db import migrations, models


ENVIRONMENTS = [
    ("unknown", "Desconocido"), ("sandbox", "Sandbox"), ("live", "Live"), ("simulated", "Simulado"),
]


class Migration(migrations.Migration):
    dependencies = [("payments", "0009_paypal_capture_tracking")]

    operations = [
        migrations.AddField(
            model_name="paymentattempt", name="environment",
            field=models.CharField(choices=ENVIRONMENTS, default="unknown", editable=False, max_length=9),
        ),
        *[
            migrations.AddField(
                model_name=model_name, name="transaction_environment",
                field=models.CharField(choices=ENVIRONMENTS, default="unknown", editable=False, max_length=9),
            )
            for model_name in ("vpspayment", "traderpayment", "forexplanpayment", "stockplanpayment")
        ],
    ]
