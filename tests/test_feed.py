from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import pytest

from app.feed import ATOM, CONTENT, DISCLOSURE, ITUNES, as_html, build_feed, timestamp, with_disclosure
from tests.fakes import SHOW

FEED, COVER = "https://files.test/feed.xml", "https://files.test/cover.jpg"
ODD = "R&D <b>\"l'été\"</b> ]]> 🎧\x00\x0b\ud800\ufffe fin"
ODD_CLEAN = "R&D <b>\"l'été\"</b> ]]> 🎧 fin"


def episode(**changes):
    return {
        "id": "0123456789abcdef",
        "title": "Les ponts",
        "description": "Pourquoi ils tiennent.",
        "language": "fr",
        "status": "published",
        "published_at": "2026-01-02T03:04:05+00:00",
        "audio": {"url": "https://files.test/a.m4a", "type": "audio/x-m4a", "bytes": 1234, "seconds": 61.6},
    } | changes


def channel(*episodes, **show):
    raw = build_feed(SHOW | show, episodes, FEED, COVER)
    assert raw.count(b"<?xml") == 1
    return ET.fromstring(raw).find("channel")


def itunes(element, name):
    return element.find(f"{{{ITUNES}}}{name}")


def test_show_details():
    show = channel(subcategory="", explicit=False)
    assert show.findtext("title") == "Nicoco Show"
    assert show.findtext("link") == FEED
    assert show.findtext("language") == "fr"
    assert show.find(f"{{{ATOM}}}link").attrib == {"href": FEED, "rel": "self", "type": "application/rss+xml"}
    assert itunes(show, "author").text == "Nicolas"
    assert itunes(show, "image").get("href") == COVER
    assert itunes(show, "explicit").text == "false"
    assert itunes(show, "category").get("text") == "Technology"
    assert len(itunes(show, "category")) == 0


def test_subcategory_is_nested():
    show = channel(category="Education", subcategory="Courses")
    assert itunes(itunes(show, "category"), "category").get("text") == "Courses"


def test_episode_details():
    item = channel(episode()).find("item")
    assert item.find("guid").attrib == {"isPermaLink": "false"}
    assert item.find("enclosure").attrib == {
        "url": "https://files.test/a.m4a",
        "length": "1234",
        "type": "audio/x-m4a",
    }
    assert itunes(item, "duration").text == "62"
    assert itunes(item, "image").get("href") == COVER
    assert parsedate_to_datetime(item.findtext("pubDate")).isoformat() == "2026-01-02T03:04:05+00:00"


def test_own_cover_is_used():
    item = channel(episode(cover_url="https://files.test/own.jpg")).find("item")
    assert itunes(item, "image").get("href") == "https://files.test/own.jpg"


def test_guid_stays_the_same_when_everything_else_changes():
    before = channel(episode()).findtext("item/guid")
    after = channel(episode(title="Autre", description="Autre", published_at="2026-05-05T00:00:00+00:00"))
    assert before == after.findtext("item/guid") == "0123456789abcdef"


def test_only_published_episodes_newest_first():
    show = channel(
        episode(title="old", published_at="2025-01-01T00:00:00+00:00"),
        episode(title="new", published_at="2026-01-01T00:00:00+00:00"),
        *(episode(title="hidden", status=s) for s in ("waiting for files", "processing", "failed")),
    )
    assert [i.findtext("title") for i in show.iter("item")] == ["new", "old"]


def test_odd_characters_give_valid_xml():
    item = channel(
        episode(title=ODD, description=ODD, chapters=[{"start": 0, "title": ODD}]), title=ODD, description=ODD
    ).find("item")
    assert item.findtext("title") == ODD_CLEAN
    assert item.findtext("description").startswith(ODD_CLEAN)
    html = item.findtext(f"{{{CONTENT}}}encoded")
    assert "R&amp;D &lt;b&gt;" in html and "<b>" not in html


@pytest.mark.parametrize("language", ["fr", "en"])
def test_disclosure_is_on_the_show_and_every_episode(language):
    show = channel(episode(language=language), episode(language=None), language=language)
    items = show.findall("item")
    texts = [show.findtext("description")]
    texts += [i.findtext(tag) for i in items for tag in ("description", f"{{{CONTENT}}}encoded")]
    assert len(texts) == 5
    assert all(DISCLOSURE[language] in text for text in texts)


def test_disclosure_follows_the_episode_language():
    item = channel(episode(language="en"), language="fr").find("item")
    assert item.findtext("description").endswith(DISCLOSURE["en"])


def test_disclosure_variants():
    assert with_disclosure("", "fr-FR") == DISCLOSURE["fr"]
    assert with_disclosure("x", "de").endswith(DISCLOSURE["en"])
    once = with_disclosure("x", "fr")
    assert with_disclosure(once, "fr") == once


def test_chapters_are_listed_in_the_notes():
    chapters = [{"start": 0, "title": "Début"}, {"start": 3725.5, "title": "Fin"}]
    text = channel(episode(chapters=chapters)).findtext("item/description")
    assert "\n\n00:00 Début\n1:02:05 Fin\n\n" in text


def test_timestamp_and_html():
    assert [timestamp(s) for s in (59.9, 60, 3600)] == ["00:59", "01:00", "1:00:00"]
    assert as_html("a\nb\n \nc") == "<p>a<br/>b</p><p>c</p>"
