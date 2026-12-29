from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase

from applications.payments.models import (
    ForexPlanPayment, StockPlanPayment, TraderPayment, VpsPayment,
)


class PaidInvoiceAdminTests(SimpleTestCase):
    def setUp(self):
        self.request = RequestFactory().get("/admin/")
        self.request.user = get_user_model()(is_active=True, is_staff=True, is_superuser=True)

    def test_paid_invoices_are_view_only_for_all_four_types(self):
        for model in (VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment):
            with self.subTest(model=model.__name__):
                panel = admin.site._registry[model]
                paid = model(status="Pagado")
                pending = model(status="Pagar")
                self.assertTrue(panel.has_view_permission(self.request, paid))
                self.assertFalse(panel.has_change_permission(self.request, paid))
                self.assertFalse(panel.has_delete_permission(self.request, paid))
                self.assertTrue(panel.has_change_permission(self.request, pending))
                self.assertEqual(panel.has_delete_permission(self.request, pending), model is not TraderPayment)
                self.assertIn("resend_invoice_email", panel.get_actions(self.request))

    def test_post_reloads_current_row_under_lock(self):
        panel = admin.site._registry[VpsPayment]
        previous = VpsPayment(pk=1, status="Pagar")
        current = VpsPayment(pk=1, status="Pagado")
        request = RequestFactory().post("/admin/payments/vpspayment/1/change/")
        request.user = self.request.user
        with patch("django.contrib.admin.ModelAdmin.get_object", return_value=previous), patch.object(
            VpsPayment._default_manager, "using"
        ) as using:
            using.return_value.select_for_update.return_value.filter.return_value.first.return_value = current
            self.assertIs(panel.get_object(request, "1"), current)
            using.return_value.select_for_update.assert_called_once_with()
            using.return_value.select_for_update.return_value.filter.assert_called_once_with(pk=1)
            self.assertFalse(panel.has_change_permission(request, current))

    def test_rejects_mixed_bulk_delete_even_if_paid_after_initial_selection(self):
        panel = admin.site._registry[VpsPayment]
        older = VpsPayment(pk=1, status="Pagar")
        pending = VpsPayment(pk=2, status="Pagar")
        paid = VpsPayment(pk=1, status="Pagado")
        # The query is already evaluated by Django when the confirmation is posted.
        queryset = type("Selection", (list,), {"db": "default"})([older, pending])
        from contextlib import nullcontext
        from django.core.exceptions import PermissionDenied
        with patch("applications.payments.admin.transaction.atomic", return_value=nullcontext()), patch.object(
            VpsPayment._default_manager, "using"
        ) as using, patch("django.contrib.admin.ModelAdmin.delete_queryset") as delete:
            locked = using.return_value.filter.return_value.select_for_update.return_value.order_by
            locked.return_value = [paid, pending]
            with self.assertRaises(PermissionDenied):
                panel.delete_queryset(self.request, queryset)
            delete.assert_not_called()
