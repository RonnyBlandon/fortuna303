from django.db import models
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from .managers import UserManager
from fortuna_303.business_time import business_date

class Level(models.Model):
    account_level = models.CharField('Nivel', max_length=20)
    min_balance = models.DecimalField('Balance Minimo', max_digits=10, decimal_places=2)
    max_balance = models.DecimalField('Balance Maximo', max_digits=10, decimal_places=2)
    price = models.DecimalField('Precio', max_digits=6, decimal_places=2)

    def __str__(self):
        return str(self.id) + ' - ' + self.account_level + ' ' + str(self.max_balance) + ' - ' + str(self.price)


class User(AbstractBaseUser, PermissionsMixin):
    
    name = models.CharField('Nombre', max_length=20)
    last_name = models.CharField('Apellido', max_length=20)
    email = models.EmailField('Correo Electronico', max_length=60, unique=True)
    level = models.ForeignKey(Level, on_delete=models.CASCADE)
    subscriber = models.BooleanField('Suscriptor')
    due_payments = models.BooleanField('¿Tiene pagos vencidos?')
    id_customer_stripe = models.CharField('ID customer stripe', max_length=255, blank=True, null=True)
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=False)
    sandbox_buyer = models.BooleanField(default=False, editable=False)

    class Meta:
        unique_together = ('email',)
    
    USERNAME_FIELD = 'email'

    REQUIRED_FIELDS = ['name', 'last_name', 'level']

    objects = UserManager()

    def __str__(self):
        return str(self.id) + ' - ' + self.name + ' ' + self.last_name + ' - ' + self.email

    def get_full_name(self):
        return self.name + " " + self.last_name

    @property
    def has_active_forex(self):
        from applications.payments.environment import buyer_allowed, payment_environment, service_transactions
        from applications.payments.models import ForexPlanPayment
        if not buyer_allowed(self, payment_environment()):
            return False
        last_payment = service_transactions(ForexPlanPayment.objects.filter(
            id_user=self.id,
            status='Pagado'
        )).order_by('-expiration').first()
        if last_payment:
            return last_payment.expiration >= business_date()
        return False

    @property
    def forex_plan_info(self):
        from applications.payments.environment import can_use_transaction
        from applications.payments.models import ForexPlanPayment
        payments = ForexPlanPayment.objects.filter(
            id_user=self.id
        ).order_by('-created_date')
        
        result = []
        seen_plans = set()
        
        for payment in payments:
            if payment.plan_type not in seen_plans:
                seen_plans.add(payment.plan_type)
                result.append({
                    'id': payment.id,
                    'plan_type': payment.plan_type,
                    'plan_name': payment.get_plan_type_display(),
                    'expiration': payment.expiration,
                    'status': payment.status,
                    'is_active': payment.status == 'Pagado' and can_use_transaction(payment) and payment.expiration >= business_date(),
                    'needs_renewal': payment.status == 'Pagar'
                })
        
        return result if result else None

    @property
    def has_forex_inicio_active(self):
        from applications.payments.models import ForexPlanPayment
        return ForexPlanPayment.objects.filter(
            id_user=self.id,
            plan_type='inicio'
        ).exclude(status='Cancelado').exists()

    @property
    def has_forex_elevate_active(self):
        from applications.payments.models import ForexPlanPayment
        return ForexPlanPayment.objects.filter(
            id_user=self.id,
            plan_type='elevate'
        ).exclude(status='Cancelado').exists()

    @property
    def has_stock_active(self):
        from applications.payments.models import StockPlanPayment
        return StockPlanPayment.objects.filter(
            id_user=self.id
        ).exclude(status='Cancelado').exists()

    @property
    def stock_plan_info(self):
        from applications.payments.environment import can_use_transaction
        from applications.payments.models import StockPlanPayment
        last_payment = StockPlanPayment.objects.filter(
            id_user=self.id
        ).order_by('-created_date').first()
        if last_payment:
            return {
                'id': last_payment.id,
                'expiration': last_payment.expiration,
                'status': last_payment.status,
                'is_active': last_payment.status == 'Pagado' and can_use_transaction(last_payment) and last_payment.expiration >= business_date(),
                'needs_renewal': last_payment.status == 'Pagar'
            }
        return None


class VerificationCode(models.Model):
    class Purpose(models.TextChoices):
        ACTIVATION = "activation", "Activación"
        RESET = "reset", "Recuperación"

    user = models.OneToOneField(User, on_delete=models.CASCADE)
    purpose = models.CharField(max_length=10, choices=Purpose)
    request_id = models.UUIDField()
    digest = models.CharField(max_length=64)
    issued_at = models.DateTimeField()
    failures = models.PositiveSmallIntegerField(default=0)
