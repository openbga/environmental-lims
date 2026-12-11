"""Calendar months in the laboratory time zone.

Laboratory performance is reported by calendar month, in calendar time (docs/product.md, "Next:
role dashboards"). A month is named `YYYY-MM`: that string is the one grammar the performance page,
the lists it opens and their filters share, so a record counted in a month is the record the list
for that month shows. Month edges are midnight in the laboratory time zone (`TIME_ZONE`), not UTC.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from django import forms
from django.utils import timezone

KEY = re.compile(r"(\d{4})-(0[1-9]|1[0-2])", re.ASCII)
FIRST_YEAR, LAST_YEAR = 2000, 2999  # a month outside these never reaches a query or a date
MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


@dataclass(frozen=True, order=True)
class Month:
    year: int
    number: int

    @classmethod
    def parse(cls, text):
        """The month named `YYYY-MM` (ASCII digits only), or ValueError."""
        found = KEY.fullmatch(text or "")
        if not found:
            raise ValueError("Use the form YYYY-MM, for example 2026-11.")
        month = cls(int(found.group(1)), int(found.group(2)))
        if not FIRST_YEAR <= month.year <= LAST_YEAR:
            raise ValueError(f"Choose a month from {FIRST_YEAR}-01 to {LAST_YEAR}-12.")
        return month

    @classmethod
    def of(cls, moment):
        """The laboratory-time month an aware moment (or a date) falls in."""
        if isinstance(moment, datetime):
            moment = timezone.localtime(moment, timezone.get_default_timezone())
        return cls(moment.year, moment.month)

    @classmethod
    def current(cls, now=None):
        return cls.of(now or timezone.now())

    @property
    def key(self):
        return f"{self.year:04d}-{self.number:02d}"

    @property
    def label(self):
        return f"{MONTH_NAMES[self.number - 1]} {self.year}"

    def shifted(self, months):
        index = self.year * 12 + (self.number - 1) + months
        return Month(index // 12, index % 12 + 1)

    @property
    def previous(self):
        return self.shifted(-1)

    @property
    def start(self):
        """Midnight at the start of the month, laboratory time zone."""
        return timezone.make_aware(
            datetime(self.year, self.number, 1), timezone.get_default_timezone()
        )

    @property
    def end(self):
        """Midnight at the start of the next month: the month is `start <= moment < end`."""
        return self.shifted(1).start

    @property
    def first_day(self):
        return date(self.year, self.number, 1)

    def trailing(self, count):
        """This month and the `count - 1` before it, oldest first."""
        return [self.shifted(-offset) for offset in range(count - 1, -1, -1)]

    def contains(self, moment):
        return self.start <= moment < self.end

    def __str__(self):
        return self.key


def last_complete(now=None):
    """The last month that has ended: the performance page's default."""
    return Month.current(now).previous


class MonthField(forms.CharField):
    """A `YYYY-MM` filter. The text is kept as typed; a malformed or future month is a validation
    error, so a list shows its invalid-filter state rather than an unfiltered list."""

    def __init__(self, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault("help_text", "Calendar month in laboratory time, as YYYY-MM.")
        super().__init__(**kwargs)

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return ""
        try:
            month = Month.parse(value.strip())
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc
        if month > Month.current():
            raise forms.ValidationError("That month has not started yet.")
        return month.key


# Rolling periods counted back from now, as (days back to the start, days back to the end):
# the Clients and projects page reads on-time delivery over the last 30 days and the 30 before.
ROLLING = {"last30": (30, 0), "prior30": (60, 30)}


def window_of(key, now=None):
    """The (start, end) of a delivery period named by a month key (`YYYY-MM`) or a rolling period
    (`last30`, `prior30`): a moment is in it when `start <= moment < end`."""
    if key in ROLLING:
        now = now or timezone.now()
        back, forward = ROLLING[key]
        return now - timedelta(days=back), now - timedelta(days=forward)
    month = Month.parse(key)
    return month.start, month.end


class PeriodField(MonthField):
    """A `YYYY-MM` filter that also takes the rolling periods `last30` and `prior30`."""

    def clean(self, value):
        text = (value or "").strip()
        if text in ROLLING:
            return text
        return super().clean(value)
