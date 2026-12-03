"""The lead from the website form, and the checks it must pass.

Validation runs before any model call, so bad input costs nothing. It is also
the first guardrail: the form is untrusted input from the internet.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlparse

# Max characters per field. Caps keep a hostile or broken form from sending
# huge text, which would cost tokens and bloat the database.
MAX_LENGTHS: dict[str, int] = {
    "name": 200,
    "email": 254,  # the longest valid email address (RFC 5321)
    "company": 200,
    "website": 2048,
    "message": 5000,
}

# A deliberately simple email check: something@something.tld, no spaces.
# Fully validating email addresses by regex is famously impossible; this
# catches typos and junk, which is all we need before a human reads the lead.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class LeadValidationError(ValueError):
    """Raised when the form data is missing a field or has a bad value."""


@dataclass(frozen=True)  # frozen: a validated lead can't be changed afterwards
class Lead:
    name: str
    email: str
    company: str
    website: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def validate_lead(data: Any) -> Lead:
    """Check raw form data and return a Lead. Raises LeadValidationError.

    Keys other than the five form fields are ignored, so nothing extra is
    stored (SPEC: store only what the form provided).
    """
    if not isinstance(data, dict):
        raise LeadValidationError("Lead must be a JSON object.")

    fields: dict[str, str] = {}
    for field_name, max_len in MAX_LENGTHS.items():
        fields[field_name] = _clean_field(data, field_name, max_len)

    if not EMAIL_RE.match(fields["email"]):
        raise LeadValidationError(f"Invalid email: {fields['email']!r}")
    _check_url(fields["website"])
    return Lead(**fields)


def _clean_field(data: dict[str, Any], field_name: str, max_len: int) -> str:
    """Return one required field as a stripped, non-empty, capped string."""
    value = data.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise LeadValidationError(f"Missing or empty field: {field_name}")
    value = value.strip()
    if len(value) > max_len:
        raise LeadValidationError(f"Field {field_name} is longer than {max_len} characters.")
    return value


def _check_url(url: str) -> None:
    """The website must be an http(s) URL with a host name."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise LeadValidationError(f"Invalid website URL (needs http(s) and a host): {url!r}")
