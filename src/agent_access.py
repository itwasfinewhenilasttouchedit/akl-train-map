"""Agent onboarding, API keys and aggregate usage for Hoki's read-only agent API.

Flow: an agent POSTs its name and its operator's email; the operator receives a
one-time code by email; the agent POSTs the code back and is issued an API key
by default. The key is shown once, stored only as a SHA-256 digest, scoped
read-only, and can be rotated or revoked.

State lives in the same SQLite database as Fleet accounts (FEEDBACK_DB): one
state volume, no new service. Nothing here touches rider accounts, sessions,
reports or rides, and nothing returned to an agent reads those tables.

What is stored, and for how long:
  agent_pending   email, agent name, salted code digest, attempts. Deleted on
                  use, on the fifth wrong code, on failed delivery (that
                  challenge only), or by the purge timer within
                  PURGE_INTERVAL_S of expiry (10 min).
  agent_account   operator email + agent name. Deleted 30 days after its last
                  key was revoked.
  agent_key       key prefix (for display), SHA-256 of the key, scope,
                  created/revoked times, last-used DAY. Revoked rows go after
                  30 days.
  agent_usage     request counts per key per UTC day per endpoint name. No
                  IPs, no query strings, no timestamps finer than a day.
                  Deleted after 90 days.
Codes and keys are never logged, and never stored in the clear.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone

import auth

CODE_TTL_S = int(os.environ.get("AGENT_CODE_TTL", "600"))
CODE_DIGITS = 8
MAX_CODE_ATTEMPTS = 5
MAX_AGENTS_PER_EMAIL = 5
KEY_PREFIX = "hoki_"
SCOPES = ("read",)
USAGE_RETENTION_DAYS = 90
REVOKED_RETENTION_DAYS = 30

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{1,39}")
_CODE_RE = re.compile(r"\d{%d}" % CODE_DIGITS)
_KEY_RE = re.compile(re.escape(KEY_PREFIX) + r"[A-Za-z0-9_-]{43}")


class OnboardingError(ValueError):
    """A request that is malformed in itself (never depends on stored state)."""


def _now() -> int:
    return int(time.time())


def _day(ts: int | None = None) -> str:
    return datetime.fromtimestamp(_now() if ts is None else ts, timezone.utc).strftime("%Y-%m-%d")


def canonical_agent_name(value) -> str:
    """2-40 chars: letters, digits, space, _ and -. Collapses inner spaces.

    No dots, slashes or colons, so the name cannot carry a URL into the
    verification email an unknown party can cause us to send.
    """
    name = re.sub(r"\s+", " ", str(value or "")).strip()
    if not _NAME_RE.fullmatch(name):
        raise OnboardingError(
            "agent_name must be 2-40 characters: letters, digits, spaces, _ or -")
    return name


def canonical_email(value) -> str:
    try:
        return auth.canonical_email(value)
    except ValueError as exc:
        raise OnboardingError(str(exc)) from None


def init_db() -> None:
    with auth._conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS agent_pending(
          email TEXT PRIMARY KEY,
          agent_name TEXT NOT NULL,
          code_salt BLOB NOT NULL,
          code_hash TEXT NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0,
          expires_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS agent_account(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          email TEXT NOT NULL,
          agent_name TEXT NOT NULL,
          agent_name_cf TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          UNIQUE(email, agent_name_cf));
        CREATE TABLE IF NOT EXISTS agent_key(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          account_id INTEGER NOT NULL REFERENCES agent_account(id),
          key_prefix TEXT NOT NULL,
          key_hash TEXT NOT NULL UNIQUE,
          scopes TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          last_used_day TEXT,
          revoked_at INTEGER,
          revoked_reason TEXT);
        CREATE INDEX IF NOT EXISTS idx_agent_key_account ON agent_key(account_id);
        CREATE TABLE IF NOT EXISTS agent_usage(
          key_id INTEGER NOT NULL,
          day TEXT NOT NULL,
          endpoint TEXT NOT NULL,
          hits INTEGER NOT NULL,
          PRIMARY KEY(key_id, day, endpoint));
        """)


