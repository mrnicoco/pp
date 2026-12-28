import io
import threading

import pytest

from app import server
from app.server import Publisher, wsgi
from app.web import Response


class Echo:
    def __init__(self, response=None):
        self.response = response or Response(200, "é", {"X-Test": "1"})

    def handle(self, request):
        self.request = request
        return self.response


def serve(app, path="/", **environ):
    seen = []
    base = {"REQUEST_METHOD": "GET", "PATH_INFO": path, "wsgi.input": io.BytesIO(b"body")}
    body = b"".join(wsgi(app)(base | environ, lambda *given: seen.extend(given)))
    return seen[0], seen[1], body


def test_wsgi_passes_the_request_on():
    app = Echo()
    answer = serve(app, "/token", REQUEST_METHOD="POST", QUERY_STRING="a=%26&b=1", HTTP_AUTHORIZATION="Bearer x")
    assert answer == ("200 OK", [("X-Test", "1")], "é".encode())
    request = app.request
    assert (request.method, request.path, request.body) == ("POST", "/token", b"body")
    assert request.query == {"a": "&", "b": "1"}
    assert request.bearer == "x"


@pytest.mark.parametrize("path", ["/authorize?client_id=x", "/authorize#x", "/caf\xc3\xa9", "/a b"])
def test_wsgi_keeps_a_decoded_path_whole(path):
    app = Echo()
    serve(app, path)
    assert app.request.query == {}
    assert app.request.path not in ("/authorize", "/caf", "/a")


@pytest.mark.parametrize("status, line", [(201, "201 Created"), (302, "302 Found"), (404, "404 Error")])
def test_wsgi_status(status, line):
    assert serve(Echo(Response(status)))[0] == line


def test_wsgi_with_the_real_app(app):
    status, headers, body = serve(app, "/.well-known/oauth-protected-resource/mcp")
    assert status == "200 OK" and ("Content-Type", "application/json") in headers and b"/mcp" in body


def test_publisher_resumes_and_survives_a_failure(library, make_episode, monkeypatch):
    make_episode("waiting")
    interrupted = make_episode("interrupted")
    library.save(interrupted | {"status": "processing"})
    published, done = [], threading.Event()

    def publish(given, episode_id):
        assert given is library
        published.append(episode_id)
        if episode_id == "last":
            done.set()
        if len(published) == 1:
            raise RuntimeError("storage is down")
        return {"status": "published"}

    monkeypatch.setattr(server, "publish", publish)
    publisher = Publisher(library)
    publisher.start()
    publisher.add("last")
    assert done.wait(5)
    assert published == [interrupted["id"], "last"]
