"""Account-backed magic-link authentication for Fleet progress.

Secrets are never stored: magic links and sessions are opaque random values whose
SHA-256 digests are persisted in the existing SQLite state database.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from email.message import EmailMessage
from pathlib import Path

DB_PATH = Path(os.environ.get("FEEDBACK_DB") or
               (Path(__file__).resolve().parent.parent / "output" / "feedback.db"))
TOKEN_TTL = int(os.environ.get("FLEET_MAGIC_LINK_TTL", "900"))
SESSION_TTL = int(os.environ.get("FLEET_SESSION_TTL", "2592000"))


def _canonical_raw(value: str) -> str:
    value = str(value or "").strip()
    if value and not value.startswith("@"):
        value = "@" + value
    return value


OWNER_USERNAME = _canonical_raw(os.environ.get("FLEET_OWNER_USERNAME", "@TheHoki"))
OWNER_EMAIL = os.environ.get("FLEET_OWNER_EMAIL", "").strip().casefold()


def canonical_username(value: str) -> str:
    value = _canonical_raw(value)
    if not re.fullmatch(r"@[A-Za-z0-9][A-Za-z0-9_.-]{1,30}", value):
        raise ValueError("username must be 2-31 letters, numbers, . _ or - and is displayed with @")
    if value.casefold() != OWNER_USERNAME.casefold() and "hoki" in value.casefold():
        raise ValueError("that username is reserved")
    return value


def canonical_email(value: str) -> str:
    value = str(value or "").strip().casefold()
    if len(value) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise ValueError("enter a valid email address")
    return value


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    return c


def init_db() -> None:
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS fleet_user(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          email TEXT NOT NULL UNIQUE,
          username TEXT,
          username_cf TEXT UNIQUE,
          created_at INTEGER NOT NULL,
          verified_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS fleet_magic_link(
          token_hash TEXT PRIMARY KEY,
          email TEXT NOT NULL,
          username TEXT,
          expires_at INTEGER NOT NULL,
          used_at INTEGER);
        CREATE INDEX IF NOT EXISTS idx_fleet_magic_expiry
          ON fleet_magic_link(expires_at);
        CREATE TABLE IF NOT EXISTS fleet_session(
          session_hash TEXT PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES fleet_user(id),
          expires_at INTEGER NOT NULL,
          created_at INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_fleet_session_expiry
          ON fleet_session(expires_at);
        CREATE TABLE IF NOT EXISTS fleet_rate_limit(
          bucket TEXT NOT NULL,
          window_start INTEGER NOT NULL,
          hits INTEGER NOT NULL,
          expires_at INTEGER,
          PRIMARY KEY(bucket, window_start));
        CREATE TABLE IF NOT EXISTS fleet_ridden(
          user_id INTEGER NOT NULL REFERENCES fleet_user(id),
          set_no INTEGER NOT NULL,
          marked_at INTEGER NOT NULL,
          PRIMARY KEY(user_id, set_no));
        CREATE TABLE IF NOT EXISTS fleet_ride(
          user_id INTEGER NOT NULL REFERENCES fleet_user(id),
          set_no INTEGER NOT NULL,
          started_at INTEGER NOT NULL,
          ended_at INTEGER NOT NULL,
          sample_count INTEGER NOT NULL,
          max_distance_m REAL NOT NULL,
          max_accuracy_m REAL NOT NULL,
          verified_at INTEGER NOT NULL,
          PRIMARY KEY(user_id, set_no));
        """)
        # Older production schemas made usernames mandatory.  Rebuild the
        # table transactionally; SQLite cannot alter a NOT NULL constraint.
        cols = {r[1]: r for r in c.execute("PRAGMA table_info(fleet_user)")}
        if cols.get("username", (None, None, None, 0))[3]:
            c.execute("ALTER TABLE fleet_user RENAME TO fleet_user_old")
            c.execute("""CREATE TABLE fleet_user(
              id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE,
              username TEXT, username_cf TEXT UNIQUE, created_at INTEGER NOT NULL,
              verified_at INTEGER NOT NULL)""")
            c.execute("""INSERT INTO fleet_user
              (id,email,username,username_cf,created_at,verified_at)
              SELECT id,email,username,username_cf,created_at,verified_at
              FROM fleet_user_old""")
            c.execute("DROP TABLE fleet_user_old")
        # Per-row expiry for rate buckets (see allow_rate). Older databases
        # lack the column; their rows keep NULL and age out conservatively.
        rate_cols = {r[1] for r in c.execute("PRAGMA table_info(fleet_rate_limit)")}
        if "expires_at" not in rate_cols:
            c.execute("ALTER TABLE fleet_rate_limit ADD COLUMN expires_at INTEGER")
        c.execute("CREATE INDEX IF NOT EXISTS idx_fleet_rate_expiry ON fleet_rate_limit(expires_at)")
        magic_cols = {r[1]: r for r in c.execute("PRAGMA table_info(fleet_magic_link)")}
        if magic_cols.get("username", (None, None, None, 0))[3]:
            c.execute("ALTER TABLE fleet_magic_link RENAME TO fleet_magic_link_old")
            c.execute("""CREATE TABLE fleet_magic_link(
              token_hash TEXT PRIMARY KEY, email TEXT NOT NULL, username TEXT,
              expires_at INTEGER NOT NULL, used_at INTEGER)""")
            c.execute("""INSERT INTO fleet_magic_link(token_hash,email,username,expires_at,used_at)
              SELECT token_hash,email,username,expires_at,used_at FROM fleet_magic_link_old""")
            c.execute("DROP TABLE fleet_magic_link_old")


