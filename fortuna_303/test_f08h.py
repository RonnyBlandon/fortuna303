from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import requests
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from applications.payments.checkout import FINANCIAL_CONFLICT, pending_status_url, start_checkout
from applications.payments.models import PaymentAttempt, VpsPayment
from applications.payments.recovery import recover_attempt
from applications.payments.tests import (
    TEST_SECRETS, make_attempt, make_user, oauth, paypal_order, paypal_webhook_response, post_paypal, response,
)
from fortuna_303.test_f08f import run_request
from fortuna_303.test_f08g import SECRETS, local_url


@override_settings(FORTUNA_SECRETS=SECRETS)
class PaymentLifecycleTests(TestCase):
    def setUp(self):
        self.user = make_user("f08h")
        self.client.force_login(self.user)

    def post(self, route, attempt, **data):
        return self.client.post(local_url(route, attempt), data, HTTP_ACCEPT="application/json")

    def retriable_funding(self, issue):
        attempt = make_attempt(self.user, "paypal")
        order = response(paypal_order(attempt))
        with patch("requests.Session.request", side_effect=[
            oauth(), order, response({"details": [{"issue": issue}]}, 422), order,
        ]) as api:
            result = self.post("payment_status", attempt).json()
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "open")
        self.assertFalse(result["retry"])
        self.assertEqual(api.call_count, 4)
        return attempt

    def test_instrument_declined_does_not_close_the_original_order(self):
        attempt = self.retriable_funding("INSTRUMENT_DECLINED")
        with patch("requests.Session.request") as api:
            self.assertEqual(start_checkout(self.user.pk, "first-payment", "", None)[0], "open")
        api.assert_not_called()
        self.assertEqual(PaymentAttempt.objects.get().pk, attempt.pk)

    def test_resume_post_credits_session_that_completed_since_it_was_open(self):
        attempt = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(return_outcome="resume_checkout")
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED"))]) as query:
            self.client.get(local_url("payment_resume", attempt))
            query.assert_not_called()
            self.assertEqual(self.post("payment_resume", attempt).status_code, 302)
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_historical_cancelled_paypal_order_cannot_be_captured_via_return(self):
        attempt = make_attempt(self.user, "paypal")
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt))]):
            self.post("payment_cancel", attempt)
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt))]) as api:
            self.post("payment_status", attempt)
        self.assertFalse(any(call.args[1].endswith("/capture") for call in api.call_args_list))
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "open")

    def test_terminal_paypal_funding_decline_differs_from_approved_without_capture(self):
        attempt = make_attempt(self.user, "paypal")
        with patch("requests.Session.request", side_effect=[
            oauth(), response(paypal_order(attempt)), response({"details": [{"issue": "INSTRUMENT_DECLINED"}]}, 422),
            response(paypal_order(attempt, "COMPLETED", "DECLINED")),
        ]):
            self.assertEqual(self.post("payment_status", attempt).json()["outcome"], "rejected")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "closed")
        page = self.client.get(pending_status_url(attempt))
        self.assertContains(page, "Volver a comprar")
        self.assertFalse(VpsPayment.objects.exists())

    def test_decline_with_failed_readback_does_not_allow_admin_to_capture(self):
        attempt = make_attempt(self.user, "paypal")
        approved = response(paypal_order(attempt))
        with patch("requests.Session.request", side_effect=[
            oauth(), approved, response({"details": [{"issue": "INSTRUMENT_DECLINED"}]}, 422), requests.Timeout(),
        ]):
            self.assertFalse(self.post("payment_status", attempt).json()["retry"])
        with patch("requests.Session.request", side_effect=[oauth(), approved]) as api:
            self.assertEqual(recover_attempt(attempt), "pending")
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET"])
        self.assertEqual(attempt.buyer_disposition, PaymentAttempt.BuyerDisposition.FUNDING_DECLINED)

    def test_explicit_cancel_does_not_bypass_cooldown_or_budget(self):
        attempt = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(
            return_cycles=3, return_started_at=timezone.now() - timedelta(minutes=1),
        )
        page = self.client.get(local_url("payment_cancel", attempt))
        self.assertContains(page, "Solicitar cancelación")
        self.assertNotContains(page, 'id="payment-reconciliation"')
        other_tab = Client()
        other_tab.force_login(self.user)
        with patch("requests.Session.request", side_effect=requests.Timeout("private")) as api:
            self.assertEqual(self.post("payment_cancel", attempt, manual="1").json()["outcome"], "temporary_error")
            for browser in (self.client, other_tab):
                self.assertEqual(browser.post(local_url("payment_cancel", attempt), {"manual": "1"},
                                              HTTP_ACCEPT="application/json").json()["outcome"], "cooldown")
                browser.get(local_url("payment_cancel", attempt))
            api.assert_called_once()
        attempt.refresh_from_db()
        self.assertEqual((attempt.return_cycles, attempt.status), (3, "open"))

    def test_manual_cancel_error_redirects_to_status_without_starting_an_automatic_return(self):
        attempt = make_attempt(self.user, "paypal")
        with patch("requests.Session.request", side_effect=requests.Timeout("private")) as api:
            page = self.client.post(local_url("payment_cancel", attempt), {"manual": "1"}, follow=True)
        self.assertContains(page, "Pago pendiente de confirmación")
        self.assertNotContains(page, 'id="payment-reconciliation"')
        api.assert_called_once()
        attempt.refresh_from_db()
        self.assertEqual(attempt.return_cycles, 0)

    def test_resume_paypal_annulled_or_paid_settles_without_new_capture(self):
        for index, (order_status, capture, expected) in enumerate((
            ("VOIDED", None, "Pago cancelado."), ("COMPLETED", "COMPLETED", "Factura pagada"),
        )):
            buyer = make_user(f"f08h-resume-{index}")
            self.client.force_login(buyer)
            attempt = make_attempt(buyer, "paypal", suffix=str(index))
            PaymentAttempt.objects.filter(pk=attempt.pk).update(return_outcome="resume_checkout")
            with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, order_status, capture))]) as api:
                self.assertRedirects(self.post("payment_resume", attempt), pending_status_url(attempt))
                self.post("payment_resume", attempt)
            self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET"])
            self.assertContains(self.client.get(pending_status_url(attempt)), expected)
        self.assertEqual(VpsPayment.objects.count(), 1)

    def test_resume_missing_link_or_communication_error_cannot_loop(self):
        for index, outcome in enumerate(("resume_unavailable", "temporary_error")):
            buyer = make_user(f"f08h-noresume-{index}")
            self.client.force_login(buyer)
            attempt = make_attempt(buyer, "paypal", suffix=str(index))
            PaymentAttempt.objects.filter(pk=attempt.pk).update(return_outcome="resume_checkout")
            provider = [oauth(), response({**paypal_order(attempt, "CREATED"), "links": []})]
            if outcome == "temporary_error":
                provider[1] = requests.Timeout()
            with patch("requests.Session.request", side_effect=provider) as api:
                self.post("payment_resume", attempt)
                self.post("payment_resume", attempt)
            self.assertEqual(api.call_count, 2)
            attempt.refresh_from_db()
            self.assertEqual((attempt.status, attempt.return_outcome), ("open", outcome))
            self.assertNotContains(self.client.get(pending_status_url(attempt)), "Continuar con")

    def test_cancelled_approved_order_without_link_stays_pending_until_void(self):
        attempt = make_attempt(self.user, "paypal")
        approved = response({**paypal_order(attempt), "links": []})
        with patch("requests.Session.request", side_effect=[oauth(), approved, oauth(), approved]) as api:
            self.assertEqual(self.post("payment_cancel", attempt).json()["outcome"], "cancel_review")
            self.assertEqual(recover_attempt(attempt), "cancel_review")
        self.assertEqual([call.args[0] for call in api.call_args_list], ["POST", "GET", "POST", "GET"])
        self.assertNotContains(self.client.get(pending_status_url(attempt)), "Continuar con")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(recovery_checked_at=timezone.now() - timedelta(minutes=1))
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, "VOIDED"))]):
            self.assertEqual(recover_attempt(attempt), "cancelled")

    def test_isolated_paypal_not_found_does_not_release_the_obligation(self):
        attempt = make_attempt(self.user, "paypal")
        with patch("requests.Session.request", side_effect=[oauth(), response({"name": "RESOURCE_NOT_FOUND"}, 404)]):
            self.assertEqual(self.post("payment_cancel", attempt).json()["outcome"], "pending")
        self.assertEqual(start_checkout(self.user.pk, "first-payment", "", None),
                         ("open", pending_status_url(attempt)))
        self.assertFalse(VpsPayment.objects.exists())

    def test_paypal_funding_decline_requires_review_even_when_provider_links_reapproval(self):
        attempt = make_attempt(self.user, "paypal")
        approved = response(paypal_order(attempt))
        reapprove = response(paypal_order(attempt, "PAYER_ACTION_REQUIRED"))
        declined = response({"details": [{"issue": "INSTRUMENT_DECLINED"}]}, 422)
        with patch("requests.Session.request", side_effect=[
            oauth(), approved, declined, reapprove, oauth(), reapprove,
        ]) as api:
            self.assertEqual(self.post("payment_status", attempt).json()["outcome"], "invalid_method")
            self.client.get(local_url("payment_resume", attempt))
            self.assertEqual(api.call_count, 4)
            self.assertEqual(recover_attempt(attempt), "pending")
            self.assertEqual(self.post("payment_resume", attempt).url, pending_status_url(attempt))
            self.assertEqual(self.post("payment_status", attempt).json()["outcome"], "pending")
        self.assertEqual(sum(call.args[1].endswith("/capture") for call in api.call_args_list), 1)
        page = self.client.get(pending_status_url(attempt))
        self.assertNotContains(page, "Continuar con")
        self.assertContains(page, "requiere una revisión en PayPal")
        self.assertFalse(VpsPayment.objects.exists())

    def test_resume_and_manual_cancellation_require_owner_and_csrf(self):
        attempt = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(return_outcome="resume_checkout")
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        with patch("requests.Session.request") as api:
            for route in ("payment_resume", "payment_cancel"):
                self.assertEqual(csrf.post(local_url(route, attempt), {"manual": "1"}).status_code, 403)
                self.client.force_login(make_user(f"other-{route[-6:]}"))
                self.assertEqual(self.post(route, attempt, manual="1").status_code, 404)
            api.assert_not_called()

    @override_settings(FORTUNA_SECRETS=TEST_SECRETS)
    def test_late_payment_against_closed_attempt_blocks_the_obligation_without_accrediting(self):
        attempt = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(status="closed", return_outcome="cancelled")
        with patch("requests.Session.request", side_effect=[
            oauth(), response({"verification_status": "SUCCESS"}), response(paypal_order(attempt, "COMPLETED", "COMPLETED")),
        ] * 2):
            for _ in range(2):
                self.assertEqual(post_paypal(Client(), attempt).status_code, 200)
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.return_outcome), ("closed", FINANCIAL_CONFLICT))
        status, url = start_checkout(self.user.pk, "first-payment", "", None)
        self.assertEqual((status, url), ("closed", pending_status_url(attempt)))
        self.assertContains(self.client.get(url), "requiere revisión financiera")
        self.assertNotContains(self.client.get(url), "Volver a comprar")
        self.assertFalse(VpsPayment.objects.exists())

    def test_admin_does_not_report_closed_success_when_provider_reports_payment(self):
        attempt = make_attempt(self.user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(status="closed", return_outcome="cancelled")
        operator = make_user("f08h-admin")
        operator.is_staff = operator.is_superuser = True
        operator.save(update_fields=["is_staff", "is_superuser"])
        self.client.force_login(operator)
        url = reverse("admin:payments_paymentattempt_changelist")
        with patch("requests.Session.request", side_effect=[oauth(), response(paypal_order(attempt, "COMPLETED", "COMPLETED"))]):
            result = self.client.post(url, {
                "action": "reconcile_with_provider", "_selected_action": str(attempt.pk), "reconcile": "1", "status": "paid",
            }, follow=True)
        self.assertContains(result, "Cobro contradictorio.")
        self.assertNotContains(result, "Intento cerrado con evidencia")
        self.assertContains(self.client.get(url, {"financial_review": "required"}), attempt.reference)
        self.assertFalse(VpsPayment.objects.exists())

    @override_settings(FORTUNA_SECRETS=TEST_SECRETS)
    def test_checkout_withholds_new_provider_link_if_late_evidence_arrives_during_creation(self):
        original = make_attempt(self.user, "paypal", suffix="prior")
        PaymentAttempt.objects.filter(pk=original.pk).update(status="closed", return_outcome="cancelled")

        def provider(method, url, **kwargs):
            if url.endswith("/orders") and method == "POST":
                current = PaymentAttempt.objects.get(status="open")
                self.assertEqual(post_paypal(Client(), original).status_code, 200)
                return response({**paypal_order(current, "CREATED"), "id": "ORDERNEW"})
            orders = {original.provider_order: paypal_order(original, "COMPLETED", "COMPLETED")}
            return paypal_webhook_response(url, orders)

        with patch("requests.Session.request", side_effect=provider):
            self.assertEqual(start_checkout(self.user.pk, "first-payment", "", None),
                             ("closed", pending_status_url(original)))
        self.assertEqual(PaymentAttempt.objects.get(status="open").provider_order, "ORDERNEW")
        self.assertFalse(VpsPayment.objects.exists())


@override_settings(FORTUNA_SECRETS=TEST_SECRETS)
class ConcurrentLifecycleTests(TransactionTestCase):
    def test_cancel_excludes_other_buyer_and_admin_requests_while_webhook_settles_once(self):
        user = make_user("f08h-race")
        attempt = make_attempt(user, "paypal")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(return_outcome="resume_checkout")
        browser, other = Client(), Client()
        browser.force_login(user)
        other.force_login(user)
        started, release = Event(), Event()
        orders = {attempt.provider_order: paypal_order(attempt, "COMPLETED", "COMPLETED")}

        def provider(method, url, **kwargs):
            if method == "GET" and not started.is_set():
                started.set()
                self.assertTrue(release.wait(10))
            return paypal_webhook_response(url, orders)

        with (
            patch("requests.Session.request", side_effect=provider),
            patch("applications.payments.checkout.notify_payment") as notify,
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            cancelled = pool.submit(run_request, lambda: browser.post(
                local_url("payment_cancel", attempt), {"manual": "1"}, HTTP_ACCEPT="application/json",
            ))
            self.assertTrue(started.wait(10))
            try:
                protected = pool.submit(run_request, lambda: recover_attempt(attempt))
                returned = pool.submit(run_request, lambda: other.post(
                    local_url("payment_status", attempt), HTTP_ACCEPT="application/json",
                ))
                self.assertEqual(protected.result(5), "busy")
                self.assertFalse(returned.result(5).json()["retry"])
                self.assertEqual(other.post(local_url("payment_resume", attempt)).url, pending_status_url(attempt))
                self.assertEqual(post_paypal(Client(), attempt).status_code, 200)
            finally:
                release.set()
            self.assertEqual(cancelled.result(10).json()["outcome"], "paid")
        self.assertEqual(VpsPayment.objects.count(), 1)
        notify.assert_called_once()


class LifecycleMigrationTests(TransactionTestCase):
    def test_legacy_flags_are_backfilled_without_rewriting_financial_rows(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        previous = [("payments", "0006_payment_return_budget") if app == "payments" else (app, name) for app, name in latest]
        executor.migrate(previous)
        try:
            state = MigrationExecutor(connection).loader.project_state(previous).apps
            old_model = state.get_model("payments", "PaymentAttempt")
            buyer = make_user("f08h-migration", state)
            buyer2 = make_user("f08h-old-closed", state)
            old_cancel = old_model.objects.create(
                user=buyer, provider="paypal", service="first-payment", provider_order="OLDCANCEL",
                amount=20, description="Prueba", return_cycles=1, return_outcome="cancel_review",
            )
            old_rejection = old_model.objects.create(
                user=buyer2, provider="paypal", service="first-payment", provider_order="OLDREJECT",
                amount=20, description="Prueba", status="closed", return_outcome="invalid_method",
            )
        finally:
            MigrationExecutor(connection).migrate(latest)
        for old, flag in ((old_cancel, "cancelled"), (old_rejection, "legacy_review")):
            new = PaymentAttempt.objects.get(pk=old.pk)
            self.assertEqual(new.buyer_disposition, flag)
            self.assertEqual((new.status, new.provider_order, new.amount, new.return_outcome, new.return_cycles),
                             (old.status, old.provider_order, old.amount, old.return_outcome, old.return_cycles))
