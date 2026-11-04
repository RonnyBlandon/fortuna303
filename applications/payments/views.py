import json
import logging
from datetime import date

import stripe
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse, reverse_lazy
from django.views.generic import TemplateView, View

from fortuna_303.settings.secrets import get_secret

from .checkout import PROVIDER_ERRORS, reconcile_paypal, record_result, start_checkout
from .models import ForexPlanPayment, PaymentAttempt, StockPlanPayment, TraderPayment, VpsPayment
from .paypal import PayPalOrders
from .products import TITLES, quote
from .protocol import InvalidPayment, parse_reference, valid_identifier
from .stripe import retrieve_session, session_result, validate_session


logger = logging.getLogger(__name__)


class PaymentsView(LoginRequiredMixin, TemplateView):
    template_name = "payments/payments.html"
    login_url = reverse_lazy("users_app:user_login")

    def get_context_data(self, **kwargs):
        context = super(PaymentsView, self).get_context_data(**kwargs)
        id_user = self.request.user.id

        vps_payment = VpsPayment.objects.vps_payments_by_user(id_user)
        paginator1 = Paginator(vps_payment, 10)
        page = self.request.GET.get('page')
        context['vps_payments'] = paginator1.get_page(page)
        context['vps_payments_pages'] = paginator1.num_pages

        trader_payment = TraderPayment.objects.trader_payments_by_user(id_user)
        paginator2 = Paginator(trader_payment, 10)
        page2 = self.request.GET.get('page2')
        context['trader_payments'] = paginator2.get_page(page2)
        context['trader_payments_pages'] = paginator2.num_pages

        forex_payments = ForexPlanPayment.objects.forex_payments_by_user(id_user)
        stock_payments = StockPlanPayment.objects.stock_payments_by_user(id_user)

        additional_payments = []
        for payment in forex_payments:
            additional_payments.append({
                'id': payment.id,
                'plan_type': payment.get_plan_type_display(),
                'created_date': payment.created_date,
                'expiration': payment.expiration,
                'total': payment.total,
                'status': payment.status,
                'payment_type': 'forex'
            })
        for payment in stock_payments:
            additional_payments.append({
                'id': payment.id,
                'plan_type': 'Paquete Anual',
                'created_date': payment.created_date,
                'expiration': payment.expiration,
                'total': payment.total,
                'status': payment.status,
                'payment_type': 'stock'
            })

        additional_payments.sort(key=lambda x: x['created_date'], reverse=True)
        paginator3 = Paginator(additional_payments, 10)
        page3 = self.request.GET.get('page3')
        context['additional_payments'] = paginator3.get_page(page3)
        context['additional_payments_pages'] = paginator3.num_pages
        context['range'] = range(1, 9)

        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.GET.get('page'):
            data = list(context['vps_payments'].object_list.values())
            for register in data:
                register.pop('id_user_id')
                register.pop('transaction_id')
                register.pop('payment_method')
            return JsonResponse({'vps_payments': data, 'total_pages': context['vps_payments_pages']})

        elif self.request.GET.get('page2'):
            data = list(context['trader_payments'].object_list.values())
            for register in data:
                register.pop('id_user_id')
                register.pop('transaction_id')
                register.pop('payment_method')
            return JsonResponse({'trader_payments': data, 'total_pages': context['trader_payments_pages']})

        elif self.request.GET.get('page3'):
            data = []
            for payment in context['additional_payments'].object_list:
                data.append({
                    'id': payment['id'],
                    'plan_type': payment['plan_type'],
                    'created_date': str(payment['created_date']),
                    'expiration': str(payment['expiration']),
                    'total': str(payment['total']),
                    'status': payment['status'],
                    'payment_type': payment['payment_type']
                })
            return JsonResponse({'additional_payments': data, 'total_pages': context['additional_payments_pages']})
        
        else:
            response_kwargs.setdefault('content_type', self.content_type)
            return self.response_class(
                request=self.request,
                template=self.get_template_names(),
                context=context,
                using=self.template_engine,
                **response_kwargs
            )


