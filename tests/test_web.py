import hashlib
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from app.auth import _encode
from tests.conftest import ADDRESS, PASSWORD

CLAUDE = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 50
CHALLENGE = _encode(hashlib.sha256(VERIFIER.encode()).digest())


def data(response):
    return json.loads(response.body)


def location(response):
    parts = urlsplit(response.headers["Location"])
    return parts._replace(query="").geturl(), {k: v[0] for k, v in parse_qs(parts.query).items()}


@pytest.fixture
def register(send):
    return lambda *uris: data(send("POST", "/register", as_json={"redirect_uris": uris or [CLAUDE]}))["client_id"]


def asking(client, **changes):
    return {
        "client_id": client,
        "redirect_uri": CLAUDE,
        "response_type": "code",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "a&b=c",
    } | changes


@pytest.fixture
def get_code(send):
    def get_code(client, **changes):
        return location(send("POST", "/authorize", asking(client, password=PASSWORD, **changes)))[1]["code"]

    return get_code


@pytest.fixture
def exchange(send):
    def exchange(client, right_code, **changes):
        form = {"grant_type": "authorization_code", "client_id": client, "code": right_code}
        return send("POST", "/token", form | {"redirect_uri": CLAUDE, "code_verifier": VERIFIER} | changes)

    return exchange


@pytest.fixture
def refresh(send):
    return lambda client, token: send(
        "POST", "/token", {"grant_type": "refresh_token", "client_id": client, "refresh_token": token}
    )


# Discovery


def test_discovery(send):
    refused = send("POST", "/mcp")
    assert refused.status == 401
    where = re.fullmatch(r'Bearer resource_metadata="(.+)"', refused.headers["WWW-Authenticate"])[1]
    assert where.startswith(ADDRESS)
    for path in (urlsplit(where).path, "/.well-known/oauth-protected-resource/mcp"):
        assert data(send("GET", path)) == {"resource": f"{ADDRESS}/mcp", "authorization_servers": [ADDRESS]}
    server = data(send("GET", "/.well-known/oauth-authorization-server"))
    assert server["issuer"] == ADDRESS
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["token_endpoint_auth_methods_supported"] == ["none"]


# Registration


def test_register(send):
    made = send("POST", "/register", as_json={"redirect_uris": [CLAUDE], "client_name": "Claude"})
    assert made.status == 201
    assert data(made)["redirect_uris"] == [CLAUDE]
    assert "client_secret" not in data(made)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{",
        b"\xff",
        b"[]",
        b"null",
        b"{}",
        b'{"redirect_uris": []}',
        b'{"redirect_uris": [5]}',
        b'{"redirect_uris": [["x"]]}',
        b'{"redirect_uris": "http://localhost/callback"}',
        b'{"redirect_uris": ["https://claude.ai/api/mcp/auth_callback", "https://evil.test/"]}',
    ],
)
def test_register_refuses(send, body):
    refused = send("POST", "/register", body=body)
    assert (refused.status, data(refused)) == (400, {"error": "invalid_redirect_uri"})


# Sign-in


def test_the_whole_sign_in(send, register, get_code, exchange, refresh):
    client = register()
    form = send("GET", "/authorize?" + urlencode(asking(client)))
    assert form.status == 200 and "claude.ai is asking" in form.body
    assert "form-action 'self' https://claude.ai;" in form.headers["Content-Security-Policy"]
    answer = exchange(client, get_code(client))
    assert answer.status == 200 and answer.headers["Cache-Control"] == "no-store"
    renewed = data(refresh(client, data(answer)["refresh_token"]))
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    for tokens in (data(answer), renewed):
        assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600
        assert send("POST", "/mcp", as_json=ping, authorization=f"Bearer {tokens['access_token']}").status == 200


def test_state_comes_back_with_the_code(send, register):
    done = send("POST", "/authorize", asking(register(), password=PASSWORD))
    uri, values = location(done)
    assert done.status == 302 and uri == CLAUDE
    assert values["state"] == "a&b=c" and values["code"]


@pytest.mark.parametrize("password", ["", "wrong", PASSWORD + " "])
def test_wrong_password(send, register, password):
    refused = send("POST", "/authorize", asking(register(), password=password))
    assert refused.status == 401 and "Location" not in refused.headers
    assert "Wrong password." in refused.body


def test_a_password_in_the_address_is_ignored(send, register):
    shown = send("GET", "/authorize?" + urlencode(asking(register(), password=PASSWORD)))
    assert shown.status == 200 and "Location" not in shown.headers


@pytest.mark.parametrize(
    "changes",
    [
        {"client_id": ""},
        {"client_id": "é.é"},
        {"redirect_uri": ""},
        {"redirect_uri": "https://evil.test/"},
        {"redirect_uri": "https://claude.com/api/mcp/auth_callback"},  # allowed, but not registered
        {"redirect_uri": "http://localhost/callback"},
    ],
)
def test_unknown_clients_and_addresses_are_never_redirected_to(send, register, changes):
    for method in ("GET", "POST"):
        form = asking(register(), password=PASSWORD) | changes
        refused = send(method, "/authorize?" + urlencode(form), form)
        assert refused.status == 400 and "Location" not in refused.headers


