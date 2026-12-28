import io
import socket
import ssl
from pathlib import Path

import pytest
from fakes import make_library
from PIL import Image
from test_media import make, packets

from app import publish as publishing
from app.library import InvalidInput
from app.publish import download, publish

MUSIC = "anoisesrc=d=3:c=pink:a=0.3:r=44100,pan=stereo|c0=c0|c1=0.5*c0"
UNEXPECTED = "Something went wrong while processing the files."


@pytest.fixture(scope="session")
def files(tmp_path_factory):
    folder = tmp_path_factory.mktemp("files")
    make(folder / "audio.wav", "-c:a", "pcm_s24le", sound=MUSIC)
    make(folder / "audio.mp3", "-b:a", "192k", sound=MUSIC)
    make(folder / "mono.mp3", "-ac", "1", "-b:a", "192k", sound=MUSIC)
    Image.new("RGB", (1400, 1400), "navy").save(folder / "cover.png")
    Image.new("RGB", (1400, 1000), "navy").save(folder / "wide.png")
    return {path.name: path.read_bytes() for path in folder.iterdir()}


@pytest.fixture
def library(tmp_path):
    library = make_library()
    create_link = library.private.create_link

    def create_local_link(key, access, minutes):
        """Give ffmpeg a local file instead of an https address."""
        link_id, url = create_link(key, access, minutes)
        if access == "ObjectRead":
            assert not any(link["access"] == "ObjectWrite" for link in library.private.links.values())
            url = str(tmp_path / link_id)
            Path(url).write_bytes(library.private.get(key))
        return link_id, url

    library.private.create_link = create_local_link
    return library


def upload(library, episode, audio, cover=None):
    for source, data in ((episode["audio_source"], audio), (episode.get("cover_source"), cover)):
        if data is not None:
            library.private.put(f"uploads/{episode['id']}/{source}", data, "application/octet-stream")


def start(library, episode_id):
    library.save(library.episode(episode_id) | {"status": "processing", "error": None})


def ready(library, audio, audio_format="mp3", cover=None):
    """Create an episode with its files uploaded, waiting to be processed."""
    episode, _ = library.create("Titre", "Notes", audio_format, cover_format=cover and "png")
    upload(library, episode, audio, cover)
    start(library, episode["id"])
    return episode["id"]


def episode_files(library, episode_id):
    return sorted(library.public.list(f"{episode_id}-"), key=lambda item: item["name"])


def fails(library, episode_id):
    """Publish an episode that can't be, and return the message saved on it."""
    publish(library, episode_id)
    saved = library.episode(episode_id)
    assert saved["status"] == "failed"
    assert not saved.get("links")
    assert not {"audio", "cover_url", "published_at"} & set(saved)
    assert library.private.links == {}
    assert episode_files(library, episode_id) == []
    return saved["error"]


def test_publishes_wav_with_cover(library, files):
    episode_id = ready(library, files["audio.wav"], "wav", files["cover.png"])
    publish(library, episode_id)
    saved = library.episode(episode_id)
    assert (saved["status"], saved["error"]) == ("published", None)
    assert saved["published_at"]

    cover, audio = episode_files(library, episode_id)
    assert saved["cover_url"] == library.public.public_url(cover["name"])
    details = saved["audio"]
    assert details["url"] == library.public.public_url(audio["name"])
    assert (details["type"], details["codec"], details["bytes"]) == ("audio/x-m4a", "aac", audio["size"])
    assert details["seconds"] == pytest.approx(3, abs=0.1)
    assert library.public.details[audio["name"]]["content_type"] == "audio/x-m4a"
    assert "immutable" in library.public.details[cover["name"]]["cache_control"]
    assert Image.open(io.BytesIO(library.public.get(cover["name"]))).format == "JPEG"
    assert details["url"].encode() in library.public.get("feed.xml")

    assert not saved.get("links")
    assert library.private.links == {}
    assert list(library.private.list("uploads/")) == []


def test_publishes_mp3_unchanged(library, files, tmp_path):
    episode_id = ready(library, files["audio.mp3"])
    publish(library, episode_id)
    (audio,) = episode_files(library, episode_id)
    (tmp_path / "given.mp3").write_bytes(files["audio.mp3"])
    (tmp_path / "result.mp3").write_bytes(library.public.get(audio["name"]))
    assert packets(tmp_path / "result.mp3") == packets(tmp_path / "given.mp3")
    assert library.episode(episode_id)["audio"]["type"] == "audio/mpeg"


@pytest.mark.parametrize("status", ["waiting for files", "published", "failed"])
def test_only_processes_episodes_that_were_started(library, files, status):
    episode_id = ready(library, files["audio.mp3"])
    library.save(library.episode(episode_id) | {"status": status})
    assert publish(library, episode_id)["status"] == status
    assert list(library.public.list()) == []


