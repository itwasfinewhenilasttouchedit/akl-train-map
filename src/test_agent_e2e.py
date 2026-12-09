#!/usr/bin/env python3
"""End-to-end agent onboarding against the real server and a real SMTP socket.

Starts src/server.py under uvicorn (LIVE_FEED=off, so AT is never polled) and
a local SMTP server speaking implicit TLS with a throwaway certificate that
the server process is told to trust via SSL_CERT_FILE. The server's own
auth.send_email() delivers the code over that TLS connection (certificate
verified); the test reads it from the captured message, verifies, and uses
the key on the API and MCP.

This proves the code path and the transport protocol. It does NOT prove
delivery by the production mail provider; nothing here sends real email.

Optional: MCP_CLIENT_CMD (a shell command) is run with HOKI_MCP_URL and
HOKI_KEY in its environment, to exercise a real MCP client (see
src/check_mcp_client.py).
"""
import base64
import json
import os
import re
import shlex
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SRC = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="agent-e2e-"))
MAILS: list[dict] = []


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- SMTP (TLS)
def make_cert() -> tuple[Path, Path]:
    key, crt = TMP / "smtp.key", TMP / "smtp.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
    return key, crt


def smtp_session(conn: ssl.SSLSocket) -> None:
    f = conn.makefile("rwb")

    def send(line: str) -> None:
        f.write((line + "\r\n").encode())
        f.flush()

    mail = {"auth": None, "rcpt": [], "data": ""}
    send("220 localhost test-capture ESMTP")
    while True:
        raw = f.readline()
        if not raw:
            return
        line = raw.decode().rstrip("\r\n")
        cmd = line.split(" ", 1)[0].upper()
        if cmd in ("EHLO", "HELO"):
            send("250-localhost")
            send("250 AUTH PLAIN")
        elif cmd == "AUTH":
            parts = line.split()
            mail["auth"] = base64.b64decode(parts[2]).split(b"\0")[1].decode() if len(parts) > 2 else None
            send("235 ok")
        elif cmd == "MAIL":
            send("250 ok")
        elif cmd == "RCPT":
            mail["rcpt"].append(line.split(":", 1)[1].strip(" <>"))
            send("250 ok")
        elif cmd == "DATA":
            send("354 go")
            body = []
            while True:
                part = f.readline().decode()
                if part in (".\r\n", ".\n"):
                    break
                body.append(part)
            mail["data"] = "".join(body)
            MAILS.append(dict(mail))
            send("250 queued")
        elif cmd == "QUIT":
            send("221 bye")
            return
        else:
            send("250 ok")


def run_smtp(port: int, key: Path, crt: Path) -> None:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(str(crt), str(key))
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(5)

    def loop():
        while True:
            c, _ = srv.accept()
            try:
                with ctx.wrap_socket(c, server_side=True) as tc:
                    smtp_session(tc)
            except Exception as exc:  # noqa: BLE001
                print("smtp session error:", type(exc).__name__, exc)
    threading.Thread(target=loop, daemon=True).start()


# ---------------------------------------------------------------- HTTP
def call(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw and raw[:1] in b"{[" else raw.decode()), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw and raw[:1] in b"{[" else raw.decode()), dict(e.headers)


