import json
from urllib.parse import urlencode

import pytest

from app.auth import hash_password
from app.web import App, Request
from tests.fakes import make_library

ADDRESS = "https://podcast.test"
PASSWORD = "mot de passe très long"
PASSWORD_HASH = hash_password(PASSWORD)


@pytest.fixture
def library():
    return make_library()


@pytest.fixture
def make_episode(library):
    """Create an episode, and mark it published when given a publication time."""

    def make(title="Les ponts", published_at=None, **given):
        given = {"description": "Pourquoi ils tiennent.", "audio_format": "wav"} | given
        episode, _ = library.create(title, **given)
        if published_at:
            url = library.public.public_url(f"{episode['id']}-1.m4a")
            audio = {"url": url, "type": "audio/x-m4a", "bytes": 5, "seconds": 61.6}
            episode |= {"status": "published", "published_at": published_at, "audio": audio}
            library.public.put(f"{episode['id']}-1.m4a", b"audio", "audio/x-m4a")
            library.save(episode)
        return episode

    return make


@pytest.fixture
def started():
    """The ids of the episodes sent for processing."""
    return []


@pytest.fixture
def app(library, started):
    return App(library, started.append, ADDRESS, "signing key", PASSWORD_HASH)


@pytest.fixture
def send(app):
    """Send a request with a form, JSON or raw body. Other keywords are headers."""

    def send(method, url, form=None, as_json=None, body=b"", **headers):
        if form is not None:
            body = urlencode(form).encode()
        if as_json is not None:
            body = json.dumps(as_json).encode()
        return app.handle(Request(method, url, headers, body))

    return send
