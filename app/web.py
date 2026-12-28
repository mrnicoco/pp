"""Routes for the connector, its sign-in, and the upload page."""

import html
import json
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from app import auth, connector
from app.auth import DAY, HOUR, MINUTE
from app.library import UPLOAD_MINUTES, InvalidInput

PAGES = Path(__file__).parent / "pages"


@dataclass
class Request:
    method: str
    url: str
    headers: dict = field(default_factory=dict)  # lower-case names
    body: bytes = b""

    @property
    def path(self):
        return urlsplit(self.url).path.rstrip("/") or "/"

    @property
    def query(self):
        return {k: v[0] for k, v in parse_qs(urlsplit(self.url).query).items()}

    @property
    def form(self):
        return {k: v[0] for k, v in parse_qs(self.body.decode("utf-8", "replace")).items()}

    @property
    def json(self):
        try:
            value = json.loads(self.body)
        except ValueError:
            value = None
        if not isinstance(value, dict):
            raise InvalidInput("The request must be a JSON object.")
        return value

    @property
    def address(self):
        """The visitor's address. Caddy sets this header, and ignores one sent by the visitor."""
        return self.headers.get("x-forwarded-for", "").rpartition(",")[2].strip()

    @property
    def bearer(self):
        kind, _, token = self.headers.get("authorization", "").partition(" ")
        return token.strip() if kind.lower() == "bearer" else ""

    @property
    def cookies(self):
        # http.cookies gives up on every cookie when it dislikes one of them.
        pairs = (part.strip().partition("=") for part in self.headers.get("cookie", "").split(";"))
        return {name: value for name, _, value in pairs}


@dataclass
class Response:
    status: int = 200
    body: str = ""
    headers: dict = field(default_factory=dict)


def as_json(value, status=200, **headers):
    # Escaped to ASCII, because JSON can hold lone surrogates that UTF-8 can't.
    return Response(
        status,
        json.dumps(value),
        {"Content-Type": "application/json", "Cache-Control": "no-store", **headers},
    )


