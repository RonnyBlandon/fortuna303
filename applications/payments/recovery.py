import logging
from datetime import timedelta
from time import monotonic

from django.db import transaction
from django.utils import timezone

from applications.users.models import User

from .checkout import (
    ACTIVE_PROVIDER, CAPTURE, CAPTURE_PENDING, CAPTURE_REVIEW, CHECKOUT_RESERVED, CREATION_WINDOW, ENVIRONMENT_REVIEW,
    OBLIGATION_REVIEW,
    PAYPAL_RESUME_REVIEW, RETURN_CYCLES, RETURN_SECONDS, authorize_creation, bind_order, blocking_review, buyer_outcome,
    can_finalize_paypal, capture_can_send, close_uncreated, creation_marker, provider_error_outcome, reconcile_paypal,
    reconciliation_lock, record_result, return_outcome, settle_paypal, update_open_outcome, verify_target,
)
from .models import PaymentAttempt
from .paypal import PayPalOrders
from .protocol import InvalidPayment, ProviderResponseError, ProviderUnavailable


logger = logging.getLogger(__name__)
OPEN = PaymentAttempt.Status.OPEN
RESUME = "resume_checkout"
DISPOSITION = PaymentAttempt.BuyerDisposition
ACTION_COOLDOWN = timedelta(seconds=30)


def can_request_cancellation(attempt):
    return (
        attempt.provider == ACTIVE_PROVIDER and attempt.status == OPEN and bool(attempt.provider_order)
        and attempt.operational_environment and not attempt.financial_review
    )


def can_cancel_return(attempt):
    return (
        can_request_cancellation(attempt) and attempt.cancellation_checked_at is None
    )


@transaction.atomic
def store_observation(attempt, state, resumable=None, *, pending="pending"):
    User.objects.select_for_update().get(pk=attempt.user_id)
    if state == OPEN:
        attempt.refresh_from_db(fields=["capture_tracking", "capture_requested_at"])
        if attempt.capture_tracking == CAPTURE.PENDING:
            pending = CAPTURE_PENDING
        update_open_outcome(attempt, RESUME if resumable and capture_can_send(attempt) and not blocking_review(attempt) else pending)
    else:
        attempt.refresh_from_db(fields=["status", "return_outcome", "buyer_disposition"])


def cancel_return(attempt, *, explicit=False):
    with reconciliation_lock(attempt) as acquired:
        attempt.refresh_from_db()
        if not acquired:
            return "busy"
        if not can_request_cancellation(attempt):
            return return_outcome(attempt)
        now = timezone.now()
        if explicit:
            if attempt.cancellation_checked_at and now - attempt.cancellation_checked_at < ACTION_COOLDOWN:
                return "cooldown"
        elif not can_cancel_return(attempt):
            return return_outcome(attempt)
        else:
            attempt.return_cycles = min(attempt.return_cycles + 1, RETURN_CYCLES)
        attempt.cancellation_checked_at = now
        if attempt.buyer_disposition not in PAYPAL_RESUME_REVIEW:
            attempt.buyer_disposition = DISPOSITION.CANCELLED
        attempt.save(update_fields=["return_cycles", "cancellation_checked_at", "buyer_disposition"])
        try:
            with PayPalOrders(deadline=monotonic() + RETURN_SECONDS) as paypal:
                order = paypal.order(attempt)
                unit = paypal.validate_order(attempt, order)
                state, _ = settle_paypal(attempt, paypal, order, unit)
                # Only close locally if the validated provider order has no capture
                # and this application has never sent a capture request. A late
                # payment notification remains subject to financial conflict checks.
                if state == OPEN and can_close_cancelled(attempt, paypal.has_captures(unit)):
                    state = record_result(attempt, PaymentAttempt.Status.CLOSED, None, reason="cancelled", local_cancel=True)
                store_observation(attempt, state, paypal_resume_url(attempt, paypal, order, unit) if state == OPEN else None,
                                  pending="cancel_review")
        except InvalidPayment:
            update_open_outcome(attempt, "invalid")
        except ProviderUnavailable as error:
            update_open_outcome(attempt, provider_error_outcome(error))
        except Exception as error:
            logger.error("Error interno al consultar la cancelación de un pago (%s).", type(error).__name__)
            update_open_outcome(attempt, "internal_error")
        return buyer_outcome(attempt, review=attempt.status == OPEN and blocking_review(attempt))


