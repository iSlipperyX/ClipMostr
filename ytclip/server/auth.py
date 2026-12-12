"""Who's asking: passwords, sessions, API keys and one-time links.

* Passwords are hashed with scrypt (n=2^15, r=8, p=1) and a random salt: "scrypt$32768$8$1$<salt>$<hash>".
* A session is a random token in an HttpOnly, SameSite=Lax cookie; only its SHA-256 is stored. Each session has
  its own CSRF token, which the web page sends back in an X-CSRF-Token header on every change.
* An API key looks like "cm_live_<8 characters>_<32 characters>". The first part is shown in lists so a key can
  be recognised; only the SHA-256 of the whole key is stored, so a lost key can't be shown again, only revoked.
* Email confirmation and password reset links carry a random token whose hash is stored with an expiry; each
  works once.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time

from .store import Store, new_id

SESSION_DAYS = 30
CONFIRM_HOURS = 72
RESET_HOURS = 2
KEY_PREFIX = "cm_live_"
EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}$")
MIN_PASSWORD = 10


class AuthError(RuntimeError):
    """A reason someone couldn't sign in, sign up or use a link, fit to show them."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_password(password: str, n: int = 2 ** 15) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=8, p=1, maxmem=128 * 1024 * 1024, dklen=32)
    return f"scrypt${n}$8$1${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, digest = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                             maxmem=128 * 1024 * 1024, dklen=len(bytes.fromhex(digest)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), digest)


# Checked against when a password is chosen; a real breach list is better, but this stops the worst.
_COMMON = frozenset("""password password1 password123 123456789 1234567890 qwertyuiop iloveyou12 letmein123
    welcome123 admin12345 abc123456 11111111111 football12 monkey1234 dragon1234 sunshine12""".split())


def password_problem(password: str, email: str = "") -> str:
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters for your password."
    if len(password) > 256:
        return "That password is too long (256 characters at most)."
    if password.lower() in _COMMON or (email and password.lower() == email.lower()):
        return "That password is too easy to guess. Try a short sentence."
    return ""


def clean_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not EMAIL.match(email):
        raise AuthError("That doesn't look like an email address.")
    return email


# ---------------------------------------------------------------- sessions

def start_session(store: Store, uid: str, ip: str = "", agent: str = "") -> tuple[str, str]:
    """(token for the cookie, CSRF token)."""
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    now = time.time()
    with store.tx() as db:
        db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (_sha(token), uid, csrf, now, now + SESSION_DAYS * 86400, ip[:64], agent[:200]))
        db.execute("DELETE FROM sessions WHERE expires < ?", (now,))
    return token, csrf


def session_user(store: Store, token: str) -> tuple[dict, dict] | None:
    """(user, session) for a cookie's token, while the session lasts and the account is enabled."""
    if not token or len(token) > 200:
        return None
    sess = store.one("SELECT * FROM sessions WHERE token_hash = ?", (_sha(token),))
    if not sess or sess["expires"] < time.time():
        return None
    user = store.user(sess["user_id"])
    if not user or user["disabled"]:
        return None
    return user, sess


def end_session(store: Store, token: str) -> None:
    with store.tx() as db:
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (_sha(token or ""),))


def end_all_sessions(store: Store, uid: str) -> None:
    with store.tx() as db:
        db.execute("DELETE FROM sessions WHERE user_id = ?", (uid,))


# ---------------------------------------------------------------- API keys

def new_api_key(store: Store, uid: str, name: str = "") -> tuple[str, dict]:
    """(the key, shown once; its row)."""
    prefix = secrets.token_hex(4)
    key = f"{KEY_PREFIX}{prefix}_{secrets.token_urlsafe(24)}"
    kid = new_id("k")
    with store.tx() as db:
        db.execute("INSERT INTO api_keys (id, user_id, name, prefix, key_hash, created) VALUES (?, ?, ?, ?, ?, ?)",
                   (kid, uid, (name or "API key").strip()[:60], f"{KEY_PREFIX}{prefix}", _sha(key), time.time()))
    return key, store.one("SELECT id, name, prefix, created, last_used, revoked FROM api_keys WHERE id = ?", (kid,))


def key_user(store: Store, key: str) -> dict | None:
    if not key.startswith(KEY_PREFIX) or len(key) > 120:
        return None
    row = store.one("SELECT * FROM api_keys WHERE key_hash = ? AND revoked = 0", (_sha(key),))
    if not row:
        return None
    user = store.user(row["user_id"])
    if not user or user["disabled"]:
        return None
    if time.time() - row["last_used"] > 60:  # not on every request
        with store.tx() as db:
            db.execute("UPDATE api_keys SET last_used = ? WHERE id = ?", (time.time(), row["id"]))
    return user


def list_keys(store: Store, uid: str) -> list[dict]:
    return store.all("SELECT id, name, prefix, created, last_used FROM api_keys WHERE user_id = ? AND revoked = 0 "
                     "ORDER BY created DESC", (uid,))


def revoke_key(store: Store, uid: str, kid: str) -> bool:
    with store.tx() as db:
        cur = db.execute("UPDATE api_keys SET revoked = 1 WHERE id = ? AND user_id = ? AND revoked = 0", (kid, uid))
        return cur.rowcount > 0


# ---------------------------------------------------------------- one-time links

def new_link_token(store: Store, uid: str, purpose: str) -> str:
    hours = CONFIRM_HOURS if purpose == "confirm" else RESET_HOURS
    token = secrets.token_urlsafe(32)
    with store.tx() as db:
        db.execute("UPDATE tokens SET used = 1 WHERE user_id = ? AND purpose = ? AND used = 0", (uid, purpose))
        db.execute("INSERT INTO tokens VALUES (?, ?, ?, ?, 0)", (_sha(token), uid, purpose, time.time() + hours * 3600))
    return token


def use_link_token(store: Store, token: str, purpose: str) -> str:
    """The account a link is for, marking it used; AuthError when it's unknown, used or expired."""
    with store.tx() as db:
        row = db.execute("SELECT * FROM tokens WHERE token_hash = ? AND purpose = ?",
                         (_sha(token or ""), purpose)).fetchone()
        if row is None or row["used"]:
            raise AuthError("That link has already been used or isn't valid. Ask for a new one.")
        if row["expires"] < time.time():
            raise AuthError("That link has expired. Ask for a new one.")
        db.execute("UPDATE tokens SET used = 1 WHERE token_hash = ?", (row["token_hash"],))
        return row["user_id"]