def validate_account(email: str, username: str) -> tuple[str, str]:
    email = canonical_email(email)
    username = canonical_username(username)
    if username.casefold() == OWNER_USERNAME.casefold():
        if not OWNER_EMAIL or not hmac.compare_digest(email, OWNER_EMAIL):
            raise ValueError("that username is reserved")
    return email, username


def create_magic_link(email: str, username: str | None = None) -> str:
    email = canonical_email(email)
    if username is not None:
        _, username = validate_account(email, username)
    now = int(time.time())
    raw = secrets.token_urlsafe(32)
    with _conn() as c:
        row = c.execute("SELECT username FROM fleet_user WHERE email=?", (email,)).fetchone()
        if row and username is not None and row["username"] and row["username"].casefold() != username.casefold():
            raise ValueError("that email already has another username")
        if username is not None:
            collision = c.execute("SELECT email FROM fleet_user WHERE username_cf=?",
                                  (username.casefold(),)).fetchone()
            if collision and collision["email"] != email:
                raise ValueError("that username is already taken")
        c.execute("DELETE FROM fleet_magic_link WHERE email=? OR expires_at<?", (email, now))
        c.execute("INSERT INTO fleet_magic_link(token_hash,email,username,expires_at) VALUES(?,?,?,?)",
                  (_hash(raw), email, username, now + TOKEN_TTL))
    return raw


def consume_magic_link(raw: str) -> tuple[int, str] | None:
    if not isinstance(raw, str) or len(raw) < 32 or len(raw) > 128:
        return None
    now = int(time.time())
    with _conn() as c:
        row = c.execute("SELECT * FROM fleet_magic_link WHERE token_hash=? AND used_at IS NULL AND expires_at>=?",
                        (_hash(raw), now)).fetchone()
        if not row:
            return None
        # Consume before creating a session: a token can never be replayed.
        c.execute("UPDATE fleet_magic_link SET used_at=? WHERE token_hash=? AND used_at IS NULL",
                  (now, row["token_hash"]))
        if c.total_changes != 1:
            return None
        user = c.execute("SELECT * FROM fleet_user WHERE email=?", (row["email"],)).fetchone()
        if user is None:
            name = row["username"]
            c.execute("INSERT INTO fleet_user(email,username,username_cf,created_at,verified_at) VALUES(?,?,?,?,?)",
                      (row["email"], name, name.casefold() if name else None, now, now))
            uid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        else:
            if row["username"] is not None and user["username_cf"] != row["username"].casefold():
                return None
            uid = user["id"]
        session = secrets.token_urlsafe(32)
        c.execute("INSERT INTO fleet_session(session_hash,user_id,expires_at,created_at) VALUES(?,?,?,?)",
                  (_hash(session), uid, now + SESSION_TTL, now))
        return uid, session


