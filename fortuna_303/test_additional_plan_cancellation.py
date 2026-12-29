from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from applications.payments.additional_plans import cancel_additional_plan, plan_registered, plan_summary
from applications.payments.protocol import InvalidPayment
from applications.payments.models import StockPlanPayment
from scripts_de_fortuna303.funtions_payment import add_renewals


class PlanCancellationTests(SimpleTestCase):
    def setUp(self):
        self.user = SimpleNamespace(pk=10, is_active=True)
        self.paid = SimpleNamespace(pk=22, expiration=date(2027, 1, 29), status="Pagado")
        self.cancellation = SimpleNamespace(ends_on=self.paid.expiration)
        self.history = Mock()
        self.history.order_by.return_value.first.return_value = self.paid
        self.history.exclude.return_value.exists.return_value = True
        self.history.filter.return_value.exists.return_value = False

    def test_remains_active_until_end_inclusive_then_can_repurchase(self):
        module = "applications.payments.additional_plans"
        for plan in ("inicio", "elevate", "stock"):
            with self.subTest(plan=plan), \
                 patch(module + ".plan_history", return_value=self.history), \
                 patch(module + ".latest_paid_plan", return_value=self.paid), \
                 patch(module + ".period_cancellation", return_value=self.cancellation), \
                 patch(module + ".buyer_allowed", return_value=True), \
                 patch(module + ".business_date", return_value=self.paid.expiration) as today:
                self.assertTrue(plan_registered(self.user, plan))
                summary = plan_summary(self.user, plan)
                self.assertTrue(summary["is_active"])
                self.assertFalse(summary["can_cancel"])
                self.assertFalse(summary["needs_renewal"])
                today.return_value = date(2027, 1, 30)
                self.assertFalse(plan_registered(self.user, plan))
                self.assertFalse(plan_summary(self.user, plan)["is_active"])

    def test_baja_creates_only_cancellation_and_cancels_unpaid_renewal_once(self):
        module = "applications.payments.additional_plans"
        pending = self.history.filter.return_value
        pending.exclude.return_value.exists.return_value = False
        attempts = Mock()
        attempts.filter.return_value.exists.return_value = False
        with patch(module + ".User.objects.select_for_update") as users, \
             patch(module + ".buyer_allowed", return_value=True), \
             patch(module + ".plan_history", return_value=self.history), \
             patch(module + ".latest_paid_plan", return_value=self.paid), \
             patch(module + ".period_cancellation", side_effect=[None, self.cancellation]), \
             patch(module + ".plan_attempts", return_value=attempts), \
             patch(module + ".PlanCancellation.objects.create", return_value=self.cancellation) as create, \
             patch(module + ".transaction.on_commit") as callback:
            users.return_value.get.return_value = self.user
            self.assertTrue(cancel_additional_plan.__wrapped__(self.user.pk, "inicio"))
            self.assertFalse(cancel_additional_plan.__wrapped__(self.user.pk, "inicio"))
        create.assert_called_once_with(user=self.user, plan="inicio", paid_payment_id=22, ends_on=self.paid.expiration)
        pending.update.assert_called_once_with(status="Cancelado")
        self.history.update.assert_not_called()
        callback.assert_called_once()

    def test_open_payment_blocks_baja_without_mutating_invoices(self):
        module = "applications.payments.additional_plans"
        attempts = Mock()
        attempts.filter.return_value.exists.return_value = True
        with patch(module + ".User.objects.select_for_update") as users, \
             patch(module + ".buyer_allowed", return_value=True), \
             patch(module + ".plan_history", return_value=self.history), \
             patch(module + ".latest_paid_plan", return_value=self.paid), \
             patch(module + ".period_cancellation", return_value=None), \
             patch(module + ".plan_attempts", return_value=attempts), \
             patch(module + ".PlanCancellation.objects.create") as create:
            users.return_value.get.return_value = self.user
            with self.assertRaises(InvalidPayment):
                cancel_additional_plan.__wrapped__(self.user.pk, "stock")
        create.assert_not_called()
        self.history.filter.return_value.update.assert_not_called()

    def test_cancelled_period_never_generates_renewal_at_expiry(self):
        module = "scripts_de_fortuna303.funtions_payment"
        with patch(module + ".User.objects.select_for_update") as users, \
             patch(module + ".buyer_allowed", return_value=True), \
             patch(module + ".can_use_transaction", return_value=True), \
             patch(module + ".period_cancellation", return_value=self.cancellation), \
             patch.object(StockPlanPayment.objects, "filter", return_value=self.history), \
             patch.object(StockPlanPayment.objects, "create") as create, \
             patch(module + ".bill_notice") as notify:
            users.return_value.get.return_value = self.user
            add_renewals.__wrapped__(self.user.pk, StockPlanPayment, self.paid.expiration)
        create.assert_not_called()
        notify.assert_not_called()