def main() -> int:
    key, crt = make_cert()
    smtp_port, http_port = free_port(), free_port()
    run_smtp(smtp_port, key, crt)
    base = f"http://127.0.0.1:{http_port}"
    env = {**os.environ,
           "LIVE_FEED": "off", "ARCHIVE_DB": "off", "AGENT_ACCESS": "on",
           "FEEDBACK_DB": str(TMP / "state.db"),
           "FLEET_SMTP_HOST": "localhost", "FLEET_SMTP_PORT": str(smtp_port),
           "FLEET_SMTP_TLS_MODE": "implicit_tls", "FLEET_SMTP_FROM": "noreply@hoki.test",
           "FLEET_SMTP_USER": "test-user", "FLEET_SMTP_PASSWORD": "test-only-password",
           "SSL_CERT_FILE": str(crt), "PYTHONUNBUFFERED": "1"}
    env.pop("AT_API_KEY", None)
    log = open(TMP / "server.log", "w+")
    proc = subprocess.Popen([sys.executable, "-W", "ignore", "-m", "uvicorn", "server:app",
                             "--host", "127.0.0.1", "--port", str(http_port)],
                            cwd=SRC, env=env, stdout=log, stderr=subprocess.STDOUT)
    ok = 0
    secrets_seen: list[str] = []
    try:
        for _ in range(120):
            try:
                if call("GET", base + "/api/health")[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            raise SystemExit("server did not start")

        st, body, _ = call("GET", base + "/llms.txt")
        assert st == 200 and "/api/agent/mcp" in body, "llms.txt"
        ok += 1
        st, body, _ = call("POST", base + "/api/agent/onboard",
                           {"agent_name": "E2E Bot", "email": "operator@example.test"})
        assert st == 202 and body["ok"] is True, (st, body)
        ok += 1
        for _ in range(50):
            if MAILS:
                break
            time.sleep(0.1)
        assert len(MAILS) == 1, "no message captured over TLS"
        mail = MAILS[0]
        assert mail["rcpt"] == ["operator@example.test"] and mail["auth"] == "test-user", mail["rcpt"]
        assert "Subject: Your Hoki agent verification code" in mail["data"]
        code = re.search(r"\n\s+(\d{8})\s*\n", mail["data"]).group(1)
        secrets_seen += [code, "operator@example.test", "test-only-password"]
        ok += 1

        st, body, _ = call("POST", base + "/api/agent/verify",
                           {"email": "operator@example.test", "code": "%08d" % ((int(code) + 1) % 10 ** 8)})
        assert st == 400 and body["reason"] == "invalid_or_expired", "wrong code"
        st, body, hdr = call("POST", base + "/api/agent/verify", {"email": "operator@example.test", "code": code})
        assert st == 201 and body["api_key"].startswith("hoki_"), (st, body)
        assert hdr.get("cache-control") == "no-store"
        api_key = body["api_key"]
        secrets_seen.append(api_key)
        st, _, _ = call("POST", base + "/api/agent/verify", {"email": "operator@example.test", "code": code})
        assert st == 400, "code reused"
        ok += 1

        auth = {"Authorization": "Bearer " + api_key}
        assert call("GET", base + "/api/agent/v1/status")[0] == 401
        for path in ("status", "vehicles", "stations", "ferry/terminals", "alerts", "whoami"):
            st, body, _ = call("GET", base + "/api/agent/v1/" + path, headers=auth)
            assert st == 200, (path, st, body)
            if path != "whoami":
                assert body["meta"]["data_kind"] in ("live", "scheduled", "reference"), path
                assert "Auckland Transport" in body["meta"]["attribution"], path
            ok += 1
        st, stations, _ = call("GET", base + "/api/agent/v1/stations", headers=auth)
        assert len(stations["data"]["stations"]) > 30, "stations from GTFS"
        st, terms, _ = call("GET", base + "/api/agent/v1/ferry/terminals", headers=auth)
        term = terms["data"]["terminals"][0]
        st, body, _ = call("GET", base + "/api/agent/v1/ferry/departures?terminal="
                           + urllib.parse.quote(term.get("code") or term["name"]), headers=auth)
        assert st == 200 and body["meta"]["data_kind"] == "scheduled", (st, body.get("meta"))
        ok += 1
        st, body, _ = call("GET", base + "/api/agent/v1/status", headers=auth)
        print("status meta:", json.dumps({k: body["meta"].get(k) for k in (
            "data_kind", "source", "warming", "stale", "data_age_s", "gtfs_valid_to", "schedule_past_end")}))

        mcp_h = {**auth, "Accept": "application/json, text/event-stream"}
        st, body, _ = call("POST", base + "/api/agent/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "e2e", "version": "0"}}}, mcp_h)
        assert st == 200 and body["result"]["serverInfo"]["name"] == "hoki"
        st, body, _ = call("POST", base + "/api/agent/mcp",
                           {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "list_ferry_terminals", "arguments": {}}}, mcp_h)
        assert st == 200 and body["result"]["isError"] is False
        assert body["result"]["structuredContent"]["data"]["terminals"], "terminals via MCP"
        ok += 1
        # Real server, chunked body with no Content-Length: refused at the cap.
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", http_port, timeout=20)
        pad = b'{"jsonrpc":"2.0","id":3,"method":"ping","params":{"pad":"' + b"x" * 50000 + b'"}}'
        conn.request("POST", "/api/agent/mcp", body=iter([pad[i:i + 4096] for i in range(0, len(pad), 4096)]),
                     headers={**mcp_h, "Content-Type": "application/json"}, encode_chunked=True)
        resp = conn.getresponse()
        assert resp.status == 413, resp.status
        conn.close()
        st, body, _ = call("POST", base + "/api/agent/mcp", {"jsonrpc": "2.0", "id": 4, "method": "ping"},
                           {**mcp_h, "MCP-Protocol-Version": "1999-01-01"})
        assert st == 400, "unsupported MCP-Protocol-Version"
        ok += 1
        # Real server (review t_d54e5689): JSON refused by Accept quality is a
        # 406; a lone surrogate (escaped or raw bytes) is a controlled 400, in
        # MCP and in onboarding, never a 500.
        st, body, _ = call("POST", base + "/api/agent/mcp", {"jsonrpc": "2.0", "id": 5, "method": "ping"},
                           {**mcp_h, "Accept": "*/*, application/json;q=0"})
        assert st == 406, ("Accept q=0", st)
        # Real server (review t_e96cc28e): Accept split over several field
        # lines is one field, and a parameter the JSON lacks does not match.
        for lines, want in ((["*/*", "application/json;q=0"], 406),
                            (['application/json;profile="sample"'], 406),
                            # review t_b94dc96b: no charset is emitted, and a
                            # parameter after q is still a media parameter.
                            (["application/json; charset=utf-8"], 406),
                            (["application/json; charset=utf-8;q=0", "application/json"], 200),
                            (['application/json;q=0.5;profile="sample"'], 406),
                            (['application/json;profile="sample";q=0.5'], 406),
                            (["text/event-stream", "application/json"], 200)):
            conn = http.client.HTTPConnection("127.0.0.1", http_port, timeout=20)
            raw = b'{"jsonrpc":"2.0","id":7,"method":"ping"}'
            conn.putrequest("POST", "/api/agent/mcp", skip_accept_encoding=True)
            for k, v in {**auth, "Content-Type": "application/json",
                         "Content-Length": str(len(raw))}.items():
                conn.putheader(k, v)
            for v in lines:
                conn.putheader("Accept", v)
            conn.endheaders(raw)
            resp = conn.getresponse()
            resp.read()
            conn.close()
            assert resp.status == want, ("Accept lines", lines, resp.status, want)
        for path, raw, hdrs in (
                ("/api/agent/mcp", b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}', mcp_h),
                ("/api/agent/mcp", b'{"jsonrpc":"2.0","id":6,"method":"ping","params":{"x":"\xed\xa0\x80"}}', mcp_h),
                ("/api/agent/onboard", b'{"agent_name":"E2E Bot","email":"x\\ud800@example.test"}', {})):
            conn = http.client.HTTPConnection("127.0.0.1", http_port, timeout=20)
            conn.request("POST", path, body=raw, headers={**hdrs, "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read())
            conn.close()
            assert resp.status == 400, (path, resp.status, data)
            if path.endswith("/mcp"):
                assert data["error"]["code"] == -32700 and data["id"] is None, data
        ok += 1

        cmd = os.environ.get("MCP_CLIENT_CMD")
        if cmd:
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=120,
                               env={**os.environ, "HOKI_MCP_URL": base + "/api/agent/mcp", "HOKI_KEY": api_key})
            out = r.stdout + r.stderr
            assert api_key not in out, "client printed the key"
            print(out.strip())
            assert r.returncode == 0, "MCP client failed"
            ok += 1

        st, body, _ = call("POST", base + "/api/agent/v1/key/revoke", headers=auth)
        assert st == 200 and body["revoked"] is True
        assert call("GET", base + "/api/agent/v1/status", headers=auth)[0] == 401
        ok += 1
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
    log.seek(0)
    server_log = log.read()
    for s in secrets_seen:
        assert s not in server_log, "secret appeared in the server log"
    ok += 1
    ok += fleet_untrusted_tls(smtp_port)
    print(f"test_agent_e2e: {ok} checks passed (local TLS SMTP capture; no real email sent)")
    return 0


def fleet_untrusted_tls(smtp_port: int) -> int:
    """Fleet sign-in, agent access OFF, SMTP cert NOT trusted (no SSL_CERT_FILE).

    Delivery must fail closed (no mail), the client must get the same generic
    200, and the operator must get a log line naming the failure class, with
    neither the recipient nor the sign-in token in it. Regression: the cert
    error is a ValueError and used to be swallowed silently.
    """
    http_port = free_port()
    base = f"http://127.0.0.1:{http_port}"
    env = {**os.environ,
           "LIVE_FEED": "off", "ARCHIVE_DB": "off", "AGENT_ACCESS": "off",
           "FEEDBACK_DB": str(TMP / "fleet-untrusted.db"),
           "FLEET_SMTP_HOST": "localhost", "FLEET_SMTP_PORT": str(smtp_port),
           "FLEET_SMTP_TLS_MODE": "implicit_tls", "FLEET_SMTP_FROM": "noreply@hoki.test",
           "FLEET_SMTP_USER": "test-user", "FLEET_SMTP_PASSWORD": "test-only-password",
           "PYTHONUNBUFFERED": "1"}
    for name in ("AT_API_KEY", "SSL_CERT_FILE", "SSL_CERT_DIR", "ACCESS_LOG"):
        env.pop(name, None)
    log = open(TMP / "server-untrusted.log", "w+")
    proc = subprocess.Popen([sys.executable, "-W", "ignore", "-m", "uvicorn", "server:app",
                             "--host", "127.0.0.1", "--port", str(http_port)],
                            cwd=SRC, env=env, stdout=log, stderr=subprocess.STDOUT)
    n = 0
    rider = "untrusted-rider@example.test"
    mails_before = len(MAILS)
    try:
        for _ in range(120):
            try:
                if call("GET", base + "/api/health")[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            raise SystemExit("untrusted-TLS server did not start")
        st, body, _ = call("POST", base + "/api/auth/request", {"email": rider})
        assert st == 200 and body["ok"] is True, (st, body)
        n += 1
        st, _, _ = call("POST", base + "/api/agent/onboard",
                        {"agent_name": "Off Bot", "email": rider})
        assert st == 503, "agent onboarding must be closed with AGENT_ACCESS=off"
        n += 1
        time.sleep(0.5)
        assert len(MAILS) == mails_before, "mail delivered over an untrusted certificate"
        n += 1
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
    log.seek(0)
    server_log = log.read()
    assert ("magic-link delivery failed: tls-certificate-verification (SSLCertVerificationError)"
            in server_log), "TLS delivery failure was not logged"
    for leak in (rider, "auth-token", "test-only-password", "Traceback"):
        assert leak not in server_log, "delivery failure log leaked %r" % leak
    n += 1
    print("Fleet, agent access off: untrusted SMTP cert -> no mail, generic 200, "
          "class-only operator log")
    return n


if __name__ == "__main__":
    sys.exit(main())
