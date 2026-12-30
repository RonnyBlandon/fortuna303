"""Vigencia y baja de planes adicionales con renovación manual."""
from django.db import transaction
from django.db.models import Q

from applications.users.models import User
from fortuna_303.business_time import business_date

from .environment import buyer_allowed, payment_environment, service_transactions
from .models import ForexPlanPayment, PaymentAttempt, PlanCancellation, StockPlanPayment
from .protocol import InvalidPayment


PLAN_NAMES = dict(PlanCancellation.Plan.choices)


def plan_history(user, plan):
    if plan in {PlanCancellation.Plan.START, PlanCancellation.Plan.ELEVATE}:
        return ForexPlanPayment.objects.filter(id_user=user, plan_type=plan)
    if plan == PlanCancellation.Plan.STOCK:
        return StockPlanPayment.objects.filter(id_user=user)
    raise InvalidPayment("Plan no válido.")


def latest_paid_plan(history):
    return service_transactions(history.filter(status="Pagado")).order_by("-expiration", "-pk").first()


def period_cancellation(user, plan, paid):
    if paid is None:
        return None
    return PlanCancellation.objects.filter(user=user, plan=plan, paid_payment_id=paid.pk).first()


def plan_registered(user, plan):
    history = plan_history(user, plan)
    paid = latest_paid_plan(history)
    cancellation = period_cancellation(user, plan, paid)
    if cancellation and cancellation.ends_on < business_date():
        # An ended membership never prevents a subsequent purchase.
        return history.filter(status="Pagar").exists()
    latest_effective = history.filter(status__in=("Pagado", "Reembolsado")).order_by("-expiration", "-pk").first()
    if latest_effective and latest_effective.status == "Reembolsado" and (not paid or paid.expiration < business_date()):
        return history.filter(status="Pagar").exists()
    return history.exclude(status__in=("Cancelado", "Reembolsado")).exists()


def plan_summary(user, plan):
    history = plan_history(user, plan)
    paid = latest_paid_plan(history)
    latest = history.order_by("-pk").first()
    if latest is None:
        return None
    cancellation = period_cancellation(user, plan, paid)
    pending = history.filter(status="Pagar").order_by("-pk").first() if not cancellation else None
    active = bool(paid and paid.expiration >= business_date() and buyer_allowed(user, payment_environment()))
    chosen = paid if active or cancellation else pending or latest
    return {
        "id": chosen.pk, "plan_type": plan, "plan_name": PLAN_NAMES[plan],
        "expiration": paid.expiration if active or cancellation else chosen.expiration,
        "status": chosen.status, "is_active": active, "needs_renewal": bool(pending and not active),
        "cancellation": cancellation, "can_cancel": bool(
            paid and not cancellation and user.is_active and buyer_allowed(user, payment_environment())
        ),
    }


def plan_attempts(user, plan):
    if plan == PlanCancellation.Plan.STOCK:
        services, payment_plan = ("stock-plan", "renewal-stock"), ""
    else:
        services, payment_plan = ("forex-plan", "renewal-forex"), plan
    return PaymentAttempt.objects.filter(user=user, service__in=services, plan=payment_plan)


@transaction.atomic
def cancel_additional_plan(user_id, plan):
    from .checkout import financial_review_query
    from applications.vps.notifications import notify_subscription_cancelled

    user = User.objects.select_for_update().get(pk=user_id, is_active=True)
    if not buyer_allowed(user, payment_environment()):
        raise InvalidPayment("Esta cuenta no está autorizada para gestionar el plan.")
    history = plan_history(user, plan)
    paid = latest_paid_plan(history)
    if paid is None:
        raise InvalidPayment("No hay un período pagado para ese plan.")
    if period_cancellation(user, plan, paid):
        return False
    if plan_attempts(user, plan).filter(Q(status=PaymentAttempt.Status.OPEN) | financial_review_query()).exists():
        raise InvalidPayment("Primero resuelve el intento de pago pendiente o en revisión.")
    # Do not alter paid invoices, even when the paid period has not yet ended.
    # An unpaid, uncaptured renewal generated at expiry is no longer payable.
    pending = history.filter(status="Pagar")
    if pending.exclude(payment_method="", transaction_id="", transaction_environment="unknown").exists():
        raise InvalidPayment("La renovación tiene datos de pago que requieren revisión.")
    cancellation = PlanCancellation.objects.create(user=user, plan=plan, paid_payment_id=paid.pk,
                                                    ends_on=paid.expiration)
    pending.update(status="Cancelado")
    transaction.on_commit(lambda: notify_subscription_cancelled(user, PLAN_NAMES[plan], ends_on=cancellation.ends_on))
    return True
