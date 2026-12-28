"""Episodes and their files, kept in two buckets.

The public bucket holds what listeners download: the feed, audio and covers.
The private bucket holds one JSON file per episode, the show's details, and
files waiting to be processed.
"""

import re
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from app.feed import build_feed, clean
from app.storage import NotFound

AUDIO_FORMATS = ("wav", "flac", "m4a", "mp3")
COVER_FORMATS = ("jpg", "png")
LANGUAGES = ("fr", "en")
UPLOAD_MINUTES = 60
GIB = 1024**3


class InvalidInput(ValueError):
    """A problem to explain to the person, in words they can act on."""


def now():
    return datetime.now(UTC).isoformat(timespec="seconds")


def check_text(name, value, limit):
    if not isinstance(value, str) or not clean(value):
        raise InvalidInput(f"The {name} is missing.")
    if len(value) > limit:
        raise InvalidInput(f"The {name} is longer than {limit} characters.")
    return clean(value)


def check_chapters(chapters):
    checked = []
    if not isinstance(chapters or [], list):
        raise InvalidInput("Chapters must be a list.")
    for chapter in chapters or []:
        start = chapter.get("start") if isinstance(chapter, dict) else None
        if isinstance(start, bool) or not isinstance(start, (int, float)) or not 0 <= start < 360000:
            raise InvalidInput("Each chapter needs a start time in seconds.")
        checked.append({"start": start, "title": check_text("chapter title", chapter.get("title"), 200)})
    starts = [c["start"] for c in checked]
    if starts != sorted(set(starts)):
        raise InvalidInput("Chapters must be in order, each with a different start time.")
    return checked


def check_format(name, value, allowed):
    value = str(value).lower().lstrip(".")
    value = {"jpeg": "jpg", "aac": "m4a", "mp4": "m4a"}.get(value, value)
    if value not in allowed:
        raise InvalidInput(f"The {name} must be one of: {', '.join(allowed)}.")
    return value


def check_files(audio_format, cover_format):
    """Return the names to store the uploaded files under. The cover is optional."""
    names = {"audio": f"audio.{check_format('audio format', audio_format, AUDIO_FORMATS)}"}
    if cover_format:
        names["cover"] = f"cover.{check_format('cover format', cover_format, COVER_FORMATS)}"
    return names


class Library:
    def __init__(self, public, private):
        self.public = public
        self.private = private
        self.rebuilding = threading.Lock()

    def show(self):
        return self.private.get_json("show.json")

    def episode(self, episode_id):
        if not re.fullmatch(r"[0-9a-f]{16}", str(episode_id)):
            raise InvalidInput("That episode doesn't exist.")
        try:
            return self.private.get_json(f"episodes/{episode_id}.json")
        except NotFound:
            raise InvalidInput("That episode doesn't exist.") from None

    def save(self, episode):
        self.private.put_json(f"episodes/{episode['id']}.json", episode)

    def episodes(self):
        names = [o["name"] for o in self.private.list("episodes/")]
        with ThreadPoolExecutor(16) as pool:
            found = [e for e in pool.map(self._read_if_there, names) if e]
        return sorted(found, key=lambda e: e.get("published_at") or e["created_at"], reverse=True)

    def _read_if_there(self, name):
        try:
            return self.private.get_json(name)
        except NotFound:  # deleted since it was listed
            return None

    def create(
        self, title, description, audio_format, language="fr", cover_format=None, chapters=None, audio_url=None
    ):
        if audio_url is not None and not re.fullmatch(r"https://[!-~]+", str(audio_url)):
            raise InvalidInput("The audio address must start with https:// and have no spaces or accents.")
        files = check_files(audio_format, cover_format)
        episode = {
            "id": secrets.token_hex(8),
            "title": check_text("title", title, 250),
            "description": check_text("description", description, 3500),
            "language": check_format("language", language, LANGUAGES),
            "chapters": check_chapters(chapters),
            "status": "waiting for files",
            "created_at": now(),
            "audio_source": files["audio"],
            "links": [],
        }
        if audio_url:
            episode["audio_url"] = audio_url
            del files["audio"]
        uploads = self._link_uploads(episode, files)
        self.save(episode)
        return episode, uploads

    def _link_uploads(self, episode, files):
        """Create upload links for the given files and note them on the episode."""
        uploads = {}
        for kind, name in files.items():
            episode[f"{kind}_source"] = name
            key = f"uploads/{episode['id']}/{name}"
            link_id, uploads[kind] = self.private.create_link(key, "ObjectWrite", UPLOAD_MINUTES)
            episode["links"].append(link_id)
        return uploads

    def new_links(self, episode_id, audio_format, cover_format=None):
        """Replace the upload links, for files chosen on the upload page."""
        episode = self.episode(episode_id)
        if episode["status"] not in ("waiting for files", "failed"):
            raise InvalidInput("This episode already has its files.")
        if not audio_format:
            raise InvalidInput("Choose an audio file.")
        files = check_files(audio_format, cover_format)
        self.close_links(episode)
        episode["links"] = []
        episode.pop("audio_url", None)
        episode.pop("cover_source", None)
        uploads = self._link_uploads(episode, files)
        self.save(episode)
        return uploads

    def close_links(self, episode):
        while episode.get("links"):
            self.private.delete_link(episode["links"][-1])
            episode["links"].pop()

    def check_uploads(self, episode):
        """Refuse to go on while a file is missing, so that it can still be sent."""
        for kind in ("audio", "cover"):
            name = episode.get(f"{kind}_source")
            if name and not (kind == "audio" and episode.get("audio_url")):
                try:
                    self.private.size(f"uploads/{episode['id']}/{name}")
                except NotFound:
                    raise InvalidInput(f"The {kind} file hasn't been uploaded yet.") from None

    def remove_uploads(self, episode_id):
        for item in list(self.private.list(f"uploads/{episode_id}/")):
            self.private.delete(item["name"])

    def update(self, episode_id, title=None, description=None, chapters=None):
        episode = self.episode(episode_id)
        if episode["status"] == "processing":
            raise InvalidInput("This episode is being processed. Try again when it's done.")
        if title is not None:
            episode["title"] = check_text("title", title, 250)
        if description is not None:
            episode["description"] = check_text("description", description, 3500)
        if chapters is not None:
            episode["chapters"] = check_chapters(chapters)
        self.save(episode)
        if episode["status"] == "published":
            self.rebuild_feed()
        return episode

    def delete(self, episode_id):
        episode = self.episode(episode_id)
        if episode["status"] == "processing":
            raise InvalidInput("This episode is being processed. Try again when it's done.")
        self.close_links(episode)
        self.private.delete(f"episodes/{episode_id}.json")
        if episode["status"] == "published":
            self.rebuild_feed()
        self.remove_uploads(episode_id)
        for item in list(self.public.list(f"{episode_id}-")):
            self.public.delete(item["name"])
        return episode

    def used_bytes(self):
        return sum(item["size"] for item in self.public.list())

    def rebuild_feed(self):
        feed_url, cover_url = self.public.public_url("feed.xml"), self.public.public_url("cover.jpg")
        # One at a time, so that an older list of episodes can't overwrite a newer one.
        with self.rebuilding:
            feed = build_feed(self.show(), self.episodes(), feed_url, cover_url)
            self.public.put("feed.xml", feed, "application/rss+xml; charset=utf-8", "max-age=300")
