import uuid

from django.db import models
from applications.users.models import User
from applications.vps.models import AccountManagement
from .environment import PaymentEnvironment, buyer_allowed, payment_environment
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
    transaction_environment = models.CharField(max_length=9, choices=PaymentEnvironment, default=PaymentEnvironment.UNKNOWN, editable=False)
    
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
    transaction_environment = models.CharField(max_length=9, choices=PaymentEnvironment, default=PaymentEnvironment.UNKNOWN, editable=False)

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
    transaction_environment = models.CharField(max_length=9, choices=PaymentEnvironment, default=PaymentEnvironment.UNKNOWN, editable=False)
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
    transaction_environment = models.CharField(max_length=9, choices=PaymentEnvironment, default=PaymentEnvironment.UNKNOWN, editable=False)
    
    objects = StockPlanPaymentManager()

    def __str__(self):
        return str(self.id) + ' - ' + str(self.created_date) + ' - ' + str(self.expiration) + ' - ' + self.status


STRIPE_CONFIRMED_CLOSURES = {
    "cancelled", "rejected", "insufficient_funds", "card_declined", "expired_card", "invalid_method", "not_created",
}


class PaymentAttempt(models.Model):
    class Provider(models.TextChoices):
        PAYPAL = "paypal", "Paypal"
        STRIPE = "stripe", "Stripe"

    class Status(models.TextChoices):
        OPEN = "open", "Abierto"
        PAID = "paid", "Pagado"
        CLOSED = "closed", "Cerrado"

    class BuyerDisposition(models.TextChoices):
        CANCELLED = "cancelled", "Cancelación solicitada"
        FUNDING_DECLINED = "funding_declined", "Financiación rechazada"
        RESUMED = "resumed", "Continuación solicitada"
        REAPPROVAL = "reapproval", "Enlace de nueva aprobación entregado"
        FINALIZING = "finalizing", "Finalización solicitada"
        LEGACY_REVIEW = "legacy_review", "Cierre histórico por comprobar"

    class CaptureTracking(models.TextChoices):
        UNKNOWN = "unknown", "Historial de captura sin verificar"
        READY = "ready", "Sin solicitud de captura"
        REQUESTED = "requested", "Captura solicitada"
        PENDING = "pending", "Captura pendiente en PayPal"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.PROTECT)
    provider = models.CharField(max_length=6, choices=Provider)
    environment = models.CharField(max_length=9, choices=PaymentEnvironment, default=PaymentEnvironment.UNKNOWN, editable=False)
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
    conflicting_transaction_id = models.CharField(max_length=255, blank=True, default="")
    fulfilled_payment_id = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    return_started_at = models.DateTimeField(null=True, blank=True)
    return_cycles = models.PositiveSmallIntegerField(default=0)
    return_outcome = models.CharField(max_length=24, blank=True, default="")
    buyer_disposition = models.CharField(max_length=16, choices=BuyerDisposition, blank=True, default="")
    cancellation_checked_at = models.DateTimeField(null=True, blank=True)
    recovery_checked_at = models.DateTimeField(null=True, blank=True)
    capture_tracking = models.CharField(max_length=9, choices=CaptureTracking, default=CaptureTracking.READY)
    capture_requested_at = models.DateTimeField(null=True, blank=True)
    simulated_order_status = models.CharField(max_length=10, blank=True, editable=False)

    @property
    def retired_provider_review(self):
        return self.provider == self.Provider.STRIPE and (
            self.status == self.Status.OPEN
            or (self.status == self.Status.CLOSED and self.return_outcome not in STRIPE_CONFIRMED_CLOSURES)
        )

    @property
    def environment_matches(self):
        return self.environment != PaymentEnvironment.UNKNOWN and self.environment == payment_environment()

    @property
    def operational_environment(self):
        return self.environment_matches and buyer_allowed(self.user, self.environment)

    @property
    def financial_review(self):
        return (
            self.retired_provider_review or self.return_outcome == "financial_conflict"
            or self.buyer_disposition == self.BuyerDisposition.LEGACY_REVIEW
            or (self.status == self.Status.OPEN and not self.environment_matches)
        )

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



class PlanCancellation(models.Model):
    """Baja solicitada para un período ya pagado, sin modificar su factura."""
    class Plan(models.TextChoices):
        START = "inicio", "Paquete Inicio"
        ELEVATE = "elevate", "Paquete Elevate"
        STOCK = "stock", "Paquete Anual"

    user = models.ForeignKey(User, on_delete=models.PROTECT)
    plan = models.CharField(max_length=7, choices=Plan)
    paid_payment_id = models.PositiveBigIntegerField()
    ends_on = models.DateField()
    requested_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "plan", "paid_payment_id"], name="plan_cancellation_once_per_payment")
        ]

class PaymentRefund(models.Model):
    """One refund request linked to the original verified PayPal capture."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attempt = models.ForeignKey(PaymentAttempt, related_name="refunds", on_delete=models.PROTECT)
    actor = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=9, decimal_places=2)
    reason = models.CharField(max_length=255)
    status = models.CharField(max_length=12, default="requested", db_index=True)
    provider_refund_id = models.CharField(max_length=255, null=True, blank=True, unique=True)
    review_note = models.CharField(max_length=255, blank=True)
    customer_mail = models.CharField(max_length=12, default="pending")
    admin_mail = models.CharField(max_length=12, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name="fortuna_refund_positive")]

    def __str__(self):
        return f"{self.attempt.reference} - {self.amount} USD - {self.status}"
