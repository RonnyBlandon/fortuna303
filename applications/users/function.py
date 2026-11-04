"""Funciones extras de python para la aplicacion users."""
import logging
from smtplib import SMTPException

from django.core.mail import EmailMultiAlternatives, send_mail
from django.template.loader import get_template
from fortuna_303.settings.secrets import get_secret


logger = logging.getLogger(__name__)


def send_notice(send, *args):
    try:
        send(*args)
    except (SMTPException, OSError):
        logger.warning("No se pudo enviar un correo de seguridad de Fortuna303.")


def notification_admin_by_mail(affair: str, message: str):
    # Enviamos un correo de notificación de un evento
    email_remitente = get_secret("EMAIL")
    send_mail(affair, message, email_remitente, [email_remitente,])


def create_mail(user_mail, subject, template_name, context):
    template = get_template(template_name)
    content = template.render(context)

    message = EmailMultiAlternatives(
        subject=subject,
        body='',
        from_email=get_secret("EMAIL"),
        to=[
            user_mail
        ],
        cc=[]
    )

    message.attach_alternative(content, 'text/html')
    return message
