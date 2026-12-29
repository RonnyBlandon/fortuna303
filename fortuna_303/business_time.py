from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


LOCAL_ZONE = timezone(timedelta(hours=-6))


def sandbox_time(value):
    if value:
        try:
            moment = datetime.fromisoformat(value)
            if moment.utcoffset() is not None:
                return moment
        except ValueError:
            pass
        raise ImproperlyConfigured("FORTUNA_SANDBOX_NOW requiere fecha y hora ISO 8601 con zona.")
    return None


def business_now():
    if settings.MANUAL_SANDBOX and settings.SANDBOX_NOW is not None:
        return settings.SANDBOX_NOW.astimezone(LOCAL_ZONE)
    return datetime.now(LOCAL_ZONE)


def business_date():
    return business_now().date()