def test_missing_files(library, files):
    assert fails(library, ready(library, None)) == "The audio file hasn't been uploaded yet."
    episode_id = ready(library, files["audio.mp3"], cover=files["cover.png"])
    library.private.delete(f"uploads/{episode_id}/cover.png")
    assert fails(library, episode_id) == "The cover file hasn't been uploaded yet."


def test_refused_files(library, files, monkeypatch):
    assert "must be stereo" in fails(library, ready(library, files["mono.mp3"]))
    assert "damaged or incomplete" in fails(library, ready(library, b"not audio"))
    assert "must be square" in fails(library, ready(library, files["audio.mp3"], cover=files["wide.png"]))
    monkeypatch.setattr(publishing, "MAX_COVER", 100)
    assert "larger than 20 MB" in fails(library, ready(library, files["audio.mp3"], cover=files["cover.png"]))
    monkeypatch.setattr(publishing, "MAX_UPLOAD", 100)
    assert "larger than 2 GB" in fails(library, ready(library, files["audio.mp3"]))


def test_storage_limit(files, library):
    episode_id = ready(library, files["audio.mp3"])
    show = library.show()
    library.private.put_json("show.json", show | {"max_storage_gb": 100_000 / 1024**3})
    library.public.put("other", bytes(40_000), "audio/mpeg")  # the episode is about 72 kB
    assert "Delete an episode first" in fails(library, episode_id)
    library.public.delete("other")
    start(library, episode_id)
    assert publish(library, episode_id)["status"] == "published"


def test_retry_with_new_files(library, files):
    episode_id = ready(library, files["mono.mp3"], cover=files["cover.png"])
    fails(library, episode_id)
    uploads = library.new_links(episode_id, "wav")
    assert set(uploads) == {"audio"}
    upload(library, library.episode(episode_id), files["audio.wav"])
    start(library, episode_id)
    publish(library, episode_id)
    saved = library.episode(episode_id)
    assert (saved["status"], saved["error"]) == ("published", None)
    assert "cover_url" not in saved
    assert len(episode_files(library, episode_id)) == 1
    assert list(library.private.list("uploads/")) == []


def break_once(monkeypatch, target, name, when=lambda *args: True):
    original, broken = getattr(target, name), []

    def call(*args, **options):
        if not broken and when(*args):
            broken.append(True)
            raise RuntimeError("secret detail")
        return original(*args, **options)

    monkeypatch.setattr(target, name, call)


@pytest.mark.parametrize("step", ["upload cover", "rebuild feed", "close links"])
def test_unexpected_problem_leaves_nothing_public_and_can_be_retried(library, files, monkeypatch, step):
    episode_id = ready(library, files["audio.mp3"], cover=files["cover.png"])
    if step == "upload cover":
        break_once(monkeypatch, library.public, "put", lambda key, *_: key.endswith(".jpg"))
    elif step == "rebuild feed":
        break_once(monkeypatch, library, "rebuild_feed")
    else:
        break_once(monkeypatch, library, "close_links")
    assert fails(library, episode_id) == UNEXPECTED
    start(library, episode_id)
    assert publish(library, episode_id)["status"] == "published"
    assert len(episode_files(library, episode_id)) == 2


def test_leftover_uploads_do_not_fail_a_published_episode(library, files, monkeypatch):
    episode_id = ready(library, files["audio.mp3"])
    break_once(monkeypatch, library, "remove_uploads")
    publish(library, episode_id)
    assert library.episode(episode_id)["status"] == "published"


def test_audio_from_an_address(library, files, monkeypatch):
    def fake_download(url, path):
        assert url == "https://audio.test/a.mp3"
        Path(path).write_bytes(files["audio.mp3"])

    monkeypatch.setattr(publishing, "download", fake_download)
    episode, _ = library.create("Titre", "Notes", "mp3", audio_url="https://audio.test/a.mp3")
    start(library, episode["id"])
    assert publish(library, episode["id"])["status"] == "published"


class Network:
    """Stands in for DNS, sockets and TLS. Answers are raw HTTP responses, given in order."""

    def __init__(self):
        self.hosts = {"audio.test": ["93.184.215.14"], "cdn.test": ["2606:2800::1", "93.184.215.15"]}
        self.answers = []
        self.connections = []
        self.requests = []

    def getaddrinfo(self, host, port, *args, **options):
        found = self.hosts.get(host, [host] if host[0].isdigit() or ":" in host else [])
        if not found:
            raise socket.gaierror("not found")
        return [(None, socket.SOCK_STREAM, 6, "", (address, port)) for address in found]

    def create_connection(self, address, timeout=None, *args, **options):
        assert timeout
        self.connections.append(address)
        return self

    def wrap_socket(self, plain, server_hostname):
        self.connections[-1] += (server_hostname,)
        return self

    def sendall(self, data):
        self.requests.append(data.decode())

    def makefile(self, *args, **options):
        return io.BytesIO(self.answers.pop(0))

    def close(self):
        pass


