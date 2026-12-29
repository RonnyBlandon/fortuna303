import re
from io import StringIO
from unittest.mock import patch

from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from applications.payments.checkout import record_result
from applications.payments.environment import PaymentEnvironment, buyer_allowed
from applications.payments.models import VpsPayment
from applications.payments.tests import make_attempt
from applications.users.codes import RESEND_DELAY
from applications.users.models import Level, User, VerificationCode
from applications.users.tests import NEW_PASSWORD, PASSWORD, make_user, url
from applications.users.views import CODE_DELIVERY_FAILED
from applications.vps.service_environment import service_user_allowed
from fortuna_303.manual import development_mail, sandbox_buyer_emails
from scripts_de_fortuna303.funtions_payment import notify


OWNER = "buyer@example.org"
OTHER = "other@example.net"
SMTP_INPUT = {"EMAIL": "sender@example.org", "PASS_EMAIL": "synthetic-smtp-password"}
MAILERS, SENDER, RECIPIENTS = development_mail(SMTP_INPUT, "smtp", OWNER)
SMTP_SEND = "django.core.mail.backends.smtp.EmailBackend.send_messages"
LOCAL_ORIGIN = "http://127.0.0.1:8000"


class MailConfigurationTests(SimpleTestCase):
    def test_explicit_modes_and_separate_allowlists(self):
        self.assertEqual(development_mail({}, "console", "")[2], frozenset())
        self.assertEqual(sandbox_buyer_emails(f" {OWNER.upper()}, demo@example.invalid "),
                         {OWNER, "demo@example.invalid"})
        self.assertEqual(RECIPIENTS, {OWNER})
        self.assertEqual(MAILERS["default"]["OPTIONS"]["username"], SENDER)
        self.assertTrue(MAILERS["default"]["OPTIONS"]["use_tls"])
        for mode, recipient in (("typo", OWNER), ("smtp", ""), ("smtp", f"{OWNER},{OTHER}"),
                                ("smtp", f"Nombre <{OWNER}>"), ("smtp", f"{OWNER}\n{OTHER}")):
            with self.subTest(mode=mode, recipient=recipient), self.assertRaises(ImproperlyConfigured):
                development_mail(SMTP_INPUT, mode, recipient)
        with self.assertRaisesMessage(ImproperlyConfigured, "PASS_EMAIL"):
            development_mail({"EMAIL": SENDER}, "smtp", OWNER)

    @override_settings(MAILERS=MAILERS, MANUAL_SMTP_USER=SENDER, MANUAL_SMTP_RECIPIENTS=RECIPIENTS)
    def test_smtp_filters_every_envelope_recipient_and_sender(self):
        with patch(SMTP_SEND, side_effect=len) as smtp:
            self.assertEqual(mail.EmailMessage("Código", "", SENDER, [OWNER.upper()]).send(), 1)
            allowed = smtp.call_args.args[0]
            for blocked in (
                mail.EmailMessage("Código", "", OTHER, [OWNER]),
                mail.EmailMessage("Código", "", SENDER, [OTHER]),
                mail.EmailMessage("Código", "", SENDER, [OWNER], cc=[OTHER]),
                mail.EmailMessage("Código", "", SENDER, [OWNER], bcc=[OTHER]),
            ):
                self.assertEqual(blocked.send(), 0)
            self.assertEqual(len(allowed), 1)
            self.assertEqual(allowed[0].recipients(), [OWNER.upper()])
            smtp.assert_called_once()


    @override_settings(MAILERS=MAILERS, MANUAL_SMTP_USER=SENDER,
                       MANUAL_SMTP_RECIPIENTS=RECIPIENTS, MANUAL_SANDBOX=True,
                       PAYMENT_ENVIRONMENT="sandbox")
    def test_admin_purchase_notice_only_for_authorized_buyer(self):
        from applications.users.function import notification_admin_by_mail
        with patch(SMTP_SEND, side_effect=len) as smtp:
            self.assertEqual(notification_admin_by_mail("Pago", "test", payment_buyer=OWNER), 1)
            notice = smtp.call_args.args[0][0]
            self.assertEqual(notice.to, [SENDER])
            for buyer in (OTHER, ""):
                rejected = mail.EmailMessage("Pago", "", SENDER, [SENDER])
                rejected.local_payment_admin_buyer = buyer
                self.assertEqual(rejected.send(), 0)
            rejected = mail.EmailMessage("Pago", "", SENDER, [SENDER], bcc=[OTHER])
            rejected.local_payment_admin_buyer = OWNER
            self.assertEqual(rejected.send(), 0)
            smtp.assert_called_once()


