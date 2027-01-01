
import json
import logging
from contextlib import contextmanager
from datetime import timedelta
from hashlib import blake2b
from time import monotonic

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac

from applications.users.models import User
from applications.vps.models import AccountMt5
from fortuna_303.settings.secrets import get_secret

from .environment import PaymentEnvironment, buyer_allowed, payment_environment, require_attempt_environment
from .models import STRIPE_CONFIRMED_CLOSURES, PaymentAttempt, VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment
from .notifications import notify_payment
from .paypal import CAPTURE_ERRORS, PayPalOrders
from .products import RENEWALS, outstanding_mt5, quote, renewal, renewal_period, validate_eligibility
from .protocol import CheckoutNotCreated, InvalidPayment, ProviderResponseError, ProviderUnavailable, valid_identifier


logger = logging.getLogger(__name__)
PAYMENT_MODELS = (VpsPayment, TraderPayment, ForexPlanPayment, StockPlanPayment)
ACTIVE_PROVIDER = PaymentAttempt.Provider.PAYPAL
RETURN_SECONDS = 15
RETURN_CYCLES = 3
RETURN_RETRYABLE = {"", "pending", "temporary_error", "provider_server", "cancel_review", "capture_pending"}
CHECKOUT_RESERVED = "checkout_reserved"
CREATION_PREFIX = "create_"
CREATION_WINDOW = timedelta(hours=5)
PAYPAL_CAPTURE_FAILURES = frozenset(CAPTURE_ERRORS.values())
FINANCIAL_CONFLICT = "financial_conflict"
OBLIGATION_REVIEW = "obligation_review"
ENVIRONMENT_REVIEW = "environment_review"
RETIRED_PROVIDER_REVIEW = "retired_provider_review"
CAPTURE_REVIEW = "capture_review"
CAPTURE_PENDING = "capture_pending"
DISPOSITION = PaymentAttempt.BuyerDisposition
CAPTURE = PaymentAttempt.CaptureTracking
CAPTURE_RETRY_WINDOW = timedelta(minutes=5)
LEGACY_REVIEW = DISPOSITION.LEGACY_REVIEW
RETIRED_REVIEW = Q(provider=PaymentAttempt.Provider.STRIPE) & (
    Q(status=PaymentAttempt.Status.OPEN)
    | (Q(status=PaymentAttempt.Status.CLOSED) & ~Q(return_outcome__in=STRIPE_CONFIRMED_CLOSURES))
)
FINANCIAL_REVIEW = RETIRED_REVIEW | Q(return_outcome=FINANCIAL_CONFLICT) | Q(buyer_disposition=LEGACY_REVIEW)
PAYPAL_RESUME_REVIEW = {DISPOSITION.FUNDING_DECLINED, DISPOSITION.RESUMED, DISPOSITION.FINALIZING}


def financial_review_query():
    return FINANCIAL_REVIEW | (
        Q(status=PaymentAttempt.Status.OPEN) & (
            Q(environment=PaymentEnvironment.UNKNOWN) | ~Q(environment=payment_environment())
        )
    )


def obligation_attempts(user_id, service, plan, payment, *, target_payment_id=0):
    attempts = PaymentAttempt.objects.filter(service=service)
    if not payment:
        if target_payment_id:
            return attempts.filter(target_payment_id=target_payment_id)
        return attempts.filter(user_id=user_id, plan=plan, target_payment_id=0)
    return attempts.filter(
        Q(target_payment_id=payment.pk)
        | Q(user_id=user_id, target_payment_id__in=renewal_period(payment).values("pk")),
    )


def active_attempt(user_id, service, details):
    attempts = obligation_attempts(user_id, service, details.plan, details.payment).order_by("created_at", "pk")
    attempt = attempts.filter(financial_review_query()).first() or attempts.filter(status=PaymentAttempt.Status.OPEN).first()
    if attempt and attempt.user_id != user_id:
        raise InvalidPayment("El intento abierto pertenece a otro usuario y requiere revisión.")
    return attempt


def check_obligation_review(attempt, payment=None):
    if blocking_review(attempt, payment):
        raise InvalidPayment("La obligación tiene una discrepancia financiera pendiente.")


def blocking_review(attempt, payment=None):
    if payment is None and attempt.target_payment_id and attempt.service in RENEWALS:
        payment = RENEWALS[attempt.service].objects.filter(pk=attempt.target_payment_id).first()
    return obligation_attempts(
        attempt.user_id, attempt.service, attempt.plan, payment, target_payment_id=attempt.target_payment_id,
    ).filter(financial_review_query()).order_by("created_at", "pk").first()


