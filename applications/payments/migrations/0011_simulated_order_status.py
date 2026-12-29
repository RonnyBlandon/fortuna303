from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("payments", "0010_payment_environment")]

    operations = [
        migrations.AddField(
            model_name="paymentattempt", name="simulated_order_status",
            field=models.CharField(blank=True, editable=False, max_length=10),
        ),
    ]
