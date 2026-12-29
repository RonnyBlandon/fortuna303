from unittest.mock import Mock, patch

from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse

from applications.users.views import UserLoginView


@override_settings(ALLOWED_HOSTS=["127.0.0.1"])
class LoginReturnTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.login_path = reverse("users_app:user_login")
        self.confirm = reverse("payments_app:paypal_confirmation") + "?token=EXAMPLE123"
        self.panel = reverse("vps_app:panel_user")

    def view(self, request):
        view = UserLoginView()
        view.setup(request)
        return view

    def test_return_to_paypal_after_login(self):
        request = self.factory.get(self.login_path, {"next": self.confirm}, HTTP_HOST="127.0.0.1")
        self.assertEqual(self.view(request).get_redirect_url(), self.confirm)
        request = self.factory.post(self.login_path, {"next": self.confirm}, HTTP_HOST="127.0.0.1")
        with patch("applications.users.views.login"):
            response = self.view(request).form_valid(Mock())
        self.assertEqual(response.url, self.confirm)

    def test_reject_external_or_insecure_redirect(self):
        for target in ("https://evil.example/", "//evil.example/", "http://127.0.0.1/path", "/\\evil.example"):
            with self.subTest(target=target):
                request = self.factory.post(self.login_path, {"next": target},
                                            HTTP_HOST="127.0.0.1", secure=True)
                self.assertEqual(self.view(request).get_success_url(), self.panel)

    def test_normal_login_goes_to_panel(self):
        request = self.factory.post(self.login_path, HTTP_HOST="127.0.0.1")
        self.assertEqual(self.view(request).get_success_url(), self.panel)


class PendingPaymentReturnTests(SimpleTestCase):
    def test_pending_link_can_start_original_order_without_a_new_checkout(self):
        from applications.payments.models import PaymentAttempt
        from applications.payments.views import PaymentStatusView

        factory = RequestFactory()
        attempt = Mock(
            provider=PaymentAttempt.Provider.PAYPAL,
            operational_environment=True, status=PaymentAttempt.Status.OPEN,
            provider_order="EXAMPLE123", buyer_disposition="", return_cycles=0,
            return_started_at=None, return_outcome="",
        )
        view = PaymentStatusView()
        view.setup(factory.get("/payments/status/example/?checkout=pending"))
        self.assertFalse(view.can_auto_process(attempt))
        self.assertTrue(view.can_start_reconciliation(attempt))
        view.setup(factory.get("/payments/status/example/"))
        self.assertTrue(view.can_auto_process(attempt))
        attempt.return_cycles = 3
        self.assertFalse(view.can_start_reconciliation(attempt))
        attempt.return_cycles = 0
        attempt.status = PaymentAttempt.Status.PAID
        self.assertFalse(view.can_start_reconciliation(attempt))