@transaction.atomic
def reserve_attempt(user_id, service, plan, payment_id, provider, *, check_provider):
    if provider != ACTIVE_PROVIDER:
        raise InvalidPayment("PayPal es el único método de pago disponible.")
    user = User.objects.select_for_update().get(pk=user_id)
    details = quote(user, service, plan, payment_id, lock=True)
    attempt = active_attempt(user_id, service, details)
    if attempt:
        return attempt, False
    environment = payment_environment()
    if not buyer_allowed(user, environment):
        raise InvalidPayment("Esta cuenta no está autorizada para iniciar pagos en este entorno.")
    if check_provider and (configuration_error := checkout_configuration_error()):
        raise InvalidPayment(configuration_error)
    attempt = PaymentAttempt.objects.create(
        user=user, service=service, provider=provider, environment=environment, plan=details.plan,
        target_payment_id=details.payment.pk if details.payment else 0,
        amount=details.amount, description=details.description,
        target_expiration=details.expiration if details.payment else None,
        target_management_id=getattr(details.payment, "id_management_id", None),
        return_outcome=CHECKOUT_RESERVED if check_provider else "",
    )
    verify_target(attempt, user, lock=True)
    return attempt, True


def reserve(user_id, service, plan, payment_id, provider):
    attempt, _ = reserve_attempt(user_id, service, plan, payment_id, provider, check_provider=False)
    return attempt


def verify_target(attempt, user, *, lock=False):
    if not user.is_active:
        raise InvalidPayment("El usuario no está activo.")
    if not attempt.environment_matches or not buyer_allowed(user, attempt.environment):
        raise InvalidPayment("El entorno del intento requiere revisión financiera.")
    if attempt.target_payment_id:
        payment = renewal(user, attempt.service, attempt.target_payment_id, lock=lock)
        if (
            payment.total != attempt.amount
            or payment.expiration != attempt.target_expiration
            or getattr(payment, "plan_type", "") != attempt.plan
            or getattr(payment, "id_management_id", None) != attempt.target_management_id
        ):
            raise InvalidPayment("El importe pendiente cambió después de iniciar el pago.")
        check_obligation_review(attempt, payment)
        return payment
    check_obligation_review(attempt)
    validate_eligibility(user, attempt.service, attempt.plan)
    return None


@transaction.atomic
def bind_order(attempt, order_id):
    current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
    require_attempt_environment(current)
    if current.provider_order and current.provider_order != order_id:
        raise InvalidPayment("El proveedor devolvió otra orden para el mismo intento.")
    if not current.provider_order:
        try:
            current.provider_order = order_id
            fields = ["provider_order"]
            if current.return_outcome.startswith(CREATION_PREFIX):
                current.return_outcome = ""
                fields.append("return_outcome")
            current.save(update_fields=fields)
        except IntegrityError as error:
            if getattr(error.__cause__.diag, "constraint_name", None) != "payment_provider_order_unique":
                raise
            raise InvalidPayment("La orden del proveedor ya pertenece a otro intento.") from error
    attempt.provider_order = order_id
    attempt.return_outcome = current.return_outcome


