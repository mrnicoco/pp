"""In-memory stand-ins for Oracle Object Storage."""

import copy
import json

from app.library import Library
from app.storage import AlreadyExists, NotFound

SHOW = {
    "title": "Nicoco Show",
    "author": "Nicolas",
    "description": "La tech et l'ingénierie.",
    "language": "fr",
    "category": "Technology",
    "max_storage_gb": 9,
}


class FakeBucket:
    """Has the public methods of app.storage.Bucket.

    For tests: `objects` maps key to bytes, `details` maps key to the content
    type and cache control, and `links` maps the id of each open link to its
    key, access, minutes and url. `deleted_links` lists the ids of closed links.
    """

    def __init__(self, name):
        self.name = name
        self.host = "https://objectstorage.test"
        self.objects = {}
        self.details = {}
        self.links = {}
        self.deleted_links = []
        self._link_count = 0

    def public_url(self, key):
        return f"{self.host}/{self.name}/{key}"

    def get(self, key):
        if key not in self.objects:
            raise NotFound(key)
        return self.objects[key]

    def get_json(self, key):
        return json.loads(self.get(key))

    def size(self, key):
        return len(self.get(key))

    def put(self, key, data, content_type, cache_control=None, only_if_new=False):
        if only_if_new and key in self.objects:
            raise AlreadyExists(key)
        self.objects[key] = data if isinstance(data, bytes) else data.read()
        self.details[key] = {"content_type": content_type, "cache_control": cache_control}

    def put_json(self, key, value, **options):
        self.put(key, json.dumps(value, ensure_ascii=False, indent=2).encode(), "application/json", **options)

    def delete(self, key):
        self.objects.pop(key, None)
        self.details.pop(key, None)

    def list(self, prefix=""):
        for key in sorted(self.objects):
            if key.startswith(prefix):
                yield {"name": key, "size": len(self.objects[key])}

    def create_link(self, key, access, minutes):
        self._link_count += 1
        link_id = f"{self.name}-link-{self._link_count}"
        url = f"{self.host}/p/{link_id}/{key}"
        self.links[link_id] = {"key": key, "access": access, "minutes": minutes, "url": url}
        return link_id, url

    def delete_link(self, link_id):
        if self.links.pop(link_id, None):
            self.deleted_links.append(link_id)


def make_library(**show):
    """Return a Library on two empty buckets, with a show.json. Keywords change the show's details."""
    library = Library(FakeBucket("public"), FakeBucket("private"))
    library.private.put_json("show.json", copy.deepcopy(SHOW) | show)
    return library
