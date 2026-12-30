import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import TemplateView, View

from .checkout import (
    ACTIVE_PROVIDER, CAPTURE_PENDING, CAPTURE_REVIEW, ENVIRONMENT_REVIEW, FINANCIAL_CONFLICT, LEGACY_REVIEW,
    OBLIGATION_REVIEW, RETIRED_PROVIDER_REVIEW, RETURN_RETRYABLE, RETURN_CYCLES, RETURN_SECONDS, active_attempt,
    blocking_review, buyer_outcome, can_finalize_paypal, capture_can_send, checkout_configuration_error, financial_review_query,
    pending_status_url, reconcile_return, settle_paypal, start_checkout,
)
from .models import ForexPlanPayment, PaymentAttempt, StockPlanPayment, TraderPayment, VpsPayment
from .environment import PaymentEnvironment, buyer_allowed, payment_environment
from .paypal import PayPalOrders
from .simulated_paypal import ORDER_PREFIX, enabled as simulated_paypal_enabled
from fortuna_303.business_time import business_date
from .products import RENEWALS, TITLES, quote
from .protocol import InvalidPayment, ProviderUnavailable, valid_identifier
from .recovery import (
    RESUME, can_cancel_return, can_request_cancellation, can_resume, cancel_return, finalize_paypal,
    resume_checkout,
)


logger = logging.getLogger(__name__)


class PaymentsView(LoginRequiredMixin, TemplateView):
    template_name = "payments/payments.html"
    login_url = reverse_lazy("users_app:user_login")

    def get(self, request, *args, **kwargs):
        token = request.GET.get("token")
        if request.GET.get("checkout") == "cancelled" and valid_identifier(token):
            attempt = PaymentAttempt.objects.filter(
                user=request.user, provider=PaymentAttempt.Provider.PAYPAL, provider_order=token,
            ).first()
            if attempt:
                return redirect("payments_app:payment_cancel", pk=attempt.pk)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_id = self.request.user.id
        attempts = list(PaymentAttempt.objects.filter(user_id=user_id).prefetch_related("refunds").order_by("-created_at", "-pk"))
        vps = VpsPayment.objects.vps_payments_by_user(user_id)
        trader = TraderPayment.objects.trader_payments_by_user(user_id)
        forex = ForexPlanPayment.objects.forex_payments_by_user(user_id)
        stock = StockPlanPayment.objects.stock_payments_by_user(user_id)

        groups = (
            ("vps", payment_rows(vps, attempts, "renewal-vps", "first-payment"), "page", "vps_page"),
            ("trader", payment_rows(trader, attempts, "renewal-trader"), "page2", "management_page"),
            ("additional", payment_rows(forex, attempts, "renewal-forex", "forex-plan")
             + payment_rows(stock, attempts, "renewal-stock", "stock-plan"), "page3", "plans_page"),
        )
        for name, rows, legacy_param, page_param in groups:
            rows.sort(key=lambda row: (row["created_date"], row["id"] or 0), reverse=True)
            paginator = Paginator(rows, 10)
            context[f"{name}_payments"] = paginator.get_page(self.request.GET.get(legacy_param) or self.request.GET.get(page_param))
            context[f"{name}_payments_pages"] = paginator.num_pages

        context["pending_vps_checkout"] = next((
            attempt for attempt in attempts if attempt.service == "first-payment"
            and not attempt.target_payment_id and (attempt.financial_review or attempt.status == PaymentAttempt.Status.OPEN)
        ), None)
        context["checkout_cancelled"] = self.request.GET.get("checkout") == "cancelled"
        return context

    def render_to_response(self, context, **response_kwargs):
        for param, group in (("page", "vps"), ("page2", "trader"), ("page3", "additional")):
            if self.request.GET.get(param):
                key = f"{group}_payments"
                fields = ("id", "created_date", "expiration", "total", "status", "plan_type", "payment_type")
                data = [{field: row[field] for field in fields if field in row} for row in context[key]]
                return JsonResponse({key: data, "total_pages": context[f"{key}_pages"]})
        return super().render_to_response(context, **response_kwargs)


