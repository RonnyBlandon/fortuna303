from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("payments", "0005_trader_payment_ownership")]

    operations = [
        migrations.AddField(
            model_name="paymentattempt",
            name="return_started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="paymentattempt",
            name="return_cycles",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="paymentattempt",
            name="return_outcome",
            field=models.CharField(blank=True, default="", max_length=24),
        ),
    ]