def record_result(attempt, result, reference, *, reason="", local_cancel=False):
    if attempt.provider != ACTIVE_PROVIDER:
        raise InvalidPayment("Este proveedor solo se conserva en el historial.")
    require_attempt_environment(attempt)
    if result == PaymentAttempt.Status.OPEN and attempt.status != PaymentAttempt.Status.CLOSED and reason != CAPTURE_PENDING:
        return result
    try:
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=attempt.user_id)
            current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
            current.user = user
            require_attempt_environment(current)
            if current.provider_order != attempt.provider_order or not current.provider_order:
                raise InvalidPayment("Falta vincular la orden con el intento.")
            if result == PaymentAttempt.Status.PAID and current.transaction_id != reference and (
                current.status != PaymentAttempt.Status.OPEN or blocking_review(current)
            ):
                if not valid_identifier(reference):
                    raise InvalidPayment("La transacción no tiene una referencia válida.")
                if not current.conflicting_transaction_id:
                    current.conflicting_transaction_id = reference
                    logger.warning("Evidencia de pago contradictoria en el intento %s. Requiere revisión financiera.", current.pk)
                current.return_outcome = FINANCIAL_CONFLICT
                current.save(update_fields=["return_outcome", "conflicting_transaction_id"])
                return FINANCIAL_CONFLICT
            if current.return_outcome == FINANCIAL_CONFLICT:
                return FINANCIAL_CONFLICT
            if current.status == PaymentAttempt.Status.PAID:
                return current.status
            if local_cancel and (
                current.capture_tracking != CAPTURE.READY or current.capture_requested_at is not None
                or current.buyer_disposition != DISPOSITION.CANCELLED
            ):
                return current.status
            if current.status == PaymentAttempt.Status.CLOSED:
                if result == PaymentAttempt.Status.OPEN:
                    # An abandoned PayPal order may remain CREATED or APPROVED.
                    # No capture can be sent by this application after local closure.
                    # Pending/paid captures still trigger financial review.
                    if (current.return_outcome == "cancelled" and current.buyer_disposition == DISPOSITION.CANCELLED
                            and current.capture_tracking == CAPTURE.READY and current.capture_requested_at is None
                            and not reason):
                        return current.status
                    current.buyer_disposition = LEGACY_REVIEW
                    current.save(update_fields=["buyer_disposition"])
                    return LEGACY_REVIEW
                if current.buyer_disposition == LEGACY_REVIEW:
                    current.buyer_disposition = ""
                    current.return_outcome = reason
                    current.save(update_fields=["buyer_disposition", "return_outcome"])
                return current.status
            if result == PaymentAttempt.Status.OPEN:
                if reason == CAPTURE_PENDING:
                    current.capture_tracking = CAPTURE.PENDING
                    current.return_outcome = reason
                    current.save(update_fields=["capture_tracking", "return_outcome"])
                return current.status
            if result == PaymentAttempt.Status.PAID:
                apply_payment(current, user, reference)
            current.status = result
            current.return_outcome = reason
            current.save(update_fields=["status", "transaction_id", "fulfilled_payment_id", "return_outcome"])
            return current.status
    except IntegrityError as error:
        if getattr(error.__cause__.diag, "constraint_name", None) != "payment_provider_transaction_unique":
            raise
        raise InvalidPayment("La transacción ya fue acreditada a otro intento.") from error


def apply_payment(attempt, user, reference):
    if not valid_identifier(reference):
        raise InvalidPayment("La transacción no tiene una referencia válida.")
    method = "Paypal"
    if any(model.objects.filter(payment_method__iexact=method, transaction_id=reference).exists()
           for model in PAYMENT_MODELS):
        raise InvalidPayment("La transacción ya está registrada en el historial.")
    payment = verify_target(attempt, user, lock=True)
    if payment:
        payment.status = "Pagado"
        payment.payment_method = method
        payment.transaction_id = reference
        payment.transaction_environment = attempt.environment
        payment.save(update_fields=["status", "payment_method", "transaction_id", "transaction_environment"])
        if isinstance(payment, (VpsPayment, TraderPayment)):
            from applications.vps.service_environment import account_remote_allowed
            if not outstanding_mt5(user):
                disconnected = AccountMt5.objects.filter(id_user=user, status="0")
                matching = [account.pk for account in disconnected if account_remote_allowed(account)]
                if matching:
                    disconnected.filter(pk__in=matching).update(reconnect=True)
                elif user.due_payments and not AccountMt5.objects.get_account_mt5(user.pk).exists():
                    user.due_payments = False
                    user.save(update_fields=["due_payments"])
    elif attempt.service == "first-payment":
        payment = VpsPayment.objects.save_payment_vps(attempt.amount, user, method, reference, attempt.environment)
        user.subscriber = True
        user.save(update_fields=["subscriber"])
    elif attempt.service == "forex-plan":
        payment = ForexPlanPayment.objects.save_payment_forex(attempt.amount, user, method, reference, attempt.plan, attempt.environment)
    else:
        payment = StockPlanPayment.objects.save_payment_stock(attempt.amount, user, method, reference, attempt.environment)
    attempt.transaction_id = reference
    attempt.fulfilled_payment_id = payment.pk
    transaction.on_commit(lambda: notify_payment(payment))


def pending_status_url(attempt):
    return reverse("payments_app:payment_status", args=[attempt.pk]) + "?checkout=pending"