def can_close_cancelled(attempt, has_captures):
    return (
        attempt.buyer_disposition == DISPOSITION.CANCELLED
        and attempt.capture_tracking == CAPTURE.READY
        and attempt.capture_requested_at is None
        and not has_captures
    )


def paypal_resume_url(attempt, paypal, order, unit):
    if (attempt.buyer_disposition == "" or (attempt.buyer_disposition == DISPOSITION.CANCELLED
            and not can_close_cancelled(attempt, False))) and capture_can_send(attempt):
        return paypal.resume_url(order, unit)
    return None


def can_resume(attempt):
    return (
        attempt.provider == ACTIVE_PROVIDER and attempt.status == OPEN and bool(attempt.provider_order)
        and attempt.return_outcome == RESUME and attempt.operational_environment and not attempt.financial_review
        and (attempt.buyer_disposition == "" or (attempt.buyer_disposition == DISPOSITION.CANCELLED
             and not can_close_cancelled(attempt, False))) and capture_can_send(attempt)
    )


@transaction.atomic
def publish_resume(attempt, link, state):
    user = User.objects.select_for_update().get(pk=attempt.user_id)
    current = PaymentAttempt.objects.select_for_update().get(pk=attempt.pk)
    if blocking_review(current):
        return None, buyer_outcome(current, review=True)
    if state != OPEN or not can_resume(current):
        return None, return_outcome(current)
    if link:
        verify_target(current, user, lock=True)
        # El enlace proviene de una orden todavía sin aprobación ni capturas.
        current.buyer_disposition = DISPOSITION.REAPPROVAL
        current.save(update_fields=["buyer_disposition"])
    update_open_outcome(current, "pending" if link else "resume_unavailable")
    return link, return_outcome(current)


def resume_checkout(attempt):
    with reconciliation_lock(attempt) as acquired:
        attempt.refresh_from_db()
        review = blocking_review(attempt)
        if not acquired or review or not can_resume(attempt):
            return None, buyer_outcome(attempt, review=review)
        link = None
        try:
            with PayPalOrders(deadline=monotonic() + RETURN_SECONDS) as paypal:
                order = paypal.order(attempt)
                unit = paypal.validate_order(attempt, order)
                state, _ = settle_paypal(attempt, paypal, order, unit)
                if state == OPEN:
                    link = paypal_resume_url(attempt, paypal, order, unit)
            return publish_resume(attempt, link, state)
        except InvalidPayment:
            update_open_outcome(attempt, "invalid")
        except ProviderUnavailable as error:
            update_open_outcome(attempt, provider_error_outcome(error))
        return None, buyer_outcome(attempt, review=blocking_review(attempt))


def finalize_paypal(attempt):
    with reconciliation_lock(attempt) as acquired:
        attempt.refresh_from_db()
        if not acquired:
            return "busy"
        review = blocking_review(attempt)
        if review or not can_finalize_paypal(attempt):
            return buyer_outcome(attempt, review=review)
        try:
            with PayPalOrders(deadline=monotonic() + RETURN_SECONDS) as paypal:
                order = paypal.order(attempt)
                unit = paypal.validate_order(attempt, order)
                state, reason = settle_paypal(attempt, paypal, order, unit)
                if state != OPEN:
                    attempt.refresh_from_db()
                    return buyer_outcome(attempt, review=blocking_review(attempt))
                if reason == CAPTURE_PENDING:
                    return reason
                if order["status"] != "APPROVED":
                    return "paypal_not_approved"
                _, reason = reconcile_paypal(attempt, paypal, order, finalize=True)
                outcome = "pending" if reason in {None, "", OBLIGATION_REVIEW} else reason
        except InvalidPayment:
            outcome = "invalid"
        except ProviderUnavailable as error:
            outcome = provider_error_outcome(error)
        update_open_outcome(attempt, outcome)
        return buyer_outcome(attempt, review=blocking_review(attempt))


