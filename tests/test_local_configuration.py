import runpy
from contextlib import contextmanager
from datetime import date
from io import StringIO
from unittest.mock import MagicMock, Mock, patch

from django.conf import settings
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.core.mail import EmailMessage
from django.db import OperationalError
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse

from applications.payments.models import PaymentAttempt, VpsPayment
from applications.payments.paypal import PayPalOrders
from applications.payments.tests import INVOICE, make_attempt, make_user
from applications.users.codes import ACTIVATE, issue_code
from applications.users.models import Level, User, VerificationCode
from applications.users.tests import CAPTCHA, NEW_PASSWORD, make_user as make_account_user
from fortuna_303.manual import (
    ManualSandboxMiddleware, RestrictedSMTPBackend, ensure_manual_database, manual_origin,
    sandbox_credentials, verify_manual_connection,
)
from scripts_de_fortuna303.bootstrap import run_job


LOCAL = "http://localhost:8001"
SANDBOX_INPUT = {
    "PAYPAL_SANDBOX_CLIENT_ID": "SyntheticSandboxClient",
    "PAYPAL_SANDBOX_CLIENT_SECRET": "SyntheticSandboxSecret",
    "PAYPAL_SANDBOX_MERCHANT_ID": "SYNTHETC23456",
}
MANUAL_CONFIG = {
    **SANDBOX_INPUT,
    "SECRET_KEY": "Synthetic-Test-Only-8pm!N39AV$-Dw70hrM+RjtK4z0-W2mVxC",
    "RECAPTCHA_DEV_PUBLIC_KEY": "SyntheticDevelopmentPublic",
    "RECAPTCHA_DEV_PRIVATE_KEY": "SyntheticDevelopmentPrivate",
    "DB_NAME": "fortuna_local", "HOST": "localhost", "PORT": 5432,
    "USER": "synthetic", "PASSWORD": "synthetic",
}


def load_manual_profile(values):
    with (
        patch.dict("os.environ", {
            "FORTUNA_MANUAL_ORIGIN": LOCAL, "FORTUNA_MANUAL_SMTP": "",
        }),
        patch("fortuna_303.settings.secrets.read_secrets", return_value=values),
        patch("django.db.backends.signals.connection_created.connect") as signal,
    ):
        config = runpy.run_module("fortuna_303.settings.development")
    signal.assert_called_once()
    return config


@contextmanager
def manual_signing():
    config = load_manual_profile(MANUAL_CONFIG)
    with override_settings(SECRET_KEY=config["SECRET_KEY"], SECRET_KEY_FALLBACKS=[]):
        yield


