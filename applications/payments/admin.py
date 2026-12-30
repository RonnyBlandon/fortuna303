from decimal import Decimal
from django.urls import reverse
from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, router, transaction
from django.shortcuts import redirect
from django.template.response import TemplateResponse

from applications.users.function import send_notice

from .checkout import (
    ACTIVE_PROVIDER, CAPTURE_PENDING, CAPTURE_REVIEW, FINANCIAL_CONFLICT, LEGACY_REVIEW,
    OBLIGATION_REVIEW, financial_review_query,
)
from .environment import PaymentEnvironment, buyer_allowed, can_use_transaction, payment_environment
from .models import PaymentAttempt, VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment, PlanCancellation, PaymentRefund
from .notifications import invoice_mail
from .protocol import TraderPaymentOwnershipConflict
from .recovery import recover_attempt


class PaymentRecoveryForm(forms.Form):
    original_id = forms.RegexField(
        r"\A[A-Za-z0-9_-]+\Z", max_length=255, required=False, label="Identificador remoto original",
        help_text="Opcional. Usa el identificador de la orden original en PayPal.",
    )



class RefundForm(forms.Form):
    request_id = forms.UUIDField(widget=forms.HiddenInput)
    amount = forms.DecimalField(max_digits=9, decimal_places=2, min_value=Decimal("0.01"),
                                label="Importe a reembolsar (USD)")
    reason = forms.CharField(max_length=255, label="Motivo", widget=forms.Textarea(attrs={"rows": 3}))
    confirm = forms.BooleanField(label="Confirmo la devolución de este importe por PayPal.")

    def __init__(self, *args, remaining, **kwargs):
        from uuid import uuid4
        super().__init__(*args, **kwargs)
        self.fields["request_id"].initial = uuid4()
        self.fields["amount"].initial = remaining


class FinancialReviewFilter(admin.SimpleListFilter):
    title = "revisión financiera"
    parameter_name = "financial_review"

    def lookups(self, request, model_admin):
        return [("required", "Requiere revisión")]

    def queryset(self, request, queryset):
        if self.value() == "required":
            return queryset.filter(financial_review_query())
        return queryset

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
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'payment_method', 'id_user')
    list_filter = ('status', 'payment_method', 'created_date', 'expiration')
    search_fields = ('created_date', 'expiration',)
    readonly_fields = ("transaction_environment",)


    change_form_template = "admin/payments/refund_link.html"

    def change_view(self, request, object_id, form_url="", extra_context=None):
        from .refund_service import can_refund, invoice_for_attempt, INVOICES
        link = None
        if request.method == "GET" and can_refund(request.user):
            obj = self.get_object(request, object_id)
            if obj and obj.transaction_id and obj.payment_method.lower() == "paypal":
                services = [service for service, model in INVOICES.items() if model is self.model]
                attempt = PaymentAttempt.objects.filter(user_id=obj.id_user_id, provider="paypal",
                    service__in=services, fulfilled_payment_id=obj.pk, transaction_id=obj.transaction_id).first()
                if attempt:
                    try:
                        invoice_for_attempt(attempt)
                        link = reverse("admin:payments_paymentattempt_refund", args=[attempt.pk])
                    except ValueError:
                        pass
        return super().change_view(request, object_id, form_url, {**(extra_context or {}), "refund_link": link})

    def has_change_permission(self, request, obj=None):
        return (obj is None or (obj.status not in {"Pagado", "Reembolsado"} and not obj.transaction_id)) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return (obj is None or (obj.status not in {"Pagado", "Reembolsado"} and not obj.transaction_id)) and super().has_delete_permission(request, obj)

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None and request.method == "POST":
            # Django's change/delete views already wrap POST in an atomic block.
            # Re-read under lock in case a payment completed after the form opened.
            db = router.db_for_write(self.model)
            return self.model._default_manager.using(db).select_for_update().filter(pk=obj.pk).first()
        return obj

    def delete_queryset(self, request, queryset):
        # The default bulk-delete confirmation checks object permissions; recheck
        # under lock so a payment confirmed in the meantime cannot be deleted.
        with transaction.atomic(using=queryset.db):
            selected = self.model._default_manager.using(queryset.db).filter(pk__in=[obj.pk for obj in queryset])
            locked = list(selected.select_for_update().order_by("pk"))
            if any(not self.has_delete_permission(request, obj) for obj in locked):
                raise PermissionDenied("No se pueden eliminar facturas pagadas.")
            super().delete_queryset(request, selected.filter(pk__in=[obj.pk for obj in locked]))

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and obj.transaction_environment != PaymentEnvironment.UNKNOWN:
            return (*fields, "payment_method", "transaction_id", "id_user")
        return (*fields, "id_user") if obj else fields

    def resend_invoice_email(self, request, queryset):
        sent = 0
        blocked = 0
        isolated = 0
        failed = 0
        for invoice in queryset:
            if not can_use_transaction(invoice) or not buyer_allowed(invoice.id_user, payment_environment()):
                isolated += 1
                continue
            try:
                _, mail = invoice_mail(invoice)
            except TraderPaymentOwnershipConflict:
                blocked += 1
                continue
            if send_notice(mail.send):
                sent += 1
            else:
                failed += 1
        if blocked:
            self.message_user(
                request,
                f"Facturas omitidas por titularidad inconsistente: {blocked}. Requieren conciliación.",
                level=messages.ERROR,
            )
        if sent:
            self.message_user(request, "Los correos de las facturas válidas se han reenviado.")
        if isolated:
            self.message_user(request, "Facturas omitidas por procedencia no autorizada.", messages.WARNING)
        if failed:
            self.message_user(request, f"No se pudieron enviar {failed} facturas.", messages.ERROR)
    
    actions = [resend_invoice_email]


