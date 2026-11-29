"""A self-signed certificate for Wi-Fi access, so receipts sent from a phone are encrypted on the network.
The Mac itself keeps using plain http://127.0.0.1, which never leaves the machine."""
import datetime
import hashlib
import ipaddress
import os
import socket

from .config import paths


RENEW_DAYS = 30


def _current(cert, key, ips):
    """The saved certificate is reused while it has a month left and names every address asked for."""
    if not (cert.exists() and key.exists()):
        return False
    from cryptography import x509
    try:
        c = x509.load_pem_x509_certificate(cert.read_bytes())
        san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (ValueError, x509.ExtensionNotFound):
        return False
    have = {str(a) for a in san.get_values_for_type(x509.IPAddress)}
    want = set()
    for ip in ips:
        try:
            want.add(str(ipaddress.ip_address(ip)))
        except ValueError:
            pass
    left = c.not_valid_after_utc - datetime.datetime.now(datetime.timezone.utc)
    return left > datetime.timedelta(days=RENEW_DAYS) and want <= have


def files(ips=()):
    d = paths.root / "tls"
    cert, key = d / "cert.pem", d / "key.pem"
    if _current(cert, key, ips):
        return cert, key
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    host = socket.gethostname().split(".")[0] or "receipt-ledger"
    names = [x509.DNSName("localhost"), x509.DNSName(f"{host}.local"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    for ip in ips:
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(ip)))
        except ValueError:
            pass
    k = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Receipt Ledger on {host}")])
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(k.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
         .not_valid_after(now + datetime.timedelta(days=397))
         .add_extension(x509.SubjectAlternativeName(names), critical=False)
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .sign(k, hashes.SHA256()))
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    tmp = key.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # private from the first byte
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    os.replace(tmp, key)
    cert.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    return cert, key


def fingerprint() -> str:
    """SHA-256 of the certificate, shown in Settings so the phone's warning can be checked against it."""
    p = paths.root / "tls" / "cert.pem"
    if not p.exists():
        return ""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    der = x509.load_pem_x509_certificate(p.read_bytes()).public_bytes(serialization.Encoding.DER)
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))
