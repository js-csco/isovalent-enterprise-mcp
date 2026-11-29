"""Inspect a TLS server without trusting it, to explain certificate errors.

Used by check_flow_sources when a flow source rejects our TLS setup: it shows who
issued the server certificate (which CA we need), the DNS names it is valid for
(which server name to use) and whether the server demands a client certificate.
"""

from __future__ import annotations

import socket
import ssl
from typing import Any

from cryptography import x509
from cryptography.x509.oid import NameOID


def _cn(name: x509.Name) -> str:
    attrs = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return attrs[0].value if attrs else name.rfc4514_string()


def probe_tls(address: str, timeout: float = 5.0) -> dict[str, Any]:
    host, _, port = address.rpartition(":")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # inspection only: nothing is sent over this connection
    ctx.set_alpn_protocols(["h2"])
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                der = tls.getpeercert(binary_form=True)
                version = tls.version()
                # With TLS 1.3 a missing client certificate is only reported after the
                # handshake. A gRPC server that accepts us sends its HTTP/2 SETTINGS frame.
                tls.settimeout(2.0)
                try:
                    # Data -> accepted. Closed right away -> very likely wants a client cert.
                    client_cert_required = not tls.recv(1)
                except ssl.SSLError as exc:
                    client_cert_required = True if "CERTIFICATE_REQUIRED" in str(exc).upper() else None
                except (socket.timeout, TimeoutError):
                    client_cert_required = None  # unknown
    except ssl.SSLError as exc:
        if "CERTIFICATE_REQUIRED" in str(exc).upper():
            return {"tls": True, "client_cert_required": True, "error": str(exc)}
        return {"tls": False, "error": f"TLS handshake failed: {exc}"}
    except OSError as exc:
        return {"error": f"Cannot connect: {exc}"}

    cert = x509.load_der_x509_certificate(der)
    try:
        sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        dns_names = sans.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:
        dns_names = []
    return {
        "tls": True,
        "tls_version": version,
        "subject": _cn(cert.subject),
        "issuer": _cn(cert.issuer),
        "self_signed": cert.issuer == cert.subject,
        "dns_names": dns_names,
        "valid_until": cert.not_valid_after_utc.isoformat(),
        "client_cert_required": client_cert_required,
        "address_matches_cert": host in dns_names,
    }
