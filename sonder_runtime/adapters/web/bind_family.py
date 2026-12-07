"""Socket family and bind host for an HTTP listener address."""
from __future__ import annotations

import ipaddress
import socket


def bind_host(host: str) -> str:
    """``host`` without the brackets of a URL-style IPv6 literal (``[::1]``)."""
    text = str(host)
    if text.startswith("[") and text.endswith("]"):
        return text[1:-1]
    return text


def bind_family(host: str) -> int:
    """``AF_INET6`` for an IPv6 literal, else ``AF_INET``.

    A hostname such as ``localhost`` stays on IPv4, the previous behaviour.
    """
    try:
        version = ipaddress.ip_address(bind_host(host).split("%", 1)[0]).version
    except ValueError:
        return socket.AF_INET
    return socket.AF_INET6 if version == 6 else socket.AF_INET