class PaymentFormView(LoginRequiredMixin, TemplateView):
    template_name = "payments/payment-form.html"
    login_url = reverse_lazy("users_app:user_login")

    def get(self, request, *args, **kwargs):
        service = self.kwargs["payment_type"]
        payment_id = self.kwargs.get("pk")
        try:
            details = quote(request.user, service, request.GET.get("plan", "inicio"), payment_id)
        except InvalidPayment:
            return render(request, "home/error_404.html", status=404)
        context = self.get_context_data(
            title=TITLES[service], payment_type=service, date=date.today(),
            price=details.amount, expiration=details.expiration, description=details.description,
            payment_id=payment_id, plan_type=details.plan,
        )
        return self.render_to_response(context)


class CheckoutSessionView(LoginRequiredMixin, View):
    login_url = reverse_lazy("users_app:user_login")

    def post(self, request, *args, **kwargs):
        provider = request.POST.get("payment-method")
        try:
            if provider not in PaymentAttempt.Provider.values or request.POST.get("terms-and-conditions") != "True":
                raise InvalidPayment("Debe elegir un método de pago y aceptar los términos.")
            state, link = start_checkout(
                request.user.pk, request.POST.get("type"), request.POST.get("plan-type", "inicio"),
                request.POST.get("id-payment"), provider,
            )
        except InvalidPayment as error:
            messages.error(request, str(error))
        except PROVIDER_ERRORS:
            messages.warning(request, "El proveedor no confirmó la solicitud. Puede reintentar el mismo pago.")
        else:
            if link:
                return HttpResponseRedirect(link)
            payment_message(request, state)
        return redirect("payments_app:payments")


def payment_message(request, state):
    if state == PaymentAttempt.Status.PAID:
        messages.success(request, "Su pago fue procesado exitosamente.")
    elif state == PaymentAttempt.Status.CLOSED:
        messages.info(request, "El proveedor cerró el intento de pago.")
    else:
        messages.info(request, "El proveedor todavía no confirma el pago.")


class PayPalConfirmationView(LoginRequiredMixin, TemplateView):
    template_name = "payments/paypal-confirmation.html"
    login_url = reverse_lazy("users_app:user_login")

    def get(self, request, *args, **kwargs):
        attempt = self.owned_attempt(request.GET.get("token"))
        if attempt is None:
            return render(request, "home/error_404.html", status=404)
        return self.render_to_response(self.get_context_data(attempt=attempt))

    def post(self, request, *args, **kwargs):
        attempt = self.owned_attempt(request.POST.get("token"))
        if attempt is None:
            return render(request, "home/error_404.html", status=404)
        try:
            with PayPalOrders() as paypal:
                state = reconcile_paypal(attempt, paypal, capture=True)
        except InvalidPayment:
            messages.error(request, "La orden no coincide con el importe pendiente. Solicite una revisión.")
        except PROVIDER_ERRORS:
            messages.warning(request, "PayPal no confirmó la operación. Puede verificar el mismo pago nuevamente.")
        else:
            payment_message(request, state)
            if state != PaymentAttempt.Status.OPEN:
                return redirect("payments_app:payments")
        return HttpResponseRedirect(
            reverse("payments_app:paypal_confirmation") + "?token=" + attempt.provider_order
        )

    def owned_attempt(self, token):
        if not valid_identifier(token):
            return None
        return PaymentAttempt.objects.filter(
            provider=PaymentAttempt.Provider.PAYPAL, provider_order=token, user=self.request.user,
        ).first()