def set_username(user_id: int, value: str) -> str:
    """Set or change a username, enforcing the public naming rules."""
    name = canonical_username(value)
    with _conn() as c:
        if name.casefold() == OWNER_USERNAME.casefold():
            user = c.execute("SELECT email FROM fleet_user WHERE id=?", (user_id,)).fetchone()
            if not user or not OWNER_EMAIL or not hmac.compare_digest(user["email"], OWNER_EMAIL):
                raise ValueError("that username is reserved")
        hit = c.execute("SELECT id FROM fleet_user WHERE username_cf=? AND id<>?",
                        (name.casefold(), user_id)).fetchone()
        if hit:
            raise ValueError("that username is already taken")
        c.execute("UPDATE fleet_user SET username=?,username_cf=? WHERE id=?",
                  (name, name.casefold(), user_id))
    return name


# Longest window any allow_rate caller uses; bounds legacy rows with no expiry.
RATE_MAX_WINDOW_S = 86400


def allow_rate(bucket: str, limit: int, window_s: int,
               now: int | None = None) -> bool:
    """Atomically allow a persistent fixed-window request bucket.

    Each row carries its own expiry (window_start + its window), and pruning
    only drops rows past THEIR OWN expiry. Buckets with different windows
    share this table: pruning by the caller's window would let an hourly
    check delete still-current daily buckets and silently reset daily caps.
    """
    now = int(time.time() if now is None else now)
    window_s = int(window_s)
    start = now - (now % window_s)
    with _conn() as c:
        c.execute("DELETE FROM fleet_rate_limit WHERE expires_at IS NOT NULL AND expires_at <= ?",
                  (now,))
        # Rows written before expires_at existed: keep them for the longest
        # window any caller uses, rather than guess theirs.
        c.execute("DELETE FROM fleet_rate_limit WHERE expires_at IS NULL AND window_start < ?",
                  (now - RATE_MAX_WINDOW_S,))
        c.execute("INSERT INTO fleet_rate_limit(bucket,window_start,hits,expires_at) VALUES(?,?,1,?) "
                  "ON CONFLICT(bucket,window_start) DO UPDATE SET hits=hits+1, "
                  "expires_at=MAX(COALESCE(expires_at,0), excluded.expires_at)",
                  (str(bucket), start, start + window_s))
        hits = c.execute("SELECT hits FROM fleet_rate_limit WHERE bucket=? AND window_start=?",
                         (str(bucket), start)).fetchone()[0]
        return int(hits) <= int(limit)


def purge_rate_limits(now: int | None = None) -> int:
    """Drop expired rate buckets without waiting for the next allow_rate call.

    Bucket names are salted IP hashes and email hashes; at zero traffic they
    should still go once their window has passed. Returns rows deleted.
    """
    now = int(time.time() if now is None else now)
    with _conn() as c:
        n = c.execute("DELETE FROM fleet_rate_limit WHERE expires_at IS NOT NULL AND expires_at <= ?",
                      (now,)).rowcount
        n += c.execute("DELETE FROM fleet_rate_limit WHERE expires_at IS NULL AND window_start < ?",
                       (now - RATE_MAX_WINDOW_S,)).rowcount
        return n


def user_for_session(raw: str | None) -> sqlite3.Row | None:
    if not raw:
        return None
    now = int(time.time())
    with _conn() as c:
        row = c.execute("""SELECT u.* FROM fleet_session s JOIN fleet_user u ON u.id=s.user_id
                          WHERE s.session_hash=? AND s.expires_at>=?""", (_hash(raw), now)).fetchone()
        return row


def revoke_session(raw: str | None) -> None:
    if raw:
        with _conn() as c:
            c.execute("DELETE FROM fleet_session WHERE session_hash=?", (_hash(raw),))


def ridden_for_user(user_id: int) -> set[int]:
    with _conn() as c:
        return {int(r[0]) for r in c.execute("SELECT set_no FROM fleet_ridden WHERE user_id=?", (user_id,))}


def set_ridden(user_id: int, set_no: int, ridden: bool) -> None:
    if not 1 <= int(set_no) <= 9999:
        raise ValueError("set number out of range")
    with _conn() as c:
        if ridden:
            c.execute("INSERT OR REPLACE INTO fleet_ridden(user_id,set_no,marked_at) VALUES(?,?,?)",
                      (user_id, int(set_no), int(time.time())))
        else:
            c.execute("DELETE FROM fleet_ridden WHERE user_id=? AND set_no=?", (user_id, int(set_no)))