@pytest.mark.parametrize(
    "changes",
    [
        {"response_type": "token"},
        {"code_challenge_method": "plain"},
        {"code_challenge": ""},
        {"code_challenge": "é" * 43},
    ],
)
def test_pkce_is_required(send, register, changes):
    refused = send("POST", "/authorize", asking(register(), password=PASSWORD, **changes))
    assert location(refused) == (CLAUDE, {"error": "invalid_request", "state": "a&b=c"})


def test_claude_code_can_use_any_port(register, get_code, exchange):
    client = register("http://localhost/callback")
    address = "http://localhost:3118/callback"
    code = get_code(client, redirect_uri=address)
    assert exchange(client, code, redirect_uri="http://localhost:3119/callback").status == 400
    assert exchange(client, code, redirect_uri=address).status == 200


def test_sign_in_page_escapes_what_it_is_given(send, register):
    attack = '"><script>alert(1)</script>{{client_id}}'
    shown = send("GET", "/authorize?" + urlencode(asking(register(), state=attack)))
    assert "<script" not in shown.body
    assert "&quot;&gt;&lt;script&gt;" in shown.body


# Tokens


@pytest.mark.parametrize(
    "changes",
    [
        {"code": ""},
        {"code": "é.é"},
        {"code_verifier": ""},
        {"code_verifier": "w" * 50},
        {"redirect_uri": "https://claude.com/api/mcp/auth_callback"},
    ],
)
def test_bad_exchange_is_refused_without_using_up_the_code(register, get_code, exchange, changes):
    client = register()
    code = get_code(client)
    refused = exchange(client, code, **changes)
    assert (refused.status, data(refused)) == (400, {"error": "invalid_grant"})
    assert exchange(client, code).status == 200


def test_codes_and_refresh_tokens_work_once(register, get_code, exchange, refresh):
    client = register()
    code = get_code(client)
    token = data(exchange(client, code))["refresh_token"]
    assert refresh(client, token).status == 200
    for replay in (exchange(client, code), refresh(client, token)):
        assert (replay.status, data(replay)) == (400, {"error": "invalid_grant"})


def test_tokens_belong_to_one_client(register, get_code, exchange, refresh):
    client, other = register(), register()
    code = get_code(client)
    assert data(exchange(other, code)) == {"error": "invalid_grant"}
    token = data(exchange(client, code))["refresh_token"]
    assert data(refresh(other, token)) == {"error": "invalid_grant"}
    assert refresh("nobody", token).status == 401


def test_expired_and_mixed_up_tokens(app, send, register, exchange, refresh):
    client = register()
    client_id = app.tokens.read("client", client)["id"]
    old = app.tokens.issue("code", -1, client=client_id, redirect=CLAUDE, challenge=CHALLENGE)
    assert exchange(client, old).status == 400
    for kind, seconds in (("refresh", -1), ("access", 60)):
        assert data(refresh(client, app.tokens.issue(kind, seconds, client=client_id))) == {"error": "invalid_grant"}
    for kind, seconds in (("access", -1), ("refresh", 60), ("upload", 60), ("studio", 60)):
        token = app.tokens.issue(kind, seconds, client=client_id, episode="x")
        assert send("POST", "/mcp", authorization=f"Bearer {token}").status == 401


def test_unsupported_grant(send, register):
    refused = send("POST", "/token", {"grant_type": "client_credentials", "client_id": register()})
    assert (refused.status, data(refused)) == (400, {"error": "unsupported_grant_type"})


# Connector


@pytest.fixture
def access(app):
    return f"Bearer {app.tokens.issue('access', 60)}"


@pytest.mark.parametrize("header", ["", "Bearer", "Bearer ", "Bearer é.é", "Basic abc", "Bearer a.b.c"])
def test_mcp_refuses_malformed_tokens(send, header):
    assert send("POST", "/mcp", authorization=header).status == 401


def test_mcp_transport(send, access):
    assert send("GET", "/mcp", authorization=access).headers["Allow"] == "POST"
    assert send("DELETE", "/mcp", authorization=access).status == 405
    bad = send("POST", "/mcp", body=b"{", authorization=access)
    assert bad.status == 400 and data(bad)["error"]["code"] == -32700
    message = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    note = send("POST", "/mcp/", as_json=message, authorization=access)
    assert (note.status, note.body) == (202, "")


def test_mcp_answers_can_be_sent_even_with_lone_surrogates(send, access):
    for message in (
        {"id": 1, "method": "\ud800"},
        {"id": "\ud800", "method": "tools/call", "params": {"name": "\ud800"}},
    ):
        answer = send("POST", "/mcp", as_json={"jsonrpc": "2.0"} | message, authorization=access)
        assert answer.status == 200 and answer.body.encode()


