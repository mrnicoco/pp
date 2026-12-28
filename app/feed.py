"""Builds the podcast feed."""

import html
import re
from datetime import datetime
from email.utils import format_datetime
from xml.etree import ElementTree as ET

ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM = "http://www.w3.org/2005/Atom"
CONTENT = "http://purl.org/rss/1.0/modules/content/"
for _prefix, _uri in (("itunes", ITUNES), ("atom", ATOM), ("content", CONTENT)):
    ET.register_namespace(_prefix, _uri)

# Apple requires AI-generated content to be disclosed for the show and for
# every episode, so this is added here and can't be forgotten.
DISCLOSURE = {
    "fr": "Contenu créé avec l'intelligence artificielle, y compris les voix.",
    "en": "Created with artificial intelligence, including the voices.",
}

# Characters that XML 1.0 can't contain, even escaped.
_INVALID = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def clean(text):
    return _INVALID.sub("", text or "").strip()


def disclosure(language):
    return DISCLOSURE.get(language.lower().split("-")[0], DISCLOSURE["en"])


def with_disclosure(text, language):
    text, line = clean(text), disclosure(language)
    return text if line in text else f"{text}\n\n{line}".strip()


def timestamp(seconds):
    seconds = int(seconds)
    hours, minutes, rest = seconds // 3600, seconds // 60 % 60, seconds % 60
    return f"{hours}:{minutes:02}:{rest:02}" if hours else f"{minutes:02}:{rest:02}"


def episode_notes(episode, language):
    text = clean(episode["description"])
    if episode.get("chapters"):
        lines = [f"{timestamp(c['start'])} {clean(c['title'])}" for c in episode["chapters"]]
        text += "\n\n" + "\n".join(lines)
    return with_disclosure(text, language)


def as_html(text):
    paragraphs = re.split(r"\n\s*\n", text)
    return "".join(
        "<p>{}</p>".format(html.escape(p, quote=False).replace("\n", "<br/>")) for p in paragraphs
    )


def build_feed(show, episodes, feed_url, default_cover_url):
    """Return the RSS document. Only published episodes are included."""
    language = show["language"]
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")

    def add(parent, tag, text=None, **attributes):
        element = ET.SubElement(parent, tag, attributes)
        element.text = clean(text) if text is not None else None
        return element

    show_text = with_disclosure(show["description"], language)
    add(channel, "title", show["title"])
    add(channel, "link", show.get("link") or feed_url)
    add(channel, f"{{{ATOM}}}link", href=feed_url, rel="self", type="application/rss+xml")
    add(channel, "description", show_text)
    add(channel, "language", language)
    add(channel, f"{{{ITUNES}}}author", show["author"])
    add(channel, f"{{{ITUNES}}}image", href=default_cover_url)
    add(channel, f"{{{ITUNES}}}explicit", "true" if show.get("explicit") else "false")
    add(channel, f"{{{ITUNES}}}type", "episodic")
    category = ET.SubElement(channel, f"{{{ITUNES}}}category", {"text": show["category"]})
    if show.get("subcategory"):
        ET.SubElement(category, f"{{{ITUNES}}}category", {"text": show["subcategory"]})

    published = [e for e in episodes if e.get("status") == "published"]
    for episode in sorted(published, key=lambda e: e["published_at"], reverse=True):
        item = add(channel, "item")
        notes = episode_notes(episode, episode.get("language") or language)
        add(item, "title", episode["title"])
        add(item, "guid", episode["id"], isPermaLink="false")
        add(item, "pubDate", format_datetime(datetime.fromisoformat(episode["published_at"])))
        add(item, "description", notes)
        add(item, f"{{{CONTENT}}}encoded", as_html(notes))
        audio = episode["audio"]
        add(item, "enclosure", url=audio["url"], length=str(audio["bytes"]), type=audio["type"])
        add(item, f"{{{ITUNES}}}duration", str(round(audio["seconds"])))
        add(item, f"{{{ITUNES}}}image", href=episode.get("cover_url") or default_cover_url)
        add(item, f"{{{ITUNES}}}explicit", "true" if show.get("explicit") else "false")
        add(item, f"{{{ITUNES}}}episodeType", "full")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="utf-8")
