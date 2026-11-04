import uuid

from django.db import models
from applications.users.models import User
from applications.vps.models import AccountManagement
from .managers import VpsPaymentManager, TraderPaymentManager, ForexPlanPaymentManager, StockPlanPaymentManager

payment_status = (('Pagar', 'No Pagado'), ('Pagado', 'Pagado'), ('Cancelado', 'Cancelado'), ('Reembolsado', 'Reembolsado'))
payment_methods = (('Paypal', 'Paypal'), ('Stripe', 'Stripe'))
forex_plan_types = (('inicio', 'Paquete Inicio'), ('elevate', 'Paquete Elevate'))

class VpsPayment(models.Model):
    created_date = models.DateField('Fecha de creación', max_length=20)
    expiration = models.DateField('Fecha de vencimiento', max_length=20)
    total = models.DecimalField('Total', max_digits=9, decimal_places=2)
    status = models.CharField('Estado', max_length=12, choices=payment_status)
    id_user = models.ForeignKey(User, on_delete=models.CASCADE)
    payment_method = models.CharField('Metodo de Pago', max_length=20, blank=True, choices=payment_methods)
    transaction_id = models.CharField('ID Transacción', max_length=255, blank=True)
    
    objects = VpsPaymentManager()

    def __str__(self):
        return str(self.id) + ' - ' +  str(self.created_date) + ' - ' + str(self.expiration) + ' - ' + self.status


class TraderPayment(models.Model):
    created_date = models.DateField('Fecha de creación')
    expiration = models.DateField('Fecha de creación')
    id_management = models.ForeignKey(AccountManagement, on_delete=models.CASCADE)
    total = models.DecimalField('Total', max_digits=9, decimal_places=2)
    status = models.CharField('Estado', max_length=12, choices=payment_status)
    id_user = models.ForeignKey(User, on_delete=models.CASCADE)
    payment_method = models.CharField('Metodo de Pago', max_length=20, blank=True, choices=payment_methods)
    transaction_id = models.CharField('ID Transacción', max_length=255, blank=True)

    objects = TraderPaymentManager()

    def __str__(self):
        return str(self.id)+' - '+str(self.created_date)+' - '+str(self.expiration)+' - '+self.status+str(self.total)


class ForexPlanPayment(models.Model):
    created_date = models.DateField('Fecha de creación')
    expiration = models.DateField('Fecha de vencimiento')
    total = models.DecimalField('Total', max_digits=9, decimal_places=2)
    status = models.CharField('Estado', max_length=12, choices=payment_status)
    id_user = models.ForeignKey(User, on_delete=models.CASCADE)
    payment_method = models.CharField('Metodo de Pago', max_length=20, blank=True, choices=payment_methods)
    transaction_id = models.CharField('ID Transacción', max_length=255, blank=True)
    plan_type = models.CharField('Tipo de Plan', max_length=20, choices=forex_plan_types)
    
    objects = ForexPlanPaymentManager()

    def __str__(self):
        return str(self.id) + ' - ' + str(self.created_date) + ' - ' + str(self.expiration) + ' - ' + self.status + ' - ' + self.plan_type


class StockPlanPayment(models.Model):
    created_date = models.DateField('Fecha de creación')
    expiration = models.DateField('Fecha de vencimiento')
    total = models.DecimalField('Total', max_digits=9, decimal_places=2)
    status = models.CharField('Estado', max_length=12, choices=payment_status)
    id_user = models.ForeignKey(User, on_delete=models.CASCADE)
    payment_method = models.CharField('Metodo de Pago', max_length=20, blank=True, choices=payment_methods)
    transaction_id = models.CharField('ID Transacción', max_length=255, blank=True)
    
    objects = StockPlanPaymentManager()

    def __str__(self):
        return str(self.id) + ' - ' + str(self.created_date) + ' - ' + str(self.expiration) + ' - ' + self.status


class PaymentAttempt(models.Model):
    class Provider(models.TextChoices):
        PAYPAL = "paypal", "Paypal"
        STRIPE = "stripe", "Stripe"

    class Status(models.TextChoices):
        OPEN = "open", "Abierto"
        PAID = "paid", "Pagado"
        CLOSED = "closed", "Cerrado"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.PROTECT)
    provider = models.CharField(max_length=6, choices=Provider)
    status = models.CharField(max_length=6, choices=Status, default=Status.OPEN)
    service = models.CharField(max_length=20)
    plan = models.CharField(max_length=20, blank=True)
    amount = models.DecimalField(max_digits=9, decimal_places=2)
    description = models.CharField(max_length=255)
    target_payment_id = models.PositiveBigIntegerField(default=0)
    target_expiration = models.DateField(null=True, blank=True)
    target_management_id = models.PositiveBigIntegerField(null=True, blank=True)
    provider_order = models.CharField(max_length=255, null=True, blank=True)
    provider_customer = models.CharField(max_length=255, blank=True)
    transaction_id = models.CharField(max_length=255, null=True, blank=True)
    fulfilled_payment_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def reference(self):
        return "fp3_" + self.pk.hex

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "service", "plan"],
                condition=models.Q(status="open", target_payment_id=0), name="payment_open_initial_unique",
            ),
            models.UniqueConstraint(
                fields=["service", "target_payment_id"],
                condition=models.Q(status="open", target_payment_id__gt=0), name="payment_open_renewal_unique",
            ),
            models.UniqueConstraint(fields=["provider", "provider_order"], name="payment_provider_order_unique"),
            models.UniqueConstraint(
                fields=["provider", "transaction_id"], name="payment_provider_transaction_unique",
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="payment_attempt_positive_amount"),
            models.CheckConstraint(
                condition=(
                    models.Q(status="paid", provider_order__isnull=False, transaction_id__isnull=False,
                             fulfilled_payment_id__isnull=False)
                    | models.Q(status__in=["open", "closed"], transaction_id__isnull=True,
                               fulfilled_payment_id__isnull=True)
                ),
                name="payment_attempt_result_consistent",
            ),
        ]