def creation_marker(attempt, paypal):
    scope = "local-paypal-simulation" if paypal.simulated else get_secret(f"{paypal.credential_prefix}_CLIENT_ID")
    body = paypal.order_body(attempt)
    serialized = json.dumps([attempt.provider, attempt.environment, settings.PAYMENTS_LIVE_MODE, scope, body], sort_keys=True)
    fingerprint = salted_hmac("fortuna303.checkout.creation", serialized, algorithm="sha256").hexdigest()[:16]
    return CREATION_PREFIX + fingerprint


@transaction.atomic
def authorize_creation(attempt, paypal, *, replay=False):
    user = User.objects.select_for_update().get(pk=attempt.user_id)
    verify_target(attempt, user, lock=True)
    if attempt.provider_customer and attempt.provider_customer != paypal.merchant:
        raise InvalidPayment("El vendedor PayPal no coincide con el intento original.")
    attempt.provider_customer = paypal.merchant
    fields = ["provider_customer"]
    if not replay:
        attempt.return_outcome = creation_marker(attempt, paypal)
        fields.append("return_outcome")
    attempt.save(update_fields=fields)


def close_uncreated(attempt, outcome):
    # Solo se llama antes de enviar la creación o tras un rechazo explícito de la primera solicitud.
    updated = PaymentAttempt.objects.filter(pk=attempt.pk, status=PaymentAttempt.Status.OPEN,
                                            provider_order__isnull=True).update(
        status=PaymentAttempt.Status.CLOSED, return_outcome=outcome,
    )
    if updated:
        attempt.status = PaymentAttempt.Status.CLOSED
        attempt.return_outcome = outcome


def checkout_link(attempt):
    require_attempt_environment(attempt)
    with PayPalOrders() as paypal:
        paypal.authenticate()
        authorize_creation(attempt, paypal)
        order = paypal.create_order(attempt)
        if not order.get("purchase_units"):
            order = paypal.order(attempt, order.get("id"))
        unit = paypal.validate_order(attempt, order)
        bind_order(attempt, order["id"])
        state, _ = settle_paypal(attempt, paypal, order, unit)
        if state != PaymentAttempt.Status.OPEN:
            return state, pending_status_url(attempt)
        if order.get("status") in {"APPROVED", "COMPLETED"}:
            return state, reverse("payments_app:paypal_confirmation") + "?token=" + attempt.provider_order
        return state, paypal.approval_url(order)


def checkout_configuration_error():
    from .simulated_paypal import enabled
    if not settings.MANUAL_SANDBOX or enabled():
        return ""
    required = ("PAYPAL_SANDBOX_CLIENT_ID", "PAYPAL_SANDBOX_CLIENT_SECRET", "PAYPAL_SANDBOX_MERCHANT_ID")
    missing = [key for key in required if not settings.FORTUNA_SECRETS.get(key)]
    return "Falta configurar " + ", ".join(missing) + " en secret.json." if missing else ""


def start_checkout(user_id, service, plan, payment_id, provider=ACTIVE_PROVIDER):
    attempt, created = reserve_attempt(user_id, service, plan, payment_id, provider, check_provider=True)
    if not created:
        return attempt.status, pending_status_url(attempt)
    with reconciliation_lock(attempt) as acquired:
        attempt.refresh_from_db()
        if not acquired or attempt.status != PaymentAttempt.Status.OPEN:
            return attempt.status, pending_status_url(attempt)
        rejected = False
        try:
            result = checkout_link(attempt)
            with transaction.atomic():
                User.objects.select_for_update().get(pk=attempt.user_id)
                review = blocking_review(attempt)
                if review:
                    local = review if review.user_id == attempt.user_id else attempt
                    return local.status, pending_status_url(local)
                return result
        except InvalidPayment:
            outcome = "invalid"
        except ProviderUnavailable as error:
            outcome = provider_error_outcome(error)
            rejected = isinstance(error, CheckoutNotCreated)
        except Exception as error:
            logger.error("Error interno al iniciar un intento de pago (%s).", type(error).__name__)
            outcome = "internal_error"
        attempt.refresh_from_db()
        if rejected or attempt.return_outcome == CHECKOUT_RESERVED:
            close_uncreated(attempt, outcome)
        elif attempt.provider_order:
            update_open_outcome(attempt, outcome)
        if review := blocking_review(attempt):
            local = review if review.user_id == attempt.user_id else attempt
            return local.status, pending_status_url(local)
        return attempt.status, pending_status_url(attempt)


