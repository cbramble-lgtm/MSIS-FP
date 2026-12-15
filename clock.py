"""The app's fixed "today", so the synthetic data always lines up with the demo script."""
import os
from datetime import date, timedelta

DEFAULT_TODAY = "2026-12-14"
FREEZE_DAYS = 7          # dealers can change specs up to 7 days before build (site visit)
HORIZON_WORKDAYS = 31    # about 7 weeks of build days: this week plus a full month after the freeze
PLANT_HOLIDAYS = {"2026-12-24", "2026-12-25", "2026-12-31", "2027-01-01"}


def today():
    return date.fromisoformat(os.environ.get("PRODTOGO_TODAY", DEFAULT_TODAY))


def freeze_end():
    """First build date that is outside the freeze. Anything before it is locked."""
    return today() + timedelta(days=FREEZE_DAYS)


def is_frozen(build_date):
    if isinstance(build_date, str):
        build_date = date.fromisoformat(build_date)
    return build_date < freeze_end()


def build_days():
    """Working build days on the chart, starting today."""
    days, d = [], today()
    while len(days) < HORIZON_WORKDAYS:
        if d.weekday() < 5 and d.isoformat() not in PLANT_HOLIDAYS:
            days.append(d.isoformat())
        d += timedelta(days=1)
    return days


def nice(day):
    """2026-12-21 -> Mon Dec 21"""
    d = date.fromisoformat(day) if isinstance(day, str) else day
    return d.strftime("%a %b ") + str(d.day)
