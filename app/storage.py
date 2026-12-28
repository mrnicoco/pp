"""The few Oracle Object Storage operations this project needs."""

import json
import os
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import oci
from oci.object_storage.models import CreatePreauthenticatedRequestDetails


class NotFound(Exception):
    pass


class AlreadyExists(Exception):
    pass


def connect():
    """Return a client for the server's own identity: a key if it has one, or else that of an Oracle server."""
    config, options = {"region": os.environ["REGION"]}, {}
    if os.environ.get("ORACLE_USER"):
        for name in ("tenancy", "user", "fingerprint", "key_file"):
            config[name] = os.environ[f"ORACLE_{name.upper()}"]
    else:
        options["signer"] = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
    return oci.object_storage.ObjectStorageClient(config, retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY, **options)


class Bucket:
    def __init__(self, client, namespace, name, region):
        self.client = client
        self.where = (namespace, name)
        self.host = f"https://objectstorage.{region}.oraclecloud.com"
        self.base = f"{self.host}/n/{quote(namespace, safe='')}/b/{quote(name, safe='')}"

    def public_url(self, key):
        return f"{self.base}/o/{quote(key, safe='')}"

    def _call(self, operation, *args, **options):
        try:
            return getattr(self.client, operation)(*self.where, *args, **options)
        except oci.exceptions.ServiceError as error:
            kind = {404: NotFound, 412: AlreadyExists}.get(error.status)
            if kind:
                raise kind(*args[:1]) from None
            raise

    def get(self, key):
        return self._call("get_object", key).data.content

    def get_json(self, key):
        return json.loads(self.get(key))

    def size(self, key):
        return int(self._call("head_object", key).headers["content-length"])

    def put(self, key, data, content_type, cache_control=None, only_if_new=False):
        """Upload bytes, or a file opened in binary mode."""
        options = {"content_type": content_type}
        if cache_control:
            options["cache_control"] = cache_control
        if only_if_new:
            options["if_none_match"] = "*"
        self._call("put_object", key, data, **options)

    def put_json(self, key, value, **options):
        body = json.dumps(value, ensure_ascii=False, indent=2).encode()
        self.put(key, body, "application/json", **options)

    def delete(self, key):
        try:
            self._call("delete_object", key)
        except NotFound:
            pass

    def list(self, prefix=""):
        """Yield {"name", "size"} for every object under a prefix."""
        start = None
        while True:
            page = self._call("list_objects", prefix=prefix, start=start, fields="name,size", limit=1000).data
            for item in page.objects:
                yield {"name": item.name, "size": item.size}
            start = page.next_start_with
            if not start:
                return

    def create_link(self, key, access, minutes):
        """Create a temporary link to one object. Returns (id, url)."""
        details = CreatePreauthenticatedRequestDetails(
            name=f"{access}-{key}"[:200],
            object_name=key,
            access_type=access,
            time_expires=datetime.now(UTC) + timedelta(minutes=minutes),
        )
        link = self._call("create_preauthenticated_request", details).data
        return link.id, self.host + link.access_uri

    def delete_link(self, link_id):
        try:
            self._call("delete_preauthenticated_request", link_id)
        except NotFound:
            pass