def record_ride(user_id: int, set_no: int, started_at: int, ended_at: int,
                sample_count: int, max_distance_m: float,
                max_accuracy_m: float) -> bool:
    """Record verification metadata; raw browser coordinates are discarded."""
    now = int(time.time())
    with _conn() as c:
        cur = c.execute("""INSERT OR IGNORE INTO fleet_ride
          (user_id,set_no,started_at,ended_at,sample_count,max_distance_m,
           max_accuracy_m,verified_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (user_id, int(set_no), int(started_at), int(ended_at),
                         int(sample_count), float(max_distance_m),
                         float(max_accuracy_m), now))
        if cur.rowcount != 1:
            return False
        c.execute("INSERT OR IGNORE INTO fleet_ridden(user_id,set_no,marked_at) VALUES(?,?,?)",
                  (user_id, int(set_no), now))
        return True


def smtp_configured() -> bool:
    """True when the deployment has the settings send_email() needs.

    Says nothing about whether delivery works; only that it can be attempted.
    """
    mode = os.environ.get("FLEET_SMTP_TLS_MODE", "").strip().casefold()
    return bool(os.environ.get("FLEET_SMTP_HOST", "").strip()
                and os.environ.get("FLEET_SMTP_FROM", "").strip()
                and mode in ("implicit_tls", "starttls"))


def send_magic_link(email: str, raw: str, base_url: str) -> None:
    # Fragment data is not sent in the initial HTTP request, so the token is
    # absent from origin/proxy/access logs, browser history URL queries, and
    # Referer headers. The app redeems it with POST after loading the shell.
    url = base_url.rstrip("/") + "/#auth-token=" + raw
    send_email(email, "Your Hoki Fleet sign-in link",
               "Open this one-time Fleet sign-in link (expires soon):\n\n" + url)


def delivery_failure_class(exc: BaseException) -> str:
    """A log-safe label for a mail delivery failure.

    Only exception CLASS names and a coarse category, never str(exc): SMTP
    exceptions such as SMTPRecipientsRefused embed the recipient address, and
    a traceback could include the message body (sign-in link or code).
    """
    if isinstance(exc, ssl.SSLCertVerificationError):
        kind = "tls-certificate-verification"
    elif isinstance(exc, ssl.SSLError):
        kind = "tls"
    elif isinstance(exc, smtplib.SMTPAuthenticationError):
        kind = "smtp-auth"
    elif isinstance(exc, smtplib.SMTPRecipientsRefused):
        kind = "smtp-recipient-refused"
    elif isinstance(exc, smtplib.SMTPException):
        kind = "smtp"
    elif isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        kind = "network"
    else:
        kind = "other"
    return f"{kind} ({type(exc).__name__})"


def send_email(to: str, subject: str, body: str) -> None:
    """Send one plain-text message through the deployment's SMTP transport.

    Shared by Fleet magic links and agent verification codes, so there is one
    transport, one set of FLEET_SMTP_* settings and one TLS policy.
    """
    host = os.environ.get("FLEET_SMTP_HOST", "").strip()
    if not host:
        raise RuntimeError("FLEET_SMTP_HOST is not configured")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("FLEET_SMTP_FROM", "").strip()
    msg["To"] = to
    msg.set_content(body)
    port = int(os.environ.get("FLEET_SMTP_PORT", "587"))
    tls_mode = os.environ.get("FLEET_SMTP_TLS_MODE", "").strip().casefold()
    # Explicit verifying context: smtplib's default for SMTP_SSL/starttls does
    # not check the server certificate, and these messages carry one-time
    # sign-in links and codes.
    ctx = ssl.create_default_context()
    if tls_mode == "implicit_tls":
        smtp = smtplib.SMTP_SSL(host, port, timeout=10, context=ctx)
    elif tls_mode == "starttls":
        smtp = smtplib.SMTP(host, port, timeout=10)
        smtp.starttls(context=ctx)
    else:
        raise RuntimeError(
            "FLEET_SMTP_TLS_MODE must be explicitly set to implicit_tls or starttls"
        )
    with smtp:
        smtp.login(os.environ.get("FLEET_SMTP_USER", ""),
                   os.environ.get("FLEET_SMTP_PASSWORD", ""))
        smtp.send_message(msg)
