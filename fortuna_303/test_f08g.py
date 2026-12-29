from datetime import timedelta
from unittest.mock import patch

import requests
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from applications.payments.checkout import pending_status_url, reserve, start_checkout
from applications.payments.models import PaymentAttempt, VpsPayment
from applications.payments.recovery import recover_attempt
from applications.payments.tests import (
    TEST_SECRETS, make_attempt, make_user, oauth, paypal_order, response,
)


SECRETS = {**TEST_SECRETS, "PAYPAL_WEBHOOK_ID": ""}


def local_url(name, attempt):
    return reverse(f"payments_app:{name}", args=[attempt.pk])


@override_settings(FORTUNA_SECRETS=SECRETS)
class PaymentRecoveryTests(TestCase):
    def setUp(self):
        self.user = make_user("f08g")
        self.client.force_login(self.user)

    def start(self, provider):
        return start_checkout(self.user.pk, "first-payment", "", None, provider)

    def post(self, route, attempt, **data):
        return self.client.post(local_url(route, attempt), data, HTTP_ACCEPT="application/json").json()

    def test_paypal_authentication_failure_before_creating_order_allows_new_checkout(self):
        with patch("requests.Session.request", return_value=response({"message": "private"}, 401)) as api:
            state, location = self.start("paypal")
        api.assert_called_once()
        self.assertTrue(api.call_args.args[1].endswith("/token"))
        attempt = PaymentAttempt.objects.get()
        self.assertEqual((state, attempt.status, attempt.provider_order), ("closed", "closed", None))
        self.assertContains(self.client.get(location), "rechazó la autenticación")
        self.assertNotContains(self.client.get(location), "private")
        def retry_provider(method, url, **kwargs):
            if url.endswith("/token"):
                return oauth()
            current = PaymentAttempt.objects.get(status="open")
            return response({**paypal_order(current, "CREATED"), "id": "ORDERNEW"}, 201)

        with patch("requests.Session.request", side_effect=retry_provider) as api:
            self.assertEqual(self.start("paypal"), ("open", "https://www.sandbox.paypal.com/checkoutnow"))
        self.assertEqual(api.call_count, 2)
        self.assertEqual(PaymentAttempt.objects.count(), 2)

    def test_explicit_paypal_creation_rejection_closes_but_ambiguous_failure_does_not(self):
        with patch("requests.Session.request", side_effect=[oauth(), response({"name": "INVALID_REQUEST"}, 400)]):
            self.assertEqual(self.start("paypal")[0], "closed")
        attempt = PaymentAttempt.objects.get()
        self.assertEqual((attempt.status, attempt.return_outcome), ("closed", "invalid"))
        with patch("requests.Session.request", side_effect=[
            oauth(), response({"details": [{"issue": "DECIMAL_PRECISION"}]}, 422),
        ]):
            self.assertEqual(self.start("paypal")[0], "closed")
        with patch("requests.Session.request", side_effect=[oauth(), requests.Timeout()]):
            self.assertEqual(self.start("paypal")[0], "open")
        pending = PaymentAttempt.objects.get(status="open")
        page = self.client.get(pending_status_url(pending))
        self.assertContains(page, "No se pudo confirmar la apertura")
        self.assertNotContains(page, pending.return_outcome)
        with patch("requests.Session.request") as create:
            self.assertEqual(self.start("paypal"), ("open", pending_status_url(pending)))
        create.assert_not_called()

    def test_paypal_lost_creation_replays_same_key_and_body_then_recovers_once(self):
        order_requests = []

        def api(method, url, **kwargs):
            if url.endswith("/token"):
                return oauth()
            if method == "POST" and url.endswith("/orders"):
                order_requests.append((kwargs["headers"]["PayPal-Request-Id"], kwargs["json"]))
                if len(order_requests) == 1:
                    raise requests.Timeout()
                attempt = PaymentAttempt.objects.get()
                return response({**paypal_order(attempt, "COMPLETED", "COMPLETED"), "id": "ORDERORIGINAL"})
            self.fail("La orden ya pagada no requiere otra captura.")

        with patch("requests.Session.request", side_effect=api):
            self.assertEqual(self.start("paypal")[0], "open")
            attempt = PaymentAttempt.objects.get()
            self.assertEqual(recover_attempt(attempt), "paid")
            self.assertEqual(recover_attempt(attempt), "paid")
        self.assertEqual(len(order_requests), 2)
        self.assertEqual(order_requests[0], order_requests[1])
        self.assertEqual(order_requests[0][0], str(attempt.pk))
        self.assertEqual(attempt.provider_order, "ORDERORIGINAL")
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_paypal_recovery_never_replays_an_old_or_changed_request(self):
        with patch("requests.Session.request", side_effect=[oauth(), requests.Timeout()]):
            self.start("paypal")
        attempt = PaymentAttempt.objects.get()
        with (
            override_settings(PAYMENT_RETURN_ORIGIN="https://other.example.invalid"),
            patch("requests.Session.request") as api,
        ):
            self.assertEqual(recover_attempt(attempt), "original_id_required")
        api.assert_not_called()
        PaymentAttempt.objects.filter(pk=attempt.pk).update(created_at=timezone.now() - timedelta(hours=6))
        with patch("requests.Session.request") as api:
            self.assertEqual(recover_attempt(attempt), "original_id_required")
        api.assert_not_called()
        with patch("requests.Session.request", side_effect=[
            oauth(), response({**paypal_order(attempt, "COMPLETED", "COMPLETED"), "id": "ORDERVERIFIED"}),
        ]) as api:
            self.assertEqual(recover_attempt(attempt, "ORDERVERIFIED"), "paid")
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET"])
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_legacy_paypal_without_creation_marker_must_use_authenticated_original_id(self):
        legacy = reserve(self.user.pk, "first-payment", "", None, "paypal")
        legacy.return_outcome = "temporary_error"
        legacy.save(update_fields=["return_outcome"])
        other = make_user("f08g-other-order")
        unrelated = make_attempt(other, "paypal", suffix="other")
        with patch("requests.Session.request") as api:
            self.assertEqual(recover_attempt(legacy), "original_id_required")
        api.assert_not_called()
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(unrelated, "COMPLETED", "COMPLETED")),
        ]):
            self.assertEqual(recover_attempt(legacy, unrelated.provider_order), "invalid")
        legacy.refresh_from_db()
        self.assertIsNone(legacy.provider_order)
        self.assertFalse(VpsPayment.objects.exists())
        PaymentAttempt.objects.filter(pk=legacy.pk).update(recovery_checked_at=timezone.now() - timedelta(minutes=1))
        with patch("requests.Session.request", side_effect=[
            oauth(), response({**paypal_order(legacy, "VOIDED"), "id": "ORDEROLD"}),
        ]):
            self.assertEqual(recover_attempt(legacy, "ORDEROLD"), "cancelled")
        self.assertEqual((legacy.status, legacy.provider_order), ("closed", "ORDEROLD"))

    def test_cancel_and_following_returns_share_the_three_cycle_limit(self):
        attempt = make_attempt(self.user, "paypal")
        order = response(paypal_order(attempt, "CREATED"))
        with patch("requests.Session.request", side_effect=[oauth(), order] * 4) as api:
            self.assertTrue(self.post("payment_status", attempt)["retry"])
            self.assertTrue(self.post("payment_status", attempt)["retry"])
            self.post("payment_cancel", attempt)
            self.assertEqual(self.client.post(local_url("payment_resume", attempt)).status_code, 302)
            for route in ("payment_cancel", "payment_status", "payment_status"):
                self.assertFalse(self.post(route, attempt)["retry"])
        self.assertEqual(api.call_count, 8)
        attempt.refresh_from_db()
        self.assertEqual(attempt.return_cycles, 3)
        self.assertFalse(VpsPayment.objects.exists())

    def test_paypal_cancel_can_resume_the_same_order_without_capturing_on_cancel(self):
        attempt = make_attempt(self.user, "paypal")
        order = response(paypal_order(attempt, "CREATED"))
        with patch("requests.Session.request", side_effect=[oauth(), order, oauth(), order]) as api:
            result = self.post("payment_cancel", attempt)
            self.assertEqual((result["outcome"], result["retry"]), ("resume_checkout", False))
            page = self.client.get(result["url"])
            self.assertContains(page, "Continuar con Paypal")
            self.assertNotContains(page, "payment-return.js")
            self.assertRedirects(self.client.post(local_url("payment_resume", attempt)),
                                 "https://www.sandbox.paypal.com/checkoutnow", fetch_redirect_response=False)
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET", "POST", "GET"])
        attempt.refresh_from_db()
        self.assertEqual((attempt.return_cycles, attempt.return_started_at), (1, None))
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), response({}, 201), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as provider:
            self.assertEqual(self.post("payment_status", attempt)["outcome"], "pending")
            provider.assert_not_called()
            page = self.client.post(local_url("paypal_finalize", attempt), follow=True)
            self.assertContains(page, "Factura pagada")
        attempt.refresh_from_db()
        self.assertEqual(attempt.return_cycles, 1)
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_paypal_cancellation_closes_only_an_authentically_voided_order(self):
        attempt = make_attempt(self.user, "paypal")
        with patch("requests.Session.request", side_effect=[oauth(), requests.Timeout()]):
            result = self.post("payment_cancel", attempt)
        self.assertIn("pendiente de confirmación", result["message"])
        self.assertNotIn("Pago cancelado", result["message"])
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "open")
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, "VOIDED"))]):
            self.assertEqual(recover_attempt(attempt), "cancelled")
        self.assertEqual(attempt.status, "closed")
        self.assertFalse(VpsPayment.objects.exists())

    def test_cancelled_paypal_browser_does_not_capture_an_approved_order_in_admin(self):
        attempt = make_attempt(self.user, "paypal")
        approved = response(paypal_order(attempt))
        with patch("requests.Session.request", side_effect=[oauth(), approved, oauth(), approved]) as api:
            self.assertEqual(self.post("payment_cancel", attempt)["outcome"], "cancel_review")
            self.assertEqual(recover_attempt(attempt), "cancel_review")
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET", "POST", "GET"])
        self.assertFalse(VpsPayment.objects.exists())
        self.assertEqual(attempt.status, "open")

    def test_pending_purchase_offers_status_and_keeps_other_services_accessible(self):
        vps = make_attempt(self.user, "stripe")
        forex = make_attempt(self.user, "stripe", "forex-plan", suffix="forex")
        listing = self.client.get(reverse("payments_app:payments"))
        self.assertContains(listing, pending_status_url(vps))
        self.assertNotContains(listing, "Adquirir VPS + Copytrading")
        plans = self.client.get(reverse("vps_app:additional_plans"))
        self.assertContains(plans, pending_status_url(forex))
        self.assertContains(plans, reverse("payments_app:payment_form", args=["stock-plan"]))
        for attempt in (vps, forex):
            status_page = self.client.get(pending_status_url(attempt))
            self.assertNotContains(status_page, "payment-reconciliation")
            self.assertNotContains(status_page, "form-payment")

    def test_legacy_return_only_resolves_an_owned_specific_paypal_token(self):
        attempt = make_attempt(self.user, "paypal")
        legacy = reverse("payments_app:payments")
        self.assertRedirects(self.client.get(legacy, {"checkout": "cancelled", "token": attempt.provider_order}),
                             local_url("payment_cancel", attempt), fetch_redirect_response=False)
        other = make_user("f08g-other")
        self.client.force_login(other)
        with patch("requests.Session.request") as provider:
            self.assertEqual(self.client.get(local_url("payment_cancel", attempt)).status_code, 404)
            self.assertEqual(self.client.post(local_url("payment_cancel", attempt)).status_code, 404)
            self.assertContains(self.client.get(legacy, {"checkout": "cancelled", "token": attempt.provider_order}),
                                "Regresaste del proveedor.")
        provider.assert_not_called()

    def test_admin_recovers_bound_legacy_attempt_without_webhook_or_budget_reset(self):
        attempt = make_attempt(self.user, "paypal")
        start = timezone.now() - timedelta(hours=3)
        PaymentAttempt.objects.filter(pk=attempt.pk).update(return_started_at=start, return_cycles=3)
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED"))]) as retrieve:
            self.assertFalse(self.post("payment_status", attempt)["retry"])
            retrieve.assert_not_called()
            self.assertEqual(recover_attempt(attempt), "paid")
            self.assertEqual(recover_attempt(attempt), "paid")
        self.assertEqual(retrieve.call_count, 2)
        self.assertEqual((attempt.return_started_at, attempt.return_cycles), (start, 3))
        self.assertContains(self.client.get(local_url("payment_status", attempt)), "Factura pagada")
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_superuser_admin_action_requires_csrf_and_does_not_accept_arbitrary_states(self):
        attempt = make_attempt(self.user, "paypal")
        admin = make_user("f08g-admin")
        admin.is_staff = admin.is_superuser = True
        admin.save(update_fields=["is_staff", "is_superuser"])
        staff = make_user("f08g-staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        staff.user_permissions.add(Permission.objects.get(codename="view_paymentattempt"))
        url = reverse("admin:payments_paymentattempt_changelist")
        form = {"action": "reconcile_with_provider", "_selected_action": str(attempt.pk)}
        for user in (staff, admin):
            self.client.force_login(user)
            with patch("requests.Session.request") as provider:
                page = self.client.post(url, form)
                if user == admin:
                    self.assertContains(page, "Identificador remoto original")
                provider.assert_not_called()
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(admin)
        self.assertEqual(csrf_client.post(url, {**form, "reconcile": "1"}).status_code, 403)
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED"))]) as retrieve:
            self.assertEqual(self.client.post(url, {**form, "reconcile": "1", "status": "closed"}).status_code, 302)
        self.assertEqual(retrieve.call_count, 2)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "paid")
