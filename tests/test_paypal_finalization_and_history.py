import importlib.util
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Event
from unittest.mock import patch

import requests
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from applications.payments.checkout import CAPTURE_REVIEW, FINANCIAL_CONFLICT, RETIRED_PROVIDER_REVIEW, pending_status_url, start_checkout
from applications.payments.models import PaymentAttempt, VpsPayment
from applications.payments.recovery import recover_attempt
from applications.payments.tests import INVOICE, TEST_SECRETS, make_attempt, make_user, oauth, paypal_order, post_paypal, response
from tests.test_payment_return_budget import run_request
from tests.test_payment_recovery import local_url
from tests.test_payment_conflicts import capture_keys


TRACKING = PaymentAttempt.CaptureTracking


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class InitialApprovalRecoveryTests(TestCase):
    def test_initial_approval_can_be_finalized_after_three_automatic_read_failures(self):
        user = make_user("f08j-buyer")
        self.client.force_login(user)
        attempt = make_attempt(user, "paypal")
        status_url = reverse("payments_app:payment_status", args=[attempt.pk])
        explicit_url = reverse("payments_app:paypal_finalize", args=[attempt.pk])
        with patch("requests.Session.request", side_effect=[
            oauth(), requests.Timeout(), oauth(), requests.Timeout(), oauth(), requests.Timeout(),
            oauth(), response(paypal_order(attempt)),
        ]) as provider:
            for _ in range(3):
                self.client.post(status_url, HTTP_ACCEPT="application/json")
            self.assertEqual(recover_attempt(attempt), "pending")
        attempt.refresh_from_db()
        self.assertEqual((attempt.return_cycles, attempt.buyer_disposition, attempt.status), (3, "", "open"))
        self.assertEqual(attempt.capture_tracking, TRACKING.READY)
        self.assertFalse(any(call.args[1].endswith("/capture") for call in provider.call_args_list))
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), response({}, 201), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as provider:
            self.assertContains(self.client.get(pending_status_url(attempt)), f'action="{explicit_url}"')
            provider.assert_not_called()
            self.assertContains(self.client.post(explicit_url, follow=True), "Factura pagada")
            self.assertContains(self.client.post(explicit_url, follow=True), "Factura pagada")
        self.assertEqual(len(capture_keys(provider)), 1)
        attempt.refresh_from_db()
        self.assertEqual((attempt.return_cycles, attempt.status, attempt.capture_tracking), (3, "paid", TRACKING.REQUESTED))
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_recent_ambiguous_capture_uses_the_same_key_and_keeps_confirmed_pending_capture(self):
        user = make_user("f08j-ambiguous")
        self.client.force_login(user)
        attempt = make_attempt(user, "paypal")
        approved = response(paypal_order(attempt))
        pending = response(paypal_order(attempt, "APPROVED", "PENDING"))
        with patch("requests.Session.request", side_effect=[
            oauth(), approved, requests.Timeout(), approved,
            oauth(), requests.Timeout(), oauth(), requests.Timeout(),
            oauth(), approved, requests.Timeout(), pending,
            oauth(), approved,
            oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ]) as provider:
            for _ in range(3):
                self.client.post(local_url("payment_status", attempt), HTTP_ACCEPT="application/json")
            attempt.refresh_from_db()
            first_capture_at = attempt.capture_requested_at
            self.assertEqual(attempt.capture_tracking, TRACKING.REQUESTED)
            page = self.client.post(local_url("paypal_finalize", attempt), follow=True)
            self.assertContains(page, "captura pendiente")
            self.assertNotContains(page, '<button class="link-button" type="submit">Finalizar pago en PayPal')
            self.assertEqual(recover_attempt(attempt), "capture_pending")
            self.assertEqual(self.client.post(local_url("payment_status", attempt), HTTP_ACCEPT="application/json").json()["retry"], False)
            self.client.post(local_url("paypal_finalize", attempt))
            PaymentAttempt.objects.filter(pk=attempt.pk).update(recovery_checked_at=None)
            self.assertEqual(recover_attempt(attempt), "paid")
        keys = capture_keys(provider)
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])
        attempt.refresh_from_db()
        self.assertEqual((attempt.capture_requested_at, attempt.return_cycles), (first_capture_at, 3))
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_old_or_untracked_capture_stays_in_review_and_admin_can_confirm_paid(self):
        for index, tracking in enumerate((TRACKING.REQUESTED, TRACKING.UNKNOWN)):
            user = make_user(f"f08j-old-{index}")
            self.client.force_login(user)
            attempt = make_attempt(user, "paypal", suffix=str(index))
            PaymentAttempt.objects.filter(pk=attempt.pk).update(
                return_cycles=3, capture_tracking=tracking,
                capture_requested_at=timezone.now() - timedelta(hours=6) if tracking == TRACKING.REQUESTED else None,
            )
            with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt))]) as provider:
                self.assertEqual(recover_attempt(attempt), CAPTURE_REVIEW)
                self.assertNotContains(self.client.get(pending_status_url(attempt)), 'action="' + local_url("paypal_finalize", attempt))
                self.client.post(local_url("paypal_finalize", attempt))
                self.assertEqual(provider.call_count, 2)
                self.assertFalse(capture_keys(provider))
            PaymentAttempt.objects.filter(pk=attempt.pk).update(recovery_checked_at=None)
            paid = paypal_order(attempt, "COMPLETED", "COMPLETED", f"CAPTUREOLD{index}")
            with patch("requests.Session.request", side_effect=[oauth(), response(paid)]):
                self.assertEqual(recover_attempt(attempt), "paid")
        self.assertEqual(VpsPayment.objects.count(), 2)

    def test_exhausted_cancelled_or_funding_rejected_order_cannot_be_finalized(self):
        for index, disposition in enumerate(("cancelled", "funding_declined")):
            user = make_user(f"f08j-stop-{index}")
            self.client.force_login(user)
            attempt = make_attempt(user, "paypal", suffix=str(index))
            PaymentAttempt.objects.filter(pk=attempt.pk).update(return_cycles=3, buyer_disposition=disposition)
            with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt))]) as provider:
                recover_attempt(attempt)
                page = self.client.post(local_url("paypal_finalize", attempt), follow=True)
                self.assertNotContains(page, 'action="' + local_url("paypal_finalize", attempt))
                self.client.post(local_url("payment_status", attempt))
                self.assertEqual(provider.call_count, 2)
        self.assertFalse(VpsPayment.objects.exists())


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class RetiredStripeHistoryTests(TestCase):
    def setUp(self):
        self.user = make_user("f08j-history")
        self.client.force_login(self.user)

    def test_starts_without_sdk_and_rejects_tampered_providers_and_retired_routes(self):
        self.assertIsNone(importlib.util.find_spec("stripe"))
        checkout = reverse("payments_app:checkout_session")
        form = self.client.get(reverse("payments_app:payment_form", args=["first-payment"]))
        self.assertContains(form, "Pagar con PayPal")
        self.assertNotContains(form, 'name="payment-method"')
        with patch("requests.Session.request") as provider:
            for method in ("stripe", "unknown", ["stripe", "paypal"]):
                page = self.client.post(checkout, {"type": "first-payment", "terms-and-conditions": "True",
                                                   "payment-method": method}, follow=True)
                self.assertContains(page, "PayPal es el único método de pago disponible")
            for route in (self.client.get, self.client.post):
                page = route("/webhook-stripe/")
                self.assertEqual(page.status_code, 404)
            provider.assert_not_called()
        self.assertFalse(PaymentAttempt.objects.exists())

    def test_historical_paid_invoice_remains_visible_to_owner_and_admin(self):
        attempt = make_attempt(self.user, "stripe")
        invoice = VpsPayment.objects.create(id_user=self.user, **{
            **INVOICE, "status": "Pagado", "payment_method": "Stripe", "transaction_id": "pi_historical_f08j",
        })
        PaymentAttempt.objects.filter(pk=attempt.pk).update(
            status="paid", transaction_id=invoice.transaction_id, fulfilled_payment_id=invoice.pk,
            return_outcome=FINANCIAL_CONFLICT, conflicting_transaction_id="pi_historical_conflict",
        )
        with patch("requests.Session.request") as provider:
            page = self.client.get(local_url("payment_status", attempt))
            self.assertContains(page, "Factura pagada")
            self.assertContains(page, invoice.transaction_id)
            self.assertContains(self.client.get(reverse("payments_app:payments")), "Stripe")
            operator = make_user("f08j-admin")
            operator.is_staff = operator.is_superuser = True
            operator.save(update_fields=["is_staff", "is_superuser"])
            self.client.force_login(operator)
            self.assertContains(self.client.get(reverse("admin:payments_vpspayment_changelist")), "Stripe")
            self.assertContains(self.client.get(reverse("admin:payments_paymentattempt_changelist")), "Stripe · retirado")
            self.assertEqual(self.client.get(local_url("payment_status", attempt)).status_code, 404)
            provider.assert_not_called()

    def test_stripe_open_or_uncertain_attempts_remain_unchanged_and_block_payment(self):
        for index, (status, outcome) in enumerate((("open", "checkout_reserved"), ("closed", "temporary_error"))):
            user = make_user(f"f08j-review-{index}")
            self.client.force_login(user)
            attempt = make_attempt(user, "stripe", suffix=str(index))
            PaymentAttempt.objects.filter(pk=attempt.pk).update(status=status, return_outcome=outcome)
            before = PaymentAttempt.objects.values().get(pk=attempt.pk)
            with patch("requests.Session.request") as provider:
                self.assertEqual(start_checkout(user.pk, "first-payment", "", None), (status, pending_status_url(attempt)))
                page = self.client.get(pending_status_url(attempt))
                self.assertContains(page, "Este intento de Stripe requiere revisión financiera")
                for name in ("payment_status", "payment_cancel", "payment_resume"):
                    self.client.post(local_url(name, attempt), {"manual": "1"})
                attempt.refresh_from_db()
                self.assertEqual(recover_attempt(attempt, "cs_other"), RETIRED_PROVIDER_REVIEW)
                provider.assert_not_called()
            self.assertEqual(PaymentAttempt.objects.values().get(pk=attempt.pk), before)

    def test_admin_rejects_forged_expiration_and_keeps_financial_review(self):
        attempt = make_attempt(self.user, "stripe")
        operator = make_user("f08j-operator")
        operator.is_staff = operator.is_superuser = True
        operator.save(update_fields=["is_staff", "is_superuser"])
        self.client.force_login(operator)
        url = reverse("admin:payments_paymentattempt_changelist")
        with patch("requests.Session.request") as provider:
            self.assertContains(self.client.get(url, {"financial_review": "required"}), attempt.reference)
            page = self.client.post(url, {
                "action": "reconcile_with_provider", "_selected_action": str(attempt.pk),
                "reconcile": "1", "operation": "expire", "status": "closed",
            }, follow=True)
            self.assertContains(page, "proveedor retirado")
            self.assertContains(page, "evidencia externa autorizada")
            provider.assert_not_called()
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.provider, attempt.recovery_checked_at), ("open", "stripe", None))

    def test_retired_renewal_blocks_same_period_and_allows_independent_paypal_purchase(self):
        invoice = VpsPayment.objects.create(id_user=self.user, **INVOICE)
        duplicate = VpsPayment.objects.create(id_user=self.user, **INVOICE)
        attempt = make_attempt(self.user, "stripe", "renewal-vps", invoice.pk)
        with patch("requests.Session.request") as provider:
            self.assertEqual(start_checkout(self.user.pk, "renewal-vps", "", duplicate.pk),
                             ("open", pending_status_url(attempt)))
            provider.assert_not_called()

        def provider(method, url, **kwargs):
            if url.endswith("/token"):
                return oauth()
            order = PaymentAttempt.objects.get(service="stock-plan")
            return response({**paypal_order(order, "CREATED"), "id": "ORDERINDEPENDENT"})

        with patch("requests.Session.request", side_effect=provider) as api:
            self.assertEqual(start_checkout(self.user.pk, "stock-plan", "", None),
                             ("open", "https://www.sandbox.paypal.com/checkoutnow"))
        self.assertEqual(api.call_count, 2)
        self.assertEqual(PaymentAttempt.objects.get(service="stock-plan").provider, "paypal")


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class ConcurrentInitialApprovalTests(TransactionTestCase):
    def test_two_tabs_cannot_finalize_the_initial_approval_twice(self):
        buyer = make_user("f08j-concurrent")
        attempt = make_attempt(buyer, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(return_cycles=3)
        clients = Client(), Client()
        for client in clients:
            client.force_login(buyer)
        capturing, release = Event(), Event()

        def provider(method, url, **kwargs):
            if url.endswith("/token"):
                return oauth()
            if url.endswith("/capture"):
                capturing.set()
                self.assertTrue(release.wait(8))
                return response({}, 201)
            return response(paypal_order(attempt, "COMPLETED", "COMPLETED") if release.is_set() else paypal_order(attempt))

        with patch("requests.Session.request", side_effect=provider) as api, ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run_request, lambda: clients[0].post(local_url("paypal_finalize", attempt), follow=True))
            self.assertTrue(capturing.wait(8))
            try:
                second = pool.submit(run_request, lambda: clients[1].post(local_url("paypal_finalize", attempt), follow=True))
                self.assertContains(second.result(5), "otra operación en curso")
            finally:
                release.set()
            self.assertContains(first.result(5), "Factura pagada")
        self.assertEqual(len(capture_keys(api)), 1)
        self.assertEqual(VpsPayment.objects.count(), 1)


