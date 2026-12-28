"""Checks and prepares audio and covers."""

import json
import math
import os
import re
import subprocess

from PIL import Image, ImageOps

from app.library import InvalidInput

LOSSLESS = ("flac", "alac")  # and every pcm_* codec
TARGET_LOUDNESS = -16.0  # LKFS, Apple's target
PEAK_LIMIT = -1.0  # dB, for the finished file
PEAK_CEILING = -1.5  # dB, before encoding, because AAC can raise peaks a little
MIN_BITRATE = 128_000
BITRATE_MARGIN = 0.95  # files labelled 128 kbps can measure slightly lower
COVER_MIN, COVER_MAX = 1400, 3000
COVER_LARGEST = 6000  # larger images would need too much memory to open
# Without this, a playlist sent as audio could make ffmpeg open other files and addresses.
SAFE_FORMATS = ("-format_whitelist", "wav,w64,aiff,flac,mp3,aac,mov,ogg,matroska")
DAMAGED = "The audio file couldn't be read as WAV, FLAC, M4A or MP3. It may be damaged or incomplete."


def _input(source):
    """Options for ffmpeg to read a file, giving up on a connection that hangs."""
    timeout = ("-rw_timeout", "60000000") if source.startswith("https://") else ()  # microseconds
    return (*SAFE_FORMATS, *timeout)


def _run(*command):
    done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    if done.returncode:
        # The address of a private file can appear in the output, so keep links out of the log.
        print(re.sub(r"https?://\S+", "[link]", done.stderr[-2000:]))
        raise InvalidInput(DAMAGED)
    return done


def inspect(source):
    """Describe the audio at a path or https address."""
    fields = "stream=codec_name,channels,sample_rate,bit_rate,duration:format=duration,bit_rate"
    options = ("-v", "warning", "-select_streams", "a:0", "-show_entries", fields, "-of", "json")
    out = _run("ffprobe", *options, *_input(source), source)
    found = json.loads(out.stdout)
    if not found.get("streams"):
        raise InvalidInput("The file has no audio in it.")
    stream, container = found["streams"][0], found["format"]
    # Files written as a stream don't give their length, so ffprobe estimates it.
    estimated = "Estimating duration from bitrate" in out.stderr
    unknown_size = "Ignoring maximum wav data size" in out.stderr
    if estimated and stream["codec_name"].startswith("pcm_") and not unknown_size:
        raise InvalidInput(DAMAGED)  # shorter than its header says
    return {
        "codec": stream["codec_name"],
        "channels": int(stream["channels"]),
        "rate": int(stream["sample_rate"]),
        "bitrate": int(stream.get("bit_rate") or container.get("bit_rate") or 0),
        "seconds": float(stream.get("duration") or container.get("duration") or 0),
        "estimated": estimated,
    }


def is_lossless(info):
    return info["codec"] in LOSSLESS or info["codec"].startswith("pcm_")


def check(info):
    if info["channels"] != 2:
        raise InvalidInput("The audio must be stereo. This file has {channels} channel(s).".format(**info))
    if is_lossless(info):
        if info["rate"] < 44_100:
            raise InvalidInput("The audio must be at least 44.1 kHz.")
    elif info["codec"] not in ("mp3", "aac"):
        raise InvalidInput("The audio must be WAV, FLAC, M4A or MP3. This file uses {codec}.".format(**info))
    elif info["bitrate"] < MIN_BITRATE * BITRATE_MARGIN:
        raise InvalidInput(f"The audio must be at least 128 kbps. This file is {info['bitrate'] // 1000} kbps.")
    if info["seconds"] < 1:
        raise InvalidInput("The audio is empty.")


def measure(source, peak=True):
    """Decode the whole file. Return (integrated loudness in LKFS, true peak in dB, seconds)."""
    # Timestamps are counted from the decoded samples, so damaged parts make the file shorter.
    measures = f"asetpts=N/SR/TB,ebur128=peak={'true' if peak else 'none'}:framelog=quiet"
    command = ("ffmpeg", "-hide_banner", "-nostats", "-progress", "pipe:1", *_input(source), "-i", source)
    done = _run(*command, "-map", "0:a:0", "-af", measures, "-f", "null", "-")
    times = re.findall(r"out_time_us=(\d+)", done.stdout)
    if not times or "Summary:" not in done.stderr:
        raise InvalidInput(DAMAGED)
    report = done.stderr[done.stderr.rindex("Summary:") :]
    integrated = float(re.search(r"\bI:\s+(\S+)", report)[1])
    highest = float(re.search(r"\bPeak:\s+(\S+)", report)[1]) if peak else None
    return integrated, highest, int(times[-1]) / 1_000_000


