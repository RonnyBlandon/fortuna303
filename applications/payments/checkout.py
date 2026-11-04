
import logging
from datetime import timedelta

import stripe
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from applications.users.models import User
from applications.vps.models import AccountMt5

from . import stripe as stripe_checkout
from .models import PaymentAttempt, VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment
from .notifications import notify_payment
from .paypal import PayPalOrders
from .products import quote, renewal, validate_eligibility
from .protocol import InvalidPayment, ProviderUnavailable, valid_identifier


logger = logging.getLogger(__name__)
PROVIDER_ERRORS = (ProviderUnavailable, stripe.StripeError)
PAYMENT_MODELS = (VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment)


@transaction.atomic
def reserve(user_id, service, plan, payment_id, provider):
    user = User.objects.select_for_update().get(pk=user_id)
    details = quote(user, service, plan, payment_id, lock=True)
    slot = {
        "service": service, "status": PaymentAttempt.Status.OPEN,
        "target_payment_id": details.payment.pk if details.payment else 0,
    }
    if not details.payment:
        slot.update(user=user, plan=details.plan)
    attempt, _ = PaymentAttempt.objects.get_or_create(**slot, defaults={
        "user": user, "provider": provider, "plan": details.plan,
        "amount": details.amount, "description": details.description,
        "target_expiration": details.expiration if details.payment else None,
        "target_management_id": getattr(details.payment, "id_management_id", None),
    })
    if attempt.user_id != user.pk:
        raise InvalidPayment("El intento abierto pertenece a otro usuario y requiere revisión.")
    verify_target(attempt, user, lock=True)
    return attempt


def verify_target(attempt, user, *, lock=False):
    if not user.is_active:
        raise InvalidPayment("El usuario no está activo.")
    if attempt.target_payment_id:
        payment = renewal(user, attempt.service, attempt.target_payment_id, lock=lock)
        if (
            payment.total != attempt.amount
            or payment.expiration != attempt.target_expiration
            or getattr(payment, "plan_type", "") != attempt.plan
            or getattr(payment, "id_management_id", None) != attempt.target_management_id
        ):
            raise InvalidPayment("El importe pendiente cambió después de iniciar el pago.")
        return payment
    validate_eligibility(user, attempt.service, attempt.plan)
    return None


@transaction.atomic
def bind_order(attempt, order_id):
    current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
    if current.provider_order and current.provider_order != order_id:
        raise InvalidPayment("El proveedor devolvió otra orden para el mismo intento.")
    if not current.provider_order:
        try:
            current.provider_order = order_id
            current.save(update_fields=["provider_order"])
        except IntegrityError as error:
            if getattr(error.__cause__.diag, "constraint_name", None) != "payment_provider_order_unique":
                raise
            raise InvalidPayment("La orden del proveedor ya pertenece a otro intento.") from error
    attempt.provider_order = order_id


def record_result(attempt, result, reference):
    if result == PaymentAttempt.Status.OPEN:
        return result
    try:
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=attempt.user_id)
            current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
            if current.provider_order != attempt.provider_order or not current.provider_order:
                raise InvalidPayment("Falta vincular la orden con el intento.")
            if current.status == PaymentAttempt.Status.PAID:
                if result == PaymentAttempt.Status.PAID and current.transaction_id != reference:
                    raise InvalidPayment("La transacción difiere de la acreditación previa.")
                return current.status
            if current.status == PaymentAttempt.Status.CLOSED:
                if result == PaymentAttempt.Status.PAID:
                    raise InvalidPayment("Se recibió un cobro para un intento cerrado.")
                return current.status
            if result == PaymentAttempt.Status.PAID:
                apply_payment(current, user, reference)
            current.status = result
            current.save(update_fields=["status", "transaction_id", "fulfilled_payment_id"])
            return current.status
    except IntegrityError as error:
        if getattr(error.__cause__.diag, "constraint_name", None) != "payment_provider_transaction_unique":
            raise
        raise InvalidPayment("La transacción ya fue acreditada a otro intento.") from error