def attempt_label(attempt):
    if attempt.financial_review:
        return "En revisión"
    if attempt.status == PaymentAttempt.Status.PAID:
        return "Pagado"
    outcome = buyer_outcome(attempt, review=False)
    if attempt.status == PaymentAttempt.Status.CLOSED:
        if outcome == "cancelled":
            return "Cancelado"
        if outcome in {"rejected", "insufficient_funds", "card_declined", "expired_card", "invalid_method"}:
            return "Rechazado"
        return "Error" if outcome != "closed" else "Cerrado"
    if attempt.buyer_disposition == PaymentAttempt.BuyerDisposition.CANCELLED:
        return "Cancelación solicitada"
    if attempt.buyer_disposition == PaymentAttempt.BuyerDisposition.FUNDING_DECLINED:
        return "Rechazado · En revisión"
    if outcome in {"temporary_error", "provider_server", "provider_error", "authentication_error", "internal_error", "invalid", "creation_unknown"}:
        return "Error · En revisión"
    if outcome == CAPTURE_PENDING:
        return "Pendiente en PayPal"
    if outcome in {CAPTURE_REVIEW, OBLIGATION_REVIEW, LEGACY_REVIEW, ENVIRONMENT_REVIEW, RETIRED_PROVIDER_REVIEW}:
        return "En revisión"
    return "Por confirmar"


def payment_rows(payments, attempts, renewal, initial=None):
    """Combine real invoices and non-invoiced attempts without inventing invoices."""
    relevant = [a for a in attempts if a.service in {renewal, initial}]
    rows = []
    attached = set()
    for payment in payments:
        plan = (payment.get_plan_type_display() if isinstance(payment, ForexPlanPayment)
                else "Paquete Anual" if isinstance(payment, StockPlanPayment) else "")
        kind = "forex" if isinstance(payment, ForexPlanPayment) else "stock" if isinstance(payment, StockPlanPayment) else ""
        row = dict(id=payment.pk, plan_type=plan, payment_type=kind, created_date=payment.created_date,
                   expiration=payment.expiration, total=payment.total, status=payment.status,
                   transaction_id=payment.transaction_id, payment_method=payment.get_payment_method_display(),
                   renewal=renewal)
        linked = [a for a in relevant if a.fulfilled_payment_id == payment.pk
                  and a.status == PaymentAttempt.Status.PAID]
        if payment.status == "Pagar":
            linked = [a for a in relevant if a.service == renewal and a.target_payment_id == payment.pk]
            linked.sort(key=lambda a: not (a.financial_review or a.status == PaymentAttempt.Status.OPEN))
        if linked:
            chosen = linked[0]
            row["attempt_url"] = pending_status_url(chosen)
            row["status"] = ("Pagado · En revisión" if payment.status == "Pagado" and chosen.financial_review
                             else attempt_label(chosen) if payment.status == "Pagar" else payment.status)
            if chosen.status == PaymentAttempt.Status.PAID:
                refunds = getattr(chosen, "refunds", None)
                if refunds is not None:
                    from decimal import Decimal
                    returned = sum((r.amount for r in refunds.all() if r.status == "completed"), Decimal("0.00"))
                    if returned and payment.status != "Reembolsado":
                        row["status"] = f"Reembolso parcial ({returned:.2f} USD)"
            row["payment_method"] = row["payment_method"] or chosen.get_provider_display()
            attached.update(a.pk for a in linked)
        rows.append(row)
    for attempt in relevant:
        if attempt.pk in attached or attempt.status == PaymentAttempt.Status.PAID:
            continue
        plan = (dict(ForexPlanPayment._meta.get_field("plan_type").choices).get(attempt.plan, attempt.plan)
                if attempt.service in {"forex-plan", "renewal-forex"}
                else "Paquete Anual" if attempt.service in {"stock-plan", "renewal-stock"} else "")
        rows.append(dict(id=None, plan_type=plan, created_date=(timezone.localtime(attempt.created_at) if timezone.is_aware(attempt.created_at) else attempt.created_at).date(),
                         expiration=attempt.target_expiration, total=attempt.amount, status=attempt_label(attempt),
                         payment_method=attempt.get_provider_display(), transaction_id=attempt.transaction_id,
                         attempt_url=pending_status_url(attempt), renewal=renewal))
    return rows