def page(name, status=200, form_targets="'self'", **values):
    text = (PAGES / name).read_text(encoding="utf-8")
    text = text.replace("{{style}}", (PAGES / "style.css").read_text(encoding="utf-8"))
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", html.escape(str(value), quote=True))
    policy = (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; "
        f"connect-src 'self' https://*.oraclecloud.com; form-action {form_targets}; "
        "frame-ancestors 'none'; base-uri 'none'"
    )
    return Response(
        status,
        text,
        {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-store",
            "Content-Security-Policy": policy,
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


class App:
    def __init__(self, library, start_publish_job, address, signing_key, password_hash):
        self.library = library
        self.start_publish_job = start_publish_job
        self.address = address.rstrip("/")
        self.password_hash = password_hash
        self.guesses = auth.Guesses()
        self.starting = threading.Lock()
        self.tokens = auth.Tokens(signing_key, library.private)
        self.tools = connector.Tools(library, self.start_publishing, self.upload_page)

    def handle(self, request):
        try:
            return self.route(request)
        except InvalidInput as error:
            return as_json({"error": str(error)}, 400)
        except Exception:
            traceback.print_exc()
            return as_json({"error": "Something went wrong. Details are in the server's log."}, 500)

    def route(self, request):
        path, method = request.path, request.method.upper()
        if path == "/mcp":
            return self.mcp(request)
        if path.startswith("/.well-known/oauth-protected-resource"):
            return as_json({"resource": f"{self.address}/mcp", "authorization_servers": [self.address]})
        if path == "/.well-known/oauth-authorization-server":
            return as_json(self.metadata())
        if path == "/register" and method == "POST":
            return self.register(request)
        if path == "/authorize" and method in ("GET", "POST"):
            return self.authorize(request)
        if path == "/token" and method == "POST":
            return self.token(request)
        if path == "/studio" and method in ("GET", "POST"):
            return self.studio(request)
        if path == "/upload" and method == "GET":
            return page("upload.html", mode="upload")
        if path.startswith("/api/episodes"):
            return self.api(request, path.split("/")[3:])
        return as_json({"error": "Not found"}, 404)

    # Publishing

    def start_publishing(self, episode_id):
        with self.starting:  # so that asking twice doesn't process an episode twice
            episode = self.library.episode(episode_id)
            if episode["status"] in ("processing", "published"):
                return episode
            self.library.check_uploads(episode)
            episode |= {"status": "processing", "error": None}
            self.library.save(episode)
        self.start_publish_job(episode_id)
        return episode

    def upload_page(self, episode_id):
        # After "#", so that the link's secret never reaches a server log.
        token = self.tokens.issue("upload", UPLOAD_MINUTES * MINUTE, episode=episode_id)
        return f"{self.address}/upload#{token}"

    # Claude's connector

    def mcp(self, request):
        if not self.tokens.read("access", request.bearer):
            where = f'Bearer resource_metadata="{self.address}/.well-known/oauth-protected-resource"'
            return as_json({"error": "invalid_token"}, 401, **{"WWW-Authenticate": where})
        if request.method.upper() != "POST":
            return as_json({"error": "Use POST"}, 405, Allow="POST")
        try:
            message = json.loads(request.body)
        except ValueError:
            return as_json(connector.failure(None, -32700, "Invalid JSON"), 400)
        result = connector.answer(message, self.tools)
        return Response(202) if result is None else as_json(result)

    def metadata(self):
        return {
            "issuer": self.address,
            "authorization_endpoint": f"{self.address}/authorize",
            "token_endpoint": f"{self.address}/token",
            "registration_endpoint": f"{self.address}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
        }

    def register(self, request):
        try:
            asked = json.loads(request.body)
            redirects = asked["redirect_uris"]
            valid = bool(redirects) and all(auth.allowed_redirect(uri) for uri in redirects)
        except (ValueError, KeyError, TypeError):
            valid = False
        if not valid:
            return as_json({"error": "invalid_redirect_uri"}, 400)
        client = self.tokens.issue("client", 3650 * DAY, redirects=redirects)
        return as_json(
            {
                "client_id": client,
                "redirect_uris": redirects,
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
            201,
        )

    def authorize(self, request):
        given = request.query if request.method.upper() == "GET" else request.form
        client = self.tokens.read("client", given.get("client_id"))
        redirect = given.get("redirect_uri", "")
        known = client and auth.allowed_redirect(redirect)
        if not known or not any(auth.same_redirect(r, redirect) for r in client["redirects"]):
            return page("message.html", 400, message="This sign-in link isn't valid. Start again from Claude.")
        challenge = given.get("code_challenge", "")
        supported = given.get("response_type") == "code" and given.get("code_challenge_method") == "S256"
        if not supported or not auth.valid_challenge(challenge):
            return self.redirect(redirect, error="invalid_request", state=given.get("state"))
        problem = ""
        if request.method.upper() == "POST":
            problem = self.guesses.check(request.address, given.get("password", ""), self.password_hash)
            if not problem:
                code = self.tokens.issue(
                    "code", 5 * MINUTE, client=client["id"], redirect=redirect, challenge=challenge
                )
                return self.redirect(redirect, code=code, state=given.get("state"))
        parts = urlsplit(redirect)
        keep = ("client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "state")
        # Browsers apply form-action to the redirect that follows the form too.
        return page(
            "sign-in.html",
            401 if problem else 200,
            form_targets=f"'self' {parts.scheme}://{parts.netloc}",
            action="/authorize",
            problem=problem,
            reason=f"{parts.hostname} is asking to publish, edit and delete episodes of your podcast.",
            **{key: given.get(key, "") for key in keep},
        )

    def redirect(self, uri, **values):
        query = urlencode({k: v for k, v in values.items() if v})
        return Response(302, "", {"Location": f"{uri}?{query}", "Cache-Control": "no-store"})

    def token(self, request):
        given = request.form
        client = self.tokens.read("client", given.get("client_id"))
        grant = given.get("grant_type")
        if not client:
            return as_json({"error": "invalid_client"}, 401)
        if grant == "authorization_code":
            claims = self.tokens.read("code", given.get("code"))
            valid = (
                claims
                and claims["client"] == client["id"]
                and claims["redirect"] == given.get("redirect_uri")
                and auth.pkce_matches(given.get("code_verifier"), claims["challenge"])
            )
        elif grant == "refresh_token":
            claims = self.tokens.read("refresh", given.get("refresh_token"))
            valid = claims and claims["client"] == client["id"]
        else:
            return as_json({"error": "unsupported_grant_type"}, 400)
        if not valid or not self.tokens.use_once(claims):
            return as_json({"error": "invalid_grant"}, 400)
        return as_json(
            {
                "access_token": self.tokens.issue("access", HOUR, client=client["id"]),
                "token_type": "Bearer",
                "expires_in": HOUR,
                "refresh_token": self.tokens.issue("refresh", 90 * DAY, client=client["id"]),
            }
        )

    # The upload page

    def studio(self, request):
        if request.method.upper() == "GET":
            if self.tokens.read("studio", request.cookies.get("studio")):
                return page("upload.html", mode="studio")
            problem = ""
        elif not (
            problem := self.guesses.check(request.address, request.form.get("password", ""), self.password_hash)
        ):
            token = self.tokens.issue("studio", 12 * HOUR)
            cookie = f"studio={token}; Path=/; Max-Age={12 * HOUR}; Secure; HttpOnly; SameSite=Strict"
            return Response(303, "", {"Location": "/studio", "Set-Cookie": cookie, "Cache-Control": "no-store"})
        empty = dict.fromkeys(
            ("client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "state"), ""
        )
        return page(
            "sign-in.html",
            401 if problem else 200,
            action="/studio",
            problem=problem,
            reason="Sign in to add an episode.",
            **empty,
        )

    def api(self, request, parts):
        """/api/episodes, /api/episodes/ID, /api/episodes/ID/publish or /links"""
        method = request.method.upper()
        episode_id = parts[0] if parts else None
        owner = self.tokens.read("studio", request.cookies.get("studio"))
        upload = self.tokens.read("upload", request.bearer)
        if not owner and not (upload and episode_id == upload["episode"]):
            return as_json({"error": "Your session has expired. Open the page again."}, 401)
        if method == "POST" and not parts:
            given = request.json
            required = {k: given.get(k) or "" for k in ("title", "description", "audio_format")}
            optional = {k: given[k] for k in ("language", "cover_format", "chapters") if given.get(k)}
            episode, uploads = self.library.create(**required, **optional)
            return as_json({"id": episode["id"], "uploads": uploads}, 201)
        if method == "GET" and len(parts) == 1:
            return as_json(connector.summary(self.library.episode(episode_id)))
        if method == "POST" and parts[1:] == ["links"]:
            given = request.json
            uploads = self.library.new_links(episode_id, given.get("audio_format"), given.get("cover_format"))
            return as_json({"id": episode_id, "uploads": uploads})
        if method == "POST" and parts[1:] == ["publish"]:
            return as_json(connector.summary(self.start_publishing(episode_id)))
        return as_json({"error": "Not found"}, 404)
