
import logging

from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from applications.users.function import create_mail, notification_admin_by_mail, attach_payment_logo

from .environment import buyer_allowed, can_use_transaction, payment_environment
from .models import ForexPlanPayment, StockPlanPayment, TraderPayment
from .protocol import TraderPaymentOwnershipConflict


logger = logging.getLogger(__name__)


def payment_context(payment, *, admin=False, confirmed_at=None):
    if isinstance(payment, TraderPayment) and not TraderPayment.objects.with_consistent_owner().filter(
        pk=payment.pk, id_user_id=payment.id_user_id, id_management_id=payment.id_management_id,
    ).exists():
        raise TraderPaymentOwnershipConflict()

    user = payment.id_user
    context = {
        "id_payment": payment.pk, "name": user.get_full_name(), "status": payment.status,
        "created_date": payment.created_date, "expiration": payment.expiration, "price": payment.total,
        "transaction_id": payment.transaction_id,
        "payment_method": payment.get_payment_method_display(),
        "transaction_environment": payment.get_transaction_environment_display(),
    }
    if isinstance(payment, TraderPayment):
        service = "GESTION DE CUENTAS MT5"
        context["id_management"] = payment.id_management_id
    elif isinstance(payment, ForexPlanPayment):
        service = f"FOREX PLAN - {payment.get_plan_type_display()}"
    elif isinstance(payment, StockPlanPayment):
        service = "STOCK PLAN - PAQUETE ANUAL"
    else:
        service = "VPS+COPYTRADING"
    origin = settings.PAYMENT_RETURN_ORIGIN.rstrip("/")
    context.update(service=service, is_admin=admin, user_email=user.email, confirmed_at=confirmed_at,
                   badge="PAGO CONFIRMADO" if payment.status == "Pagado" else "ESTADO DEL PAGO",
                   heading="Nuevo pago recibido" if admin else "¡Gracias por tu pago!",
                   intro=("Se confirmó un pago. Consulta los datos del servicio en el panel." if admin
                          else "Tu pago ha sido registrado. Consulta tu servicio y vigencia desde tu cuenta."),
                   button="Gestionar pago" if admin else "Ver mis pagos",
                   action_url=origin + (reverse(f"admin:payments_{payment._meta.model_name}_change", args=[payment.pk])
                                        if admin else reverse("payments_app:payments")),
                   contact_url=origin + reverse("home_app:contact"))
    return service, context


def invoice_mail(payment, *, confirmed_at=None):
    service, context = payment_context(payment, confirmed_at=confirmed_at)
    mail = create_mail(payment.id_user.email, f"Fortuna303 · Comprobante de pago #{payment.pk}",
                       "payments/invoice.html", context)
    mail.body = (f"{context['heading']}\n{service} · {payment.total:.2f} USD\n"
                 f"Estado: {payment.status}\nVencimiento: {payment.expiration}\n"
                 f"Referencia: {payment.transaction_id}\n{context['action_url']}\n"
                 "Comprobante de pago. No constituye una factura fiscal.")
    attach_payment_logo(mail)
    return service, mail


def notify_payment(payment):
    if not can_use_transaction(payment) or not buyer_allowed(payment.id_user, payment_environment()):
        return
    service = payment._meta.verbose_name
    try:
        service, mail = invoice_mail(payment, confirmed_at=timezone.now())
        if not mail.send():
            logger.warning("No se entregó la factura de un pago confirmado.")
    except TraderPaymentOwnershipConflict:
        logger.error("Avisos omitidos por titularidad inconsistente. Pago local %s.", payment.pk)
        return
    except Exception:
        logger.error("Falló el envío de la factura de un pago confirmado.")
    try:
        admin_context = payment_context(payment, admin=True, confirmed_at=timezone.now())[1]
        notification_admin_by_mail(
            f"NUEVO PAGO DE {service} RECIBIDO.",
            f"Importe #{payment.pk}. Usuario #{payment.id_user_id}. Total: {payment.total} USD. "
            f"Método: {payment.payment_method}. Referencia: {payment.transaction_id}. "
            f"Vencimiento: {payment.expiration}.\n{admin_context['action_url']}\n"
            "Comprobante de pago. No constituye una factura fiscal.",
            payment_buyer=payment.id_user.email,
            payment_context=admin_context,
        )
    except Exception:
        logger.error("Falló el aviso administrativo de un pago confirmado.")

def send_refund_notice(refund, *, admin=False):
    from .refund_service import invoice_for_attempt, refund_total
    payment = invoice_for_attempt(refund.attempt)
    if not can_use_transaction(payment):
        return False
    service, context = payment_context(payment, admin=admin, confirmed_at=refund.completed_at)
    total = refund_total(refund.attempt)
    context.update(
        heading="Reembolso confirmado", badge="REEMBOLSO PAYPAL",
        intro=("PayPal confirmó la devolución al medio de pago original. "
               + ("Se devolvió el importe íntegro del cobro." if total == payment.total
                  else "La devolución es parcial; no cancela por sí sola la vigencia del servicio.")),
        price=refund.amount, original_price=payment.total, refund_reason=refund.reason,
        refund_reference=refund.provider_refund_id, transaction_id=payment.transaction_id,
        status="Reembolsado" if total == payment.total else "Reembolso parcial",
        action_url=settings.PAYMENT_RETURN_ORIGIN.rstrip("/") + (
            reverse("admin:payments_paymentattempt_refund", args=[refund.attempt_id]) if admin
            else reverse("payments_app:payments")),
        button="Consultar devolución" if admin else "Ver mis pagos",
    )
    subject=f"Fortuna303 — Reembolso confirmado #{payment.pk}"
    body=(f"{context['heading']}\n{service}\nComprobante #{payment.pk}\n"
          f"Importe devuelto: {refund.amount:.2f} USD\nTotal original: {payment.total:.2f} USD\n"
          f"Motivo: {refund.reason}\nReferencia PayPal: {refund.provider_refund_id}\n"
          f"{context['action_url']}\nComprobante de reembolso. No constituye una factura fiscal.")
    if admin:
        return notification_admin_by_mail(subject, body, payment_buyer=payment.id_user.email, payment_context=context)
    mail=create_mail(payment.id_user.email, subject, "payments/invoice.html", context)
    mail.body=body
    attach_payment_logo(mail)
    return mail.send()
