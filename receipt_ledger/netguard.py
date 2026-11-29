"""Outbound connections a customer can aim (today: their IMAP server) must not reach the hosted service's own
private network — the cloud metadata endpoint, the database, other services in the VPC. A name is resolved once,
every address it gives is checked, and the connection then goes to the checked address itself, so a DNS answer
that changes between the check and the connect (DNS rebinding) can't slip past."""
from __future__ import annotations

import imaplib
import ipaddress
import socket


class Blocked(ValueError):
    pass


def check(host: str, port: int) -> list[tuple]:
    """[(family, sockaddr)] for host:port, or Blocked if any address is not on the public internet."""
    host = (host or "").strip()
    if not host:
        raise Blocked("No server name")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as e:
        raise Blocked(f"Couldn't find a server called {host}") from e
    out = []
    for family, _, _, _, sa in infos:
        ip = ipaddress.ip_address(sa[0].split("%")[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise Blocked(f"{host} points to a private or reserved address ({ip}); the hosted service only connects "
                          "to servers on the public internet")
        out.append((family, sa))
    if not out:
        raise Blocked(f"Couldn't find a server called {host}")
    return out


class PinnedIMAP4_SSL(imaplib.IMAP4_SSL):
    """IMAP over TLS to an address that was already checked; the certificate is still verified for the name."""

    def __init__(self, host, port, address, **kw):
        self._address = address
        super().__init__(host, port, **kw)

    def _create_socket(self, timeout):
        family, sa = self._address
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if timeout is not None:
                sock.settimeout(timeout)
            sock.connect(sa)
        except OSError:
            sock.close()
            raise
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


def imap(host: str, port: int, timeout: float, hosted: bool):
    if not hosted:
        return imaplib.IMAP4_SSL(host, port, timeout=timeout)
    return PinnedIMAP4_SSL(host, port, check(host, port)[0], timeout=timeout)