class PaymentFormView(LoginRequiredMixin, TemplateView):
    template_name = "payments/payment-form.html"
    login_url = reverse_lazy("users_app:user_login")

    def get(self, request, *args, **kwargs):
        service = self.kwargs["payment_type"]
        payment_id = self.kwargs.get("pk")
        try:
            details = quote(request.user, service, request.GET.get("plan", "inicio"), payment_id)
            previous = active_attempt(request.user.pk, service, details)
        except InvalidPayment:
            return render(request, "home/error_404.html", status=404)
        if previous:
            return redirect(pending_status_url(previous))
        context = self.get_context_data(
            title=TITLES[service], payment_type=service, date=business_date(),
            price=details.amount, expiration=details.expiration, description=details.description,
            payment_id=payment_id, plan_type=details.plan,
            manual_sandbox=settings.MANUAL_SANDBOX,
            simulated_paypal=simulated_paypal_enabled(),
            paypal_configuration_error=checkout_configuration_error() if buyer_allowed(request.user, payment_environment())
            else "Esta cuenta no está autorizada para iniciar pagos en este entorno.",
        )
        return self.render_to_response(context)


class CheckoutSessionView(LoginRequiredMixin, View):
    login_url = reverse_lazy("users_app:user_login")

    def post(self, request, *args, **kwargs):
        try:
            if request.POST.getlist("payment-method") not in ([], [ACTIVE_PROVIDER]):
                raise InvalidPayment("PayPal es el único método de pago disponible.")
            if request.POST.get("terms-and-conditions") != "True":
                raise InvalidPayment("Debes aceptar los términos para pagar con PayPal.")
            _, link = start_checkout(
                request.user.pk, request.POST.get("type"), request.POST.get("plan-type", "inicio"),
                request.POST.get("id-payment"),
            )
        except InvalidPayment as error:
            messages.error(request, str(error))
        else:
            return HttpResponseRedirect(link)
        return redirect("payments_app:payments")


class SimulatedPayPalView(LoginRequiredMixin, View):
    login_url = reverse_lazy("users_app:user_login")

    def attempt_for(self, request, pk, *, lock=False):
        if not simulated_paypal_enabled() or not buyer_allowed(request.user, payment_environment()):
            raise Http404
        attempts = PaymentAttempt.objects.select_for_update() if lock else PaymentAttempt.objects
        return get_object_or_404(
            attempts, pk=pk, user=request.user, provider=PaymentAttempt.Provider.PAYPAL,
            provider_order=ORDER_PREFIX + pk.hex, environment=PaymentEnvironment.SIMULATED,
        )

    def get(self, request, pk):
        attempt = self.attempt_for(request, pk)
        return render(request, "payments/simulated-paypal.html", {"attempt": attempt})

    @transaction.atomic
    def post(self, request, pk):
        attempt = self.attempt_for(request, pk, lock=True)
        if attempt.status != PaymentAttempt.Status.OPEN or attempt.financial_review:
            return redirect("payments_app:payment_status", pk=pk)
        if attempt.simulated_order_status == "CREATED":
            decision = request.POST.get("decision")
            if decision not in {"approve", "void"}:
                raise Http404
            attempt.simulated_order_status = "APPROVED" if decision == "approve" else "VOIDED"
            attempt.save(update_fields=["simulated_order_status"])
        return HttpResponseRedirect(
            reverse("payments_app:paypal_confirmation") + "?token=" + attempt.provider_order,
        )


