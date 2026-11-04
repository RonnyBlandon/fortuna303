
import stripe
from django.conf import settings
from django.db import transaction
from django.urls import reverse

from applications.users.models import User
from fortuna_303.settings.secrets import get_secret

from .protocol import InvalidPayment, ProviderUnavailable, checkout_url, valid_identifier


# Versión publicada con stripe-python 16.1.0, independiente del endpoint de webhooks.
STRIPE_API_VERSION = "2026-10-28.endive"
stripe.api_version = STRIPE_API_VERSION
stripe.api_key = get_secret("STRIPE_PRIVATE_KEY")
stripe.default_http_client = stripe.RequestsClient(timeout=10)


@transaction.atomic
def stripe_customer(user_id):
    user = User.objects.select_for_update().get(pk=user_id)
    existing = user.id_customer_stripe
    if existing and (
        not valid_identifier(existing, "cus_")
        or User.objects.filter(id_customer_stripe=existing).exclude(pk=user.pk).exists()
    ):
        raise InvalidPayment("El cliente Stripe requiere revisión.")
    if existing:
        customer = stripe.Customer.retrieve(existing)
    else:
        customer = stripe.Customer.create(
            email=user.email, name=user.get_full_name(), metadata={"fortuna_user": str(user.pk)},
            idempotency_key=f"fortuna303-customer-{user.pk}",
        )
    customer = customer.to_dict()
    customer_id = customer.get("id")
    metadata = customer.get("metadata") or {}
    if (
        not isinstance(metadata, dict) or
        not valid_identifier(customer_id, "cus_")
        or (existing and existing != customer_id)
        or customer.get("deleted")
        or customer.get("livemode") is not settings.PAYMENTS_LIVE_MODE
        or not isinstance(customer.get("email"), str) or customer["email"].casefold() != user.email.casefold()
        or metadata.get("fortuna_user", str(user.pk)) != str(user.pk)
        or User.objects.filter(id_customer_stripe=customer_id).exclude(pk=user.pk).exists()
    ):
        raise InvalidPayment("El cliente Stripe no coincide con el usuario.")
    if not existing:
        user.id_customer_stripe = customer_id
        user.save(update_fields=["id_customer_stripe"])
    return customer_id


def create_session(attempt):
    return stripe.checkout.Session.create(
        mode="payment", payment_method_types=["card"],
        line_items=[{
            "price_data": {
                "currency": "usd", "unit_amount": int(attempt.amount * 100),
                "product_data": {"name": attempt.description},
            },
            "quantity": 1,
        }],
        client_reference_id=attempt.reference, metadata={"payment_ref": attempt.reference},
        customer=attempt.provider_customer,
        success_url="https://fortuna303.com" + reverse("payments_app:payments"),
        cancel_url="https://fortuna303.com" + reverse("payments_app:payments"),
        idempotency_key=attempt.reference,
    ).to_dict()


def retrieve_session(order_id):
    if not valid_identifier(order_id, "cs_"):
        raise InvalidPayment("Sesión Stripe inválida.")
    return stripe.checkout.Session.retrieve(order_id).to_dict()


def validate_session(attempt, session):
    metadata = session.get("metadata") or {}
    if (
        not isinstance(metadata, dict) or session.get("object") != "checkout.session"
        or not valid_identifier(session.get("id"), "cs_")
        or (attempt.provider_order is not None and session["id"] != attempt.provider_order)
        or session.get("livemode") is not settings.PAYMENTS_LIVE_MODE
        or session.get("mode") != "payment"
        or metadata.get("payment_ref") != attempt.reference
        or session.get("client_reference_id") != attempt.reference
        or not valid_identifier(attempt.provider_customer, "cus_")
        or session.get("customer") != attempt.provider_customer
        or session.get("currency") != "usd"
        or type(session.get("amount_total")) is not int
        or session["amount_total"] != int(attempt.amount * 100)
    ):
        raise InvalidPayment("La sesión Stripe no coincide con el pago local.")


def session_result(session, failed=False):
    status = session.get("status")
    payment_status = session.get("payment_status")
    if status == "complete" and payment_status == "paid":
        reference = session.get("payment_intent")
        if not valid_identifier(reference, "pi_"):
            raise InvalidPayment("Stripe no devolvió un PaymentIntent válido.")
        return "paid", reference
    if payment_status == "unpaid" and (status == "expired" or (status == "complete" and failed)):
        return "closed", None
    return "open", None


def session_url(session):
    return checkout_url(session.get("url"), "checkout.stripe.com")
