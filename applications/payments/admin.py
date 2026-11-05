from django.contrib import admin, messages
from django.db import IntegrityError
from django.shortcuts import redirect

from .models import VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment
from .notifications import invoice_mail
from .protocol import TraderPaymentOwnershipConflict

class OwnershipProtectedAdmin(admin.ModelAdmin):
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except IntegrityError as error:
            if getattr(getattr(error.__cause__, "diag", None), "constraint_name", None) not in {
                "fortuna_management_owner_fixed", "fortuna_trader_owner_fk", "fortuna_trader_payment_fixed",
            }:
                raise
            self.message_user(
                request, "La titularidad de la obligación de gestión requiere conciliación.", level=messages.ERROR,
            )
            return redirect(request.path)


class PaymentAdmin(admin.ModelAdmin):
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'id_user')
    list_filter = ('status', 'payment_method', 'created_date', 'expiration')
    search_fields = ('created_date', 'expiration',)

    def resend_invoice_email(self, request, queryset):
        sent = 0
        blocked = 0
        for invoice in queryset:
            try:
                _, mail = invoice_mail(invoice)
            except TraderPaymentOwnershipConflict:
                blocked += 1
                continue
            mail.send(fail_silently=False)
            sent += 1
        if blocked:
            self.message_user(
                request,
                f"Facturas omitidas por titularidad inconsistente: {blocked}. Requieren conciliación.",
                level=messages.ERROR,
            )
        if sent:
            self.message_user(request, "Los correos de las facturas válidas se han reenviado.")
    
    actions = [resend_invoice_email]


class TraderPaymentAdmin(OwnershipProtectedAdmin, PaymentAdmin):
    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "id_user", "id_management") if obj else fields

    def has_delete_permission(self, request, obj=None):
        return False


class ForexPlanPaymentAdmin(PaymentAdmin):
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'plan_type', 'id_user')
    list_filter = ('status', 'payment_method', 'plan_type', 'created_date')
    search_fields = ('created_date', 'expiration',)


class StockPlanPaymentAdmin(PaymentAdmin):
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'id_user')
    list_filter = ('status', 'payment_method', 'created_date')
    search_fields = ('created_date', 'expiration',)


admin.site.register(VpsPayment, PaymentAdmin)
admin.site.register(TraderPayment, TraderPaymentAdmin)
admin.site.register(ForexPlanPayment, ForexPlanPaymentAdmin)
admin.site.register(StockPlanPayment, StockPlanPaymentAdmin)