def capture_can_send(attempt):
    if attempt.capture_tracking == CAPTURE.READY:
        return True
    if attempt.capture_tracking != CAPTURE.REQUESTED or not attempt.capture_requested_at:
        return False
    return timedelta(0) <= timezone.now() - attempt.capture_requested_at < CAPTURE_RETRY_WINDOW


def can_finalize_paypal(attempt):
    if (
        attempt.provider != ACTIVE_PROVIDER or not attempt.operational_environment or attempt.status != PaymentAttempt.Status.OPEN
        or not attempt.provider_order or attempt.financial_review or not capture_can_send(attempt)
    ):
        return False
    if attempt.buyer_disposition == DISPOSITION.REAPPROVAL:
        return True
    return (
        not attempt.buyer_disposition and attempt.return_outcome in RETURN_RETRYABLE and attempt.return_cycles > 0
        and (attempt.return_cycles >= RETURN_CYCLES or (
            attempt.return_started_at and timezone.now() - attempt.return_started_at >= timedelta(seconds=RETURN_SECONDS)
        ))
    )


def settle_paypal(attempt, paypal, order, unit):
    result, reference = paypal.capture_result(attempt, order, unit)
    reason = ""
    if result == PaymentAttempt.Status.CLOSED:
        reason = paypal.closed_outcome(order, unit)
    elif result == PaymentAttempt.Status.OPEN and paypal.has_captures(unit):
        reason = CAPTURE_PENDING
    return record_result(attempt, result, reference, reason=reason), reason


def reconcile_paypal(attempt, paypal, order=None, *, finalize=False):
    if order is None:
        order = paypal.order(attempt)
    unit = paypal.validate_order(attempt, order)
    state, reason = settle_paypal(attempt, paypal, order, unit)
    if state != PaymentAttempt.Status.OPEN or order["status"] != "APPROVED" or paypal.has_captures(unit):
        return state, reason

    # El llamador conserva el bloqueo por intento entre el registro persistente y la solicitud.
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=attempt.user_id)
        current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk, user=user)
        if current.status != PaymentAttempt.Status.OPEN:
            return current.status, ""
        if blocking_review(current):
            return current.status, OBLIGATION_REVIEW
        if not capture_can_send(current):
            return current.status, CAPTURE_REVIEW
        if not (can_finalize_paypal(current) if finalize else not current.buyer_disposition):
            return current.status, ""
        verify_target(current, user, lock=True)
        fields = []
        if current.capture_tracking == CAPTURE.READY:
            current.capture_tracking = CAPTURE.REQUESTED
            current.capture_requested_at = timezone.now()
            fields.extend(["capture_tracking", "capture_requested_at"])
        if finalize:
            current.buyer_disposition = DISPOSITION.FINALIZING
            fields.append("buyer_disposition")
        if fields:
            current.save(update_fields=fields)
    return capture_paypal(current, paypal, finalize=finalize)


@transaction.atomic
def capture_paypal(attempt, paypal, *, finalize):
    # Este bloqueo serializa la solicitud financiera con el registro de evidencia de la obligación.
    user = User.objects.select_for_update().get(pk=attempt.user_id)
    current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk, user=user)
    if current.status != PaymentAttempt.Status.OPEN:
        return current.status, ""
    if blocking_review(current):
        return current.status, OBLIGATION_REVIEW
    if not capture_can_send(current):
        return current.status, CAPTURE_REVIEW
    if current.buyer_disposition != (DISPOSITION.FINALIZING if finalize else ""):
        return current.status, ""
    verify_target(current, user, lock=True)
    try:
        paypal.capture(current)
    except ProviderUnavailable as error:
        # Una respuesta perdida puede ocultar una captura exitosa.
        cause = provider_error_outcome(error)
        funding_failed = cause in PAYPAL_CAPTURE_FAILURES
        if funding_failed:
            current.buyer_disposition = DISPOSITION.FUNDING_DECLINED
            current.save(update_fields=["buyer_disposition"])
        try:
            order = paypal.order(current)
            unit = paypal.validate_order(current, order)
            if order["status"] == "APPROVED" and not paypal.has_captures(unit):
                return current.status, cause
            state, reason = settle_paypal(current, paypal, order, unit)
        except (InvalidPayment, ProviderUnavailable):
            if funding_failed:
                return current.status, cause
            raise
        if funding_failed and not reason:
            reason = cause
        return state, reason

    order = paypal.order(current)
    unit = paypal.validate_order(current, order)
    return settle_paypal(current, paypal, order, unit)


def provider_error_outcome(error):
    if isinstance(error, ProviderResponseError):
        return error.outcome
    return "temporary_error"