@override_settings(
    MANUAL_SANDBOX=True, RECAPTCHA_LOCAL_FALLBACK=True, PAYMENT_ENVIRONMENT="sandbox",
    TRADING_BACKEND="simulated", SANDBOX_BUYER_EMAILS={OWNER, OTHER},
    MANUAL_SMTP_USER=SENDER, MANUAL_SMTP_RECIPIENTS=RECIPIENTS,
    MAILERS={**MAILERS, "local_console": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
    FORTUNA_SECRETS={"EMAIL": SENDER}, PAYMENT_RETURN_ORIGIN=LOCAL_ORIGIN,
)
class LocalBuyerMailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.level = Level.objects.create(account_level="0", min_balance=3000, max_balance=10000, price=70)

    def request_code(self, email, *, follow=False):
        return self.client.post(url("user_email_password"), {"email": email, "captcha": "on"}, follow=follow)

    def register_owner(self):
        return self.client.post(url("user_register"), {
            "name": "Cuenta", "last_name": "De prueba", "email": OWNER.upper(), "captcha": "on",
            "password1": PASSWORD, "password2": PASSWORD,
        }, follow=True)

    def code_from(self, smtp):
        last_message = smtp.call_args.args[0][0]
        self.assertEqual(last_message.recipients(), [OWNER])
        html = last_message.alternatives[0].content
        return re.search(r"<h2>([A-Z0-9]{6})</h2>", html)[1], html

    def test_registration_resend_activation_and_password_recovery(self):
        with patch(SMTP_SEND, side_effect=len) as smtp:
            response = self.register_owner()
            self.assertContains(response, "Activa tu cuenta")
            owner = User.objects.get(email=OWNER)
            self.assertTrue(owner.sandbox_buyer)
            activation_url = url("user_verification", pk=owner.pk)
            original, html = self.code_from(smtp)
            self.assertIn(LOCAL_ORIGIN + activation_url, html)
            self.assertFalse(owner.is_active)
            self.request_code(OWNER)
            self.assertEqual(smtp.call_count, 1)
            VerificationCode.objects.filter(user=owner).update(issued_at=timezone.now() - RESEND_DELAY)
            response = self.request_code(OWNER, follow=True)
            self.assertContains(response, "Se envió un código al correo autorizado.")
            replacement, _ = self.code_from(smtp)
            self.assertNotEqual(replacement, original)
            self.assertEqual(self.client.post(activation_url, {"validation_code": original}).status_code, 200)
            self.assertEqual(self.client.post(activation_url, {"validation_code": replacement}).status_code, 302)
            owner.refresh_from_db()
            self.assertTrue(service_user_allowed(owner))
            self.request_code(OWNER)
            reset, _ = self.code_from(smtp)
            self.assertEqual(self.client.post(url("user_change_password"), {
                "validation_code": reset, "password1": NEW_PASSWORD, "password2": NEW_PASSWORD,
            }).status_code, 302)
        owner.refresh_from_db()
        self.assertTrue(owner.check_password(NEW_PASSWORD))
        self.assertEqual(smtp.call_count, 3)
        self.assertTrue(all(message.to == ["fortuna@example.invalid"] for message in mail.outbox))

    def test_failure_is_visible_without_smtp_details_and_preserves_the_account(self):
        with patch(SMTP_SEND, return_value=0):
            response = self.register_owner()
        self.assertContains(response, CODE_DELIVERY_FAILED)
        owner = User.objects.get(email=OWNER)
        self.assertFalse(owner.is_active)
        VerificationCode.objects.filter(user=owner).update(issued_at=timezone.now() - RESEND_DELAY)
        with patch(SMTP_SEND, side_effect=OSError("synthetic private server response")):
            response = self.request_code(OWNER, follow=True)
        self.assertContains(response, CODE_DELIVERY_FAILED)
        self.assertNotContains(response, "synthetic private server response")
        self.assertTrue(VerificationCode.objects.filter(user=owner).exists())

    def test_public_recovery_keeps_the_same_response_for_another_address(self):
        make_user(self.level, OTHER)
        with patch(SMTP_SEND) as smtp:
            for email in (OTHER, "absent@example.org"):
                response = self.request_code(email, follow=True)
                self.assertContains(response, "Restablecer contraseña")
                self.assertNotContains(response, CODE_DELIVERY_FAILED)
                self.assertNotContains(response, "Se envió un código")
        smtp.assert_not_called()

    def test_adoption_changes_only_the_existing_buyers_marker(self):
        owner = make_user(self.level, OWNER, active=False)
        original = User.objects.values().get(pk=owner.pk)
        with patch("applications.vps.management.commands.authorize_sandbox_buyer.check_manual_identity") as guard:
            for _ in range(2):
                call_command("authorize_sandbox_buyer", buyer=OWNER.upper(), stdout=StringIO())
            self.assertEqual(User.objects.values().get(pk=owner.pk), {**original, "sandbox_buyer": True})
            with self.assertRaises(CommandError):
                call_command("authorize_sandbox_buyer", buyer="other@example.com")
            self.assertEqual(guard.call_count, 2)
        owner.refresh_from_db()
        self.assertTrue(buyer_allowed(owner, PaymentEnvironment.SANDBOX))
        self.assertFalse(buyer_allowed(owner, PaymentEnvironment.LIVE))
        self.assertFalse(service_user_allowed(owner))
        with override_settings(SANDBOX_BUYER_EMAILS=set()):
            self.assertFalse(buyer_allowed(owner, PaymentEnvironment.SANDBOX))
        self.assertEqual(User.objects.count(), 1)

    def test_invoice_and_renewal_notice_use_smtp_only_for_the_recipient(self):
        owner = make_user(self.level, OWNER)
        other = make_user(self.level, OTHER)
        User.objects.filter(pk__in=[owner.pk, other.pk]).update(sandbox_buyer=True)
        owner.refresh_from_db()
        other.refresh_from_db()
        attempt = make_attempt(owner, "paypal")
        with patch(SMTP_SEND, side_effect=len) as smtp:
            with self.captureOnCommitCallbacks(execute=True):
                record_result(attempt, "paid", "SYNTHETIC-MAIL-CAPTURE")
                record_result(attempt, "paid", "SYNTHETIC-MAIL-CAPTURE")
            notify(owner, "Renovación de prueba", "Aviso de prueba")
            notify(other, "Renovación de prueba", "Aviso de prueba")
        shipped = [message for call in smtp.call_args_list for message in call.args[0]]
        self.assertEqual([message.to for message in shipped], [[OWNER], [SENDER], [OWNER]])
        self.assertIn("Sandbox", shipped[0].alternatives[0].content)
        self.assertIn(LOCAL_ORIGIN + "/payments/", shipped[2].body)
        self.assertEqual(VpsPayment.objects.filter(id_user=owner, transaction_environment="sandbox").count(), 1)
        self.assertEqual(len(mail.outbox), 0)
