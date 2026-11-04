
from dateutil.relativedelta import relativedelta


def expiration_vps(date):
    return date + relativedelta(months=1)
