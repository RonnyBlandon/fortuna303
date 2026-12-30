"""Reembolsos completos y parciales, sin reescribir el cobro original."""
from decimal import Decimal, InvalidOperation
import logging
from urllib.parse import urlsplit
from uuid import UUID

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from applications.users.models import User
from applications.vps.models import AccountMt5, Mt5Action
from fortuna_303.business_time import business_date
from .environment import can_use_transaction, payment_environment, require_attempt_environment, service_transactions
from .models import PaymentAttempt, PaymentRefund, VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment
from .paypal import PayPalOrders
from .protocol import InvalidPayment, ProviderResponseError, valid_identifier

logger = logging.getLogger(__name__)
OPEN = ("requested", "pending", "review")
INVOICES = {
    "first-payment": VpsPayment, "renewal-vps": VpsPayment, "renewal-trader": TraderPayment,
    "forex-plan": ForexPlanPayment, "renewal-forex": ForexPlanPayment,
    "stock-plan": StockPlanPayment, "renewal-stock": StockPlanPayment,
}
VPS_SERVICES = ("first-payment", "renewal-vps")


def can_refund(user):
    return user.is_active and user.is_staff and user.is_superuser


def invoice_for_attempt(attempt, *, lock=False):
    require_attempt_environment(attempt)
    model = INVOICES.get(attempt.service)
    if (attempt.provider != "paypal" or attempt.status != PaymentAttempt.Status.PAID
            or not model or not attempt.fulfilled_payment_id or not valid_identifier(attempt.transaction_id)
            or attempt.financial_review):
        raise InvalidPayment("No hay una captura PayPal verificada para esta factura.")
    payments = model.objects.with_consistent_owner() if model is TraderPayment else model.objects.all()
    if lock:
        payments = payments.select_for_update()
    payment = payments.filter(pk=attempt.fulfilled_payment_id, id_user_id=attempt.user_id,
        status__in=("Pagado", "Reembolsado"), payment_method__iexact="Paypal",
        transaction_id=attempt.transaction_id, transaction_environment=attempt.environment,
        total=attempt.amount).first()
    if not payment or not can_use_transaction(payment):
        raise InvalidPayment("La factura no coincide con el cobro verificado.")
    if model is ForexPlanPayment and payment.plan_type != attempt.plan:
        raise InvalidPayment("El plan no coincide con el cobro.")
    return payment


def amount_value(value):
    try:
        value = Decimal(str(value))
        if not value.is_finite() or value <= 0 or value.quantize(Decimal("0.01")) != value:
            raise ValueError
        return value.quantize(Decimal("0.01"))
    except (ValueError, InvalidOperation, TypeError):
        raise InvalidPayment("Ingresa un importe positivo con hasta dos decimales.") from None


def refund_total(attempt):
    return attempt.refunds.filter(status="completed").aggregate(total=Sum("amount"))["total"] or Decimal("0.00")


def _history(payment):
    history = type(payment).objects.filter(id_user_id=payment.id_user_id)
    if isinstance(payment, ForexPlanPayment):
        history = history.filter(plan_type=payment.plan_type)
    return history


def _other_period_survives(payment):
    # Another paid period, current or subsequent, must not be revoked by this refund.
    if isinstance(payment, TraderPayment):
        return True
    return service_transactions(_history(payment).filter(status="Pagado").exclude(pk=payment.pk)).filter(
        Q(expiration__gte=business_date()) | Q(expiration__gte=payment.expiration)).exists()


def _pending_renewals(payment):
    if isinstance(payment, TraderPayment):
        return type(payment).objects.none(), PaymentAttempt.objects.none()
    service = {VpsPayment: "renewal-vps", ForexPlanPayment: "renewal-forex",
               StockPlanPayment: "renewal-stock"}[type(payment)]
    pending = _history(payment).filter(status="Pagar", created_date=payment.expiration)
    attempts = PaymentAttempt.objects.filter(user_id=payment.id_user_id, service=service,
                                             target_payment_id__in=pending.values("pk"))
    return pending, attempts


def _has_unresolved_renewal(payment):
    from .checkout import financial_review_query
    _, attempts = _pending_renewals(payment)
    return attempts.filter(Q(status=PaymentAttempt.Status.OPEN) | financial_review_query()).exists()