def gain_for(integrated, peak):
    """One constant change for the whole episode, so its dynamics are kept."""
    if not math.isfinite(peak):
        raise InvalidInput(DAMAGED)
    return min(TARGET_LOUDNESS - integrated, PEAK_CEILING - peak)


def _metadata(path, episode, show, seconds):
    def escape(text):
        return re.sub(r"([=;#\\\n])", r"\\\1", text)

    lines = [";FFMETADATA1"]
    for key, value in (("title", episode["title"]), ("artist", show["author"]), ("album", show["title"])):
        lines.append(f"{key}={escape(value)}")
    chapters = [c for c in episode.get("chapters", []) if c["start"] < seconds]
    starts = [c["start"] for c in chapters] + [seconds]
    for chapter, end in zip(chapters, starts[1:], strict=True):
        times = f"START={round(chapter['start'] * 1000)}\nEND={round(end * 1000)}"
        lines.append(f"[CHAPTER]\nTIMEBASE=1/1000\n{times}\ntitle={escape(chapter['title'])}")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def prepare_audio(source, folder, episode, show):
    """Write the file to publish. Returns (path, content type, details)."""
    info = inspect(source)
    check(info)
    lossless = is_lossless(info)
    integrated, peak, seconds = measure(source, peak=lossless)
    if not info["estimated"]:
        if seconds < info["seconds"] - 1:
            raise InvalidInput(DAMAGED)
        seconds = info["seconds"]  # exact, while the decoded length can miss the last tenth of a second
    if integrated <= -70:
        raise InvalidInput("The audio is silent.")
    metadata = os.path.join(folder, "metadata.txt")
    _metadata(metadata, episode, show, seconds)
    inputs = ("ffmpeg", "-hide_banner", "-nostats", "-y", *_input(source), "-i", source, "-i", metadata)
    maps = ("-map", "0:a:0", "-map_metadata", "1", "-map_chapters", "1")
    if info["codec"] == "mp3":
        path, kind, container = os.path.join(folder, "audio.mp3"), "audio/mpeg", ("-id3v2_version", "3")
    else:
        path, kind, container = os.path.join(folder, "audio.m4a"), "audio/x-m4a", ("-movflags", "+faststart")
    if lossless:
        gain = gain_for(integrated, peak)
        for _ in range(3):
            convert = ("-af", f"volume={gain:.2f}dB,aresample=48000:resampler=soxr", "-c:a", "aac", "-b:a", "256k")
            _run(*inputs, *maps, *convert, *container, path)
            excess = measure(path)[1] - PEAK_LIMIT
            if excess <= 0:
                break
            gain -= excess + 0.2
        else:
            raise InvalidInput("The audio has peaks that can't be brought below -1 dB.")
    else:
        _run(*inputs, *maps, "-c:a", "copy", *container, path)
    return path, kind, inspect(path)


def _check_cover_size(width, height):
    if width != height:
        raise InvalidInput(f"The cover must be square. This one is {width} x {height} pixels.")
    if width < COVER_MIN:
        raise InvalidInput(f"The cover must be at least {COVER_MIN} pixels wide. This one is {width}.")
    if width > COVER_LARGEST:
        raise InvalidInput(f"The cover can't be more than {COVER_LARGEST} pixels wide. This one is {width}.")


def prepare_cover(source, folder):
    """Write a cover that Apple accepts: square JPEG without transparency."""
    try:
        with Image.open(source, formats=("JPEG", "PNG")) as original:
            _check_cover_size(*original.size)
            original.load()
            ImageOps.exif_transpose(original, in_place=True)  # a copy would double the memory
    except InvalidInput:
        raise
    # Pillow raises SyntaxError and ValueError for some damaged PNG files.
    except (Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        raise InvalidInput("The cover must be a JPG or PNG image that isn't damaged or extremely large.") from None
    image = original
    if image.mode.startswith("I"):  # 16-bit grey, which Pillow would otherwise turn white
        image = image.convert("I").point(lambda value: value * (1 / 256)).convert("L")
    if image.mode in ("LA", "PA") or "transparency" in image.info:
        image = image.convert("RGBA")
    elif image.mode != "RGBA":
        image = image.convert("RGB")
    if image.width > COVER_MAX:
        image = image.resize((COVER_MAX, COVER_MAX), Image.Resampling.LANCZOS)
    if image.mode == "RGBA":
        image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image).convert("RGB")
    path = os.path.join(folder, "cover.jpg")
    image.save(path, "JPEG", quality=90)
    return path
