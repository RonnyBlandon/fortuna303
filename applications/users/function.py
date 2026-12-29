"""Funciones extras de python para la aplicacion users."""
import logging
from django.conf import settings
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.template.loader import get_template
from fortuna_303.settings.secrets import get_secret


logger = logging.getLogger(__name__)


def send_notice(send, *args):
    try:
        return send(*args)
    except (OSError, ValueError):
        logger.warning("No se pudo enviar un correo de Fortuna303.")
        return 0


def notification_admin_by_mail(affair: str, message: str):
    if settings.MANUAL_SANDBOX and settings.MANUAL_SMTP_RECIPIENTS:
        address = "fortuna@example.invalid"
        return EmailMessage(affair, message, address, [address]).send(using="local_console")
    email_remitente = get_secret("EMAIL")
    return EmailMessage(affair, message, email_remitente, [email_remitente]).send()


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