RETURN_MESSAGES = {
    "processing": "Estamos procesando tu pago.",
    "paid": "Pago confirmado.",
    "pending": "Pago pendiente de confirmación.",
    "closed": "El proveedor cerró este intento de pago.",
    "rejected": "Pago rechazado por el proveedor.",
    "cancelled": "Pago cancelado.",
    "invalid": "No se pudo validar el pago. Solicita una revisión.",
    "temporary_error": "Error temporal de comunicación con el proveedor.",
    "authentication_error": "El proveedor rechazó la autenticación de Fortuna303.",
    "provider_server": "El proveedor informó un error interno de su servidor.",
    "provider_error": "PayPal devolvió un error. Comprueba el resultado antes de intentar otro pago.",
    "internal_error": "Ocurrió un error interno al procesar el pago.",
    "not_created": "No se abrió una orden de pago. Puedes volver a realizar la compra.",
    "creation_unknown": "No se pudo confirmar la apertura del pago. El intento requiere conciliación.",
    "cancel_review": "Cancelación solicitada. No se realizará otro cobro automático. Se debe revisar si hubo una captura previa.",
    "resume_unavailable": "El proveedor ya no ofrece un enlace para continuar. Solicita una revisión de este intento.",
    "paypal_not_approved": "PayPal todavía no confirma la aprobación de esta orden. Si ya la aprobaste, consulta con soporte.",
    CAPTURE_PENDING: "PayPal informó una captura pendiente. La confirmación se actualizará cuando el proveedor resuelva el pago.",
    CAPTURE_REVIEW: "Soporte debe revisar el resultado de una posible captura anterior en PayPal.",
    ENVIRONMENT_REVIEW: "La procedencia de este intento requiere revisión antes de consultar al proveedor o volver a pagar.",
    RETIRED_PROVIDER_REVIEW: "Este intento de Stripe requiere revisión financiera. Contacta a soporte con la referencia antes de volver a pagar.",
    "cooldown": "Ya se solicitó una consulta. Espera 30 segundos antes de volver a solicitarla.",
    "busy": "Hay otra operación en curso. Consulta nuevamente el intento cuando termine.",
    FINANCIAL_CONFLICT: "El proveedor informó un cobro que contradice el registro. La obligación requiere revisión financiera.",
    OBLIGATION_REVIEW: "Hay una discrepancia en otro intento de esta obligación. El cobro y la continuación quedan bloqueados mientras soporte revisa el caso.",
    LEGACY_REVIEW: "El cierre anterior requiere confirmación del proveedor antes de volver a comprar.",
    RESUME: "Puedes continuar con la misma orden en el proveedor.",
    "insufficient_funds": "El pago fue rechazado por fondos insuficientes.",
    "card_declined": "La tarjeta fue rechazada.",
    "expired_card": "La tarjeta está vencida.",
    "invalid_method": "El proveedor no pudo usar el método de pago.",
    "paypal_approval_needed": "PayPal requiere que el comprador apruebe nuevamente la orden.",
}
INVOICE_MODELS = {
    **RENEWALS, "first-payment": VpsPayment, "forex-plan": ForexPlanPayment, "stock-plan": StockPlanPayment,
}


def status_message(attempt, outcome):
    message = RETURN_MESSAGES[outcome]
    if attempt.status == PaymentAttempt.Status.OPEN:
        if outcome == "pending" and attempt.buyer_disposition == PaymentAttempt.BuyerDisposition.CANCELLED:
            message = RETURN_MESSAGES["cancel_review"]
        elif outcome not in {"pending", CAPTURE_PENDING, RESUME}:
            message += " La comprobación automática terminó."
        elif outcome == "pending":
            message += " Puedes consultar el estado más tarde."
        if outcome not in {FINANCIAL_CONFLICT, LEGACY_REVIEW, OBLIGATION_REVIEW, RETIRED_PROVIDER_REVIEW,
                           ENVIRONMENT_REVIEW, CAPTURE_PENDING, CAPTURE_REVIEW}:
            disposition = attempt.buyer_disposition
            if disposition == PaymentAttempt.BuyerDisposition.REAPPROVAL:
                message += " Después de aprobar la orden en PayPal, pulsa «Finalizar pago en PayPal»."
            elif disposition == PaymentAttempt.BuyerDisposition.FINALIZING:
                message += " Ya solicitaste finalizar el pago. Soporte puede comprobar el resultado con la referencia del intento."
            elif disposition == PaymentAttempt.BuyerDisposition.FUNDING_DECLINED:
                message += " PayPal rechazó la captura o solicitó otra validación. La orden requiere una revisión en PayPal. Contacta a soporte con la referencia."
            elif disposition == PaymentAttempt.BuyerDisposition.RESUMED:
                message += " Soporte debe comprobar el resultado de la continuación anterior con la referencia del intento."
            elif disposition == PaymentAttempt.BuyerDisposition.CANCELLED and outcome != RESUME:
                message += " Soporte puede revisar esta orden con la referencia del intento."
            elif not disposition and attempt.provider == ACTIVE_PROVIDER and not capture_can_send(attempt):
                message += " Soporte puede comprobar el resultado de un posible envío anterior."
    return message


