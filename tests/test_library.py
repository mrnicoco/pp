import threading
from xml.etree import ElementTree as ET

import pytest

from app.library import InvalidInput

NEW = {"title": "Les ponts", "description": "Texte", "audio_format": "wav"}


def feed_titles(library):
    return [i.findtext("title") for i in ET.fromstring(library.public.get("feed.xml")).iter("item")]


def test_create_saves_the_episode_and_makes_upload_links(library):
    episode, uploads = library.create(**NEW, cover_format=".JPEG")
    assert library.episode(episode["id"]) == episode
    assert episode["status"] == "waiting for files"
    assert episode["language"] == "fr"
    links = [library.private.links[i] for i in episode["links"]]
    assert [link["key"] for link in links] == [f"uploads/{episode['id']}/{n}" for n in ("audio.wav", "cover.jpg")]
    assert {link["access"] for link in links} == {"ObjectWrite"}
    assert uploads == {"audio": links[0]["url"], "cover": links[1]["url"]}
    assert not library.public.objects


def test_create_from_an_address_needs_no_audio_upload(library):
    episode, uploads = library.create(**NEW, audio_url="https://files.test/a.wav?x=1")
    assert uploads == {} and episode["audio_url"] == "https://files.test/a.wav?x=1"


@pytest.mark.parametrize(
    "bad",
    [
        {"title": " "},
        {"title": "\x00"},
        {"title": 5},
        {"title": "x" * 251},
        {"description": None},
        {"description": "x" * 3501},
        {"language": "de"},
        {"audio_format": "ogg"},
        {"audio_format": ["wav"]},
        {"cover_format": "gif"},
        {"audio_url": "http://files.test/a.wav"},
        {"audio_url": "https://files.test/a b.wav"},
        {"audio_url": "https://files.test/\ud800.wav"},
        {"audio_url": ""},
        {"chapters": "intro"},
        {"chapters": ["intro"]},
        {"chapters": [{"start": True, "title": "a"}]},
        {"chapters": [{"start": -1, "title": "a"}]},
        {"chapters": [{"start": float("nan"), "title": "a"}]},
        {"chapters": [{"start": 0}]},
        {"chapters": [{"start": 5, "title": "a"}, {"start": 1, "title": "b"}]},
        {"chapters": [{"start": 5, "title": "a"}, {"start": 5, "title": "b"}]},
    ],
)
def test_create_refuses_bad_input_and_leaves_nothing_behind(library, bad):
    with pytest.raises(InvalidInput):
        library.create(**NEW | bad)
    assert not library.private.links
    assert list(library.private.objects) == ["show.json"]


@pytest.mark.parametrize(
    "episode_id", ["", None, "../show", "0" * 15, "0" * 17, "0" * 16 + "\n", "A" * 16, "0" * 16, "../../0123456789"]
)
def test_unknown_or_unsafe_ids(library, episode_id):
    for action in (library.episode, library.update, library.delete):
        with pytest.raises(InvalidInput, match="doesn't exist"):
            action(episode_id)


def test_new_links_replace_the_old_ones(library, make_episode):
    episode = make_episode(cover_format="png")
    uploads = library.new_links(episode["id"], "mp3")
    saved = library.episode(episode["id"])
    assert list(uploads) == ["audio"]
    assert saved["audio_source"] == "audio.mp3" and "cover_source" not in saved
    assert set(library.private.links) == set(saved["links"])


@pytest.mark.parametrize("formats", [(None, None), ("", "png"), ("ogg", None), ("wav", "gif")])
def test_refused_new_links_keep_the_old_ones(library, make_episode, formats):
    episode = make_episode()
    with pytest.raises(InvalidInput):
        library.new_links(episode["id"], *formats)
    assert list(library.private.links) == episode["links"]


def test_new_links_only_before_processing(library, make_episode):
    episode = make_episode()
    library.save(episode | {"status": "processing"})
    with pytest.raises(InvalidInput, match="already has its files"):
        library.new_links(episode["id"], "wav")


def test_updating_a_published_episode_changes_the_feed(library, make_episode):
    episode = make_episode(published_at="2026-01-01T00:00:00+00:00")
    library.update(episode["id"], title="Nouveau titre")
    assert feed_titles(library) == ["Nouveau titre"]
    assert library.episode(episode["id"])["description"] == "Pourquoi ils tiennent."


def test_updating_a_draft_leaves_the_feed_alone(library, make_episode):
    library.update(make_episode()["id"], description="Autre", chapters=[])
    assert "feed.xml" not in library.public.objects


def test_no_changes_while_processing(library, make_episode):
    episode = make_episode()
    library.save(episode | {"status": "processing"})
    for change in (lambda: library.update(episode["id"], title="x"), lambda: library.delete(episode["id"])):
        with pytest.raises(InvalidInput, match="being processed"):
            change()


def test_delete_removes_only_that_episode(library, make_episode):
    kept = make_episode("Gardé", "2026-01-01T00:00:00+00:00")
    gone = make_episode("Supprimé", "2026-01-02T00:00:00+00:00")
    library.private.put(f"uploads/{gone['id']}/audio.wav", b"-", "audio/wav")
    library.delete(gone["id"])
    assert feed_titles(library) == ["Gardé"]
    assert not [key for b in (library.public, library.private) for key in b.objects if gone["id"] in key]
    assert library.episode(kept["id"]) and f"{kept['id']}-1.m4a" in library.public.objects
    assert set(library.private.links) == set(kept["links"])


def test_episodes_are_newest_first(library, make_episode):
    make_episode("a", "2026-01-01T00:00:00+00:00")
    make_episode("c", "2026-03-01T00:00:00+00:00")
    make_episode("b", "2026-02-01T00:00:00+00:00")
    assert [e["title"] for e in library.episodes()] == ["c", "b", "a"]


def test_an_episode_deleted_while_listing_is_skipped(library, make_episode, monkeypatch):
    make_episode("a")
    listed = [*library.private.list("episodes/"), {"name": "episodes/gone.json", "size": 1}]
    monkeypatch.setattr(library.private, "list", lambda prefix: listed)
    assert [e["title"] for e in library.episodes()] == ["a"]


def test_a_slow_rebuild_cannot_overwrite_a_newer_feed(library, make_episode, monkeypatch):
    make_episode("a", "2026-01-01T00:00:00+00:00")
    reading, go_on, read = threading.Event(), threading.Event(), library.episodes

    def slow_first_read():
        found = read()
        if not reading.is_set():
            reading.set()
            go_on.wait(5)
        return found

    monkeypatch.setattr(library, "episodes", slow_first_read)
    first = threading.Thread(target=library.rebuild_feed)
    first.start()
    reading.wait(5)
    make_episode("b", "2026-01-02T00:00:00+00:00")
    second = threading.Thread(target=library.rebuild_feed)
    second.start()
    second.join(0.2)
    go_on.set()
    first.join(5)
    second.join(5)
    assert feed_titles(library) == ["b", "a"]


def test_feed_headers_and_size(library, make_episode):
    make_episode(published_at="2026-01-01T00:00:00+00:00")
    assert library.used_bytes() == 5
    library.rebuild_feed()
    assert library.public.details["feed.xml"] == {
        "content_type": "application/rss+xml; charset=utf-8",
        "cache_control": "max-age=300",
    }
