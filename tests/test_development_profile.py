import ast
import os
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from django_recaptcha.fields import ReCaptchaField

from applications.home.forms import ContactForm
from applications.payments.environment import PaymentEnvironment, buyer_allowed
from applications.users.models import User
from applications.users.forms import EmailPasswordForm, UserLoginForm, UserRegisterForm
from tests.test_local_configuration import MANUAL_CONFIG, load_manual_profile


class DevelopmentProfileTests(SimpleTestCase):
    def test_default_entry_points_select_development(self):
        for name in ("manage.py", "fortuna_303/wsgi.py", "fortuna_303/asgi.py"):
            tree = ast.parse((settings.BASE_DIR / name).read_text(encoding="utf-8"))
            selections = [
                node for node in ast.walk(tree) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute) and node.func.attr == "setdefault"
                and node.args and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "DJANGO_SETTINGS_MODULE"
            ]
            self.assertEqual(len(selections), 1)
            self.assertEqual(selections[0].args[1].value, "fortuna_303.settings.development")

    def test_manage_test_automatically_selects_protected_profile(self):
        from manage import main
        with patch.dict(os.environ, {}, clear=True), patch(
            "sys.argv", ["manage.py", "test"],
        ), patch("django.core.management.execute_from_command_line") as execute:
            main()
            self.assertEqual(os.environ["DJANGO_SETTINGS_MODULE"], "fortuna_303.settings.postgres_test")
            execute.assert_called_once()

    def test_manage_test_rejects_production_profile(self):
        from manage import main
        for environment, args in (
            ({"DJANGO_SETTINGS_MODULE": "fortuna_303.settings.prod"}, []),
            ({}, ["--settings=fortuna_303.settings.prod"]),
            ({}, ["--settings", "fortuna_303.settings.prod"]),
        ):
            with self.subTest(args=args), patch.dict(os.environ, environment, clear=True), patch(
                "sys.argv", ["manage.py", "test", *args],
            ), patch("django.core.management.execute_from_command_line") as execute:
                with self.assertRaises(SystemExit):
                    main()
                execute.assert_not_called()

    def test_no_extra_environment_or_provider_keys_needed_for_navigation(self):
        values = {k: v for k, v in MANUAL_CONFIG.items() if k in {
            "SECRET_KEY", "DB_NAME", "HOST", "PORT", "USER", "PASSWORD",
        }}
        with patch.dict("os.environ", {}, clear=True), patch(
            "fortuna_303.settings.secrets.read_secrets", return_value=values,
        ), patch("django.db.backends.signals.connection_created.connect"):
            import runpy
            config = runpy.run_module("fortuna_303.settings.development")
        self.assertEqual(config["PAYMENT_RETURN_ORIGIN"], "http://127.0.0.1:8000")
        self.assertEqual(config["PAYMENT_ENVIRONMENT"], "sandbox")
        self.assertIsNone(config["SANDBOX_BUYER_EMAILS"])
        self.assertEqual(config["DATABASES"]["default"]["NAME"], "fortuna_local")
        self.assertTrue(config["RECAPTCHA_LOCAL_FALLBACK"])
        self.assertTrue(config["MANUAL_SANDBOX"])
        self.assertFalse(config["PAYMENTS_LIVE_MODE"])
        self.assertNotIn("STRIPE_PRIVATE_KEY", config["FORTUNA_SECRETS"])
        self.assertNotIn("METAAPI_TOKEN", config["FORTUNA_SECRETS"])
        self.assertEqual(config["MAILERS"]["default"]["BACKEND"], "django.core.mail.backends.console.EmailBackend")

    @override_settings(MANUAL_SANDBOX=True, PAYMENTS_LIVE_MODE=False, SANDBOX_BUYER_EMAILS=None)
    def test_active_local_account_does_not_need_special_buyer_flag(self):
        user = User(email="local@example.invalid", is_active=True, sandbox_buyer=False)
        for environment in (PaymentEnvironment.SANDBOX, PaymentEnvironment.SIMULATED):
            self.assertTrue(buyer_allowed(user, environment))
        user.is_active = False
        self.assertFalse(buyer_allowed(user, PaymentEnvironment.SANDBOX))
        user.is_active = True
        with override_settings(SANDBOX_BUYER_EMAILS={user.email}):
            self.assertFalse(buyer_allowed(user, PaymentEnvironment.SANDBOX))
            user.sandbox_buyer = True
            self.assertTrue(buyer_allowed(user, PaymentEnvironment.SANDBOX))
        with override_settings(MANUAL_SANDBOX=False, PAYMENTS_LIVE_MODE=True):
            self.assertFalse(buyer_allowed(user, PaymentEnvironment.SANDBOX))
            self.assertFalse(buyer_allowed(user, PaymentEnvironment.LIVE))
            user.sandbox_buyer = False
            self.assertTrue(buyer_allowed(user, PaymentEnvironment.LIVE))

    @override_settings(MANUAL_SANDBOX=True, RECAPTCHA_LOCAL_FALLBACK=True)
    def test_local_forms_do_not_require_an_artificial_confirmation(self):
        instances = [ContactForm(), UserRegisterForm(), EmailPasswordForm(), UserLoginForm(request=None)]
        for form in instances:
            with self.subTest(form=type(form).__name__):
                self.assertNotIn("captcha", form.fields)

    @override_settings(MANUAL_SANDBOX=False, RECAPTCHA_LOCAL_FALLBACK=True)
    def test_production_never_uses_the_local_captcha_alternative(self):
        for form in (ContactForm(), UserRegisterForm(), EmailPasswordForm(), UserLoginForm(request=None)):
            self.assertIsInstance(form.fields["captcha"], ReCaptchaField)

    @override_settings(MANUAL_SANDBOX=True, RECAPTCHA_LOCAL_FALLBACK=True)
    def test_contact_renders_full_form_and_sends_only_to_local_test_mailbox(self):
        path = reverse("home_app:contact")
        response = self.client.get(path)
        for name in ("name", "last_name", "email", "affair", "message"):
            self.assertContains(response, f'name="{name}"')
        response = self.client.post(path, {
            "name": "Prueba", "last_name": "Local", "email": "sender@example.invalid",
            "affair": "Consulta sintética", "message": "Mensaje sintético",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["fortuna@example.invalid"])

    def test_public_routes_forms_and_error_pages_render(self):
        for path in ("/", "/contact/", "/how-does-it-work/", "/terms/", "/privacy-policy/",
                     "/user-login/", "/user-register/", "/email-password/"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'id="contenido"')
                self.assertContains(response, 'aria-controls="public-navigation"')
        self.assertEqual(self.client.get("/missing-f08c/").status_code, 404)

    def test_local_database_configuration_rejects_historical_reference(self):
        values = {**MANUAL_CONFIG, "DB_NAME": "fortuna303_migracion"}
        from django.core.exceptions import ImproperlyConfigured
        with self.assertRaises(ImproperlyConfigured):
            load_manual_profile(values)