class PayPalCaptureTrackingMigrationTests(TransactionTestCase):
    def test_0009_preserves_history_and_distinguishes_untracked_captures_from_new_orders(self):
        runner = MigrationExecutor(connection)
        latest = runner.loader.graph.leaf_nodes()
        previous = [("payments", "0008_payment_conflict_evidence") if app == "payments" else (app, name)
                    for app, name in latest]
        runner.migrate(previous)
        try:
            apps = MigrationExecutor(connection).loader.project_state(previous).apps
            model = apps.get_model("payments", "PaymentAttempt")
            buyer = make_user("f08j-migration", apps)
            rows = [
                model.objects.create(user=buyer, service="first-payment", provider="stripe", amount=Decimal("20.00"),
                                     description="Histórico", provider_order="cs_f08j_historical", provider_customer="cus_f08j",
                                     return_outcome=FINANCIAL_CONFLICT, conflicting_transaction_id="pi_f08j", return_cycles=1),
                model.objects.create(user=buyer, service="forex-plan", plan="inicio", provider="paypal", amount=Decimal("87.00"),
                                     description="Histórico", provider_order="ORDERF08J", return_cycles=3),
            ]
        finally:
            MigrationExecutor(connection).migrate(latest)
        for row in rows:
            attempt = PaymentAttempt.objects.get(pk=row.pk)
            for field in ("status", "provider", "provider_order", "provider_customer", "return_outcome",
                          "return_cycles", "transaction_id", "conflicting_transaction_id", "amount"):
                self.assertEqual(getattr(attempt, field), getattr(row, field))
            self.assertEqual(attempt.capture_tracking, TRACKING.UNKNOWN)
            self.assertIsNone(attempt.capture_requested_at)
        self.assertEqual(make_attempt(make_user("f08j-new"), "paypal").capture_tracking, TRACKING.READY)
