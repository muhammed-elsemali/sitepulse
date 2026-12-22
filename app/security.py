"""Security helpers: the admin token check and the "safe target" (SSRF) check.

A monitor visits any URL it is given, from inside our network. Without a check,
anyone who can add a site could make it visit internal services (the database
of another container, a cloud metadata service at 169.254.169.254, the admin
page of a router). So a new site must resolve only to public addresses.
"""

import ipaddress
import secrets
import socket
from urllib.parse import urlsplit

ALLOWED_SCHEMES = ("http", "https")
ALLOWED_PORTS = (None, 80, 443)


class UnsafeTarget(ValueError):
    """The URL may not be monitored. The message is safe to show to the client."""


def token_matches(given: str | None, expected: str) -> bool:
    """Constant-time comparison, so the answer time does not leak the token."""
    if not given or not expected:
        return False
    return secrets.compare_digest(given.encode(), expected.encode())


def resolve_addresses(host: str, port: int) -> list[str]:
    """Every IPv4 and IPv6 address the host name resolves to.
    Tests replace this function, so they never use the real network."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


def blocked_reason(address: str) -> str | None:
    """Why an address may not be monitored, or None if it is a public address."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])   # drop an IPv6 zone like %eth0
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped                                 # ::ffff:127.0.0.1 is 127.0.0.1
    checks = (
        ("loopback", ip.is_loopback),
        ("unspecified", ip.is_unspecified),
        ("link-local", ip.is_link_local),
        ("multicast", ip.is_multicast),
        ("reserved", ip.is_reserved),
        ("private", ip.is_private),
        ("not public", not ip.is_global),                   # e.g. 100.64.0.0/10
    )
    for name, matches in checks:
        if matches:
            return name
    return None


def check_url_form(url: str) -> None:
    """Only http and https URLs with a host name."""
    parts = urlsplit(url)
    if parts.scheme not in ALLOWED_SCHEMES or not parts.hostname:
        raise UnsafeTarget("Only http and https URLs with a host name can be monitored")


def check_target(url: str, allow_private: bool = False) -> None:
    """Raise UnsafeTarget unless the URL may be monitored.

    Always: http or https, and a host name.
    Unless allow_private: no port other than 80 or 443, and every address the
    host resolves to must be public (not localhost, private, link-local,
    reserved or multicast; IPv4 and IPv6)."""
    check_url_form(url)
    if allow_private:
        return
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        raise UnsafeTarget("The URL has an invalid port") from None
    if port not in ALLOWED_PORTS:
        raise UnsafeTarget("Only the standard ports 80 and 443 are allowed")
    host = parts.hostname
    try:
        addresses = resolve_addresses(host, port or (443 if parts.scheme == "https" else 80))
    except (OSError, UnicodeError):
        raise UnsafeTarget(f"Cannot resolve the host name {host}") from None
    if not addresses:
        raise UnsafeTarget(f"Cannot resolve the host name {host}")
    for address in addresses:
        reason = blocked_reason(address)
        if reason:
            raise UnsafeTarget(f"The host {host} points to a {reason} address ({address})")


def check_redirect(url: str) -> None:
    """Used by the checker for every redirect it follows, so a public site cannot
    send it to an internal address. A host that cannot be resolved is let
    through: the request then fails in the normal way."""
    check_url_form(url)
    parts = urlsplit(url)
    try:
        addresses = resolve_addresses(parts.hostname, parts.port or 443)
    except (OSError, UnicodeError, ValueError):
        return
    for address in addresses:
        reason = blocked_reason(address)
        if reason:
            raise UnsafeTarget(f"Redirect to a {reason} address ({address})")