@method_decorator(never_cache, name="dispatch")
class PaymentStatusView(LoginRequiredMixin, TemplateView):
    template_name = "payments/payment-status.html"
    login_url = reverse_lazy("users_app:user_login")
    reconciliation_route = "payments_app:payment_status"

    def owned_attempt(self):
        return get_object_or_404(PaymentAttempt, pk=self.kwargs["pk"], user=self.request.user)

    def can_start_reconciliation(self, attempt):
        return (
            attempt.provider == ACTIVE_PROVIDER and attempt.operational_environment
            and attempt.status == PaymentAttempt.Status.OPEN and bool(attempt.provider_order)
            and not attempt.buyer_disposition
            and attempt.return_cycles < RETURN_CYCLES
            and attempt.return_started_at is None and attempt.return_outcome in RETURN_RETRYABLE
        )

    def can_auto_process(self, attempt):
        return self.can_start_reconciliation(attempt) and self.request.GET.get("checkout") != "pending"

    def get_context_data(self, **kwargs):
        attempt = self.owned_attempt()
        review = blocking_review(attempt)
        auto_process = not review and self.can_auto_process(attempt)
        outcome = buyer_outcome(attempt, review=review)
        resumable = not review and can_resume(attempt) and not auto_process
        return super().get_context_data(
            attempt=attempt, auto_process=auto_process,
            can_check=not review and not auto_process
            and self.reconciliation_route == "payments_app:payment_status"
            and self.can_start_reconciliation(attempt),
            reconciliation_action=reverse(self.reconciliation_route, args=[attempt.pk]),
            can_resume=resumable,
            can_finalize=not review and self.reconciliation_route != "payments_app:payment_cancel"
            and can_finalize_paypal(attempt),
            can_cancel=can_request_cancellation(attempt) and not auto_process
            and (self.reconciliation_route == "payments_app:payment_cancel"
                 or attempt.buyer_disposition == PaymentAttempt.BuyerDisposition.CANCELLED),
            can_purchase_again=not review and self.can_purchase_again(attempt),
            financial_review=bool(review),
            status_message=("Cancelando el pago…" if auto_process and self.reconciliation_route == "payments_app:payment_cancel"
                            else status_message(attempt, "pending" if outcome == RESUME and not resumable else outcome)),
            return_wait_ms=RETURN_SECONDS * 1000, pending_message=(RETURN_MESSAGES["cancel_review"] if self.reconciliation_route == "payments_app:payment_cancel"
                             else status_message(attempt, "pending")),
            processing_message=("Cancelando el pago…" if self.reconciliation_route == "payments_app:payment_cancel" else RETURN_MESSAGES["processing"]),
            refunded_amount=sum((r.amount for r in attempt.refunds.all() if r.status == "completed"), 0),
            invoice=self.invoice(attempt), **kwargs,
        )

    @staticmethod
    def invoice(attempt):
        model = INVOICE_MODELS.get(attempt.service)
        if attempt.status != PaymentAttempt.Status.PAID or model is None or (
            attempt.provider == ACTIVE_PROVIDER and attempt.financial_review
        ):
            return None
        payments = model.objects.with_consistent_owner() if model is TraderPayment else model.objects.all()
        return payments.filter(
            pk=attempt.fulfilled_payment_id, id_user_id=attempt.user_id, status__in=("Pagado", "Reembolsado"),
            transaction_id=attempt.transaction_id, payment_method__iexact=attempt.provider,
            transaction_environment=attempt.environment,
        ).first()

    def can_purchase_again(self, attempt):
        if attempt.status != PaymentAttempt.Status.CLOSED or attempt.financial_review:
            return False
        try:
            details = quote(self.request.user, attempt.service, attempt.plan, attempt.target_payment_id or None)
            return active_attempt(attempt.user_id, attempt.service, details) is None
        except InvalidPayment:
            return False

    def post(self, request, *args, **kwargs):
        attempt = self.owned_attempt()
        outcome, retry = self.process(attempt)
        url = reverse("payments_app:payment_status", args=[attempt.pk])
        message = status_message(attempt, outcome)
        if request.headers.get("Accept") == "application/json":
            result = {"outcome": outcome, "message": message, "retry": retry}
            if outcome == "paid":
                result["url"] = url
            elif (self.reconciliation_route == "payments_app:payment_cancel" and outcome not in {"busy", "cooldown"}
                  or outcome == RESUME or (attempt.status == PaymentAttempt.Status.CLOSED and not attempt.financial_review)):
                result["url"] = pending_status_url(attempt)
            elif not retry and outcome in RETURN_RETRYABLE and can_finalize_paypal(attempt):
                result["url"] = pending_status_url(attempt)
            return JsonResponse(result)
        if outcome in {"busy", "cooldown"}:
            messages.info(request, message)
        return redirect(pending_status_url(attempt) if self.reconciliation_route == "payments_app:payment_cancel" else url)

    def process(self, attempt):
        return reconcile_return(attempt)