def can_replay_creation(attempt, paypal):
    # Solo se repite un cuerpo y ámbito registrados, con la clave original y dentro de la ventana más corta.
    age = timezone.now() - attempt.created_at
    return age.total_seconds() >= 0 and age < CREATION_WINDOW and attempt.return_outcome == creation_marker(attempt, paypal)


def recover_paypal(attempt, original_id):
    with PayPalOrders(deadline=monotonic() + RETURN_SECONDS) as paypal:
        order_id = attempt.provider_order or original_id
        if order_id:
            order = paypal.order(attempt, order_id)
            if order.get("id") != order_id:
                raise InvalidPayment("La orden consultada no es la orden solicitada.")
        elif can_replay_creation(attempt, paypal):
            if blocking_review(attempt):
                return
            authorize_creation(attempt, paypal, replay=True)
            order = paypal.create_order(attempt)
            if not order.get("purchase_units"):
                order = paypal.order(attempt, order.get("id"))
        else:
            raise ProviderResponseError("original_id_required")
        unit = paypal.validate_order(attempt, order)
        bind_order(attempt, order["id"])
        state, _ = settle_paypal(attempt, paypal, order, unit)
        pending = "pending"
        if attempt.buyer_disposition == DISPOSITION.CANCELLED:
            if state == OPEN and can_close_cancelled(attempt, paypal.has_captures(unit)):
                state = record_result(attempt, PaymentAttempt.Status.CLOSED, None, reason="cancelled", local_cancel=True)
            pending = "cancel_review"
        elif not attempt.buyer_disposition and order["status"] == "APPROVED" and not capture_can_send(attempt):
            pending = CAPTURE_REVIEW
        store_observation(attempt, state, paypal_resume_url(attempt, paypal, order, unit) if state == OPEN else None,
                          pending=pending)


def recover_attempt(attempt, original_id=""):
    if attempt.provider != ACTIVE_PROVIDER:
        return return_outcome(attempt)
    with reconciliation_lock(attempt) as acquired:
        attempt.refresh_from_db()
        if not acquired:
            return "busy"
        if not attempt.operational_environment:
            return ENVIRONMENT_REVIEW
        if attempt.status == PaymentAttempt.Status.PAID and not attempt.financial_review:
            return return_outcome(attempt)
        if attempt.status == PaymentAttempt.Status.CLOSED and not attempt.provider_order:
            return return_outcome(attempt)
        if original_id and attempt.provider_order and original_id != attempt.provider_order:
            return "invalid"
        if attempt.return_outcome == CHECKOUT_RESERVED and not original_id:
            if (timezone.now() - attempt.created_at).total_seconds() <= RETURN_SECONDS:
                return "busy"
            close_uncreated(attempt, "not_created")
            return return_outcome(attempt)
        now = timezone.now()
        if attempt.recovery_checked_at and now - attempt.recovery_checked_at < ACTION_COOLDOWN:
            return "cooldown"
        attempt.recovery_checked_at = now
        attempt.save(update_fields=["recovery_checked_at"])
        try:
            recover_paypal(attempt, original_id)
        except InvalidPayment:
            return buyer_outcome(attempt, review=True) if blocking_review(attempt) else "invalid"
        except ProviderUnavailable as error:
            outcome = provider_error_outcome(error)
            if outcome == "original_id_required":
                # Aportar la referencia solicitada permite continuar la misma conciliación.
                PaymentAttempt.objects.filter(pk=attempt.pk).update(recovery_checked_at=None)
            return outcome
        except Exception as error:
            logger.error("Error interno al recuperar un intento de pago (%s).", type(error).__name__)
            return "internal_error"
        return buyer_outcome(attempt, review=attempt.status == OPEN and blocking_review(attempt))
