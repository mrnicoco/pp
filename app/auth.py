"""Sign-in for the only person who can publish.

Tokens are signed rather than stored, so the server needs no database. A
code or refresh token works once: using it leaves a marker in the private
bucket.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

from app.storage import AlreadyExists

CLAUDE_CALLBACKS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
MINUTE, HOUR, DAY = 60, 3600, 86400


def _encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{_encode(salt)}.{_encode(digest)}"


def password_matches(password, stored):
    salt = _decode(stored.split(".")[0])
    return hmac.compare_digest(hash_password(password, salt), stored)


def allowed_redirect(uri):
    if uri in CLAUDE_CALLBACKS:
        return True
    # Claude Code listens on a random local port.
    return bool(re.fullmatch(r"http://(localhost|127\.0\.0\.1)(:[0-9]{1,5})?/callback", uri or ""))


def same_redirect(first, second):
    """Compare redirect addresses, ignoring the port of local ones."""
    a, b = urlsplit(first), urlsplit(second)
    if a.hostname in ("localhost", "127.0.0.1"):
        return (a.scheme, a.hostname, a.path) == (b.scheme, b.hostname, b.path)
    return first == second


class Guesses:
    """Limits wrong passwords from one internet address."""

    def __init__(self, most=5, seconds=15 * MINUTE):
        self.most, self.seconds = most, seconds
        self.wrong = {}
        self.lock = threading.Lock()

    def check(self, address, password, stored):
        """Return what is wrong, or nothing if the password is right."""
        # One at a time, so that many guesses at once can't get past the limit or exhaust the server.
        with self.lock:
            since = time.time() - self.seconds
            self.wrong = {a: recent for a, times in self.wrong.items() if (recent := [t for t in times if t > since])}
            if len(self.wrong.get(address, [])) >= self.most:
                return "Too many wrong passwords. Try again in 15 minutes."
            if password_matches(password, stored):
                self.wrong.pop(address, None)
                return ""
            self.wrong.setdefault(address, []).append(time.time())
            return "Wrong password."


class Tokens:
    def __init__(self, key, bucket):
        self.key = key.encode()
        self.bucket = bucket

    def issue(self, kind, seconds, **claims):
        claims |= {"kind": kind, "exp": int(time.time()) + seconds, "id": secrets.token_hex(12)}
        body = _encode(json.dumps(claims).encode())
        return f"{body}.{self._signature(body)}"

    def _signature(self, body):
        return _encode(hmac.new(self.key, body.encode(), hashlib.sha256).digest())

    def read(self, kind, token):
        """Return the token's claims, or None if it isn't valid."""
        body, _, signature = (token or "").partition(".")
        if not hmac.compare_digest(self._signature(body).encode(), signature.encode()):
            return None
        claims = json.loads(_decode(body))
        return claims if claims["kind"] == kind and claims["exp"] > time.time() else None

    def use_once(self, claims):
        """Return False if a code or refresh token was already used."""
        try:
            self.bucket.put(f"used/{claims['id']}", b"-", "text/plain", only_if_new=True)
        except AlreadyExists:
            return False
        return True


def valid_challenge(challenge):
    """Tell whether this can be a SHA-256 digest in base64url."""
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge or ""))


def pkce_matches(verifier, challenge):
    if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier or ""):
        return False
    return hmac.compare_digest(_encode(hashlib.sha256(verifier.encode()).digest()), challenge)
