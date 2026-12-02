"""One-command self-signed HTTPS: cert generation, SAN coverage, reuse and serve wiring."""
import datetime
import os
import stat

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec

from services.hud import tls_helper


def _san(cert_path):
    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return cert, set(san.get_values_for_type(x509.DNSName)), {str(i) for i in san.get_values_for_type(x509.IPAddress)}


def test_generates_ecdsa_cert_with_full_san_and_0600_key(tmp_path, monkeypatch):
    monkeypatch.delenv('ATLAS_TLS_EXTRA_HOSTS', raising=False)
    cert_path, key_path = tls_helper.ensure_self_signed_cert(tmp_path, extra_hosts=['atlas.example.com', '192.168.77.5'])
    assert cert_path.name == 'atlas-cert.pem' and key_path.name == 'atlas-key.pem'
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    cert, dns, ips = _san(cert_path)
    assert 'localhost' in dns and 'atlas.example.com' in dns
    assert {'127.0.0.1', '::1', '192.168.77.5'} <= ips
    assert set(tls_helper.lan_ips()) <= ips  # every detected LAN IP is covered
    assert isinstance(cert.public_key(), ec.EllipticCurvePublicKey)
    days = (cert.not_valid_after_utc - cert.not_valid_before_utc).days
    assert 3650 <= days <= 3652  # 10 years
    assert cert.not_valid_after_utc > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3600)


def test_reuses_covering_cert_and_regenerates_for_new_host(tmp_path, monkeypatch):
    monkeypatch.delenv('ATLAS_TLS_EXTRA_HOSTS', raising=False)
    cert_path, _ = tls_helper.ensure_self_signed_cert(tmp_path, extra_hosts=['a.example.com'])
    first = cert_path.read_bytes()
    again, _ = tls_helper.ensure_self_signed_cert(tmp_path, extra_hosts=['a.example.com'])
    assert again.read_bytes() == first  # reused, not rotated
    rotated, _ = tls_helper.ensure_self_signed_cert(tmp_path, extra_hosts=['b.example.com'])
    assert rotated.read_bytes() != first
    _, dns, _ = _san(rotated)
    assert 'b.example.com' in dns


def test_env_extra_hosts_are_included(tmp_path, monkeypatch):
    monkeypatch.setenv('ATLAS_TLS_EXTRA_HOSTS', '10.1.2.3, lan.example.com ,')
    cert_path, _ = tls_helper.ensure_self_signed_cert(tmp_path)
    _, dns, ips = _san(cert_path)
    assert 'lan.example.com' in dns and '10.1.2.3' in ips


def test_covers_rejects_missing_host_and_expiring_cert(tmp_path, monkeypatch):
    monkeypatch.delenv('ATLAS_TLS_EXTRA_HOSTS', raising=False)
    cert_path, _ = tls_helper.ensure_self_signed_cert(tmp_path)
    assert tls_helper._covers(cert_path, ['localhost', '127.0.0.1'])
    assert not tls_helper._covers(cert_path, ['missing.example.com'])
    monkeypatch.setattr(tls_helper, '_REUSE_MARGIN', datetime.timedelta(days=99999))
    assert not tls_helper._covers(cert_path, ['localhost'])  # too close to expiry -> rotate


def test_serve_workbench_tls_options(tmp_path, monkeypatch):
    from deploy.compose import serve_workbench as sw

    for key in ('ATLAS_TLS_CERT', 'ATLAS_TLS_KEY', 'ATLAS_TLS_SELF_SIGNED'):
        monkeypatch.delenv(key, raising=False)
    assert sw._tls_run_options() == {}
    monkeypatch.setenv('ATLAS_TLS_CERT', '/tmp/my-cert.pem')
    monkeypatch.setenv('ATLAS_TLS_KEY', '/tmp/my-key.pem')
    assert sw._tls_run_options() == {'ssl_certfile': '/tmp/my-cert.pem', 'ssl_keyfile': '/tmp/my-key.pem'}
    monkeypatch.setenv('ATLAS_TLS_SELF_SIGNED', '1')
    assert sw._tls_run_options()['ssl_certfile'] == '/tmp/my-cert.pem'  # explicit cert wins
    monkeypatch.delenv('ATLAS_TLS_CERT')
    monkeypatch.delenv('ATLAS_TLS_KEY')
    monkeypatch.setattr(sw, 'REPO', tmp_path)
    options = sw._tls_run_options()
    assert options['ssl_certfile'] == str(tmp_path / 'data' / 'tls' / 'atlas-cert.pem')
    assert os.path.isfile(options['ssl_certfile']) and os.path.isfile(options['ssl_keyfile'])
