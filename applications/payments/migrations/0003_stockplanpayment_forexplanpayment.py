# Rebuilt in F-02 from the models and the PostgreSQL catalog verified in F-01B.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0002_initial'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ForexPlanPayment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_date', models.DateField(verbose_name='Fecha de creación')),
                ('expiration', models.DateField(verbose_name='Fecha de vencimiento')),
                ('total', models.DecimalField(decimal_places=2, max_digits=9, verbose_name='Total')),
                ('status', models.CharField(choices=[('Pagar', 'No Pagado'), ('Pagado', 'Pagado'), ('Cancelado', 'Cancelado'), ('Reembolsado', 'Reembolsado')], max_length=12, verbose_name='Estado')),
                ('payment_method', models.CharField(blank=True, choices=[('Paypal', 'Paypal'), ('Stripe', 'Stripe')], max_length=20, verbose_name='Metodo de Pago')),
                ('transaction_id', models.CharField(blank=True, max_length=50, verbose_name='ID Transacción')),
                ('plan_type', models.CharField(choices=[('inicio', 'Paquete Inicio'), ('elevate', 'Paquete Elevate')], max_length=20, verbose_name='Tipo de Plan')),
                ('id_user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name='StockPlanPayment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_date', models.DateField(verbose_name='Fecha de creación')),
                ('expiration', models.DateField(verbose_name='Fecha de vencimiento')),
                ('total', models.DecimalField(decimal_places=2, max_digits=9, verbose_name='Total')),
                ('status', models.CharField(choices=[('Pagar', 'No Pagado'), ('Pagado', 'Pagado'), ('Cancelado', 'Cancelado'), ('Reembolsado', 'Reembolsado')], max_length=12, verbose_name='Estado')),
                ('payment_method', models.CharField(blank=True, choices=[('Paypal', 'Paypal'), ('Stripe', 'Stripe')], max_length=20, verbose_name='Metodo de Pago')),
                ('transaction_id', models.CharField(blank=True, max_length=50, verbose_name='ID Transacción')),
                ('id_user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
