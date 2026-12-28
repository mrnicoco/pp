"""Turns uploaded files into a published episode."""

import http.client
import ipaddress
import os
import secrets
import socket
import ssl
import tempfile
import traceback
from urllib.parse import quote, urljoin, urlsplit

from app.library import GIB, InvalidInput, now
from app.media import prepare_audio, prepare_cover
from app.storage import NotFound

MAX_UPLOAD = 2 * GIB
MAX_DOWNLOAD = 500 * 1024**2
MAX_COVER = 20 * 1024**2
READ_MINUTES = 6 * 60  # a small server can need more than an hour for a long episode


def _public_address(host):
    """Resolve a host, refusing addresses inside the server's own network."""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        raise InvalidInput("The audio address couldn't be found.") from None
    if not all(ipaddress.ip_address(address).is_global for address in found):
        raise InvalidInput("The audio address isn't on the public internet.")
    # IPv4 first, because the server may have no IPv6 connection.
    return min(found, key=lambda address: ipaddress.ip_address(address).version)


class _PinnedConnection(http.client.HTTPSConnection):
    """Connects to an address that was already checked, not to a new lookup."""

    def __init__(self, host, address):
        super().__init__(host, 443, timeout=60, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        plain = socket.create_connection((self.address, 443), self.timeout)
        self.sock = self._context.wrap_socket(plain, server_hostname=self.host)


def download(url, path):
    here, following = "", url
    for _ in range(5):
        try:
            here = urljoin(here, following)
            parts = urlsplit(here)
            normal = parts.scheme == "https" and parts.port in (None, 443) and parts.hostname
        except ValueError:
            normal = False
        if not normal:
            raise InvalidInput("The audio address must be a normal https:// address.")
        connection = _PinnedConnection(parts.hostname, _public_address(parts.hostname))
        try:
            target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            connection.request("GET", target)
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                # Some servers send spaces or accents here, as raw bytes that Python reads as Latin-1.
                location = response.headers.get("location", "")
                following = quote(location, safe="!#$%&'()*+,/:;=?@[]~", encoding="latin-1")
                continue
            if response.status != 200:
                raise InvalidInput(f"The audio address answered with error {response.status}.")
            size = 0
            with open(path, "wb") as handle:
                while chunk := response.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:
                        raise InvalidInput("Audio fetched from an address can't be larger than 500 MB.")
                    handle.write(chunk)
            if response.length:
                raise InvalidInput("The audio download was cut off before the end.")
            return
        except (OSError, http.client.HTTPException):
            raise InvalidInput("The audio couldn't be downloaded from that address.") from None
        finally:
            connection.close()
    raise InvalidInput("The audio address redirects too many times.")


def _uploaded_size(library, key, kind):
    try:
        return library.private.size(key)
    except NotFound:
        raise InvalidInput(f"The {kind} file hasn't been uploaded yet.") from None


def _publish(library, episode, folder):
    show = library.show()
    uploads = f"uploads/{episode['id']}"
    cover = None
    if episode.get("cover_source"):
        key = f"{uploads}/{episode['cover_source']}"
        if _uploaded_size(library, key, "cover") > MAX_COVER:
            raise InvalidInput("The cover file is larger than 20 MB.")
        original = os.path.join(folder, "original-cover")
        with open(original, "wb") as handle:
            handle.write(library.private.get(key))
        cover = prepare_cover(original, folder)

    if episode.get("audio_url"):
        source = os.path.join(folder, "original-audio")
        download(episode["audio_url"], source)
    else:
        key = f"{uploads}/{episode['audio_source']}"
        if _uploaded_size(library, key, "audio") > MAX_UPLOAD:
            raise InvalidInput("The audio file is larger than 2 GB.")
        # ffmpeg reads the file straight from storage, because it can be large.
        link_id, source = library.private.create_link(key, "ObjectRead", READ_MINUTES)
        episode.setdefault("links", []).append(link_id)
        library.save(episode)
    audio, kind, details = prepare_audio(source, folder, episode, show)

    size = os.path.getsize(audio)
    limit = show["max_storage_gb"]
    if library.used_bytes() + size + (os.path.getsize(cover) if cover else 0) > limit * GIB:
        raise InvalidInput(f"The podcast would use more than its {limit} GB of storage. Delete an episode first.")

    # A new name each time, so that no one is served an old copy.
    version = secrets.token_hex(4)
    name = f"{episode['id']}-{version}{os.path.splitext(audio)[1]}"
    with open(audio, "rb") as handle:
        library.public.put(name, handle, kind, "public, max-age=31536000, immutable")
    if cover:
        cover_name = f"{episode['id']}-{version}.jpg"
        with open(cover, "rb") as handle:
            library.public.put(cover_name, handle, "image/jpeg", "public, max-age=31536000, immutable")
        episode["cover_url"] = library.public.public_url(cover_name)
    episode["audio"] = {
        "url": library.public.public_url(name),
        "type": kind,
        "bytes": size,
        "seconds": round(details["seconds"], 2),
        "kbps": round(details["bitrate"] / 1000),
        "codec": details["codec"],
    }
    episode |= {"status": "published", "error": None, "published_at": now()}


def _clean_up(library, episode):
    """Close the links and remove the public files of an episode that failed."""
    for key in ("audio", "cover_url", "published_at"):
        episode.pop(key, None)
    try:
        library.close_links(episode)
        for item in list(library.public.list(f"{episode['id']}-")):
            library.public.delete(item["name"])
    except Exception:
        traceback.print_exc()


def publish(library, episode_id):
    episode = library.episode(episode_id)
    if episode["status"] != "processing":
        return episode
    try:
        # From here on, the upload links can no longer replace the files.
        library.close_links(episode)
        with tempfile.TemporaryDirectory() as folder:
            _publish(library, episode, folder)
        library.close_links(episode)
        library.save(episode)
        library.rebuild_feed()
    except Exception as error:
        if not isinstance(error, InvalidInput):
            traceback.print_exc()
        problem = str(error) if isinstance(error, InvalidInput) else "Something went wrong while processing the files."
        _clean_up(library, episode)
        episode |= {"status": "failed", "error": problem}
        library.save(episode)
        return episode
    try:
        library.remove_uploads(episode_id)
    except Exception:  # the episode is public, so leftover uploads don't make it a failure
        traceback.print_exc()
    return episode
