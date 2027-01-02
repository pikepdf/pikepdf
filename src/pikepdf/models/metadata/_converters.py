# SPDX-FileCopyrightText: 2022 James R. Barlow
# SPDX-License-Identifier: MPL-2.0

"""Converters for XMP <-> DocumentInfo value transformation."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any, NamedTuple

from pikepdf.models.metadata._constants import XMP_NS_DC, XMP_NS_PDF, XMP_NS_XMP
from pikepdf.objects import String


def encode_pdf_date(d: datetime) -> str:
    """Encode Python datetime object as PDF date string.

    From Adobe pdfmark manual:
    (D:YYYYMMDDHHmmSSOHH'mm')
    D: is an optional prefix. YYYY is the year. All fields after the year are
    optional. MM is the month (01-12), DD is the day (01-31), HH is the
    hour (00-23), mm are the minutes (00-59), and SS are the seconds
    (00-59). The remainder of the string defines the relation of local
    time to GMT. O is either + for a positive difference (local time is
    later than GMT) or - (minus) for a negative difference. HH' is the
    absolute value of the offset from GMT in hours, and mm' is the
    absolute value of the offset in minutes. If no GMT information is
    specified, the relation between the specified time and GMT is
    considered unknown. Regardless of whether or not GMT
    information is specified, the remainder of the string should specify
    the local time.

    'D:' is required in PDF/A, so we always add it.
    """
    # The formatting of %Y is not consistent as described in
    # https://bugs.python.org/issue13305 and underspecification in libc.
    # So explicitly format the year with leading zeros
    s = f"D:{d.year:04d}"
    s += d.strftime(r'%m%d%H%M%S')
    tz = d.strftime('%z')
    if tz:
        sign, tz_hours, tz_mins = tz[0], tz[1:3], tz[3:5]
        s += f"{sign}{tz_hours}'{tz_mins}"
    return s


# PDF 2.0, 7.9.4: every field after the year is optional. The Z00'00' forms
# and an offset without apostrophes are not in the spec but are found in the
# wild.
_re_pdf_date = re.compile(
    r"""
    (?:D:)?
    (?P<year>\d{4})
    (?:(?P<month>\d{2})
      (?:(?P<day>\d{2})
        (?:(?P<hour>\d{2})
          (?:(?P<minute>\d{2})
            (?:(?P<second>\d{2}))?
          )?
        )?
      )?
    )?
    (?:
      (?P<utc>Z(?:00'?(?:00'?)?)?)
      | (?P<sign>[+-])(?P<tzh>\d{2})'?(?:(?P<tzm>\d{2})'?)?
    )?
    """,
    re.VERBOSE | re.ASCII,
)


def _strip_pdf_date(s: str) -> str:
    """Remove the padding around a PDF date.

    Some producers write the terminating null byte of a C string, or pad the
    string with the white-space characters of ISO 32000-2, Table 1.
    """
    return s.strip('\0\t\n\f\r ')


def decode_pdf_date(s: str) -> datetime:
    """Decode a pdfmark date to a Python datetime object.

    A pdfmark date is a string in a particular format, as described in
    :func:`encode_pdf_date`. Omitted fields take their lowest value, so
    ``D:2020`` is the start of 2020.
    """
    if isinstance(s, String):
        s = str(s)
    m = _re_pdf_date.fullmatch(_strip_pdf_date(s))
    if m is None:
        raise ValueError(f"Date string does not match any known format: {s}")
    tz: timezone | None = None
    if m['utc'] is not None:
        tz = UTC
    elif m['sign'] is not None:
        offset = timedelta(hours=int(m['tzh']), minutes=int(m['tzm'] or 0))
        tz = timezone(-offset if m['sign'] == '-' else offset)
    return datetime(
        int(m['year']),
        int(m['month'] or 1),
        int(m['day'] or 1),
        int(m['hour'] or 0),
        int(m['minute'] or 0),
        int(m['second'] or 0),
        tzinfo=tz,
    )


# XMP Specification Part 1, 8.2.1.2: a subset of W3C Date and Time Formats.
# The time zone designator is Z or +hh:mm or -hh:mm; the colon is also
# accepted as absent, since that form is found in the wild. Fractions of a
# second may have any number of digits.
_re_xmp_date = re.compile(
    r"""
    (?P<year>\d{4})
    (?:-(?P<month>\d{2})
      (?:-(?P<day>\d{2})
        (?:T(?P<hour>\d{2}):(?P<minute>\d{2})
          (?::(?P<second>\d{2})(?:\.(?P<fraction>\d+))?)?
          (?P<tz>Z|[+-]\d{2}:?\d{2})?
        )?
      )?
    )?
    $""",
    re.VERBOSE | re.ASCII,
)


def parse_xmp_date(s: str) -> datetime:
    """Parse an XMP date, which is a subset of ISO 8601, to a datetime.

    XMP allows any number of digits in the fraction of a second and, as
    written in the wild, a time zone offset with or without a colon.
    :meth:`datetime.fromisoformat` accepts both, but also accepts ISO 8601
    forms that XMP does not, such as week dates, so the string is checked
    against the XMP grammar first. A missing time zone gives a naive
    datetime, since XMP says the time zone is then unknown. A year or
    year-month alone is not a datetime; callers handle those forms before
    calling this.
    """
    s = s.strip()
    m = _re_xmp_date.match(s)
    if m is None or m['day'] is None:
        raise ValueError(f"Date string is not a valid XMP date: {s!r}")
    return datetime.fromisoformat(s)


def encode_xmp_date(d: datetime | date) -> str:
    """Encode a datetime or date as an XMP date string.

    A time zone offset that is not a whole number of minutes is rounded to
    the nearest minute, since XMP allows only ``+hh:mm`` and ``-hh:mm``.
    """
    if not isinstance(d, datetime):
        return d.isoformat()
    offset = d.utcoffset()
    if offset is not None and offset.total_seconds() % 60:
        minutes = round(offset.total_seconds() / 60)
        d = d.replace(tzinfo=timezone(timedelta(minutes=minutes)))
    return d.isoformat()


class Converter(ABC):
    """XMP <-> DocumentInfo converter."""

    @staticmethod
    @abstractmethod
    def xmp_from_docinfo(docinfo_val: str | None) -> Any:
        """Derive XMP metadata from a DocumentInfo string."""

    @staticmethod
    @abstractmethod
    def docinfo_from_xmp(xmp_val: Any) -> str | None:
        """Derive a DocumentInfo value from equivalent XMP metadata."""


class AuthorConverter(Converter):
    """Convert XMP document authors to DocumentInfo."""

    @staticmethod
    def xmp_from_docinfo(docinfo_val: str | None) -> Any:
        """Derive XMP authors info from DocumentInfo."""
        return [docinfo_val]

    @staticmethod
    def docinfo_from_xmp(xmp_val: str | Iterable[str | None] | None) -> str | None:
        """Derive DocumentInfo authors from XMP.

        XMP supports multiple author values, while DocumentInfo has a string,
        so we return the values separated by semi-colons.
        """
        if isinstance(xmp_val, str):
            return xmp_val
        if xmp_val is None or xmp_val == [None]:
            return None
        return '; '.join(author for author in xmp_val if author is not None)


def _validate_reduced_date(
    year: int, month: int | None = None, day: int | None = None
) -> None:
    """Raise ValueError if a reduced-precision date is not a real date.

    A year alone, a year-month, and a date are all checked the way the
    full-precision paths check them, so ``2023-13`` and ``D:20230230`` are
    rejected instead of being copied into the other representation.
    """
    try:
        date(year, 1 if month is None else month, 1 if day is None else day)
    except ValueError as e:
        raise ValueError(f"Date is not a valid calendar date: {e}") from e


class DateConverter(Converter):
    """Convert XMP dates to DocumentInfo."""

    @staticmethod
    def xmp_from_docinfo(docinfo_val: str | String) -> str:  # type: ignore[override]  # a date cannot be derived from None
        """Derive XMP date from DocumentInfo."""
        if isinstance(docinfo_val, String):
            docinfo_val = str(docinfo_val)
        if docinfo_val == '':
            return ''
        val = _strip_pdf_date(docinfo_val).removeprefix('D:')
        if len(val) in (4, 6, 8) and val.isdigit():
            # Reduced precision: keep year, year-month, or date only as is
            _validate_reduced_date(
                int(val[:4]),
                int(val[4:6]) if len(val) >= 6 else None,
                int(val[6:8]) if len(val) == 8 else None,
            )
            return '-'.join(filter(None, (val[:4], val[4:6], val[6:8])))
        return decode_pdf_date(docinfo_val).isoformat()

    @staticmethod
    def docinfo_from_xmp(xmp_val: str) -> str:
        """Derive DocumentInfo from XMP."""
        xmp_val = xmp_val.strip()
        if len(xmp_val) in (4, 7) and 'T' not in xmp_val:
            # Reduced precision: year or year-month only
            year, _, month = xmp_val.partition('-')
            if not year.isdigit() or (month and not month.isdigit()):
                raise ValueError(f"Date string is not a valid XMP date: {xmp_val!r}")
            _validate_reduced_date(int(year), int(month) if month else None)
            return f'D:{xmp_val.replace("-", "")}'
        if len(xmp_val) == 10 and 'T' not in xmp_val:
            d = parse_xmp_date(xmp_val)  # Validates the date
            return f'D:{d.year:04d}{d.month:02d}{d.day:02d}'
        return encode_pdf_date(parse_xmp_date(xmp_val))


class DocinfoMapping(NamedTuple):
    """Map DocumentInfo keys to their XMP equivalents, along with converter.

    ``name`` is stored as the raw PDF name string (e.g. ``"/Author"``) rather
    than as a ``pikepdf.Name`` instance. This keeps the module-level
    DOCINFO_MAPPING free of persistent ``pikepdf.Object`` references, which
    nanobind reports as shutdown leaks. Consumers can pass the string directly
    to a ``pikepdf.Dictionary`` (which accepts str keys) or wrap it in
    ``pikepdf.Name()`` if a Name instance is specifically required.
    """

    ns: str
    key: str
    name: str
    converter: type[Converter] | None


DOCINFO_MAPPING: list[DocinfoMapping] = [
    DocinfoMapping(XMP_NS_DC, 'creator', '/Author', AuthorConverter),
    DocinfoMapping(XMP_NS_DC, 'description', '/Subject', None),
    DocinfoMapping(XMP_NS_DC, 'title', '/Title', None),
    DocinfoMapping(XMP_NS_PDF, 'Keywords', '/Keywords', None),
    DocinfoMapping(XMP_NS_PDF, 'Producer', '/Producer', None),
    DocinfoMapping(XMP_NS_XMP, 'CreateDate', '/CreationDate', DateConverter),
    DocinfoMapping(XMP_NS_XMP, 'CreatorTool', '/Creator', None),
    DocinfoMapping(XMP_NS_XMP, 'ModifyDate', '/ModDate', DateConverter),
]