class TraderPaymentAdmin(OwnershipProtectedAdmin, PaymentAdmin):
    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return tuple(dict.fromkeys((*fields, "id_user", "id_management"))) if obj else fields

    def has_delete_permission(self, request, obj=None):
        return False


class ForexPlanPaymentAdmin(PaymentAdmin):
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'payment_method', 'plan_type', 'id_user')
    list_filter = ('status', 'payment_method', 'plan_type', 'created_date')
    search_fields = ('created_date', 'expiration',)


class StockPlanPaymentAdmin(PaymentAdmin):
    list_display = ('id', 'created_date', 'expiration', 'total', 'status', 'payment_method', 'id_user')
    list_filter = ('status', 'payment_method', 'created_date')
    search_fields = ('created_date', 'expiration',)


admin.site.register(VpsPayment, PaymentAdmin)
admin.site.register(TraderPayment, TraderPaymentAdmin)
admin.site.register(ForexPlanPayment, ForexPlanPaymentAdmin)
admin.site.register(StockPlanPayment, StockPlanPaymentAdmin)


@admin.register(PaymentAttempt)
class PaymentAttemptAdmin(admin.ModelAdmin):
    list_display = ("reference", "provider_label", "environment", "status", "requires_review", "service", "amount", "created_at")
    list_filter = ("provider", "environment", "status", "service", FinancialReviewFilter)
    search_fields = ("=id", "=provider_order", "=transaction_id", "=conflicting_transaction_id")
    readonly_fields = ("reference", *(field.name for field in PaymentAttempt._meta.fields))
    actions = ["reconcile_with_provider"]


    change_form_template = "admin/payments/refund_link.html"

    def get_urls(self):
        from django.urls import path
        return [path("<path:object_id>/refund/", self.admin_site.admin_view(self.refund_view),
                     name="payments_paymentattempt_refund")] + super().get_urls()

    def change_view(self, request, object_id, form_url="", extra_context=None):
        from .refund_service import can_refund, invoice_for_attempt
        obj = self.get_object(request, object_id)
        link = None
        if obj and can_refund(request.user):
            try:
                invoice_for_attempt(obj)
                link = reverse("admin:payments_paymentattempt_refund", args=[obj.pk])
            except ValueError:
                pass
        return super().change_view(request, object_id, form_url, {**(extra_context or {}), "refund_link": link})

    def refund_view(self, request, object_id):
        from .refund_service import can_refund, invoice_for_attempt, refund_total, reserve_refund, submit_refund, reconcile_refund, OPEN
        from .paypal import PayPalOrders
        from .protocol import InvalidPayment
        if not can_refund(request.user):
            raise PermissionDenied
        attempt = self.get_object(request, object_id)
        if not attempt or not self.has_view_permission(request, attempt):
            raise PermissionDenied
        try:
            invoice = invoice_for_attempt(attempt)
        except ValueError:
            raise PermissionDenied
        refunded = refund_total(attempt)
        remaining = attempt.amount - refunded
        pending = attempt.refunds.filter(status__in=OPEN).exists()
        form = RefundForm(remaining=remaining)
        if request.method == "POST":
            if request.POST.get("operation") == "reconcile":
                try:
                    with PayPalOrders() as paypal:
                        refund = reconcile_refund(request.POST.get("refund_id", "").strip(), paypal=paypal,
                                                  expected_attempt_id=attempt.pk)
                    self.message_user(request, f"Reembolso: {refund.status}.")
                except Exception:
                    self.message_user(request, "No fue posible verificar este reembolso. Comprueba su ID en PayPal.", messages.ERROR)
                return redirect(reverse("admin:payments_paymentattempt_refund", args=[attempt.pk]))
            form = RefundForm(request.POST, remaining=remaining)
            if form.is_valid():
                try:
                    refund, created = reserve_refund(attempt.pk, request_id=form.cleaned_data["request_id"],
                        actor=request.user, amount=form.cleaned_data["amount"], reason=form.cleaned_data["reason"])
                    if created:
                        refund = submit_refund(refund)
                    self.log_change(request, attempt, f"Reembolso {refund.amount} USD: {refund.status}.")
                    self.message_user(request, f"Reembolso de {refund.amount} USD: {refund.status}.",
                                      messages.SUCCESS if refund.status == "completed" else messages.WARNING)
                    return redirect(reverse("admin:payments_paymentattempt_refund", args=[attempt.pk]))
                except InvalidPayment as exc:
                    form.add_error(None, str(exc))
        return TemplateResponse(request, "admin/payments/refund.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta, "original": attempt,
            "title": f"Reembolsos PayPal — comprobante #{invoice.pk}", "attempt": attempt, "invoice": invoice,
            "refunds": attempt.refunds.all(), "refunded": refunded, "remaining": remaining, "pending": pending,
            "form": form,
        })

    @admin.display(description="Proveedor", ordering="provider")
    def provider_label(self, attempt):
        label = attempt.get_provider_display()
        return label if attempt.provider == ACTIVE_PROVIDER else f"{label} · retirado"

    @admin.display(boolean=True, description="Revisión financiera")
    def requires_review(self, attempt):
        return attempt.financial_review

    def has_reconcile_permission(self, request):
        return request.user.is_active and request.user.is_staff and request.user.is_superuser

    @admin.action(permissions=["reconcile"], description="Conciliar intento con el proveedor")
    def reconcile_with_provider(self, request, queryset):
        if not self.has_reconcile_permission(request):
            raise PermissionDenied
        attempts = list(queryset[:2])
        if len(attempts) != 1:
            self.message_user(request, "Selecciona un solo intento para conciliar.", messages.WARNING)
            return None
        attempt, = attempts
        if attempt.provider != ACTIVE_PROVIDER:
            notice = "Stripe es un proveedor retirado."
            if attempt.financial_review:
                notice += " Este intento requiere revisión financiera con evidencia externa autorizada."
            self.message_user(request, notice, messages.WARNING)
            return None
        if not attempt.operational_environment:
            self.message_user(request, "El entorno del intento requiere revisión local con evidencia autorizada.", messages.WARNING)
            return None
        form = PaymentRecoveryForm(request.POST if request.POST.get("reconcile") == "1" else None)
        if form.is_valid():
            outcome = recover_attempt(attempt, form.cleaned_data["original_id"])
            self.log_reconciliation(request, attempt, outcome)
            return None
        return TemplateResponse(request, "admin/payments/paymentattempt/reconcile.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta, "attempt": attempt,
            "title": "Conciliar intento con el proveedor", "form": form, "checkbox_name": ACTION_CHECKBOX_NAME,
        })

    def log_reconciliation(self, request, attempt, outcome):
        if outcome == FINANCIAL_CONFLICT:
            message, level = "Cobro contradictorio. La obligación está bloqueada y requiere revisión financiera.", messages.ERROR
        elif outcome == OBLIGATION_REVIEW:
            message, level = "Otro intento de la obligación requiere revisión financiera. La continuación sigue bloqueada.", messages.WARNING
        elif outcome == LEGACY_REVIEW:
            message, level = "El proveedor aún no confirma el cierre previo. La obligación sigue bloqueada.", messages.WARNING
        elif outcome in {"busy", "cooldown", "invalid", "authentication_error", "temporary_error", "provider_server"}:
            message = {
                "busy": "Hay otra operación en curso para este intento.",
                "cooldown": "Espera 30 segundos entre consultas administrativas.",
                "invalid": "El proveedor no confirmó que la orden coincida con este intento.",
                "authentication_error": "El proveedor rechazó la autenticación.",
                "temporary_error": "La comunicación con el proveedor falló. Conserva el intento para revisión.",
                "provider_server": "El proveedor informó un error. Conserva el intento para revisión.",
            }[outcome]
            level = messages.WARNING
        elif attempt.status == PaymentAttempt.Status.PAID:
            message, level = "Pago confirmado por el proveedor.", messages.SUCCESS
        elif attempt.status == PaymentAttempt.Status.CLOSED:
            message, level = "Intento cerrado con evidencia de que no hubo pago.", messages.SUCCESS
        else:
            message = {
                "original_id_required": "El intento sigue pendiente. Localiza el identificador original en el proveedor.",
                "cancel_review": "PayPal conserva la orden sin un cierre confirmado. Consulta su estado en el proveedor.",
                "resume_checkout": "El proveedor ofrece continuar con la misma orden.",
                CAPTURE_PENDING: "PayPal aún mantiene una captura pendiente.",
                CAPTURE_REVIEW: "Revisa el resultado de la posible captura anterior en PayPal.",
            }.get(outcome, "El intento sigue pendiente de confirmación por el proveedor.")
            level = messages.WARNING
        self.log_change(request, attempt, message)
        self.message_user(request, message, level=level)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlanCancellation)
class PlanCancellationAdmin(admin.ModelAdmin):
    list_display = ("user", "plan", "ends_on", "requested_at", "paid_payment_id")
    list_filter = ("plan", "ends_on")
    readonly_fields = ("user", "plan", "ends_on", "requested_at", "paid_payment_id")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

@admin.register(PaymentRefund)
class PaymentRefundAdmin(admin.ModelAdmin):
    list_display = ("attempt", "amount", "status", "provider_refund_id", "customer_mail", "admin_mail", "created_at")
    list_filter = ("status", "customer_mail", "admin_mail")
    search_fields = ("=id", "=provider_refund_id", "=attempt__transaction_id", "attempt__user__email")
    readonly_fields = tuple(field.name for field in PaymentRefund._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