@pytest.fixture
def network(monkeypatch):
    network = Network()
    monkeypatch.setattr(socket, "getaddrinfo", network.getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", network.create_connection)
    monkeypatch.setattr(ssl, "create_default_context", lambda: network)
    return network


def answer(body=b"", status="200 OK", length=None, **headers):
    headers = {"Content-Length": len(body) if length is None else length} | headers
    lines = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    return f"HTTP/1.1 {status}\r\n{lines}\r\n".encode() + body


def test_download(network, tmp_path):
    network.answers = [answer(b"sound" * 1000)]
    download("https://audio.test/a%20b.mp3?key=1&x=%C3%A9", tmp_path / "a")
    assert (tmp_path / "a").read_bytes() == b"sound" * 1000
    assert network.connections == [("93.184.215.14", 443, "audio.test")]
    assert network.requests[0].startswith("GET /a%20b.mp3?key=1&x=%C3%A9 HTTP/1.1\r\nHost: audio.test\r\n")


def test_download_follows_redirects_and_prefers_ipv4(network, tmp_path):
    network.answers = [
        answer(status="302 Found", Location="/été 1.mp3"),
        answer(status="307 Temporary Redirect", Location="https://cdn.test/b.mp3"),
        answer(b"sound"),
    ]
    download("https://audio.test/a.mp3", tmp_path / "a")
    assert (tmp_path / "a").read_bytes() == b"sound"
    assert network.requests[1].startswith("GET /%C3%A9t%C3%A9%201.mp3 ")
    assert network.connections[-1] == ("93.184.215.15", 443, "cdn.test")


PRIVATE = [
    "127.0.0.1",
    "10.0.0.5",
    "172.16.3.4",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.0.1",
    "0.0.0.0",
    "::1",
    "fd00::1",
    "fe80::1%eth0",
    "::ffff:169.254.169.254",
]


@pytest.mark.parametrize("address", PRIVATE)
def test_download_refuses_private_addresses(network, tmp_path, address):
    network.hosts["inside.test"] = ["93.184.215.14", address]
    with pytest.raises(InvalidInput, match="public internet"):
        download("https://inside.test/a.mp3", tmp_path / "a")
    assert network.connections == []


@pytest.mark.parametrize("location", ["https://169.254.169.254/opc/v2/", "https://[::1]/", "//10.0.0.1/a"])
def test_download_refuses_redirects_to_private_addresses(network, tmp_path, location):
    network.answers = [answer(status="302 Found", Location=location)]
    with pytest.raises(InvalidInput, match="public internet"):
        download("https://audio.test/a.mp3", tmp_path / "a")
    assert len(network.connections) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://audio.test/a.mp3",
        "file:///etc/passwd",
        "https://audio.test:8443/a.mp3",
        "https://audio.test:99999/a.mp3",
        "https://[broken/a.mp3",
        "https:///a.mp3",
    ],
)
def test_download_refuses_other_addresses(network, tmp_path, url):
    with pytest.raises(InvalidInput, match="normal https"):
        download(url, tmp_path / "a")
    network.answers = [answer(status="302 Found", Location=url)]
    if url != "https:///a.mp3":  # as a redirect, this one means the same host
        with pytest.raises(InvalidInput, match="normal https"):
            download("https://audio.test/a.mp3", tmp_path / "a")


@pytest.mark.parametrize("host", ["unknown.test", "a..test", "é" * 70 + ".test"])
def test_download_from_unknown_host(tmp_path, network, monkeypatch, host):
    if host != "unknown.test":  # Python refuses these names before any lookup

        def refuse(name, *args, **options):
            name.encode("idna")
            pytest.fail("this name should be refused")

        monkeypatch.setattr(socket, "getaddrinfo", refuse)
    with pytest.raises(InvalidInput, match="couldn't be found"):
        download(f"https://{host}/a.mp3", tmp_path / "a")


def test_download_size_limit(network, tmp_path, monkeypatch):
    monkeypatch.setattr(publishing, "MAX_DOWNLOAD", 1000)
    network.answers = [answer(bytes(1000)), answer(bytes(1001))]
    download("https://audio.test/a.mp3", tmp_path / "a")
    with pytest.raises(InvalidInput, match="larger than 500 MB"):
        download("https://audio.test/a.mp3", tmp_path / "a")


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ([answer(status="404 Not Found")], "error 404"),
        ([answer(b"half", length=8)], "cut off"),
        ([b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n8\r\nhalf"], "couldn't be downloaded"),
        ([b"nonsense"], "couldn't be downloaded"),
        ([answer(status="302 Found", Location="/again")] * 5, "too many times"),
    ],
)
def test_download_problems(network, tmp_path, answers, message):
    network.answers = list(answers)
    with pytest.raises(InvalidInput, match=message):
        download("https://audio.test/a.mp3", tmp_path / "a")


def test_connection_problem(network, tmp_path, monkeypatch):
    def refuse(*args, **options):
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)
    with pytest.raises(InvalidInput, match="couldn't be downloaded"):
        download("https://audio.test/a.mp3", tmp_path / "a")
