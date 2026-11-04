
import logging

from applications.users.function import create_mail, notification_admin_by_mail

from .models import ForexPlanPayment, StockPlanPayment, TraderPayment


logger = logging.getLogger(__name__)


def invoice_mail(payment):
    user = payment.id_user
    context = {
        "id_payment": payment.pk, "name": user.get_full_name(), "status": payment.status,
        "created_date": payment.created_date, "expiration": payment.expiration, "price": payment.total,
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
    service = payment._meta.verbose_name
    try:
        service, mail = invoice_mail(payment)
        mail.send(fail_silently=False)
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
