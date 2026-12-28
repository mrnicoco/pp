"""Uses real files made by ffmpeg and Pillow."""

import json
import math
import random
import subprocess
from functools import cache

import pytest
from PIL import Image

from app import media
from app.library import InvalidInput
from app.media import prepare_audio, prepare_cover

SHOW = {"title": "Nicoco Show", "author": "Nicolas"}
EPISODE = {"title": "Épisode 1 = l'été ; #C \\o/", "chapters": []}
TONE = "aevalsrc='0.1*sin(440*2*PI*t)|0.08*sin(550*2*PI*t)':s={rate}:d=4"
# Quiet, then ten times louder, to see that the difference between the two is kept.
STEP = "aevalsrc='(0.03+0.27*gte(t,3))*sin(440*2*PI*t)|(0.03+0.27*gte(t,3))*sin(550*2*PI*t)':s=48000:d=6"


def ffmpeg(*options):
    done = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, options)], capture_output=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


def make(path, *options, sound=None, rate=48000):
    ffmpeg("-f", "lavfi", "-i", sound or TONE.format(rate=rate), *options, path)
    return str(path)


def packets(path):
    return ffmpeg("-i", path, "-map", "0:a:0", "-c", "copy", "-f", "md5", "-")


def probe(path):
    command = ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-show_chapters", "-of", "json", path]
    return json.loads(subprocess.run(command, capture_output=True, check=True).stdout)


def audio_stream(path):
    return next(s for s in probe(path)["streams"] if s["codec_type"] == "audio")


@cache
def picture():
    return Image.new("RGB", (300, 300), "red")


