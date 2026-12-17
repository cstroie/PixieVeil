"""Outbound URL policy.

RHYTHM and HTTP export send bearer tokens, RHYTHM passwords and study ZIPs:
they only go over HTTPS. Plain ``http://`` is accepted for a loopback host
only (a local test server or an on-host TLS-terminating proxy).
"""

import ipaddress
from urllib.parse import urlparse

_LOOPBACK_NAMES = {"localhost", "localhost.localdomain"}


def _is_loopback(host: str) -> bool:
    if host.lower() in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def insecure_url_reason(url: str | None) -> str | None:
    """Why *url* must not carry credentials or patient data, or None."""
    if not url:
        return None
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme == "https":
        return None
    if scheme == "http" and parsed.hostname and _is_loopback(parsed.hostname):
        return None
    if scheme == "http":
        return "must use https:// (plain http:// is only allowed for localhost)"
    return "must start with https://"