def _code_digest(salt: bytes, email: str, code: str) -> str:
    return hmac.new(salt, (email + "\n" + code).encode("utf-8"), hashlib.sha256).hexdigest()


def _key_digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


PURGE_INTERVAL_S = int(os.environ.get("AGENT_PURGE_INTERVAL", "300"))


def purge(now: int | None = None) -> None:
    """Retention: drop everything past its documented lifetime.

    Runs on a timer (agent_api.register schedules it every PURGE_INTERVAL_S,
    whether or not AGENT_ACCESS is on) as well as on each onboarding, so the
    documented lifetimes hold at zero traffic, not only when someone signs up.
    """
    now = _now() if now is None else now
    usage_cut = _day(now - USAGE_RETENTION_DAYS * 86400)
    revoked_cut = now - REVOKED_RETENTION_DAYS * 86400
    with auth._conn() as c:
        c.execute("DELETE FROM agent_pending WHERE expires_at < ?", (now,))
        c.execute("DELETE FROM agent_usage WHERE day < ?", (usage_cut,))
        c.execute("DELETE FROM agent_usage WHERE key_id IN (SELECT id FROM agent_key "
                  "WHERE revoked_at IS NOT NULL AND revoked_at < ?)", (revoked_cut,))
        c.execute("DELETE FROM agent_key WHERE revoked_at IS NOT NULL AND revoked_at < ?",
                  (revoked_cut,))
        # An account whose keys are all gone (and which is older than the
        # retention window) holds nothing but an email address: forget it.
        c.execute("""DELETE FROM agent_account WHERE created_at < ? AND NOT EXISTS
                     (SELECT 1 FROM agent_key k WHERE k.account_id = agent_account.id)""",
                  (revoked_cut,))


def start(agent_name, email) -> tuple[str, str, str, str]:
    """Create (or replace) the pending verification for an email.

    Returns (email, agent_name, code, challenge). The caller emails the code
    and must never log or return it. `challenge` identifies THIS issued code
    (its stored digest) so a failed delivery can cancel exactly this one and
    not a newer code issued to the same address meanwhile. Raises
    OnboardingError only for malformed input.
    """
    name = canonical_agent_name(agent_name)
    email = canonical_email(email)
    code = str(secrets.randbelow(10 ** CODE_DIGITS)).zfill(CODE_DIGITS)
    salt = secrets.token_bytes(16)
    digest = _code_digest(salt, email, code)
    with auth._conn() as c:
        c.execute("""INSERT INTO agent_pending(email,agent_name,code_salt,code_hash,attempts,expires_at)
                     VALUES(?,?,?,?,0,?)
                     ON CONFLICT(email) DO UPDATE SET agent_name=excluded.agent_name,
                       code_salt=excluded.code_salt, code_hash=excluded.code_hash,
                       attempts=0, expires_at=excluded.expires_at""",
                  (email, name, salt, digest, _now() + CODE_TTL_S))
    return email, name, code, digest


def cancel_pending(email: str, challenge: str) -> bool:
    """Drop one issued challenge (an undelivered code), and only that one.

    Scoped to the challenge, not the address: two onboarding requests for one
    address can overlap, and an older request whose send fails must not
    delete the newer, successfully delivered code. Returns True if a row went.
    """
    with auth._conn() as c:
        cur = c.execute("DELETE FROM agent_pending WHERE email=? AND code_hash=?",
                        (email, str(challenge)))
        return cur.rowcount == 1


class VerifyResult:
    def __init__(self, ok: bool, reason: str = "", key: str = "", info: dict | None = None):
        self.ok, self.reason, self.key, self.info = ok, reason, key, info or {}


