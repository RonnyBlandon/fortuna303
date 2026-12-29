"""Funciones extras de python para la aplicacion users."""
import logging
from email.message import MIMEPart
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


def notification_admin_by_mail(affair: str, message: str, *, payment_buyer=None, payment_context=None,
                               subscription_buyer=None, subscription_context=None):
    if ((payment_context is not None and subscription_context is not None)
            or (payment_buyer is not None and subscription_buyer is not None)):
        raise ValueError("Un aviso debe corresponder a un solo evento.")
    buyer = payment_buyer or subscription_buyer
    def build(address, recipient):
        if payment_context is None and subscription_context is None:
            return EmailMessage(affair, message, address, [recipient])
        template = "payments/admin-payment.html" if payment_context is not None else "vps/notify-unsubscribe.html"
        html = get_template(template).render(payment_context if payment_context is not None else subscription_context)
        notice = EmailMultiAlternatives(affair, message, address, [recipient])
        notice.attach_alternative(html, "text/html")
        attach_payment_logo(notice)
        return notice
    if settings.MANUAL_SANDBOX and settings.MANUAL_SMTP_RECIPIENTS:
        if (settings.PAYMENT_ENVIRONMENT == "sandbox" and buyer and
                buyer.casefold() in settings.MANUAL_SMTP_RECIPIENTS):
            address = settings.MANUAL_SMTP_USER
            notice = build(address, address)
            if subscription_buyer:
                notice.local_subscription_admin_buyer = buyer.casefold()
            else:
                notice.local_payment_admin_buyer = buyer.casefold()
            return notice.send()
        address = "fortuna@example.invalid"
        return EmailMessage(affair, message, address, [address]).send(using="local_console")
    email_remitente = get_secret("EMAIL")
    return build(email_remitente, email_remitente).send()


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

def attach_payment_logo(message):
    logo = MIMEPart()
    logo.set_content((settings.BASE_DIR / "static" / "img" / "logo.png").read_bytes(),
                     maintype="image", subtype="png", disposition="inline", cid="<fortuna-logo>")
    message.attach(logo)
