from pathlib import Path
from unittest.mock import Mock, patch

from django.contrib import admin
from django.contrib.staticfiles import finders
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from applications.payments.models import ForexPlanPayment, StockPlanPayment, TraderPayment, VpsPayment
from applications.payments.tests import INVOICE, make_attempt, management
from applications.users.models import Level, User
from applications.users.tests import CAPTCHA, PASSWORD, make_user


class PublicPagesTests(SimpleTestCase):
    def test_home_and_404_render_with_debug_off(self):
        response = self.client.get("/")
        self.assertTemplateUsed(response, "home/home.html")
        self.assertContains(response, reverse("users_app:user_register"))
        response = self.client.get("/ruta-inexistente-f06/")
        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, "home/error_404.html")

    def test_admin_assets_resolve_to_installed_django(self):
        official = Path(admin.__file__).parent / "static"
        for path in ("admin/css/base.css", "admin/js/vendor/jquery/jquery.js", "admin/img/icon-yes.svg"):
            with self.subTest(path=path):
                self.assertEqual([Path(p) for p in finders.find(path, find_all=True)], [official / path])
        self.assertIsNotNone(finders.find("css/styles.css"))

    @override_settings(DEBUG=False)
    def test_unexpected_error_renders_generic_500(self):
        client = Client(raise_request_exception=False)
        with patch("applications.home.views.HomeTemplateView.get", side_effect=RuntimeError("synthetic-detail")):
            response = client.get("/")
        self.assertNotContains(response, "synthetic-detail", status_code=500)


class FormRenderingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.level = Level.objects.create(account_level="0", min_balance=0, max_balance=1000, price=20)
        cls.user = make_user(cls.level, "forms@example.invalid")

    def test_account_forms_render_csrf_and_expected_fields(self):
        forms = (
            ("user_register", (), ("name", "last_name", "email", "password1", "password2", "captcha")),
            ("user_login", (), ("email", "password", "captcha")),
            ("user_verification", (self.user.pk,), ("validation_code",)),
            ("user_email_password", (), ("email", "captcha")),
            ("user_change_password", (), ("validation_code", "password1", "password2")),
            ("update_password", (), ("password1", "password2", "password3")),
        )
        self.client.force_login(self.user)
        for name, args, fields in forms:
            with self.subTest(form=name):
                response = self.client.get(reverse(f"users_app:{name}", args=args))
                for field in ("csrfmiddlewaretoken", *fields):
                    self.assertContains(response, f'name="{field}"')

    def test_registration_displays_validation_errors(self):
        response = self.client.post(reverse("users_app:user_register"), {})
        form = response.context["form"]
        for field in ("name", "last_name", "email", "password1", "password2", "captcha"):
            self.assertContains(response, form.errors[field], html=True)

    def test_registration_handles_missing_or_ambiguous_initial_level(self):
        self.level.account_level = "1"
        self.level.save(update_fields=["account_level"])
        for count in (0, 2):
            with self.subTest(initial_levels=count):
                for _ in range(count):
                    Level.objects.create(account_level="0", min_balance=0, max_balance=1000, price=20)
                with (
                    patch("django_recaptcha.fields.client.submit", return_value=Mock(
                        is_valid=True, action="register", extra_data={"score": 1},
                    )),
                    self.assertLogs("applications.users.views", "ERROR"),
                ):
                    response = self.client.post(reverse("users_app:user_register"), {
                        **CAPTCHA, "name": "Nueva", "last_name": "Cuenta", "email": "new@example.invalid",
                        "password1": PASSWORD, "password2": PASSWORD,
                    })
                self.assertContains(response, "El registro no está disponible temporalmente.")
                self.assertFalse(User.objects.filter(email="new@example.invalid").exists())

    def test_purchase_forms_and_additional_plans_render_server_quotes(self):
        self.client.force_login(self.user)
        plans = self.client.get(reverse("vps_app:additional_plans"))
        for service, plan, amount in (
            ("first-payment", "", 20), ("forex-plan", "inicio", 87),
            ("forex-plan", "elevate", 97), ("stock-plan", "", 797),
        ):
            with self.subTest(service=service, plan=plan):
                path = reverse("payments_app:payment_form", args=[service])
                response = self.client.get(path, {"plan": plan})
                self.assertEqual(response.context["price"], amount)
                self.assert_payment_form(response, service)
                if plan:
                    self.assertContains(plans, f'{path}?plan={plan}')
                    self.assertContains(response, f'name="plan-type" value="{plan}"')
                elif service == "stock-plan":
                    self.assertContains(plans, path)

    def assert_payment_form(self, response, service):
        self.assertTemplateUsed(response, "payments/payment-form.html")
        self.assertContains(response, f'action="{reverse("payments_app:checkout_session")}"')
        self.assertContains(response, f'name="type" value="{service}"')
        self.assertContains(response, "Pagar con PayPal")
        self.assertNotContains(response, 'name="payment-method"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')

    def test_payment_listing_and_each_owned_renewal_render(self):
        self.client.force_login(self.user)
        invoices = {
            "renewal-vps": VpsPayment.objects.create(id_user=self.user, **INVOICE),
            "renewal-trader": TraderPayment.objects.create(
                id_user=self.user, id_management=management(self.user), **INVOICE,
            ),
            "renewal-forex": ForexPlanPayment.objects.create(id_user=self.user, plan_type="inicio", **INVOICE),
            "renewal-stock": StockPlanPayment.objects.create(id_user=self.user, **INVOICE),
        }
        listing = self.client.get(reverse("payments_app:payments"))
        self.assertTemplateUsed(listing, "payments/payments.html")
        for service, invoice in invoices.items():
            with self.subTest(service=service):
                path = reverse("payments_app:payment_renewal", args=[service, invoice.pk])
                self.assertContains(listing, path)
                response = self.client.get(path)
                self.assertEqual(response.context["price"], invoice.total)
                self.assert_payment_form(response, service)
                self.assertContains(response, f'name="id-payment" value="{invoice.pk}"')

    def test_paypal_confirmation_renders_owned_post_form_and_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        attempt = make_attempt(self.user, "paypal")
        path = reverse("payments_app:paypal_confirmation")
        response = client.get(path, {"token": attempt.provider_order})
        self.assertTemplateUsed(response, "payments/paypal-confirmation.html")
        self.assertContains(response, f'name="token" value="{attempt.provider_order}"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertEqual(client.post(path, {"token": attempt.provider_order}).status_code, 403)

    def test_panel_renders_mt5_form_and_empty_history_can_be_paginated(self):
        self.user.subscriber = True
        self.user.save(update_fields=["subscriber"])
        self.client.force_login(self.user)
        path = reverse("vps_app:panel_user")
        with patch("applications.vps.views.trading_history", return_value=None):
            response = self.client.get(path)
            self.assertTemplateUsed(response, "vps/panel-user.html")
            self.assertContains(response, f'action="{reverse("vps_app:add_account_mt5")}"')
            for field in ("login", "password", "server"):
                self.assertContains(response, f'name="{field}"')
            response = self.client.get(path, {"page2": "2"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"operations": [], "total_pages": 1})

    def test_admin_login_and_superuser_pages_render(self):
        path = reverse("admin:index")
        self.assertRedirects(self.client.get(path), reverse("admin:login") + "?next=" + path)
        self.user.is_superuser = self.user.is_staff = True
        self.user.save(update_fields=["is_superuser", "is_staff"])
        self.assertTrue(self.client.login(email=self.user.email, password=PASSWORD))
        self.assertContains(self.client.get(path), reverse("admin:users_user_changelist"))
        response = self.client.get(reverse("admin:users_user_change", args=[self.user.pk]))
        self.assertContains(response, 'name="email"')