def apply_payment(attempt, user, reference):
    if not valid_identifier(reference):
        raise InvalidPayment("La transacción no tiene una referencia válida.")
    method = attempt.provider.capitalize()
    if any(model.objects.filter(payment_method__iexact=method, transaction_id=reference).exists()
           for model in PAYMENT_MODELS):
        raise InvalidPayment("La transacción ya está registrada en el historial.")
    payment = verify_target(attempt, user, lock=True)
    if payment:
        payment.status = "Pagado"
        payment.payment_method = method
        payment.transaction_id = reference
        payment.save(update_fields=["status", "payment_method", "transaction_id"])
        if isinstance(payment, (VpsPayment, TraderPayment)):
            if not (
                VpsPayment.objects.filter(id_user=user, status="Pagar").exists()
                or TraderPayment.objects.filter(id_user=user, status="Pagar").exists()
            ):
                AccountMt5.objects.filter(id_user=user, status="0").update(reconnect=True)
    elif attempt.service == "first-payment":
        payment = VpsPayment.objects.save_payment_vps(attempt.amount, user, method, reference)
        user.subscriber = True
        user.save(update_fields=["subscriber"])
    elif attempt.service == "forex-plan":
        payment = ForexPlanPayment.objects.save_payment_forex(attempt.amount, user, method, reference, attempt.plan)
    else:
        payment = StockPlanPayment.objects.save_payment_stock(attempt.amount, user, method, reference)
    attempt.transaction_id = reference
    attempt.fulfilled_payment_id = payment.pk
    transaction.on_commit(lambda: notify_payment(payment))


def prepare_stripe(attempt):
    if not attempt.provider_customer:
        customer = stripe_checkout.stripe_customer(attempt.user_id)
        PaymentAttempt.objects.filter(pk=attempt.pk, provider_customer="").update(provider_customer=customer)
        attempt.refresh_from_db(fields=["provider_customer", "provider_order"])
    return attempt


def checkout_link(attempt, *, allow_create):
    if not attempt.provider_order and (
        not allow_create or timezone.now() - attempt.created_at >= timedelta(hours=5)
    ):
        raise ProviderUnavailable("El intento necesita conciliación antes de abrir otro pago.")

    if attempt.provider == PaymentAttempt.Provider.PAYPAL:
        with PayPalOrders() as paypal:
            if attempt.provider_order:
                order = paypal.order(attempt.provider_order)
            else:
                order = paypal.create_order(attempt)
                if not order.get("purchase_units"):
                    order = paypal.order(order.get("id"))
            unit = paypal.validate_order(attempt, order)
            bind_order(attempt, order["id"])
            state = record_result(attempt, *paypal.capture_result(attempt, order, unit))
            if state != PaymentAttempt.Status.OPEN:
                return state, None
            if order.get("status") in {"APPROVED", "COMPLETED"}:
                return state, reverse("payments_app:paypal_confirmation") + "?token=" + attempt.provider_order
            return state, paypal.approval_url(order)

    prepare_stripe(attempt)
    session = (stripe_checkout.retrieve_session(attempt.provider_order) if attempt.provider_order
               else stripe_checkout.create_session(attempt))
    stripe_checkout.validate_session(attempt, session)
    bind_order(attempt, session["id"])
    state = record_result(attempt, *stripe_checkout.session_result(session))
    link = stripe_checkout.session_url(session) if state == PaymentAttempt.Status.OPEN and session["status"] == "open" else None
    return state, link


def start_checkout(user_id, service, plan, payment_id, provider):
    attempt = reserve(user_id, service, plan, payment_id, provider)
    same_provider = attempt.provider == provider
    state, link = checkout_link(attempt, allow_create=same_provider)
    if state == PaymentAttempt.Status.CLOSED:
        attempt = reserve(user_id, service, plan, payment_id, provider)
        state, link = checkout_link(attempt, allow_create=attempt.provider == provider)
    if state == PaymentAttempt.Status.OPEN and attempt.provider != provider:
        raise InvalidPayment("Hay un pago abierto para este servicio con otro proveedor.")
    return state, link


def reconcile_paypal(attempt, paypal, *, capture=False):
    if attempt.status != PaymentAttempt.Status.OPEN:
        return attempt.status
    order = paypal.order(attempt.provider_order)
    unit = paypal.validate_order(attempt, order)
    if capture and order.get("status") == "APPROVED":
        user = User.objects.get(pk=attempt.user_id)
        verify_target(attempt, user)
        try:
            paypal.capture(attempt)
        except ProviderUnavailable:
            # Una respuesta perdida puede ocultar una captura exitosa.
            order = paypal.order(attempt.provider_order)
            unit = paypal.validate_order(attempt, order)
            if order.get("status") == "APPROVED":
                raise
        else:
            order = paypal.order(attempt.provider_order)
            unit = paypal.validate_order(attempt, order)
    return record_result(attempt, *paypal.capture_result(attempt, order, unit))
