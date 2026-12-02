"""One-command self-signed HTTPS so LAN / bare-IP browsers get a secure context for the mic.

Reuses the already-required `cryptography` dependency. Generates a 10-year ECDSA P-256
X.509 certificate whose SAN covers localhost, loopback IPs, the host's LAN IPs and any
`ATLAS_TLS_EXTRA_HOSTS` entries; an existing certificate that still covers every current
host is reused as-is. The private key is always written 0600.
"""
from __future__ import annotations

import datetime
import ipaddress
import os
import socket
from pathlib import Path

CERT_NAME = "atlas-cert.pem"
KEY_NAME = "atlas-key.pem"
_VALIDITY_DAYS = 3650  # 10 years
_REUSE_MARGIN = datetime.timedelta(days=30)


def lan_ips() -> list[str]:
    """Best-effort local LAN IPv4 discovery without sending any packet."""
    found: set[str] = set()
    try:
        # UDP "connect" only selects a route; no traffic leaves the host.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.settimeout(0.5)
            probe.connect(("8.8.8.8", 80))
            found.add(probe.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in found if not ip.startswith("127."))


def _extra_hosts(extra_hosts: list[str] | None) -> list[str]:
    raw = list(extra_hosts or [])
    raw += [h.strip() for h in os.environ.get("ATLAS_TLS_EXTRA_HOSTS", "").split(",") if h.strip()]
    out: list[str] = []
    for host in raw:
        if host and host not in out:
            out.append(host)
    return out


def san_hosts(extra_hosts: list[str] | None = None) -> list[str]:
    hosts = ["localhost", "127.0.0.1", "::1"]
    for ip in lan_ips():
        if ip not in hosts:
            hosts.append(ip)
    for host in _extra_hosts(extra_hosts):
        if host not in hosts:
            hosts.append(host)
    return hosts


def _general_name(host: str):
    from cryptography import x509

    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


def _covers(cert_path: Path, hosts: list[str]) -> bool:
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID

    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    except (OSError, ValueError):
        return False
    now = datetime.datetime.now(datetime.timezone.utc)
    if cert.not_valid_after_utc - now < _REUSE_MARGIN:
        return False
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False
    # Older certs without serverAuth EKU are rejected by strict TLS stacks: regenerate them.
    try:
        eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        return False
    if ExtendedKeyUsageOID.SERVER_AUTH not in eku:
        return False
    names = set(san.get_values_for_type(x509.DNSName))
    ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    for host in hosts:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if host not in names:
                return False
        else:
            if host not in ips:
                return False
    return True


def ensure_self_signed_cert(cert_dir: str | Path, extra_hosts: list[str] | None = None) -> tuple[Path, Path]:
    """Generate (or reuse) `atlas-cert.pem` + 0600 `atlas-key.pem` covering all current hosts."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    cert_dir = Path(cert_dir)
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_path, key_path = cert_dir / CERT_NAME, cert_dir / KEY_NAME
    hosts = san_hosts(extra_hosts)
    if cert_path.is_file() and key_path.is_file() and _covers(cert_path, hosts):
        key_path.chmod(0o600)
        return cert_path, key_path

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Atlas Local HTTPS")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=_VALIDITY_DAYS))
        .add_extension(x509.SubjectAlternativeName([_general_name(h) for h in hosts]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_encipherment=True, content_commitment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    key_path.chmod(0o600)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path
