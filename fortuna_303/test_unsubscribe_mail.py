from datetime import datetime, date
from unittest.mock import patch
from django.core.mail import EmailMessage
from django.test import SimpleTestCase, override_settings
from applications.users.models import User
from applications.vps.notifications import notify_subscription_cancelled
from fortuna_303.business_time import LOCAL_ZONE
from fortuna_303.test_development_mail import MAILERS, SENDER, RECIPIENTS, OWNER, OTHER, SMTP_SEND


@override_settings(
    MAILERS=MAILERS, MANUAL_SMTP_USER=SENDER, MANUAL_SMTP_RECIPIENTS=RECIPIENTS,
    MANUAL_SANDBOX=True, PAYMENTS_LIVE_MODE=False, PAYMENT_ENVIRONMENT="sandbox",
    SIMULATED_PAYPAL=False, SANDBOX_BUYER_EMAILS={OWNER, OTHER}, FORTUNA_SECRETS={"EMAIL": SENDER},
    PAYMENT_RETURN_ORIGIN="http://127.0.0.1:8017",
)
class UnsubscribeMailTests(SimpleTestCase):
    def buyer(self, email=OWNER):
        return User(id=5, email=email, name="Cliente", last_name="Prueba", is_active=True,
                    subscriber=False, sandbox_buyer=True)

    def test_two_responsive_messages_after_unsubscribe(self):
        moment = datetime(2026, 12, 29, 16, 10, tzinfo=LOCAL_ZONE)
        with patch("applications.vps.notifications.business_now", return_value=moment), \
             patch(SMTP_SEND, side_effect=len) as smtp:
            notify_subscription_cancelled(self.buyer(), "VPS + Copytrading")
        self.assertEqual(smtp.call_count, 2)
        customer, admin = [call.args[0][0] for call in smtp.call_args_list]
        self.assertEqual(customer.to, [OWNER])
        self.assertEqual(admin.to, [SENDER])
        self.assertIn("Baja confirmada", customer.subject)
        self.assertIn("Nueva baja", admin.subject)
        for notice in (customer, admin):
            self.assertIn("VPS + Copytrading", notice.body)
            self.assertIn("29/12/2026 16:10", notice.body)
            self.assertIn("cid:fortuna-logo", notice.alternatives[0].content)
            self.assertIn("Cancelado", notice.alternatives[0].content)
            self.assertEqual(notice.attachments[0]["Content-ID"], "<fortuna-logo>")
        self.assertIn("Ir a mi cuenta", customer.alternatives[0].content)
        self.assertIn("Ver cliente", admin.alternatives[0].content)
        self.assertIn(OWNER, admin.alternatives[0].content)
        self.assertNotIn("Comprobante de pago", admin.alternatives[0].content)

    def test_scheduled_plan_baja_notifies_both_with_paid_through_date(self):
        with patch("applications.vps.notifications.business_date", return_value=date(2026, 12, 29)), \
             patch(SMTP_SEND, side_effect=len) as smtp:
            notify_subscription_cancelled(self.buyer(), "Paquete Inicio", ends_on=date(2027, 1, 29))
        self.assertEqual(smtp.call_count, 2)
        for call in smtp.call_args_list:
            notice = call.args[0][0]
            self.assertIn("29/01/2027", notice.body)
            self.assertIn("No se renovará", notice.body)
            self.assertIn("BAJA PROGRAMADA", notice.alternatives[0].content)
        self.assertIn("Ver mis planes", smtp.call_args_list[0].args[0][0].alternatives[0].content)

    def test_only_authorized_local_recipient_and_no_bcc(self):
        with patch(SMTP_SEND, side_effect=len) as smtp:
            notify_subscription_cancelled(self.buyer(OTHER), "VPS + Copytrading")
            for source, bcc in ((OTHER, []), (OWNER, [OTHER])):
                message = EmailMessage("Baja", "test", SENDER, [SENDER], bcc=bcc)
                message.local_subscription_admin_buyer = source
                self.assertEqual(message.send(), 0)
            smtp.assert_not_called()

    def test_admin_notice_runs_even_if_customer_mail_fails(self):
        with patch(SMTP_SEND, side_effect=[OSError("SMTP failure"), 1]) as smtp:
            notify_subscription_cancelled(self.buyer(), "VPS + Copytrading")
        self.assertEqual(smtp.call_count, 2)
        self.assertEqual(smtp.call_args.args[0][0].to, [SENDER])