class SandboxBoundaryTests(SimpleTestCase):
    def test_settings_profile_hardcodes_manual_database_and_disables_live(self):
        config = load_manual_profile(MANUAL_CONFIG)
        database = config["DATABASES"]["default"]
        self.assertEqual((database["NAME"], database["HOST"], database["PORT"]),
                         ("fortuna_local", "127.0.0.1", "5432"))
        self.assertFalse(config["PAYMENTS_LIVE_MODE"])
        self.assertTrue(config["DEBUG"])
        self.assertIn("console.EmailBackend", config["MAILERS"]["default"]["BACKEND"])

    def test_fresh_profile_loads_use_the_same_private_key(self):
        for _ in range(2):
            config = load_manual_profile(MANUAL_CONFIG)
            self.assertEqual(config["SECRET_KEY"], MANUAL_CONFIG["SECRET_KEY"])
            self.assertNotIn("SECRET_KEY", config["FORTUNA_SECRETS"])

    def test_missing_signing_key_fails_with_local_field_instructions(self):
        values = MANUAL_CONFIG.copy()
        del values["SECRET_KEY"]
        with self.assertRaisesMessage(ImproperlyConfigured, "Completa SECRET_KEY en el secret.json local"):
            load_manual_profile(values)

    def test_invalid_signing_keys_are_rejected_without_echoing_values(self):
        cases = {
            "short": "PrivateSynthetic",
            "default prefix": "django-insecure-" + MANUAL_CONFIG["SECRET_KEY"],
            "repeated": "xy" * 26,
            "whitespace": MANUAL_CONFIG["SECRET_KEY"] + " ",
            "control": MANUAL_CONFIG["SECRET_KEY"] + "\n",
            "non-ASCII": MANUAL_CONFIG["SECRET_KEY"] + "ñ",
            "wrong type": ["PrivateSynthetic"],
        }
        for label, value in cases.items():
            with self.subTest(case=label):
                with self.assertRaisesMessage(
                    ImproperlyConfigured, "Completa SECRET_KEY en el secret.json local",
                ) as error:
                    load_manual_profile({**MANUAL_CONFIG, "SECRET_KEY": value})
                self.assertNotIn(str(value), str(error.exception))
                self.assertNotIn(MANUAL_CONFIG["SECRET_KEY"], str(error.exception))


    @override_settings(MANUAL_SANDBOX=True, SETTINGS_MODULE="fortuna_303.settings.development")
    def test_operational_jobs_reject_manual_profile(self):
        with patch("sys.stderr", new_callable=StringIO) as error, patch("django.setup") as setup:
            self.assertEqual(run_job("unexpected", "main"), 2)
        self.assertIn("base operativa autorizada", error.getvalue())
        setup.assert_not_called()

    def test_selects_only_sandbox_credentials_and_allows_missing_webhook(self):
        config = sandbox_credentials({
            **SANDBOX_INPUT,
            "STRIPE_PRIVATE_KEY": "sk_live_Synthetic",
            "PAYPAL_LIVE_MERCHANT_ID": "LIVEABCDE2345",
            "PAYPAL_WEBHOOK_ID": "LIVEWEBHOOK123",
            "METAAPI_TOKEN": "synthetic-production-token",
        })
        self.assertNotIn("STRIPE_PRIVATE_KEY", config)
        self.assertEqual(config["PAYPAL_SANDBOX_CLIENT_ID"], SANDBOX_INPUT["PAYPAL_SANDBOX_CLIENT_ID"])
        self.assertEqual(config["PAYPAL_SANDBOX_MERCHANT_ID"], SANDBOX_INPUT["PAYPAL_SANDBOX_MERCHANT_ID"])
        self.assertEqual(config["PAYPAL_WEBHOOK_ID"], "")
        self.assertNotIn("METAAPI_TOKEN", config)

    def test_rejects_live_keys_and_known_live_identifiers(self):
        cases = (
            {"PAYPAL_LIVE_CLIENT_ID": SANDBOX_INPUT["PAYPAL_SANDBOX_CLIENT_ID"]},
            {"PAYPAL_LIVE_MERCHANT_ID": SANDBOX_INPUT["PAYPAL_SANDBOX_MERCHANT_ID"]},
            {"PAYPAL_SANDBOX_WEBHOOK_ID": "SYNTHETICWEBHOOK", "PAYPAL_WEBHOOK_ID": "SYNTHETICWEBHOOK"},
        )
        for values in cases:
            with self.subTest(fields=values.keys()), self.assertRaises(ImproperlyConfigured):
                sandbox_credentials({**SANDBOX_INPUT, **values})

    def test_origin_rejects_external_hosts_credentials_and_paths(self):
        self.assertEqual(manual_origin(LOCAL), LOCAL)
        self.assertEqual(manual_origin("http://127.0.0.1:8001"), "http://127.0.0.1:8001")
        for value in ("https://fortuna303.com", "//localhost:8001", "http://localhost:8001@other.invalid",
                      "http://localhost:8001/path", "http://localhost:8001?next=x", "http://localhost:99999"):
            with self.subTest(value=value), self.assertRaises(ImproperlyConfigured):
                manual_origin(value)

    def test_guard_checks_config_before_sql_and_closes_on_rejection(self):
        connection = Mock(alias="default", vendor="postgresql")
        connection.settings_dict = {
            "NAME": "fortuna_local", "HOST": "127.0.0.1", "PORT": 5432, "USER": "synthetic",
            "OPTIONS": {"hostaddr": "127.0.0.1"},
        }
        for change in ({"NAME": "postgres"}, {"NAME": "fortuna303_migracion"}, {"PORT": 55432},
                       {"HOST": "example.invalid"}, {"OPTIONS": {"hostaddr": "::1"}}):
            original = connection.settings_dict
            connection.settings_dict = {**original, **change}
            with self.subTest(change=change), self.assertRaises(ImproperlyConfigured):
                verify_manual_connection(None, connection)
            connection.settings_dict = original
        connection.cursor.assert_not_called()
        self.assertEqual(connection.close.call_count, 5)

    def test_guard_checks_actual_identity_and_role(self):
        cursor = Mock()
        connection = MagicMock(alias="default", vendor="postgresql")
        connection.cursor.return_value.__enter__.return_value = cursor
        connection.settings_dict = {
            "NAME": "fortuna_local", "HOST": "127.0.0.1", "PORT": 5432, "USER": "synthetic",
            "OPTIONS": {"hostaddr": "127.0.0.1"},
        }
        expected = ("fortuna_local", "127.0.0.1", "127.0.0.1", 5432, 180007,
                    "synthetic", "synthetic", "synthetic", False)
        cursor.fetchone.return_value = expected
        verify_manual_connection(None, connection)
        connection.close.assert_not_called()
        for index, wrong in ((0, "fortuna303_migracion"), (1, "192.0.2.1"), (4, 180005), (7, "other"), (8, True)):
            cursor.fetchone.return_value = (*expected[:index], wrong, *expected[index + 1:])
            with self.subTest(index=index), self.assertRaises(ImproperlyConfigured):
                verify_manual_connection(None, connection)

    @override_settings(MANUAL_SANDBOX=True, PAYMENT_RETURN_ORIGIN=LOCAL, ALLOWED_HOSTS=["localhost"])
    def test_missing_database_and_nonlocal_origin_fail_closed(self):
        connection = Mock()
        connection.ensure_connection.side_effect = OperationalError("synthetic internal detail")
        with patch("fortuna_303.manual.connections", {"default": connection}):
            with self.assertRaisesMessage(ImproperlyConfigured, "No se pudo abrir fortuna_local"):
                ensure_manual_database()
        connection.close.assert_called_once()
        with patch("fortuna_303.manual.ensure_manual_database"):
            middleware = ManualSandboxMiddleware(Mock())
        request = RequestFactory().get("/", HTTP_HOST="other.invalid")
        with override_settings(ALLOWED_HOSTS=["other.invalid"]):
            self.assertEqual(middleware(request).status_code, 403)

    @override_settings(MANUAL_SMTP_USER="test@example.invalid", MANUAL_SMTP_RECIPIENTS={"test@example.invalid"})
    def test_smtp_filters_all_recipients_and_the_sender(self):
        def message(sender, target, **kwargs):
            return EmailMessage("Prueba", "", sender, [target], **kwargs)
        allowed = message("test@example.invalid", "TEST@example.invalid")
        emails = [
            allowed,
            message("test@example.invalid", "other@example.invalid"),
            message("other@example.invalid", "test@example.invalid"),
            message("test@example.invalid", "test@example.invalid", bcc=["other@example.invalid"]),
        ]
        with patch("django.core.mail.backends.smtp.EmailBackend.send_messages", return_value=1) as send:
            self.assertEqual(RestrictedSMTPBackend(alias="default", host="smtp.gmail.com").send_messages(emails), 1)
        send.assert_called_once_with([allowed])


class SandboxSigningPersistenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        level = Level.objects.create(account_level="0", min_balance=0, max_balance=1000, price=20)
        cls.active = make_account_user(level, "f08b-active@example.invalid")
        cls.inactive = make_account_user(level, "f08b-inactive@example.invalid", active=False)

    def test_activation_code_survives_fresh_settings_load(self):
        with manual_signing():
            user = User.objects.select_for_update().get(pk=self.inactive.pk)
            code, _ = issue_code(user, ACTIVATE)
        with manual_signing():
            response = Client().post(reverse("users_app:user_verification", args=[user.pk]), {
                "validation_code": code,
            })
        self.assertEqual(response.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertFalse(VerificationCode.objects.filter(user=user).exists())

    def test_recovery_code_and_issuing_session_survive_fresh_settings_load(self):
        original = Client()
        with manual_signing(), patch("django_recaptcha.fields.client.submit", return_value=Mock(
            is_valid=True, action="recover", extra_data={"score": 1},
        )):
            response = original.post(reverse("users_app:user_email_password"), {
                **CAPTCHA, "email": self.active.email,
            })
            self.assertEqual(response.status_code, 302)
            code = mail.outbox[-1].alternatives[0].content.split("<h2>")[1].split("</h2>")[0]
        restarted = Client()
        restarted.cookies = original.cookies.copy()
        with manual_signing():
            response = restarted.post(reverse("users_app:user_change_password"), {
                "validation_code": code, "password1": NEW_PASSWORD, "password2": NEW_PASSWORD,
            })
        self.assertEqual(response.status_code, 302)
        self.active.refresh_from_db()
        self.assertTrue(self.active.check_password(NEW_PASSWORD))
        self.assertFalse(VerificationCode.objects.filter(user=self.active).exists())

    def test_authenticated_session_survives_fresh_settings_load(self):
        original = Client()
        with manual_signing():
            original.force_login(self.active)
            session_key = original.cookies[settings.SESSION_COOKIE_NAME].value
        restarted = Client()
        restarted.cookies = original.cookies.copy()
        with manual_signing():
            response = restarted.get(reverse("payments_app:payments"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.wsgi_request.user.pk, self.active.pk)
            self.assertEqual(restarted.session.session_key, session_key)


class PaymentExperienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("f08-buyer")
        cls.other = make_user("f08-other")
        cls.attempt = make_attempt(cls.user, "paypal", suffix="f08")

    def test_public_navigation_and_accessible_forms(self):
        home = self.client.get("/")
        self.assertContains(home, '<html lang="es">')
        self.assertContains(home, 'href="#contenido"')
        self.assertContains(home, 'aria-current="page">Inicio')
        self.assertContains(home, 'name="viewport"')
        login = self.client.get(reverse("users_app:user_login"))
        self.assertContains(login, '<label for="id_email">Correo electrónico:</label>', html=True)
        self.assertContains(login, 'autocomplete="current-password"')
        error = self.client.post(reverse("users_app:user_login"), {})
        self.assertContains(error, 'aria-invalid="true"')
        self.assertContains(error, 'id="id_email_error"')

    @override_settings(PAYMENT_RETURN_ORIGIN=LOCAL, FORTUNA_SECRETS=sandbox_credentials(SANDBOX_INPUT))
    def test_provider_requests_use_configured_returns(self):
        with PayPalOrders() as paypal, patch.object(paypal, "_request") as send:
            self.assertEqual(paypal.api, "https://api-m.sandbox.paypal.com")
            paypal.create_order(self.attempt)
        experience = send.call_args.kwargs["json"]["payment_source"]["paypal"]["experience_context"]
        self.assertEqual(experience["return_url"], LOCAL + reverse("payments_app:paypal_confirmation"))
        self.assertEqual(experience["cancel_url"], LOCAL + reverse("payments_app:payment_cancel", args=[self.attempt.pk]))

    @override_settings(ALLOWED_HOSTS=["testserver", "spoof.invalid"])
    def test_status_return_is_read_only_and_owner_scoped(self):
        path = reverse("payments_app:payment_status", args=[self.attempt.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.client.force_login(self.user)
        with patch("requests.Session.request") as retrieve:
            response = self.client.get(path, {"paid": 1, "next": "//spoof.invalid"}, HTTP_HOST="spoof.invalid")
        retrieve.assert_not_called()
        self.assertContains(response, "Estamos procesando tu pago.")
        self.assertContains(response, self.attempt.reference)
        self.assertNotContains(response, "Pago confirmado.")
        self.assertEqual(self.attempt.status, PaymentAttempt.Status.OPEN)
        self.assertFalse(VpsPayment.objects.filter(id_user=self.user).exists())

    def test_paid_and_closed_status_show_only_recorded_results(self):
        invoice = VpsPayment.objects.create(id_user=self.user, **{
            **INVOICE, "status": "Pagado", "payment_method": "Paypal", "transaction_id": "CAPTUREF08",
            "transaction_environment": self.attempt.environment,
        })
        self.attempt.status = PaymentAttempt.Status.PAID
        self.attempt.fulfilled_payment_id = invoice.pk
        self.attempt.transaction_id = invoice.transaction_id
        self.attempt.save()
        self.client.force_login(self.user)
        path = reverse("payments_app:payment_status", args=[self.attempt.pk])
        paid = self.client.get(path)
        self.assertContains(paid, "Pago confirmado.")
        self.assertContains(paid, invoice.transaction_id)
        self.assertContains(paid, f"#{invoice.pk}")
        listing = self.client.get(reverse("payments_app:payments"))
        self.assertContains(listing, invoice.transaction_id)
        self.attempt.status = PaymentAttempt.Status.CLOSED
        self.attempt.fulfilled_payment_id = self.attempt.transaction_id = None
        self.attempt.save()
        closed = self.client.get(path)
        self.assertContains(closed, "El proveedor cerró este intento")
        self.assertNotContains(closed, "Pago confirmado.")

    def test_invoice_pager_and_cancel_notice_do_not_change_payment_state(self):
        VpsPayment.objects.bulk_create([
            VpsPayment(id_user=self.user, **{**INVOICE, "created_date": date(2024, 1, n)})
            for n in range(1, 12)
        ])
        self.client.force_login(self.user)
        path = reverse("payments_app:payments")
        first = self.client.get(path, {"checkout": "cancelled"})
        self.assertContains(first, "Regresaste del proveedor.")
        self.assertContains(first, "?vps_page=2#vps")
        self.assertContains(first, 'class="table-scroll" role="region" tabindex="0"')
        second = self.client.get(path, {"vps_page": 2})
        self.assertContains(second, "Página 2 de 2")
        self.assertEqual(PaymentAttempt.objects.get(pk=self.attempt.pk).status, PaymentAttempt.Status.OPEN)

    @override_settings(MANUAL_SANDBOX=True, PAYMENT_ENVIRONMENT="sandbox", FORTUNA_SECRETS={})
    def test_missing_sandbox_configuration_disables_checkout_without_reserving(self):
        self.other.sandbox_buyer = True
        self.other.save(update_fields=["sandbox_buyer"])
        self.client.force_login(self.other)
        with override_settings(SANDBOX_BUYER_EMAILS={self.other.email}):
            response = self.client.get(reverse("payments_app:payment_form", args=["first-payment"]))
            self.assertContains(response, "PAYPAL_SANDBOX_CLIENT_ID")
            self.assertContains(response, 'type="submit" disabled')
            self.client.post(reverse("payments_app:checkout_session"), {
                "type": "first-payment", "terms-and-conditions": "True",
            })
        self.assertFalse(PaymentAttempt.objects.filter(user=self.other).exists())

    def test_checkout_rejects_missing_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        response = client.post(reverse("payments_app:checkout_session"), {})
        self.assertContains(response, "El formulario perdió su validez", status_code=403)

    @override_settings(MANUAL_SANDBOX=True)
    def test_panel_reports_unavailable_history_without_calling_terminal(self):
        self.client.force_login(self.user)
        with patch("applications.vps.views.trading_history") as history:
            panel = self.client.get(reverse("vps_app:panel_user"))
        history.assert_not_called()
        self.assertContains(panel, "Historial no disponible en este entorno.")
        self.assertNotContains(panel, "Cuentas y operaciones simuladas")
        self.assertNotContains(panel, 'id="modal-add"')
