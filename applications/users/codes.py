from datetime import timedelta
from secrets import choice
from string import ascii_uppercase, digits
from uuid import uuid4

from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from .models import VerificationCode


CODE_TTL = timedelta(minutes=10)
RESEND_DELAY = timedelta(minutes=1)
MAX_FAILURES = 5
ACTIVATE = VerificationCode.Purpose.ACTIVATION
RESET = VerificationCode.Purpose.RESET


def code_digest(user, purpose, request_id, code):
    value = f"{user.pk}:{user.email}:{user.password}:{purpose}:{request_id}:{code}"
    return salted_hmac("fortuna303.users.verification", value, algorithm="sha256").hexdigest()


def issue_code(user, purpose, current=None):
    """Issue a challenge while the caller holds the user row lock."""
    now = timezone.now()
    if current and current.issued_at > now - RESEND_DELAY:
        return None

    alphabet = ascii_uppercase + digits
    prefix = alphabet[:18] if purpose == ACTIVATE else alphabet[18:]
    while True:
        code = choice(prefix) + "".join(choice(alphabet) for _ in range(5))
        if current is None or not constant_time_compare(
            current.digest, code_digest(user, current.purpose, current.request_id, code)
        ):
            break

    request_id = uuid4()
    VerificationCode.objects.update_or_create(
        user=user, defaults={
            "purpose": purpose,
            "request_id": request_id,
            "digest": code_digest(user, purpose, request_id, code),
            "issued_at": now,
            "failures": 0,
        },
    )
    return code, str(request_id)


def verify_code(user, purpose, code, request_id=None):
    """Validate under the same user lock as consumption and the account change."""
    if user is None or user.is_active != (purpose == RESET):
        return None

    challenge = VerificationCode.objects.filter(user=user, purpose=purpose).first()
    if (
        challenge is None
        or (purpose == RESET and str(challenge.request_id) != request_id)
        or challenge.failures >= MAX_FAILURES
        or challenge.issued_at <= timezone.now() - CODE_TTL
    ):
        return None

    expected = code_digest(user, purpose, challenge.request_id, code)
    if not constant_time_compare(challenge.digest, expected):
        challenge.failures += 1
        challenge.save(update_fields=["failures"])
        return None

    return challenge
