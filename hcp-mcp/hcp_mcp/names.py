"""Validation of names that end up in hostnames or URL paths. A namespace or tenant name goes
into the request's host name, so an unchecked value could send the HCP login token elsewhere."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,62}")
_ANNOTATION = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}")


def name(value: str, what: str = "name") -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"invalid {what} {value!r}: letters, digits and hyphens only (max 63)")
    return value


def annotation(value: str) -> str:
    if not isinstance(value, str) or not _ANNOTATION.fullmatch(value):
        raise ValueError(f"invalid annotation name {value!r}")
    return value


def check_host(url: str, domain: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if host != domain.lower() and not host.endswith("." + domain.lower()):
        raise ValueError("refusing to send credentials outside the cluster domain")
    return url