def test_publishing_starts_once(send, access, make_episode, started, library):
    episode_id = make_episode()["id"]
    params = {"name": "publish_episode", "arguments": {"id": episode_id}}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    assert "hasn't been uploaded" in send("POST", "/mcp", as_json=message, authorization=access).body
    assert library.episode(episode_id)["status"] == "waiting for files"
    library.private.put(f"uploads/{episode_id}/audio.wav", b"audio", "audio/wav")
    for _ in range(2):
        assert '\\"processing\\"' in send("POST", "/mcp", as_json=message, authorization=access).body
    assert started == [episode_id]
    assert library.episode(episode_id)["status"] == "processing"


# Upload page


@pytest.fixture
def cookie(send):
    header = send("POST", "/studio", {"password": PASSWORD}).headers["Set-Cookie"]
    assert all(flag in header for flag in ("Secure", "HttpOnly", "SameSite=Strict"))
    return header.split(";")[0]


def test_studio_sign_in(send, cookie):
    assert 'action="/studio"' in send("GET", "/studio").body
    assert 'action="/studio"' in send("GET", "/studio", cookie="studio=é.é").body
    assert 'data-mode="studio"' in send("GET", "/studio", cookie=cookie).body
    for odd in ('a="\\012"', '{"a": 1}', "novalue"):
        assert 'data-mode="studio"' in send("GET", "/studio", cookie=f"{odd}; {cookie}").body
    refused = send("POST", "/studio", {"password": "wrong"})
    assert refused.status == 401 and "Set-Cookie" not in refused.headers


def test_studio_creates_and_publishes(send, cookie, started, library):
    details = {"title": "a", "description": "b", "audio_format": "wav", "cover_format": None}
    made = send("POST", "/api/episodes", as_json=details, cookie=cookie)
    assert made.status == 201 and list(data(made)["uploads"]) == ["audio"]
    episode = f"/api/episodes/{data(made)['id']}"
    assert data(send("GET", episode, cookie=cookie))["status"] == "waiting for files"
    assert data(send("POST", f"{episode}/links", as_json={"audio_format": "mp3"}, cookie=cookie))["uploads"]
    library.private.put(f"uploads/{data(made)['id']}/audio.mp3", b"audio", "audio/mpeg")
    assert data(send("POST", f"{episode}/publish", as_json={}, cookie=cookie))["status"] == "processing"
    assert started == [data(made)["id"]]


@pytest.mark.parametrize("body", [b"", b"{", b"[]", b"null", b"{}", b'{"title": "a"}', b'{"description": 5}'])
def test_api_explains_bad_requests(send, cookie, make_episode, body):
    for path in ("", f"/{make_episode()['id']}/links"):
        refused = send("POST", f"/api/episodes{path}", body=body, cookie=cookie)
        assert refused.status == 400 and data(refused)["error"]


def test_upload_link_only_opens_its_own_episode(app, send, make_episode, library):
    mine, other = make_episode()["id"], make_episode()["id"]
    address, _, token = app.upload_page(mine).partition("#")
    assert address == f"{ADDRESS}/upload" and token
    bearer = f"Bearer {token}"
    assert send("GET", f"/api/episodes/{mine}", authorization=bearer).status == 200
    library.private.put(f"uploads/{mine}/audio.wav", b"audio", "audio/wav")
    assert send("POST", f"/api/episodes/{mine}/publish", authorization=bearer).status == 200
    for method, path in (
        ("POST", ""),
        ("GET", f"/{other}"),
        ("POST", f"/{other}/publish"),
        ("POST", f"/{other}/links"),
        ("GET", f"/{mine}%2F..%2F{other}"),
    ):
        assert send(method, f"/api/episodes{path}", as_json={}, authorization=bearer).status == 401


def test_api_needs_a_session(send, app, access, make_episode):
    path = f"/api/episodes/{make_episode()['id']}"
    expired = app.tokens.issue("studio", -1)
    for headers in ({}, {"authorization": access}, {"cookie": f"studio={expired}"}, {"cookie": "studio="}):
        assert send("GET", path, **headers).status == 401


@pytest.mark.parametrize("episode_id", ["..", "%2e%2e%2fshow", "show.json", "0" * 16])
def test_api_refuses_unsafe_ids(send, cookie, episode_id):
    refused = send("GET", f"/api/episodes/{episode_id}", cookie=cookie)
    assert refused.status == 400 and "Nicolas" not in refused.body


# Everything else


def test_pages_have_safe_headers(send):
    for path in ("/upload", "/studio", "/authorize"):
        shown = send("GET", path)
        assert "{{" not in shown.body
        assert shown.headers["Cache-Control"] == "no-store"
        assert shown.headers["Referrer-Policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in shown.headers["Content-Security-Policy"]


@pytest.mark.parametrize("method, path", [("GET", "/"), ("GET", "/token"), ("PUT", "/studio"), ("GET", "/mcpx")])
def test_not_found(send, method, path):
    assert send(method, path).status == 404


def test_unexpected_errors_stay_private(send, app, cookie, monkeypatch, capsys):
    def fail(episode_id):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(app.library, "episode", fail)
    answer = send("GET", "/api/episodes/x", cookie=cookie)
    assert answer.status == 500 and "secret" not in answer.body
    assert "secret detail" in capsys.readouterr().err
