
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.db.models import Exists, OuterRef

from applications.vps.models import AccountManagement

from .functions import expiration_vps
from .models import VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment
from .protocol import InvalidPayment


RENEWALS = {
    "renewal-vps": VpsPayment,
    "renewal-trader": TraderPayment,
    "renewal-forex": ForexPlanPayment,
    "renewal-stock": StockPlanPayment,
}
TITLES = {
    "first-payment": "Detalles de pago - VPS + Copytrading",
    "renewal-vps": "Detalles de pago - Renovacion VPS",
    "renewal-trader": "Detalles de pago - Gestion MT5",
    "forex-plan": "Detalles de pago - Plan Forex",
    "stock-plan": "Detalles de pago - Plan Bolsa de Valores",
    "renewal-forex": "Detalles de pago - Renovacion Plan Forex",
    "renewal-stock": "Detalles de pago - Renovacion Plan Stock",
}
FOREX = {
    "inicio": (87, "Paquete Inicio - Senales automatizadas generadas por bot de trading."),
    "elevate": (97, "Paquete Elevate - Senales enviadas por trader profesional."),
}


def pending_payments(model, user):
    payments = model.objects.filter(id_user=user, status="Pagar", payment_method="", transaction_id="")
    if model is TraderPayment:
        payments = payments.filter(id_management__id_user=user)
        period = {"id_management__end_date": OuterRef("id_management__end_date"), "id_management__id_user": user}
    else:
        period = {"created_date": OuterRef("created_date"), "expiration": OuterRef("expiration")}
    confirmed = model.objects.filter(id_user=user, status="Pagado", **period)
    return payments.filter(~Exists(confirmed))


def outstanding_mt5(user):
    return pending_payments(VpsPayment, user).exists() or pending_payments(TraderPayment, user).exists()


@dataclass(frozen=True)
class Quote:
    amount: Decimal
    description: str
    expiration: date
    plan: str = ""
    payment: object = None


def renewal(user, service, payment_id, *, lock=False):
    model = RENEWALS.get(service)
    if (
        model is None or not re.fullmatch(r"[1-9][0-9]{0,18}", str(payment_id))
        or int(payment_id) > 2**63 - 1
    ):
        raise InvalidPayment("Importe pendiente inválido.")
    payments = model.objects.filter(pk=payment_id, id_user=user, status="Pagar")
    if lock:
        payments = payments.select_for_update()
    payment = payments.first()
    if payment is None or payment.payment_method or payment.transaction_id:
        raise InvalidPayment("Importe pendiente no disponible.")
    if isinstance(payment, TraderPayment):
        managements = AccountManagement.objects.filter(pk=payment.id_management_id, id_user=user)
        if lock:
            managements = managements.select_for_update()
        if not managements.exists():
            raise InvalidPayment("El titular de la gestión no coincide con el del importe.")
    return payment


def validate_eligibility(user, service, plan):
    if not user.is_active:
        raise InvalidPayment("El usuario no está activo.")
    if service == "first-payment":
        if user.subscriber or VpsPayment.objects.filter(id_user=user, status="Pagar").exists():
            raise InvalidPayment("El usuario ya tiene una suscripción o un importe VPS pendiente.")
    elif service == "forex-plan" and plan in FOREX:
        if ForexPlanPayment.objects.filter(id_user=user, plan_type=plan).exclude(status="Cancelado").exists():
            raise InvalidPayment("Este plan Forex ya se encuentra registrado.")
    elif service == "stock-plan":
        if StockPlanPayment.objects.filter(id_user=user).exclude(status="Cancelado").exists():
            raise InvalidPayment("El plan Stock ya se encuentra registrado.")
    else:
        raise InvalidPayment("Servicio o plan inválido.")


def quote(user, service, plan, payment_id, *, lock=False):
    if not user.is_active:
        raise InvalidPayment("El usuario no está activo.")
    if service in RENEWALS:
        payment = renewal(user, service, payment_id, lock=lock)
        plan = getattr(payment, "plan_type", "")
        if service == "renewal-trader":
            description = f"Gestion de cuenta de metatrader5 del {payment.created_date} al {payment.expiration}"
        elif service == "renewal-vps":
            description = "Renovacion mensual - VPS + Copytrading"
        elif service == "renewal-stock":
            description = "Renovacion anual - Plan Stock"
        elif plan in FOREX:
            description = f"Renovacion mensual - Plan Forex {plan.title()}"
        else:
            raise InvalidPayment("El plan Forex requiere revisión.")
        details = Quote(payment.total, description, payment.expiration, plan, payment)
    else:
        if payment_id not in (None, ""):
            raise InvalidPayment("El alta no acepta un importe previo.")
        validate_eligibility(user, service, plan)
        today = date.today()
        if service == "first-payment":
            details = Quote(user.level.price, "Servicio mensual vps para metatrader 5 y uso del sistema copytrading.",
                            expiration_vps(today))
        elif service == "forex-plan":
            amount, description = FOREX[plan]
            details = Quote(Decimal(amount), description, today + relativedelta(months=1), plan)
        else:
            details = Quote(Decimal(797), "Paquete Anual - Servicio anual de senales para bolsa de valores.",
                            today + relativedelta(years=1))
    if not details.amount.is_finite() or details.amount <= 0:
        raise InvalidPayment("Importe inválido.")
    return details
