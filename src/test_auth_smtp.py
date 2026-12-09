#!/usr/bin/env python3
"""SMTP transport checks; all SMTP connections are mocked."""
import os
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
os.environ["FEEDBACK_DB"] = str(Path(tempfile.mkdtemp(prefix="fleet-smtp-")) / "state.db")
import auth


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.started_tls = False
        self.logged_in = None
        self.message = None
        type(self).instances.append(self)

    def starttls(self, context=None):
        self.started_tls = True
        self.context = context

    def login(self, user, password):
        self.logged_in = (user, password)

    def send_message(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeSMTPSSL(FakeSMTP):
    pass


original_smtp = auth.smtplib.SMTP
original_ssl = auth.smtplib.SMTP_SSL
try:
    auth.smtplib.SMTP = FakeSMTP
    auth.smtplib.SMTP_SSL = FakeSMTPSSL

    common = {
        "FLEET_SMTP_HOST": "smtp.mx.cloudflare.net",
        "FLEET_SMTP_PORT": "465",
        "FLEET_SMTP_FROM": "noreply@example.test",
        "FLEET_SMTP_USER": "api_token",
        "FLEET_SMTP_PASSWORD": "test-scoped-token",
    }
    os.environ.update(common)

    # Cloudflare Email Service: implicit TLS/SSL, never STARTTLS.
    os.environ["FLEET_SMTP_TLS_MODE"] = "implicit_tls"
    auth.send_magic_link("rider@example.test", "opaque-token", "https://example.test")
    ssl_conn = FakeSMTPSSL.instances[-1]
    assert (ssl_conn.host, ssl_conn.port, ssl_conn.timeout) == (
        "smtp.mx.cloudflare.net", 465, 10
    )
    assert ssl_conn.started_tls is False
    # The certificate must be verified (smtplib's own default does not).
    assert ssl_conn.context.verify_mode == auth.ssl.CERT_REQUIRED
    assert ssl_conn.context.check_hostname is True
    assert ssl_conn.logged_in == ("api_token", "test-scoped-token")
    assert ssl_conn.message["To"] == "rider@example.test"

    # Generic SMTP remains available through explicit STARTTLS mode.
    os.environ.update({
        "FLEET_SMTP_HOST": "smtp.example.test",
        "FLEET_SMTP_PORT": "587",
        "FLEET_SMTP_USER": "generic-user",
        "FLEET_SMTP_PASSWORD": "generic-password",
        "FLEET_SMTP_TLS_MODE": "starttls",
    })
    auth.send_magic_link("rider@example.test", "opaque-token", "https://example.test")
    starttls_conn = FakeSMTP.instances[-1]
    assert (starttls_conn.host, starttls_conn.port) == ("smtp.example.test", 587)
    assert starttls_conn.started_tls is True
    assert starttls_conn.context.verify_mode == auth.ssl.CERT_REQUIRED
    assert starttls_conn.logged_in == ("generic-user", "generic-password")

    # TLS mode is required and is not guessed from the port or hostname.
    os.environ.pop("FLEET_SMTP_TLS_MODE")
    try:
        auth.send_magic_link("rider@example.test", "opaque-token", "https://example.test")
        raise AssertionError("missing TLS mode was accepted")
    except RuntimeError as exc:
        assert "FLEET_SMTP_TLS_MODE" in str(exc)
finally:
    auth.smtplib.SMTP = original_smtp
    auth.smtplib.SMTP_SSL = original_ssl

print("SMTP transport checks passed")