def reserve_refund(attempt_id, *, request_id, actor, amount, reason):
    if not can_refund(actor):
        raise InvalidPayment("Solo un administrador autorizado puede reembolsar.")
    try:
        request_id = UUID(str(request_id))
    except (ValueError, TypeError):
        raise InvalidPayment("Solicitud de reembolso no válida.") from None
    amount = amount_value(amount)
    reason = str(reason or "").strip()
    if not reason or len(reason) > 255:
        raise InvalidPayment("Indica el motivo del reembolso (máximo 255 caracteres).")
    owner = PaymentAttempt.objects.values_list("user_id", flat=True).get(pk=attempt_id)
    with transaction.atomic():
        User.objects.select_for_update().get(pk=owner)
        attempt = PaymentAttempt.objects.select_for_update().select_related("user").get(pk=attempt_id)
        invoice = invoice_for_attempt(attempt, lock=True)
        existing = PaymentRefund.objects.filter(pk=request_id).first()
        if existing:
            if (existing.attempt_id != attempt.pk or existing.actor_id != actor.pk
                    or existing.amount != amount or existing.reason != reason):
                raise InvalidPayment("La solicitud ya corresponde a otro reembolso.")
            return existing, False
        if attempt.refunds.filter(status__in=OPEN).exists():
            raise InvalidPayment("Primero concilia el reembolso anterior.")
        remaining = attempt.amount - refund_total(attempt)
        if amount > remaining or invoice.status == "Reembolsado":
            raise InvalidPayment("El importe supera el saldo reembolsable.")
        if amount == remaining and not _other_period_survives(invoice) and _has_unresolved_renewal(invoice):
            raise InvalidPayment("Primero resuelve el pago de renovación pendiente o en revisión.")
        refund = PaymentRefund.objects.create(pk=request_id, attempt=attempt, actor=actor, amount=amount, reason=reason)
    return refund, True


def _capture_id(data):
    ids = set()
    for link in data.get("links") or []:
        if not isinstance(link, dict) or link.get("rel") != "up":
            continue
        parts = urlsplit(link.get("href", ""))
        prefix = "/v2/payments/captures/"
        if (parts.scheme == "https" and parts.hostname in (
                "api.paypal.com", "api-m.paypal.com", "api.sandbox.paypal.com", "api-m.sandbox.paypal.com")
                and parts.path.startswith(prefix) and valid_identifier(parts.path[len(prefix):])):
            ids.add(parts.path[len(prefix):])
    if len(ids) != 1:
        raise InvalidPayment("El proveedor no identificó la captura original.")
    return ids.pop()


def refund_disconnect_due(user):
    """Only a confirmed refund ending VPS access can trigger remote suspension."""
    if user.subscriber:
        return False
    ids = PaymentRefund.objects.filter(attempt__user=user, attempt__service__in=VPS_SERVICES,
        attempt__environment=payment_environment(), status="completed").values("attempt__fulfilled_payment_id")
    return service_transactions(VpsPayment.objects.filter(id_user=user, status="Reembolsado", pk__in=ids)).exists()


def _disconnect_refunded_vps(refund_id, user_id):
    from scripts_de_fortuna303.funtions_payment import suspend_user
    try:
        suspend_user(user_id, Mt5Action.Kind.VPS, business_date())
    except Exception:
        logger.warning("Desconexión por reembolso pendiente de conciliación.")
    if AccountMt5.objects.filter(id_user=user_id, status="1").exists():
        PaymentRefund.objects.filter(pk=refund_id).update(
            review_note="Acceso local finalizado; desconexión MT5 pendiente de confirmar.")


def _end_entitlement(refund, payment, user):
    if isinstance(payment, TraderPayment) or _other_period_survives(payment):
        return
    pending, attempts = _pending_renewals(payment)
    from .checkout import financial_review_query
    unresolved = attempts.filter(Q(status=PaymentAttempt.Status.OPEN) | financial_review_query())
    pending.filter(payment_method="", transaction_id="", transaction_environment="unknown").exclude(
        pk__in=unresolved.values("target_payment_id")).update(status="Cancelado")
    if unresolved.exists():
        refund.review_note = "Renovación anterior pendiente de conciliación."
    if isinstance(payment, VpsPayment):
        from .products import outstanding_mt5
        user.subscriber = False
        user.due_payments = outstanding_mt5(user)
        user.save(update_fields=["subscriber", "due_payments"])
        AccountMt5.objects.filter(id_user=user).update(reconnect=False)
        # Use the existing suspension mechanism, never invent remote account state.
        transaction.on_commit(lambda: _disconnect_refunded_vps(refund.pk, user.pk), robust=True)


