
import logging

from applications.users.function import create_mail, notification_admin_by_mail

from .environment import buyer_allowed, can_use_transaction, payment_environment
from .models import ForexPlanPayment, StockPlanPayment, TraderPayment
from .protocol import TraderPaymentOwnershipConflict


logger = logging.getLogger(__name__)


def invoice_mail(payment):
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
    context["service"] = service
    return service, create_mail(
        user.email, f"FORTUNA 303 IMPORTE DE {service} #{payment.pk}", "payments/invoice.html", context
    )


def notify_payment(payment):
    if not can_use_transaction(payment) or not buyer_allowed(payment.id_user, payment_environment()):
        return
    service = payment._meta.verbose_name
    try:
        service, mail = invoice_mail(payment)
        if not mail.send():
            logger.warning("No se entregó la factura de un pago confirmado.")
    except TraderPaymentOwnershipConflict:
        logger.error("Avisos omitidos por titularidad inconsistente. Pago local %s.", payment.pk)
        return
    except Exception:
        logger.error("Falló el envío de la factura de un pago confirmado.")
    try:
        notification_admin_by_mail(
            f"NUEVO PAGO DE {service} RECIBIDO.",
            f"Importe #{payment.pk}. Usuario #{payment.id_user_id}. Total: {payment.total} USD. "
            f"Método: {payment.payment_method}. Referencia: {payment.transaction_id}.",
        )
    except Exception:
        logger.error("Falló el aviso administrativo de un pago confirmado.")
