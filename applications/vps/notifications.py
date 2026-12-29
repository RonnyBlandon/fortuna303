"""Notificaciones de bajas efectivamente completadas."""
import logging

from django.conf import settings
from django.urls import reverse

from applications.payments.environment import buyer_allowed, payment_environment
from applications.users.function import attach_payment_logo, create_mail, notification_admin_by_mail
from fortuna_303.business_time import business_now, business_date


logger = logging.getLogger(__name__)


def cancellation_context(user, service, cancelled_at, *, admin=False, ends_on=None):
    origin = settings.PAYMENT_RETURN_ORIGIN.rstrip("/")
    scheduled = ends_on is not None and ends_on >= business_date()
    context = {
        "heading": "Nueva baja de servicio" if admin else "Tu baja fue confirmada",
        "badge": "BAJA CONFIRMADA", "status": "Cancelado", "ends_on": ends_on,
        "intro": ("Un cliente ha cancelado su suscripción. El servicio quedó dado de baja."
                  if admin else "Tu solicitud se completó correctamente. El servicio quedó dado de baja."),
        "service": service, "name": user.get_full_name(), "user_email": user.email if admin else "",
        "user_id": user.pk, "cancelled_at": cancelled_at, "is_admin": admin,
        "action_url": origin + (reverse("admin:users_user_change", args=[user.pk]) if admin
                                else reverse("vps_app:panel_user")),
        "button": "Ver cliente" if admin else "Ir a mi cuenta",
        "contact_url": origin + reverse("home_app:contact"),
    }
    if ends_on is not None:
        context["service_caption"] = "Plan adicional"
        if not admin:
            context["button"] = "Ver mis planes"
            context["action_url"] = origin + reverse("vps_app:additional_plans")
        if scheduled:
            context.update(
                heading="Nueva baja programada" if admin else "Tu baja quedó programada",
                badge="BAJA PROGRAMADA", status="No se renovará",
                intro=("El cliente ha solicitado no renovar. Conserva el acceso hasta el fin del período pagado."
                       if admin else "Tu plan no se renovará. Conservas el acceso hasta el fin del período pagado."),
            )
    return context


def cancellation_text(context):
    text = (f"{context['heading']}\n{context['intro']}\n"
            f"Servicio: {context['service']}\nTitular: {context['name']}\n"
            f"Fecha: {context['cancelled_at']:%d/%m/%Y %H:%M} (hora de Honduras)\n"
            f"Estado: {context['status']}. El historial de pagos se conserva.\n")
    if context["ends_on"]:
        text += f"Acceso hasta: {context['ends_on']:%d/%m/%Y} (inclusive)\n"
    if context["is_admin"]:
        text += f"Cliente: {context['user_email']} (ID {context['user_id']})\n"
    return text + context["action_url"]


def notify_subscription_cancelled(user, service, *, ends_on=None):
    if not buyer_allowed(user, payment_environment()):
        return
    cancelled_at = business_now()
    try:
        context = cancellation_context(user, service, cancelled_at, ends_on=ends_on)
        message = create_mail(user.email, f"Fortuna303 · {'Baja programada' if context['status'] == 'No se renovará' else 'Baja confirmada'} de {service}",
                              "vps/notify-unsubscribe.html", context)
        message.body = cancellation_text(context)
        attach_payment_logo(message)
        if not message.send():
            logger.warning("No se entregó el correo de baja al cliente.")
    except Exception:
        logger.error("Falló el correo de baja al cliente.")
    try:
        context = cancellation_context(user, service, cancelled_at, admin=True, ends_on=ends_on)
        if not notification_admin_by_mail(f"Fortuna303 · {'Nueva baja programada' if context['status'] == 'No se renovará' else 'Nueva baja'} de {service}", cancellation_text(context),
                                          subscription_buyer=user.email, subscription_context=context):
            logger.warning("No se entregó el aviso administrativo de baja.")
    except Exception:
        logger.error("Falló el aviso administrativo de baja.")
