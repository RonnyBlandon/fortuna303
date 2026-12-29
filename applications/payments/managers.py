from decimal import Decimal
from django.db import models
from applications.payments.functions import expiration_vps
from fortuna_303.business_time import business_date

class VpsPaymentManager(models.Manager):
    """ Procedimientos para VpsPayment """

    def save_payment_vps(self, total: Decimal, id_user, payment_method: str, transaction_id: str, environment):
        date_now = business_date()
        expiration = expiration_vps(date_now)

        # guardamos en la base de datos
        payment = self.model(
            created_date=date_now,
            expiration=expiration,
            total=total,
            status='Pagado',
            id_user=id_user,
            payment_method=payment_method,
            transaction_id=transaction_id,
            transaction_environment=environment,
        )
        payment.save(using=self.db)
        return payment
    
    def vps_payments_by_user(self, id_user: int):
        payments = self.filter(id_user=id_user).order_by('-id')
        return payments

    def unpaid_vps_payments(self, id_user: int):
        payments = self.filter(id_user=id_user, status='Pagar')
        if payments:
            return True
        else:
            return False

    def vps_payments_by_status(self, status: str, id_user: int):
        payments = self.filter(status=status, id_user=id_user).order_by('-id')
        return payments


class TraderPaymentManager(models.Manager):
    """ Procedimientos para TraderPayment """

    _matching_owner = models.Q(id_management__id_user_id=models.F("id_user_id"))

    def with_consistent_owner(self):
        return self.filter(self._matching_owner)

    def with_conflicting_owner(self):
        return self.exclude(self._matching_owner)

    def trader_payments_by_management(self, id_management: int):
        payments = self.filter(id_management=id_management).order_by('-id')
        return payments

    def trader_payments_by_user(self, id_user: int):
        return self.with_consistent_owner().filter(id_user=id_user).order_by("-id")

    def unpaid_trader_payments(self, id_user: int):
        return self.with_consistent_owner().filter(id_user=id_user, status="Pagar").exists()

    def trader_payments_by_status(self, status: str):
        payments = self.filter(status=status).order_by('-id')
        return payments


class ForexPlanPaymentManager(models.Manager):
    """ Procedimientos para ForexPlanPayment """

    def save_payment_forex(self, total: Decimal, id_user, payment_method: str, transaction_id: str, plan_type: str, environment):
        date_now = business_date()
        from dateutil.relativedelta import relativedelta
        expiration = date_now + relativedelta(months=1)

        payment = self.model(
            created_date=date_now,
            expiration=expiration,
            total=total,
            status='Pagado',
            id_user=id_user,
            payment_method=payment_method,
            transaction_id=transaction_id,
            transaction_environment=environment,
            plan_type=plan_type
        )
        payment.save(using=self.db)
        return payment
    
    def forex_payments_by_user(self, id_user: int):
        payments = self.filter(id_user=id_user).order_by('-id')
        return payments

    def unpaid_forex_payments(self, id_user: int):
        payments = self.filter(id_user=id_user, status='Pagar')
        if payments:
            return True
        else:
            return False


class StockPlanPaymentManager(models.Manager):
    """ Procedimientos para StockPlanPayment """

    def save_payment_stock(self, total: Decimal, id_user, payment_method: str, transaction_id: str, environment):
        date_now = business_date()
        from dateutil.relativedelta import relativedelta
        expiration = date_now + relativedelta(years=1)

        payment = self.model(
            created_date=date_now,
            expiration=expiration,
            total=total,
            status='Pagado',
            id_user=id_user,
            payment_method=payment_method,
            transaction_id=transaction_id,
            transaction_environment=environment,
        )
        payment.save(using=self.db)
        return payment
    
    def stock_payments_by_user(self, id_user: int):
        payments = self.filter(id_user=id_user).order_by('-id')
        return payments

    def unpaid_stock_payments(self, id_user: int):
        payments = self.filter(id_user=id_user, status='Pagar')
        if payments:
            return True
        else:
            return False
