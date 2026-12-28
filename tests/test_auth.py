import base64
import hashlib
import time

import pytest

from app import auth
from app.auth import Tokens
from tests.fakes import FakeBucket


@pytest.fixture
def tokens():
    return Tokens("key", FakeBucket("private"))


def test_password():
    stored = auth.hash_password("été 🔑")
    assert "été" not in stored and stored != auth.hash_password("été 🔑")
    assert auth.password_matches("été 🔑", stored)
    assert not auth.password_matches("ete", stored)
    assert not auth.password_matches("", stored)


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "http://localhost/callback",
        "http://localhost:3118/callback",
        "http://127.0.0.1:65000/callback",
    ],
)
def test_allowed_redirects(uri):
    assert auth.allowed_redirect(uri)


@pytest.mark.parametrize(
    "uri",
    [
        None,
        "",
        "https://claude.ai/api/mcp/auth_callback?x=1",
        "https://claude.ai/api/mcp/auth_callback/",
        "https://claude.ai.evil.test/api/mcp/auth_callback",
        "http://claude.ai/api/mcp/auth_callback",
        "https://localhost/callback",
        "http://localhost.evil.test/callback",
        "http://localhost:80@evil.test/callback",
        "http://localhost:3118/callback\n",
        "http://localhost:\u0663/callback",
        "http://localhost:3118/other",
    ],
)
def test_refused_redirects(uri):
    assert not auth.allowed_redirect(uri)


def test_only_the_port_of_a_local_redirect_may_differ():
    assert auth.same_redirect("http://localhost/callback", "http://localhost:3118/callback")
    assert not auth.same_redirect("http://localhost/callback", "http://127.0.0.1/callback")
    assert not auth.same_redirect(*sorted(auth.CLAUDE_CALLBACKS))


def test_token_round_trip(tokens):
    claims = tokens.read("code", tokens.issue("code", 60, client="c"))
    assert claims["client"] == "c"


def test_token_of_another_kind_key_or_time(tokens):
    token = tokens.issue("code", 60)
    assert tokens.read("access", token) is None
    assert Tokens("other", tokens.bucket).read("code", token) is None
    assert tokens.read("code", tokens.issue("code", -1)) is None


@pytest.mark.parametrize("token", [None, "", ".", "a", "a.b", "é.é", "a.b.c", "\x00.\x00", "." * 50])
def test_malformed_tokens(tokens, token):
    assert tokens.read("code", token) is None


def test_tampered_tokens(tokens):
    body, signature = tokens.issue("upload", 60, episode="a").split(".")
    forged = auth._encode(auth._decode(body).replace(b'"a"', b'"b"'))
    for token in (f"{forged}.{signature}", body, f"{body}.", f"{body}.{signature}x", f"{body}=.{signature}"):
        assert tokens.read("upload", token) is None


def test_tokens_work_once(tokens):
    first, second = (tokens.read("code", tokens.issue("code", 60)) for _ in range(2))
    assert tokens.use_once(first)
    assert not tokens.use_once(first)
    assert tokens.use_once(second)


def test_pkce():
    verifier = "v" * 43
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert auth.valid_challenge(challenge)
    assert auth.pkce_matches(verifier, challenge)
    for wrong in (None, "", "v" * 42, "w" * 43, "é" * 43, challenge):
        assert not auth.pkce_matches(wrong, challenge)


@pytest.mark.parametrize("challenge", [None, "", "a" * 42, "a" * 44, "é" * 43, "a" * 42 + "=", "a" * 43 + "\n"])
def test_invalid_challenges(challenge):
    assert not auth.valid_challenge(challenge)


def test_wrong_passwords_are_limited_per_address(monkeypatch):
    stored, guesses = auth.hash_password("right password"), auth.Guesses(most=3)
    for _ in range(3):
        assert guesses.check("1.1.1.1", "wrong", stored) == "Wrong password."
    assert "Too many" in guesses.check("1.1.1.1", "right password", stored)
    assert guesses.check("2.2.2.2", "right password", stored) == ""
    later = time.time() + 16 * 60
    monkeypatch.setattr(auth.time, "time", lambda: later)
    assert guesses.check("1.1.1.1", "right password", stored) == ""