def return_outcome(attempt):
    if attempt.return_outcome == FINANCIAL_CONFLICT:
        return FINANCIAL_CONFLICT
    if attempt.buyer_disposition == LEGACY_REVIEW:
        return LEGACY_REVIEW
    if attempt.retired_provider_review:
        return RETIRED_PROVIDER_REVIEW
    if attempt.status == PaymentAttempt.Status.OPEN and attempt.provider == ACTIVE_PROVIDER and not attempt.operational_environment:
        return ENVIRONMENT_REVIEW
    if attempt.status == PaymentAttempt.Status.PAID:
        return PaymentAttempt.Status.PAID
    if attempt.return_outcome.startswith(CREATION_PREFIX):
        return "creation_unknown"
    if attempt.return_outcome == CHECKOUT_RESERVED:
        return "pending"
    return attempt.return_outcome or ("pending" if attempt.status == PaymentAttempt.Status.OPEN else attempt.status)


def buyer_outcome(attempt, *, review):
    if attempt.status == PaymentAttempt.Status.OPEN and attempt.provider == ACTIVE_PROVIDER and not attempt.operational_environment:
        return return_outcome(attempt)
    if attempt.financial_review or attempt.status == PaymentAttempt.Status.PAID:
        return return_outcome(attempt)
    if review:
        return OBLIGATION_REVIEW
    if attempt.status == PaymentAttempt.Status.OPEN and attempt.capture_tracking == CAPTURE.PENDING:
        return CAPTURE_PENDING
    return return_outcome(attempt)


def update_open_outcome(attempt, outcome):
    PaymentAttempt.objects.filter(pk=attempt.pk, status=PaymentAttempt.Status.OPEN).exclude(
        return_outcome=FINANCIAL_CONFLICT,
    ).update(return_outcome=outcome)
    attempt.refresh_from_db(fields=["status", "return_outcome", "buyer_disposition", "capture_tracking", "capture_requested_at"])


@contextmanager
def reconciliation_lock(attempt):
    key = int.from_bytes(blake2b(attempt.pk.bytes, digest_size=8, person=b"fp3-return").digest(), signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", (key,))
        acquired, = cursor.fetchone()
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", (key,))


def reconcile_return(attempt):
    with reconciliation_lock(attempt) as acquired:
        attempt.refresh_from_db()
        if blocking_review(attempt):
            return buyer_outcome(attempt, review=True), False
        remaining = RETURN_SECONDS
        if attempt.return_started_at:
            remaining -= (timezone.now() - attempt.return_started_at).total_seconds()
        if (
            not acquired or attempt.provider != ACTIVE_PROVIDER or not attempt.operational_environment
            or attempt.status != PaymentAttempt.Status.OPEN or not attempt.provider_order
            or attempt.buyer_disposition
            or attempt.return_outcome not in RETURN_RETRYABLE or remaining <= 0 or attempt.return_cycles >= RETURN_CYCLES
        ):
            return return_outcome(attempt), False

        deadline = monotonic() + remaining
        attempt.return_started_at = attempt.return_started_at or timezone.now()
        attempt.return_cycles += 1
        if not PaymentAttempt.objects.filter(pk=attempt.pk, status=PaymentAttempt.Status.OPEN).update(
            return_started_at=attempt.return_started_at, return_cycles=attempt.return_cycles,
        ):
            attempt.refresh_from_db(fields=["status", "return_outcome"])
            return return_outcome(attempt), False

        try:
            with PayPalOrders(deadline=deadline) as paypal:
                _, reason = reconcile_paypal(attempt, paypal)
            outcome = reason or "pending"
        except InvalidPayment:
            outcome = "invalid"
        except ProviderUnavailable as error:
            outcome = provider_error_outcome(error)
        except Exception as error:
            logger.error("Error interno al conciliar un intento de pago (%s).", type(error).__name__)
            outcome = "internal_error"

        update_open_outcome(attempt, "pending" if outcome == OBLIGATION_REVIEW else outcome)
        review = outcome == OBLIGATION_REVIEW or blocking_review(attempt)
        retry = (
            attempt.status == PaymentAttempt.Status.OPEN and outcome in {"pending", CAPTURE_PENDING}
            and not review and not attempt.buyer_disposition
            and attempt.return_cycles < RETURN_CYCLES and monotonic() < deadline
        )
        return buyer_outcome(attempt, review=review), retry