class PaymentCancellationView(PaymentStatusView):
    reconciliation_route = "payments_app:payment_cancel"

    def can_auto_process(self, attempt):
        return can_cancel_return(attempt)

    def process(self, attempt):
        return cancel_return(attempt, explicit=self.request.POST.get("manual") == "1"), False


@method_decorator(never_cache, name="dispatch")
class ResumePaymentView(LoginRequiredMixin, View):
    login_url = reverse_lazy("users_app:user_login")

    def get(self, request, pk):
        attempt = get_object_or_404(PaymentAttempt, pk=pk, user=request.user)
        return redirect(pending_status_url(attempt))

    def post(self, request, pk):
        attempt = get_object_or_404(PaymentAttempt, pk=pk, user=request.user)
        link, _ = resume_checkout(attempt)
        if link:
            return HttpResponseRedirect(link)
        return redirect(pending_status_url(attempt))


@method_decorator(never_cache, name="dispatch")
class FinalizePayPalView(LoginRequiredMixin, View):
    login_url = reverse_lazy("users_app:user_login")

    def post(self, request, pk):
        attempt = get_object_or_404(PaymentAttempt, pk=pk, user=request.user, provider=PaymentAttempt.Provider.PAYPAL)
        outcome = finalize_paypal(attempt)
        if outcome in {"busy", "paypal_not_approved"}:
            messages.info(request, RETURN_MESSAGES[outcome])
        return redirect(pending_status_url(attempt))


class PayPalConfirmationView(PaymentStatusView):
    template_name = "payments/paypal-confirmation.html"

    def owned_attempt(self):
        token = (self.request.POST if self.request.method == "POST" else self.request.GET).get("token")
        if not valid_identifier(token):
            raise Http404
        return get_object_or_404(
            PaymentAttempt, provider=PaymentAttempt.Provider.PAYPAL, provider_order=token, user=self.request.user,
        )


class WebhookPayPalView(View):
    events = {
        "PAYMENT.CAPTURE.COMPLETED", "PAYMENT.CAPTURE.PENDING", "PAYMENT.CAPTURE.DECLINED", "PAYMENT.CAPTURE.DENIED",
    }

    def post(self, request, *args, **kwargs):
        try:
            event = json.loads(request.body)
            if not isinstance(event, dict) or not valid_identifier(event.get("id")):
                return HttpResponse(status=400)
            if event.get("event_type") in {"PAYMENT.CAPTURE.REFUNDED", "PAYMENT.REFUND.PENDING", "PAYMENT.REFUND.FAILED"}:
                resource = event.get("resource")
                if not isinstance(resource, dict) or not valid_identifier(resource.get("id")):
                    return HttpResponse(status=400)
                from .refund_service import reconcile_refund
                with PayPalOrders() as paypal:
                    paypal.verify_webhook(event, request.headers)
                    refund = reconcile_refund(resource["id"], paypal=paypal)
                return HttpResponse(status=503 if refund and refund.status == "review" else 200)
            if event.get("event_type") not in self.events:
                return HttpResponse(status=200)
            resource = event["resource"]
            capture_id = resource["id"]
            order_id = resource["supplementary_data"]["related_ids"]["order_id"]
            if not valid_identifier(capture_id) or not valid_identifier(order_id):
                return HttpResponse(status=400)
            attempt = PaymentAttempt.objects.select_related("user").filter(
                provider=PaymentAttempt.Provider.PAYPAL, provider_order=order_id,
            ).first()
            if attempt is None:
                return HttpResponse(status=503)
            if not attempt.operational_environment:
                return HttpResponse(status=400)
            with PayPalOrders() as paypal:
                paypal.verify_webhook(event, request.headers)
                order = paypal.order(attempt)
                unit = paypal.validate_order(attempt, order)
                state, _ = paypal.capture_result(attempt, order, unit)
                if paypal.has_captures(unit) and unit["payments"]["captures"][0]["id"] != capture_id:
                    raise InvalidPayment("La referencia de captura no coincide.")
                settle_paypal(attempt, paypal, order, unit)
                if event["event_type"] == "PAYMENT.CAPTURE.COMPLETED" and state == PaymentAttempt.Status.OPEN:
                    return HttpResponse(status=503)
        except (InvalidPayment, ValueError, KeyError, TypeError, AttributeError):
            return HttpResponse(status=400)
        except ProviderUnavailable:
            return HttpResponse(status=503)
        return HttpResponse(status=200)