class WebhookStripeView(View):
    events = {"checkout.session.completed", "checkout.session.async_payment_succeeded",
              "checkout.session.async_payment_failed", "checkout.session.expired"}

    def post(self, request, *args, **kwargs):
        signature = request.headers.get("Stripe-Signature")
        if not signature:
            return HttpResponse(status=400)
        secret = get_secret("STRIPE_ENDPOINT_SECRET")
        if not secret:
            return HttpResponse(status=503)
        try:
            event = stripe.Webhook.construct_event(request.body, signature, secret).to_dict()
        except (ValueError, TypeError, AttributeError, KeyError, stripe.SignatureVerificationError):
            return HttpResponse(status=400)
        event_type = event.get("type")
        if (
            event.get("object") != "event" or not valid_identifier(event.get("id"), "evt_")
            or event.get("livemode") is not settings.PAYMENTS_LIVE_MODE or event.get("account")
            or not isinstance(event_type, str)
        ):
            return HttpResponse(status=400)
        if event_type not in self.events:
            return HttpResponse(status=200)

        try:
            obj = event["data"]["object"]
            if obj["object"] != "checkout.session" or not valid_identifier(obj["id"], "cs_"):
                return HttpResponse(status=400)
            metadata = obj.get("metadata") or {}
            if "payment_ref" not in metadata:
                logger.warning("Evento Stripe de un pago legado o ajeno. Requiere conciliación fuera del checkout.")
                return HttpResponse(status=200)
            attempt_id = parse_reference(metadata["payment_ref"])
            attempt = PaymentAttempt.objects.filter(pk=attempt_id, provider=PaymentAttempt.Provider.STRIPE).first()
            if attempt is None:
                return HttpResponse(status=400)
            if attempt.provider_order is None:
                return HttpResponse(status=503)
            if obj["id"] != attempt.provider_order:
                return HttpResponse(status=400)
            session = retrieve_session(attempt.provider_order)
            validate_session(attempt, session)
            state, reference = session_result(session, failed=event_type == "checkout.session.async_payment_failed")
            if state == PaymentAttempt.Status.OPEN and (
                event_type != "checkout.session.completed" or obj.get("payment_status") == "paid"
            ):
                return HttpResponse(status=503)
            record_result(attempt, state, reference)
        except (InvalidPayment, KeyError, TypeError, AttributeError):
            logger.warning("La confirmación Stripe no coincidió con el intento local.")
            return HttpResponse(status=400)
        except PROVIDER_ERRORS:
            return HttpResponse(status=503)
        return HttpResponse(status=200)


class WebhookPayPalView(View):
    events = {"PAYMENT.CAPTURE.COMPLETED", "PAYMENT.CAPTURE.PENDING", "PAYMENT.CAPTURE.DECLINED"}

    def post(self, request, *args, **kwargs):
        try:
            event = json.loads(request.body)
            if not isinstance(event, dict) or not valid_identifier(event.get("id")):
                return HttpResponse(status=400)
            if event.get("event_type") not in self.events:
                return HttpResponse(status=200)
            with PayPalOrders() as paypal:
                paypal.verify_webhook(event, request.headers)
                resource = event["resource"]
                capture_id = resource["id"]
                order_id = resource["supplementary_data"]["related_ids"]["order_id"]
                if not valid_identifier(capture_id) or not valid_identifier(order_id):
                    return HttpResponse(status=400)
                attempt = PaymentAttempt.objects.filter(
                    provider=PaymentAttempt.Provider.PAYPAL, provider_order=order_id,
                ).first()
                if attempt is None:
                    logger.warning("Evento PayPal sin orden local vinculada. Se requiere conciliación.")
                    return HttpResponse(status=503)
                order = paypal.order(order_id)
                unit = paypal.validate_order(attempt, order)
                state, reference = paypal.capture_result(attempt, order, unit)
                if state == PaymentAttempt.Status.PAID and reference != capture_id:
                    raise InvalidPayment("La referencia de captura no coincide.")
                record_result(attempt, state, reference)
                if event["event_type"] == "PAYMENT.CAPTURE.COMPLETED" and state == PaymentAttempt.Status.OPEN:
                    return HttpResponse(status=503)
        except (InvalidPayment, ValueError, KeyError, TypeError, AttributeError):
            return HttpResponse(status=400)
        except PROVIDER_ERRORS:
            return HttpResponse(status=503)
        return HttpResponse(status=200)