def verify(email, code) -> VerifyResult:
    """Check a code and, on success, issue a key for (email, agent name).

    Every failure that depends on stored state (no pending code, expired,
    wrong, exhausted) has the same reason, "invalid_or_expired", so the answer
    says nothing about whether the address ever asked for a code.
    """
    try:
        email = canonical_email(email)
    except OnboardingError:
        return VerifyResult(False, "invalid_or_expired")
    code = str(code or "").strip().replace(" ", "").replace("-", "")
    now = _now()
    with auth._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM agent_pending WHERE email=?", (email,)).fetchone()
        if row is None or row["expires_at"] < now:
            # Same work as the real comparison (digest, constant-time compare
            # and one write), so the state path is a weak timing oracle at
            # most; the per-client verify cap bounds how often it can be asked.
            hmac.compare_digest(_code_digest(b"\0" * 16, email, code), "0" * 64)
            if row is not None:
                c.execute("DELETE FROM agent_pending WHERE email=?", (email,))
            else:
                c.execute("UPDATE agent_pending SET attempts=attempts WHERE email=?", (email,))
            return VerifyResult(False, "invalid_or_expired")
        good = bool(_CODE_RE.fullmatch(code)) and hmac.compare_digest(
            _code_digest(row["code_salt"], email, code), row["code_hash"])
        if not good:
            attempts = int(row["attempts"]) + 1
            if attempts >= MAX_CODE_ATTEMPTS:
                c.execute("DELETE FROM agent_pending WHERE email=?", (email,))
            else:
                c.execute("UPDATE agent_pending SET attempts=? WHERE email=?", (attempts, email))
            return VerifyResult(False, "invalid_or_expired")
        # Single use: the code is gone before anything is issued.
        c.execute("DELETE FROM agent_pending WHERE email=?", (email,))
        name = row["agent_name"]
        acct = c.execute("SELECT id FROM agent_account WHERE email=? AND agent_name_cf=?",
                         (email, name.casefold())).fetchone()
        if acct is None:
            n = c.execute("SELECT COUNT(*) FROM agent_account WHERE email=?", (email,)).fetchone()[0]
            if n >= MAX_AGENTS_PER_EMAIL:
                # Only someone holding a valid code reaches this, so naming the
                # reason leaks nothing an outsider could not already know.
                return VerifyResult(False, "agent_limit")
            c.execute("INSERT INTO agent_account(email,agent_name,agent_name_cf,created_at) VALUES(?,?,?,?)",
                      (email, name, name.casefold(), now))
            account_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        else:
            account_id = acct["id"]
        # Re-verifying an existing agent is the recovery path for a lost or
        # leaked key: its previous key stops working now.
        c.execute("UPDATE agent_key SET revoked_at=?, revoked_reason='reissued' "
                  "WHERE account_id=? AND revoked_at IS NULL", (now, account_id))
        raw, info = _issue(c, account_id, now)
        info["agent_name"] = name
        return VerifyResult(True, "", raw, info)


def _issue(c: sqlite3.Connection, account_id: int, now: int) -> tuple[str, dict]:
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    prefix = raw[:len(KEY_PREFIX) + 6]
    c.execute("""INSERT INTO agent_key(account_id,key_prefix,key_hash,scopes,created_at)
                 VALUES(?,?,?,?,?)""", (account_id, prefix, _key_digest(raw), " ".join(SCOPES), now))
    key_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    return raw, {"key_id": int(key_id), "key_prefix": prefix, "scopes": list(SCOPES),
                 "created_at": now}


def lookup(raw: str | None) -> sqlite3.Row | None:
    """The active key row (joined with its agent) for a raw key, or None."""
    if not raw or not _KEY_RE.fullmatch(raw):
        return None
    with auth._conn() as c:
        return c.execute("""SELECT k.id AS key_id, k.key_prefix, k.scopes, k.created_at,
                                   k.last_used_day, a.id AS account_id, a.agent_name
                            FROM agent_key k JOIN agent_account a ON a.id=k.account_id
                            WHERE k.key_hash=? AND k.revoked_at IS NULL""",
                         (_key_digest(raw),)).fetchone()


