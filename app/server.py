"""Runs the connector and upload page, and processes episodes one at a time.

Caddy sits in front of this and provides HTTPS.
"""

import logging
import os
import queue
import threading
from urllib.parse import quote

import waitress

from app.library import Library
from app.publish import publish
from app.storage import Bucket, connect
from app.web import App, Request

log = logging.getLogger("podcast")
MAX_BODY = 1024 * 1024
REASONS = {200: "OK", 201: "Created", 202: "Accepted", 302: "Found", 303: "See Other"}


class Publisher:
    """Processes episodes in the background, so requests return at once."""

    def __init__(self, library):
        self.library = library
        self.waiting = queue.Queue()

    def start(self):
        # Pick up episodes that a restart interrupted.
        for episode in self.library.episodes():
            if episode["status"] == "processing":
                self.add(episode["id"])
        threading.Thread(target=self.run, daemon=True).start()

    def add(self, episode_id):
        self.waiting.put(episode_id)

    def run(self):
        while True:
            episode_id = self.waiting.get()
            try:
                episode = publish(self.library, episode_id)
                log.info("episode %s: %s", episode_id, episode["status"])
            except Exception:
                log.exception("episode %s could not be processed", episode_id)


def wsgi(app):
    def handle(environ, start_response):
        headers = {k[5:].replace("_", "-").lower(): v for k, v in environ.items() if k.startswith("HTTP_")}
        # The server already decoded the path, so "?" in it must not start a query.
        path, query = quote(environ["PATH_INFO"], encoding="latin-1"), environ.get("QUERY_STRING")
        url = f"{path}?{query}" if query else path
        body = environ["wsgi.input"].read()
        answer = app.handle(Request(environ["REQUEST_METHOD"], url, headers, body))
        start_response(f"{answer.status} {REASONS.get(answer.status, 'Error')}", list(answer.headers.items()))
        return [answer.body.encode()]

    return handle


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    settings = os.environ
    client = connect()
    where = (settings["NAMESPACE"], settings["REGION"])
    library = Library(
        Bucket(client, where[0], settings["PUBLIC_BUCKET"], where[1]),
        Bucket(client, where[0], settings["PRIVATE_BUCKET"], where[1]),
    )
    publisher = Publisher(library)
    publisher.start()
    library.rebuild_feed()
    app = App(library, publisher.add, settings["ADDRESS"], settings["SIGNING_KEY"], settings["PASSWORD_HASH"])
    waitress.serve(wsgi(app), host="127.0.0.1", port=8080, threads=8, max_request_body_size=MAX_BODY)


if __name__ == "__main__":
    main()