@pytest.fixture
def out(tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    return folder


@pytest.mark.parametrize(
    ("name", "rate", "options"),
    [
        ("a.wav", 44100, ["-c:a", "pcm_s16le"]),
        ("a.wav", 48000, ["-c:a", "pcm_s24le"]),
        ("a.wav", 96000, ["-c:a", "pcm_f32le"]),
        ("a.flac", 44100, ["-sample_fmt", "s16"]),
        ("a.flac", 96000, ["-sample_fmt", "s32"]),
        ("a.m4a", 48000, ["-c:a", "alac"]),
    ],
)
def test_lossless_becomes_aac(tmp_path, out, name, rate, options):
    source = make(tmp_path / name, *options, rate=rate)
    path, kind, details = prepare_audio(source, out, EPISODE, SHOW)
    stream = audio_stream(path)
    assert (path, kind) == (str(out / "audio.m4a"), "audio/x-m4a")
    assert (stream["codec_name"], stream["sample_rate"], stream["channels"]) == ("aac", "48000", 2)
    assert details["codec"] == "aac"
    assert details["seconds"] == pytest.approx(4, abs=0.1)
    integrated, peak, _ = media.measure(path)
    assert integrated == pytest.approx(-16, abs=0.3)
    assert peak <= -1


def test_bitrate_target_is_256_kbps(tmp_path, out):
    source = make(tmp_path / "a.wav", sound="anoisesrc=d=5:c=pink:a=0.2:r=48000,pan=stereo|c0=c0|c1=0.5*c0")
    details = prepare_audio(source, out, EPISODE, SHOW)[2]
    assert details["bitrate"] == pytest.approx(256_000, rel=0.08)


def test_m4a_starts_with_its_index(tmp_path, out):
    data = open(prepare_audio(make(tmp_path / "a.wav"), out, EPISODE, SHOW)[0], "rb").read()
    assert data.index(b"moov") < data.index(b"mdat")


@pytest.mark.parametrize(
    "sound",
    [
        # Short loud clicks over a quiet tone: much too quiet on average, with peaks near 0 dB.
        "aevalsrc='0.01*sin(440*2*PI*t)+0.95*lt(mod(t,0.5),0.0002)':s=48000:d=4,pan=stereo|c0=c0|c1=c0",
        "anoisesrc=d=4:c=white:a=1:r=44100,pan=stereo|c0=c0|c1=c0",
        "aevalsrc='0.99*sgn(sin(97*2*PI*t))*lt(mod(t,1),0.05)|0.99*sgn(sin(1234*2*PI*t))*lt(mod(t,1),0.05)':s=48000:d=4",
    ],
    ids=["clicks", "noise", "square bursts"],
)
def test_peak_of_the_result_stays_below_the_limit(tmp_path, out, sound):
    path = prepare_audio(make(tmp_path / "a.wav", "-c:a", "pcm_s24le", sound=sound), out, EPISODE, SHOW)[0]
    integrated, peak, _ = media.measure(path)
    assert peak <= -1
    assert integrated <= -15.7


def test_encodes_again_when_encoding_raised_the_peak(tmp_path, out, monkeypatch):
    sound = "aevalsrc='0.01*sin(440*2*PI*t)+0.95*lt(mod(t,0.5),0.0002)':s=48000:d=4,pan=stereo|c0=c0|c1=c0"
    monkeypatch.setattr(media, "PEAK_CEILING", 1.0)
    path = prepare_audio(make(tmp_path / "a.wav", "-c:a", "pcm_f32le", sound=sound), out, EPISODE, SHOW)[0]
    assert -2 < media.measure(path)[1] <= -1


def test_dynamics_are_kept(tmp_path, out):
    path = prepare_audio(make(tmp_path / "a.wav", "-c:a", "pcm_s24le", sound=STEP), out, EPISODE, SHOW)[0]

    def level(start):
        cut = tmp_path / f"{start}.wav"
        ffmpeg("-ss", start, "-t", 1.5, "-i", path, cut)
        return media.measure(str(cut))[0]

    assert level(4) - level(1) == pytest.approx(20, abs=0.2)


@pytest.mark.parametrize("cover", [False, True])
@pytest.mark.parametrize(
    ("name", "options", "result", "kind"),
    [
        ("a.mp3", ["-b:a", "128k"], "audio.mp3", "audio/mpeg"),
        ("b.mp3", ["-q:a", "0", "-write_xing", "0"], "audio.mp3", "audio/mpeg"),
        ("a.m4a", ["-b:a", "192k"], "audio.m4a", "audio/x-m4a"),
    ],
)
def test_compressed_audio_is_copied(tmp_path, out, name, options, result, kind, cover):
    sound = "anoisesrc=d=4:c=pink:a=0.3:r=44100,pan=stereo|c0=c0|c1=0.5*c0"
    source = make(tmp_path / name, *options, sound=sound)
    if cover:
        picture().save(tmp_path / "art.jpg")
        source, plain = str(tmp_path / f"art-{name}"), source
        art = ("-i", tmp_path / "art.jpg", "-map", "0:a", "-map", "1:v", "-disposition:v", "attached_pic")
        ffmpeg("-i", plain, *art, "-c", "copy", source)
        assert len(probe(source)["streams"]) == 2
    path, given_kind, details = prepare_audio(source, out, EPISODE, SHOW)
    assert (path, given_kind) == (str(out / result), kind)
    assert packets(path) == packets(source)
    assert details["seconds"] == pytest.approx(4, abs=0.1)


def test_flac_with_cover_art(tmp_path, out):
    picture().save(tmp_path / "art.jpg")
    art = ("-i", tmp_path / "art.jpg", "-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic")
    ffmpeg("-i", make(tmp_path / "plain.wav"), *art, tmp_path / "a.flac")
    path = prepare_audio(str(tmp_path / "a.flac"), out, EPISODE, SHOW)[0]
    assert [s["codec_type"] for s in probe(path)["streams"]] == ["audio"]


CHAPTERS = [
    {"start": 0, "title": "Début = l'été ; #1 \\ fin"},
    {"start": 1.5, "title": "[CHAPTER]"},
    {"start": 2, "title": "Deux\nlignes"},
    {"start": 2.25, "title": "é" * 200},
    {"start": 60, "title": "Après la fin"},
]


@pytest.mark.parametrize("name", ["a.wav", "a.mp3", "a.m4a"])
def test_chapters_and_titles_read_back(tmp_path, out, name):
    source = make(tmp_path / name, *([] if name == "a.wav" else ["-b:a", "192k"]))
    if name == "a.m4a":  # bitrate of a plain tone would be under the limit
        source = make(tmp_path / name, "-b:a", "192k", sound="anoisesrc=d=4:a=0.2,pan=stereo|c0=c0|c1=0.5*c0")
    path = prepare_audio(source, out, EPISODE | {"chapters": CHAPTERS}, SHOW)[0]
    found = probe(path)
    chapters = [(float(c["start_time"]), c["tags"]["title"]) for c in found["chapters"]]
    assert chapters == [(c["start"], c["title"]) for c in CHAPTERS[:4]]
    assert float(found["chapters"][-1]["end_time"]) == pytest.approx(4, abs=0.1)
    tags = found["format"]["tags"]
    assert (tags["title"], tags["artist"], tags["album"]) == (EPISODE["title"], "Nicolas", "Nicoco Show")


def test_old_chapters_and_tags_are_not_kept(tmp_path, out):
    old = tmp_path / "old.txt"
    old.write_text(";FFMETADATA1\ntitle=Old\ncomment=Secret\n[CHAPTER]\nTIMEBASE=1/1\nSTART=0\nEND=2\ntitle=Old\n")
    ffmpeg("-i", make(tmp_path / "a.wav"), "-i", old, "-map_metadata", 1, "-b:a", "192k", tmp_path / "a.mp3")
    found = probe(prepare_audio(str(tmp_path / "a.mp3"), out, EPISODE, SHOW)[0])
    assert found["chapters"] == []
    assert "comment" not in found["format"]["tags"]


@pytest.mark.parametrize(
    ("name", "sound", "options", "message"),
    [
        ("mono.wav", None, ["-ac", "1"], "stereo"),
        ("mono.mp3", None, ["-ac", "1", "-b:a", "192k"], "stereo"),
        ("surround.wav", None, ["-ac", "6"], "6 channel"),
        ("low.mp3", None, ["-b:a", "96k"], "at least 128 kbps"),
        ("low.m4a", None, ["-b:a", "64k"], "at least 128 kbps"),
        ("low.wav", None, ["-ar", "22050"], "44.1 kHz"),
        ("silent.wav", "anullsrc=d=3", [], "silent"),
        ("silent.mp3", "anullsrc=d=3", ["-b:a", "192k"], "silent"),
        ("short.wav", "anoisesrc=d=0.3,pan=stereo|c0=c0|c1=c0", [], "empty"),
        ("empty.wav", None, ["-t", "0"], "empty"),
        ("a.ogg", None, ["-c:a", "libvorbis"], "uses vorbis"),
        ("video.mp4", "testsrc=d=2:s=64x64", [], "no audio"),
        ("nan.wav", "aevalsrc='0/0|0/0':s=48000:d=3", ["-c:a", "pcm_f32le"], "silent"),
    ],
)
def test_refused_audio(tmp_path, out, name, sound, options, message):
    with pytest.raises(InvalidInput, match=message):
        prepare_audio(make(tmp_path / name, *options, sound=sound), out, EPISODE, SHOW)


@pytest.mark.parametrize(
    ("name", "damage"),
    [(name, "cut short") for name in ("a.wav", "a.flac", "a.mp3", "a.m4a")]
    # Not WAV here, because any bytes are valid sound in it.
    + [(name, "overwritten") for name in ("a.flac", "a.mp3", "a.m4a")],
)
def test_damaged_audio(tmp_path, out, name, damage):
    options = ["-b:a", "192k", "-movflags", "+faststart"] if name == "a.m4a" else ["-b:a", "192k"]
    source = tmp_path / name
    make(source, *options, sound="anoisesrc=d=9:c=pink:a=0.3:r=48000,pan=stereo|c0=c0|c1=0.5*c0")
    data = bytearray(source.read_bytes())
    third = len(data) // 3
    if damage == "cut short":
        del data[2 * third :]
    else:
        data[third : 2 * third] = random.Random(1).randbytes(third)
    source.write_bytes(data)
    with pytest.raises(InvalidInput, match="damaged or incomplete"):
        prepare_audio(str(source), out, EPISODE, SHOW)


@pytest.mark.parametrize("data", [b"", b"hello " * 1000, b"\x89PNG\r\n\x1a\n" + b"0" * 500])
def test_files_that_are_not_audio(tmp_path, out, data):
    (tmp_path / "a.wav").write_bytes(data)
    with pytest.raises(InvalidInput, match="damaged or incomplete"):
        prepare_audio(str(tmp_path / "a.wav"), out, EPISODE, SHOW)


def test_wav_written_as_a_stream(tmp_path, out):
    """Its header gives no length, but nothing is missing."""
    (tmp_path / "a.wav").write_bytes(ffmpeg("-f", "lavfi", "-i", TONE.format(rate=48000), "-f", "wav", "-"))
    details = prepare_audio(str(tmp_path / "a.wav"), out, EPISODE, SHOW)[2]
    assert details["seconds"] == pytest.approx(4, abs=0.1)


def test_playlist_cannot_open_other_files(tmp_path, out):
    make(tmp_path / "private.wav")
    (tmp_path / "audio").write_text("ffconcat version 1.0\nfile private.wav\n")
    with pytest.raises(InvalidInput, match="damaged or incomplete"):
        prepare_audio(str(tmp_path / "audio"), out, EPISODE, SHOW)


def test_private_links_are_not_logged(tmp_path, out, capsys):
    with pytest.raises(InvalidInput):
        prepare_audio("https://127.0.0.1:1/secret-token", out, EPISODE, SHOW)
    assert "secret-token" not in capsys.readouterr().out


def test_gain():
    assert media.gain_for(-20, -10) == 4
    assert media.gain_for(-20, -2) == 0.5
    assert media.gain_for(-10, 0) == -6
    with pytest.raises(InvalidInput):
        media.gain_for(-20, math.inf)


def cover(tmp_path, image, name="cover.png", **options):
    image.save(tmp_path / name, **options)
    with Image.open(prepare_cover(tmp_path / name, tmp_path)) as result:
        result.load()
    assert (result.format, result.mode) == ("JPEG", "RGB")
    return result


def close_to(pixel, expected):
    return all(abs(a - b) <= 3 for a, b in zip(pixel, expected, strict=True))


@pytest.mark.parametrize(("size", "expected"), [(1400, 1400), (3000, 3000), (3200, 3000)])
@pytest.mark.parametrize("name", ["cover.jpg", "cover.png"])
def test_square_covers(tmp_path, name, size, expected):
    result = cover(tmp_path, Image.new("RGB", (size, size), (200, 30, 60)), name)
    assert result.size == (expected, expected)
    assert close_to(result.getpixel((700, 700)), (200, 30, 60))


@pytest.mark.parametrize("size", [1400, 3200])
@pytest.mark.parametrize("mode", ["RGBA", "LA", "P"])
def test_transparent_covers_get_a_white_background(tmp_path, mode, size):
    options = {}
    if mode == "P":
        image, options = Image.new("P", (size, size), 0), {"transparency": 0}
        image.putpalette([255, 0, 0, 0, 0, 255])
        image.paste(1, (0, 0, 500, 500))
    else:
        image = Image.new(mode, (size, size), (0, 0) if mode == "LA" else (255, 0, 0, 0))
        image.paste((9, 255) if mode == "LA" else (0, 0, 255, 255), (0, 0, 500, 500))
    result = cover(tmp_path, image, **options)
    assert close_to(result.getpixel((900, 900)), (255, 255, 255))
    assert close_to(result.getpixel((200, 200)), (9, 9, 9) if mode == "LA" else (0, 0, 255))


@pytest.mark.parametrize(
    ("mode", "colour", "name", "expected"),
    [
        ("L", 128, "cover.png", (128, 128, 128)),
        ("I;16", 32768, "cover.png", (128, 128, 128)),
        ("1", 1, "cover.png", (255, 255, 255)),
        ("CMYK", (0, 255, 255, 0), "cover.jpg", (255, 0, 0)),
    ],
)
def test_other_colour_modes(tmp_path, mode, colour, name, expected):
    result = cover(tmp_path, Image.new(mode, (1400, 1400), colour), name)
    assert close_to(result.getpixel((700, 700)), expected)


def test_phone_photo_is_turned_the_right_way(tmp_path):
    image = Image.new("RGB", (1400, 1400), "white")
    image.paste("black", (0, 0, 1400, 700))
    exif = Image.Exif()
    exif[0x0112] = 3  # upside down
    result = cover(tmp_path, image, "cover.jpg", exif=exif)
    assert close_to(result.getpixel((700, 100)), (255, 255, 255))
    assert close_to(result.getpixel((700, 1300)), (0, 0, 0))


@pytest.mark.parametrize(
    ("size", "message"),
    [((1400, 1401), "square"), ((1399, 1399), "at least 1400"), ((6001, 6001), "more than 6000")],
)
def test_refused_cover_sizes(tmp_path, size, message):
    Image.new("1", size).save(tmp_path / "cover.png")
    with pytest.raises(InvalidInput, match=message):
        prepare_cover(tmp_path / "cover.png", tmp_path)


@pytest.mark.parametrize("damage", ["text", "gif", "cut png", "cut jpg", "bad png"])
def test_files_that_are_not_covers(tmp_path, damage):
    source = tmp_path / "cover"
    image = Image.effect_noise((1400, 1400), 50)
    if damage == "text":
        source.write_text("not an image")
    else:
        image.save(source, {"gif": "GIF", "cut jpg": "JPEG"}.get(damage, "PNG"))
    data = source.read_bytes()
    if damage.startswith("cut"):
        source.write_bytes(data[: len(data) // 2])
    if damage == "bad png":
        middle = len(data) // 2
        source.write_bytes(data[:middle] + bytes(3000) + data[middle + 3000 :])
    with pytest.raises(InvalidInput, match="JPG or PNG"):
        prepare_cover(source, tmp_path)