def reconcile_refund(refund_id, *, paypal, expected_attempt_id=None):
    data = paypal.refund_details(refund_id)
    capture_id = _capture_id(data)
    attempt = PaymentAttempt.objects.select_related("user").filter(provider="paypal", transaction_id=capture_id).first()
    if attempt is None:
        if expected_attempt_id:
            raise InvalidPayment("El reembolso no pertenece al pago.")
        return None
    if expected_attempt_id and attempt.pk != expected_attempt_id:
        raise InvalidPayment("El reembolso no pertenece al pago.")
    invoice_for_attempt(attempt)
    paypal.verify_refund_capture(attempt)
    amount = amount_value(data.get("amount", {}).get("value"))
    if data.get("amount", {}).get("currency_code") != "USD":
        raise InvalidPayment("Moneda distinta del pago original.")
    remote_status = data.get("status")
    if remote_status not in {"COMPLETED", "PENDING", "FAILED", "CANCELLED"}:
        raise InvalidPayment("Estado PayPal desconocido.")
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=attempt.user_id)
        attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
        payment = invoice_for_attempt(attempt, lock=True)
        refund = PaymentRefund.objects.filter(provider_refund_id=refund_id).first()
        invoice_id = data.get("invoice_id") or ""
        if refund is None and invoice_id.startswith("F303R-"):
            try:
                refund = PaymentRefund.objects.filter(pk=UUID(invoice_id[6:])).first()
            except ValueError:
                raise InvalidPayment("Referencia de reembolso inválida.") from None
            if not refund:
                raise InvalidPayment("La solicitud de reembolso no existe.")
        if refund is None:
            refund = PaymentRefund.objects.create(attempt=attempt, amount=amount, reason="Reembolso emitido en PayPal",
                                                   provider_refund_id=refund_id, status="pending")
        elif (refund.attempt_id != attempt.pk or refund.amount != amount
              or refund.provider_refund_id not in (None, refund_id)):
            raise InvalidPayment("Los datos de la devolución no coinciden con la solicitud.")
        if refund.provider_refund_id is None:
            refund.provider_refund_id = refund_id
            refund.save(update_fields=["provider_refund_id"])
        if refund.status == "completed":
            return refund
        if remote_status == "COMPLETED":
            accumulated = refund_total(attempt) + amount
            if accumulated > payment.total:
                refund.status = "review"
                refund.review_note = "Total devuelto superior al cobro local."
            else:
                refund.status = "completed"
                refund.completed_at = timezone.now()
                refund.review_note = ""
                if accumulated == payment.total:
                    payment.status = "Reembolsado"
                    payment.save(update_fields=["status"])
                    _end_entitlement(refund, payment, user)
                transaction.on_commit(lambda: notify_refund(refund.pk), robust=True)
        else:
            refund.status = "pending" if remote_status == "PENDING" else "failed"
            refund.review_note = ""
        refund.save(update_fields=["status", "completed_at", "review_note"])
        return refund


def submit_refund(refund):
    if refund.status != "requested" or refund.provider_refund_id:
        return refund
    if not PaymentRefund.objects.filter(pk=refund.pk, status="requested").update(status="pending"):
        return PaymentRefund.objects.get(pk=refund.pk)
    try:
        client = PayPalOrders()
    except Exception:
        PaymentRefund.objects.filter(pk=refund.pk, status="pending").update(
            status="failed", review_note="Configuración PayPal no disponible; no se solicitó reembolso.")
        return PaymentRefund.objects.get(pk=refund.pk)
    with client as paypal:
        try:
            invoice_for_attempt(refund.attempt)
            capture, existing = paypal.verify_refund_capture(refund.attempt)
            known = set(refund.attempt.refunds.filter(status="completed").values_list("provider_refund_id", flat=True))
            if capture["status"] == "REFUNDED" or any(r.get("id") not in known for r in existing if r.get("status") != "FAILED"):
                raise InvalidPayment("Primero concilia las devoluciones existentes.")
        except Exception as exc:
            logger.warning("Reembolso no solicitado: %s", type(exc).__name__)
            PaymentRefund.objects.filter(pk=refund.pk, status="pending").update(
                status="failed", review_note="No se solicitó devolución; comprueba captura y reembolsos existentes.")
            return PaymentRefund.objects.get(pk=refund.pk)
        try:
            remote_id = paypal.refund_capture(refund)
            current = PaymentRefund.objects.get(pk=refund.pk)
            if current.provider_refund_id not in (None, remote_id):
                raise InvalidPayment("Identidad remota de reembolso contradictoria.")
            PaymentRefund.objects.filter(pk=refund.pk, provider_refund_id__isnull=True).update(provider_refund_id=remote_id)
            return reconcile_refund(remote_id, paypal=paypal, expected_attempt_id=refund.attempt_id)
        except Exception as exc:
            if isinstance(exc, ProviderResponseError) and exc.outcome == "authentication_error":
                if PaymentRefund.objects.filter(pk=refund.pk, status="pending", provider_refund_id__isnull=True).update(
                        status="failed", review_note="PayPal rechazó la autorización. No emitió ID de reembolso."):
                    return PaymentRefund.objects.get(pk=refund.pk)
            logger.warning("Reembolso pendiente de conciliación: %s", type(exc).__name__)
            PaymentRefund.objects.filter(pk=refund.pk).exclude(status="completed").update(
                status="review", review_note="Resultado incierto. Verifica el ID en PayPal antes de repetir.")
            return PaymentRefund.objects.get(pk=refund.pk)


def notify_refund(refund_id):
    from .notifications import send_refund_notice
    for field, admin in (("customer_mail", False), ("admin_mail", True)):
        if not PaymentRefund.objects.filter(pk=refund_id, status="completed", **{field: "pending"}).update(
                **{field: "sending"}):
            continue
        try:
            refund = PaymentRefund.objects.select_related("attempt__user").get(pk=refund_id)
            if not send_refund_notice(refund, admin=admin):
                raise ValueError("Correo no aceptado.")
        except Exception as exc:
            logger.warning("Aviso de reembolso no entregado: %s", type(exc).__name__)
            PaymentRefund.objects.filter(pk=refund_id).update(**{field: "failed"})
        else:
            PaymentRefund.objects.filter(pk=refund_id).update(**{field: "sent"})