def record_use(key_id: int, endpoint: str) -> None:
    """Aggregate accounting: +1 for (key, UTC day, endpoint name)."""
    day = _day()
    with auth._conn() as c:
        c.execute("""INSERT INTO agent_usage(key_id,day,endpoint,hits) VALUES(?,?,?,1)
                     ON CONFLICT(key_id,day,endpoint) DO UPDATE SET hits=hits+1""",
                  (int(key_id), day, endpoint[:64]))
        c.execute("UPDATE agent_key SET last_used_day=? WHERE id=? AND "
                  "(last_used_day IS NULL OR last_used_day<>?)", (day, int(key_id), day))


def usage(key_id: int, days: int = 30) -> dict:
    since = _day(_now() - days * 86400)
    with auth._conn() as c:
        rows = c.execute("""SELECT day, endpoint, hits FROM agent_usage
                            WHERE key_id=? AND day>=? ORDER BY day, endpoint""",
                         (int(key_id), since)).fetchall()
    by_day: dict[str, int] = {}
    by_endpoint: dict[str, int] = {}
    for r in rows:
        by_day[r["day"]] = by_day.get(r["day"], 0) + int(r["hits"])
        by_endpoint[r["endpoint"]] = by_endpoint.get(r["endpoint"], 0) + int(r["hits"])
    return {"window_days": days, "total": sum(by_day.values()),
            "by_day": by_day, "by_endpoint": by_endpoint}


def rotate(key_id: int) -> tuple[str, dict] | None:
    """Revoke this key and issue its replacement, atomically."""
    now = _now()
    with auth._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT account_id FROM agent_key WHERE id=? AND revoked_at IS NULL",
                        (int(key_id),)).fetchone()
        if row is None:
            return None
        c.execute("UPDATE agent_key SET revoked_at=?, revoked_reason='rotated' WHERE id=?",
                  (now, int(key_id)))
        return _issue(c, row["account_id"], now)


def revoke(key_id: int, reason: str = "revoked") -> bool:
    with auth._conn() as c:
        cur = c.execute("UPDATE agent_key SET revoked_at=?, revoked_reason=? "
                        "WHERE id=? AND revoked_at IS NULL", (_now(), reason[:32], int(key_id)))
        return cur.rowcount == 1


def admin_summary(days: int = 30) -> list[dict]:
    """Per-key aggregate for the operator: no emails, no raw keys."""
    since = _day(_now() - days * 86400)
    with auth._conn() as c:
        rows = c.execute("""SELECT k.id, k.key_prefix, k.created_at, k.revoked_at, k.revoked_reason,
                                   k.last_used_day, a.agent_name,
                                   COALESCE((SELECT SUM(hits) FROM agent_usage u
                                             WHERE u.key_id=k.id AND u.day>=?),0) AS hits
                            FROM agent_key k JOIN agent_account a ON a.id=k.account_id
                            ORDER BY k.id DESC LIMIT 500""", (since,)).fetchall()
    return [{"key_id": r["id"], "key_prefix": r["key_prefix"], "agent_name": r["agent_name"],
             "created_at": r["created_at"], "revoked_at": r["revoked_at"],
             "revoked_reason": r["revoked_reason"], "last_used_day": r["last_used_day"],
             "hits_window": int(r["hits"])} for r in rows]


def verification_email(agent_name: str, code: str, ttl_s: int = CODE_TTL_S) -> tuple[str, str]:
    """(subject, body). The code is in the body only, never the subject."""
    mins = max(1, ttl_s // 60)
    body = (
        f"Your Hoki agent verification code is:\n\n    {code}\n\n"
        f"An AI agent calling itself \"{agent_name}\" asked for a read-only Hoki API key "
        f"and named this address as its operator. Give the code to that agent only if "
        f"you set it up. The code works once and expires in {mins} minutes.\n\n"
        "If this wasn't you, ignore this email. No key is issued without the code, "
        "and nothing else happens to this address.\n\n"
        "Hoki is an independent live map of Auckland trains and ferries "
        "(https://hoki.co.nz). Not affiliated with Auckland Transport.\n"
        "Agent API docs: https://hoki.co.nz/llms.txt\n")
    return "Your Hoki agent verification code", body
