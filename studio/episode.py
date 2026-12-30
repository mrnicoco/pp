"""Makes the audio of an episode from its script: the voices, then the mix.

    episode.py check  script.txt            read the script, and estimate its length
    episode.py voices script.txt            speak each line (resumes where it stopped)
    episode.py mix    script.txt            write episode.wav, chapters.json and report.txt

README.md explains how a script is written. Everything is written in the folder "work", beside the script.
Run it with the Python of setup.sh.
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import resource
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

HERE = Path(__file__).parent
STUDIO = Path(os.environ.get("NICOCO_STUDIO", Path.home() / ".nicoco-studio"))
SR = 48_000
TOGETHER = 64  # seconds of voice made at once, with the samples. More is faster, but needs more memory
WORDS_PER_MINUTE = 190  # of the two voices, with their pauses

# Loudness in LUFS, and how many dB each layer steps back while someone speaks.
VOICE = -16.5
THEME, THEME_DUCK = -17, 14
BED, BED_DUCK = -26, 6
SCENE, SCENE_DUCK = -29, 4
EFFECT, EFFECT_DUCK = -20, 5

# Seconds in the music files where something lands.
THEME_HIT = 16.0  # last chord of generique.ogg and final.ogg
STING_HIT, STING_VOICE = 2.75, 4.3  # the long note of virgule.ogg, and when speech can come back

TURN, SAME, AFTER_QUESTION, CUT_IN = 0.16, 0.30, 0.10, -0.22  # seconds between two lines
FILTERS = ("téléphone", "hall")


class ScriptError(Exception):
    pass


# ---- the script


def load_cast():
    cast = json.loads((HERE / "voices" / "cast.json").read_text())
    return {name.upper(): voice for name, voice in cast.items()}


def parse(path, cast):
    """Turn a script into a list of events. Raises ScriptError with every mistake at once."""
    events, mistakes = [], []
    own = Path(path).parent / "sons"

    def sound(folder, name):
        for place in (own, HERE / folder):
            for end in (".wav", ".flac", ".ogg"):
                if (place / f"{name}{end}").exists():
                    return str(place / f"{name}{end}")
        known = sorted(p.stem for p in (HERE / folder).glob("*.ogg"))
        raise ScriptError(f"there is no sound '{name}'. Known: {', '.join(known)}, and the files in {own}")

    def one(line):
        if line.startswith("## "):
            events.append({"do": "sting"})
            events.append({"do": "chapter", "title": line[3:].strip()})
        elif line.startswith("["):
            if not line.endswith("]"):
                raise ScriptError("the ] is missing")
            name, _, rest = line[1:-1].partition(":")
            name, parts = name.strip().lower(), [p.strip() for p in rest.split(",") if p.strip()]
            if name in ("générique", "final"):
                events.append({"do": "opening" if name == "générique" else "closing"})
            elif name == "virgule":
                events.append({"do": "sting"})
            elif name == "chapitre":
                events.append({"do": "chapter", "title": rest.strip()})
            elif name == "pause":
                events.append({"do": "pause", "seconds": float(parts[0])})
            elif name in ("fond", "décor", "son") and parts:
                what = {"fond": "bed", "décor": "scene", "son": "effect"}[name]
                event = {"do": what, "file": None, "gain": 0.0, "pan": 0.0, "wait": False}
                if parts[0] != "stop":
                    event["file"] = sound("music" if what == "bed" else "sfx", parts[0])
                for part in parts[1:]:
                    if part in ("gauche", "droite"):
                        event["pan"] = -0.6 if part == "gauche" else 0.6
                    elif part == "attend":
                        event["wait"] = True
                    elif found := re.fullmatch(r"([+-]?\d+(?:\.\d+)?) ?dB", part):
                        event["gain"] = float(found[1])
                    else:
                        raise ScriptError(f"'{part}' isn't gauche, droite, attend or a level such as -4 dB")
                events.append(event)
            else:
                raise ScriptError(f"[{name}] isn't known")
        else:
            found = re.fullmatch(r"([^\W\d_]+)\s*(?:\(([^)]*)\))?\s*:\s*(.+)", line)
            if not found:
                raise ScriptError("this is neither a line of speech, such as 'NINA: Bonjour', nor a [direction]")
            who, notes, text = found[1].upper(), found[2] or "", found[3].strip()
            if who not in cast:
                raise ScriptError(f"{who} isn't in voices/cast.json")
            notes = [n.strip().lower() for n in notes.split(",") if n.strip()]
            for note in notes:
                if note != "coupe" and note not in FILTERS:
                    raise ScriptError(f"({note}) isn't known. Use coupe, {' or '.join(FILTERS)}")
            if len(text) > 420:
                raise ScriptError(f"{len(text)} characters is too long for one breath. Split it below 420")
            if digits := re.findall(r"\d+", text):
                raise ScriptError(f"write numbers in letters: {', '.join(digits)}")
            effect = next((n for n in notes if n in FILTERS), None)
            events.append({"do": "say", "who": who, "text": text, "cut": "coupe" in notes, "filter": effect})

    for number, line in enumerate(Path(path).read_text().splitlines(), 1):
        line = unicodedata.normalize("NFC", line.strip())
        if not line or line.startswith("//"):
            continue
        try:
            one(line)
        except (ScriptError, ValueError, IndexError) as problem:
            mistakes.append(f"line {number}: {problem}")
    if mistakes:
        raise ScriptError("\n".join(mistakes))
    return events


def describe(events):
    said = [e for e in events if e["do"] == "say"]
    words = {}
    for e in said:
        words[e["who"]] = words.get(e["who"], 0) + len(e["text"].split())
    total = sum(words.values())
    extra = sum({"opening": 16, "closing": 6, "sting": 4, "pause": e.get("seconds", 0)}.get(e["do"], 0) for e in events)
    print(f"{len(said)} lines, {total} words, about {(total / WORDS_PER_MINUTE * 60 + extra) / 60:.1f} minutes")
    print("shares: " + ", ".join(f"{who} {n / total:.0%}" for who, n in words.items()))
    if not re.search(r"intelligence artificielle|\bIA\b", " ".join(e["text"] for e in said[:12])):
        print("WARNING: the first lines don't say that the episode is made with AI. Apple requires it.")


# ---- the voices


def key(event, cast):
    voice = cast[event["who"]]
    text = f"{event['text']}|{voice['sample']}|{voice['words']}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def plain(text):
    text = unicodedata.normalize("NFD", text.lower())
    return re.sub(r"[^a-z ]+", " ", "".join(c for c in text if not unicodedata.combining(c))).split()


def judge(audio, rate, text, listener):
    """How well a take matches its text, from 0 to 1, with what is wrong with it."""
    import librosa

    heard, _ = listener.transcribe(librosa.resample(audio, orig_sr=rate, target_sr=16_000), language="fr")
    heard = " ".join(s.text for s in heard)
    likeness = difflib.SequenceMatcher(None, "".join(plain(text)), "".join(plain(heard))).ratio()
    count = len(text.split())
    pace = count / (len(audio) / rate) * 60
    problems = []
    if likeness < 0.8:
        problems.append(f"heard as: {heard.strip()}")
    if count > 6 and not 110 < pace < 300:
        problems.append(f"{pace:.0f} words a minute")
    return likeness - 0.3 * (len(problems) > 0), problems


def speak(events, cast, folder, takes, minutes):
    import numpy as np
    import soundfile as sf
    import torch
    from faster_whisper import WhisperModel
    from qwen_tts import Qwen3TTSModel

    folder.mkdir(parents=True, exist_ok=True)
    todo = {key(e, cast): e for e in events if e["do"] == "say"}
    todo = {k: e for k, e in todo.items() if not (folder / f"{k}.json").exists()}
    if not todo:
        return True
    torch.set_num_threads(os.cpu_count())
    model = Qwen3TTSModel.from_pretrained(str(STUDIO / "base"), device_map="cpu", dtype=torch.float32)
    listener = WhisperModel(str(STUDIO / "whisper"), device="cpu", compute_type="int8", cpu_threads=os.cpu_count())
    prompts = {}
    for who in {e["who"] for e in todo.values()}:
        voice = cast[who]
        sample = str(HERE / "voices" / voice["sample"])
        prompts[who] = model.create_voice_clone_prompt(ref_audio=sample, ref_text=voice["words"])
    sample = max(sf.info(HERE / "voices" / cast[who]["sample"]).duration for who in prompts)
    # Lines of about the same length go together: a few at once take less time than one after the other.
    began, spoken, left, best = time.time(), 0.0, len(todo), {}
    for take in range(1, takes + 1):
        again = {}
        lines = sorted(todo.items(), key=lambda item: len(item[1]["text"]))
        while lines:
            count = 1
            while count < len(lines) and (count + 1) * (sample + len(lines[count][1]["text"]) / 15) <= TOGETHER:
                count += 1
            group, lines = lines[:count], lines[count:]
            torch.manual_seed(take)
            made, rate = model.generate_voice_clone(
                text=[e["text"] for _, e in group],
                language=["French"] * len(group),
                voice_clone_prompt=[prompts[e["who"]][0] for _, e in group],
            )
            for (name, event), audio in zip(group, made, strict=True):
                audio = np.asarray(audio, dtype=np.float32)
                spoken += len(audio) / rate
                score, problems = judge(audio, rate, event["text"], listener)
                if name not in best or score > best[name][0]:
                    best[name] = (score, problems, take, audio)
                if problems and take < takes:
                    again[name] = event
                    print(f"again: {event['text'][:50]}: {'; '.join(problems)}", flush=True)
                    continue
                score, problems, chosen, audio = best[name]
                sf.write(folder / f"{name}.wav", audio, rate)
                note = {"who": event["who"], "text": event["text"], "take": chosen, "score": round(score, 2)}
                (folder / f"{name}.json").write_text(json.dumps({**note, "problems": problems}, ensure_ascii=False))
                left -= 1
            passed = time.time() - began
            print(
                f"{left} lines left, {passed:.0f} s, {passed / spoken:.1f} s for a second of voice, "
                f"{resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6:.0f} GB of memory",
                flush=True,
            )
            if minutes and left and passed > minutes * 60:
                print(f"Stopped after {minutes:g} minutes. Run it again to continue.")
                return False
        todo = again
    return True


# ---- the mix


def mix(events, cast, folder, out):
    import librosa
    import numpy as np
    import pyloudnorm
    import soundfile as sf
    from scipy.signal import butter, fftconvolve, sosfilt

    meter = pyloudnorm.Meter(SR)

    def db(x):
        return 10 ** (x / 20)

    def cut(x, hz, kind="low", order=2):
        return sosfilt(butter(order, hz / (SR / 2), kind, output="sos"), x, axis=0).astype(np.float32)

    def level(x):
        if len(x) < SR * 0.45:
            x = np.concatenate([x, np.zeros((int(SR * 0.45) - len(x) + 1, *x.shape[1:]), x.dtype)])
        found = meter.integrated_loudness(x)
        return found if found > -70 else -70.0

    def read(path):
        x, rate = sf.read(path, dtype="float32", always_2d=True)
        x = np.repeat(x, 2, 1) if x.shape[1] == 1 else x[:, :2]
        return x if rate == SR else librosa.resample(x.T, orig_sr=rate, target_sr=SR).T

    def fade(x, start, end):
        a, b = min(int(start * SR), len(x)), min(int(end * SR), len(x))
        x = x.copy()
        x[:a] *= np.sin(np.linspace(0, np.pi / 2, a))[:, None]
        if b:
            x[-b:] *= np.cos(np.linspace(0, np.pi / 2, b))[:, None]
        return x

    def tighten(x, longest=0.42, kept=0.30):
        """Trim both ends, and shorten the long silences inside a line."""
        hop = SR // 100
        power = np.sqrt(np.convolve(x**2, np.ones(hop * 2) / (hop * 2), "same"))[::hop]
        loud = np.flatnonzero(power > power.max() * db(-38))
        pieces, start = [], max(0, loud[0] * hop - int(0.03 * SR))
        for before, after in zip(loud, loud[1:], strict=False):
            if (after - before) * hop > longest * SR:
                pieces.append(x[start : int(before * hop + kept * 0.6 * SR)])
                start = int(after * hop - kept * 0.4 * SR)
        pieces.append(x[start : loud[-1] * hop + int(0.10 * SR)])
        for piece in pieces:
            n = min(int(0.008 * SR), len(piece) // 2)
            piece[:n] *= np.linspace(0, 1, n)
            piece[-n:] *= np.linspace(1, 0, n)
        return np.concatenate(pieces)

    def compress(x, threshold=-22, ratio=3):
        power = 10 * np.log10(np.maximum(cut(x**2, 14, order=1), 1e-10))
        gain = -np.maximum(power - threshold, 0) * (1 - 1 / ratio)
        return x * db(np.concatenate([gain[int(0.006 * SR) :], np.zeros(int(0.006 * SR), gain.dtype)]))

    dice = np.random.default_rng(7)
    space = np.arange(int(1.6 * SR)) / SR
    hall = np.stack([cut(dice.normal(size=len(space)), 5000) * np.exp(-space * 4) for _ in range(2)], 1)
    hall /= np.sqrt((hall**2).sum(0))

    def voice(event):
        x = librosa.load(folder / f"{key(event, cast)}.wav", sr=SR)[0].copy()
        x = cut(tighten(x), 80, "high")
        x = x + 0.3 * cut(x, 3500, "high", 1) - 0.12 * (cut(x, 320, order=1) - cut(x, 160, order=1))
        x = compress(x / np.sqrt((x**2).mean()) * db(-20))
        if event["filter"] == "téléphone":
            x = np.tanh(cut(cut(x, 380, "high", 4), 3200, "low", 4) * 5) / 5
        x = x * db(VOICE - level(x))
        angle = (cast[event["who"]].get("pan", 0) + 1) * np.pi / 4
        x = np.stack([x * np.cos(angle), x * np.sin(angle)], 1) * np.sqrt(2)
        if event["filter"] == "hall":
            x = np.concatenate([x, np.zeros((len(hall), 2))])
            wet = np.stack([fftconvolve(x[:, i], hall[:, i])[: len(x)] for i in range(2)], 1)
            x = x * 0.8 + wet * 0.35
        return x.astype(np.float32)

    # First the times: speech leads, and the sounds are placed around it.
    placed, sounds, chapters = [], [], []  # (start, audio), (kind, start, end, event)
    running = {"bed": None, "scene": None}
    now, last, closing, asked = 0.0, None, None, False
    speech_end = 0.0

    def stop(kind, at):
        if running[kind]:
            start, event = running[kind]
            sounds.append((kind, start, at, event))
            running[kind] = None

    for event in events:
        do = event["do"]
        if do == "say":
            x = voice(event)
            gap = 0.0
            if last:
                gap = CUT_IN if event["cut"] else SAME if last == event["who"] else AFTER_QUESTION if asked else TURN
            start = max(0.0, now + gap)
            placed.append((start, x))
            now = speech_end = start + len(x) / SR - (1.6 if event["filter"] == "hall" else 0)
            last, asked = event["who"], event["text"].endswith("?")
        elif do == "pause":
            now, last = now + event["seconds"], None
        elif do == "chapter":
            chapters.append({"start": round(now, 2), "title": event["title"]})
        elif do == "opening":
            start = max(0.0, now - 1.5)
            sounds.append(("theme", start, None, "generique"))
            now, last = start + THEME_HIT + 0.35, None
        elif do == "sting":
            stop("bed", now)
            start = max(0.0, now - 1.0)
            sounds.append(("theme", start, None, "virgule"))
            now, last = start + STING_VOICE, None
        elif do == "closing":
            closing = now
        elif do == "effect":
            sounds.append(("effect", now, None, event))
            if event["wait"]:
                now, last = now + sf.info(event["file"]).duration * 0.8, None
        else:
            stop(do, now)
            if event["file"]:
                running[do] = (now, event)
    for kind in running:
        stop(kind, now)
    length = now + 1.5
    if closing is not None:
        hit = max(speech_end + 0.4, THEME_HIT)
        busy = max((at + STING_VOICE for kind, at, _, _ in sounds if kind == "theme"), default=0)
        start = max(hit - THEME_HIT, busy)  # after a late sting, the theme comes in partway
        sounds = [(k, at, min(end, start + 1.5) if k == "bed" else end, e) for k, at, end, e in sounds]
        sounds = [s for s in sounds if s[0] != "bed" or s[2] > s[1]]
        sounds.append(("theme", start, start - (hit - THEME_HIT), "final"))
        length = hit + 6.3
    total = int(length * SR)

    speech = np.zeros((total, 2), np.float32)
    for start, x in placed:
        i = int(start * SR)
        speech[i : i + len(x)] += x[: total - i]

    # How much someone is speaking, 0 to 1, a hundred times a second. It starts early and lets go slowly.
    hop = SR // 100
    power = np.sqrt((speech[: total // hop * hop].reshape(-1, hop * 2) ** 2).mean(1))
    talking = (power > db(-42)).astype(float)
    held = np.zeros_like(talking)
    for i in np.flatnonzero(talking):
        held[max(0, i - 20) : i + 45] = 1
    shape = np.hanning(31)
    presence = np.convolve(held, shape / shape.sum(), "same")
    clock = np.arange(len(presence)) / 100

    back = np.zeros((total, 2), np.float32)

    def put(x, start, duck):
        i = int(start * SR)
        if i < 0:
            x, i = x[-i:], 0
        x = x[: total - i]
        if not len(x):
            return
        amount = np.interp(np.arange(i, i + len(x)) / SR, clock, presence).astype(np.float32)
        x = x * db(-duck * amount)[:, None]
        middle = cut(cut(x, 900, "high", 1), 4500, "low", 1)  # leave room where speech is understood
        back[i : i + len(x)] += x - middle * (0.4 * amount)[:, None]

    def loop(x, seconds, cross=1.0):
        need, c = int(seconds * SR), int(cross * SR)
        if need <= len(x):
            return x[:need]
        up = np.sin(np.linspace(0, np.pi / 2, c))[:, None]
        made, at = np.zeros((need + len(x), 2), np.float32), 0
        while at < need:
            piece = x.copy()
            if at:
                piece[:c] *= up
            piece[-c:] *= up[::-1]
            made[at : at + len(x)] += piece
            at += len(x) - c
        return made[:need]

    for kind, start, end, event in sounds:
        if kind == "theme":
            x = read(HERE / "music" / f"{event}.ogg")
            x = x * db(THEME - level(x))
            if end:  # seconds of the closing theme to skip
                x = fade(x[int(end * SR) :], 1.0, 0)
            put(x, start, THEME_DUCK)
        elif kind == "effect":
            x = read(event["file"])
            x = x * db(min(EFFECT - level(x), -3 - 20 * np.log10(abs(x).max())) + event["gain"])
            if event["pan"]:
                x = x * np.array([min(1, 1 - event["pan"]), min(1, 1 + event["pan"])], np.float32)
            put(x, start, EFFECT_DUCK)
        else:
            x = read(event["file"])
            loud, duck = (BED, BED_DUCK) if kind == "bed" else (SCENE, SCENE_DUCK)
            x = x * db(loud - level(x) + event["gain"])
            if kind == "scene":  # recordings and long tones fade at their ends, so cross them for longer
                x = loop(x, end - start + 2, min(3, len(x) / SR / 3))
            else:
                x = loop(x, end - start + 2)
            put(fade(x, 1.2, 2.0), start, duck)

    raw, wav = out / "mix.wav", out / "episode.wav"
    sf.write(raw, speech + back, SR, subtype="FLOAT")
    beneath = held[np.minimum(np.arange(0, total, SR // 100) // hop, len(held) - 1)] > 0
    speaking = np.repeat(beneath, SR // 100)[:total]
    above = level(speech[speaking]) - level(back[speaking]) if back.any() else float("inf")

    def measure(path):
        command = ("ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=peak=true:framelog=quiet")
        report = subprocess.run((*command, "-f", "null", "-"), capture_output=True, text=True, check=True).stderr
        report = report[report.rindex("Summary:") :]
        return [float(re.search(rf"\b{name}:\s+(\S+)", report)[1]) for name in ("I", "LRA", "Peak")]

    # One gain for everything, then a limiter that works on four times as many samples, for the true peak.
    gain = -16 - measure(raw)[0]
    for _ in range(3):
        chain = f"volume={gain:.2f}dB,aresample=192000,alimiter=limit={db(-1.8):.4f}:level=0:attack=4:release=80,"
        chain += f"aresample={SR},afade=t=out:st={length - 0.5:.2f}:d=0.5"
        command = ("ffmpeg", "-v", "error", "-y", "-i", str(raw), "-af", chain, "-c:a", "pcm_s24le", str(wav))
        subprocess.run(command, check=True)
        loudness, spread, peak = measure(wav)
        if abs(loudness + 16) < 0.3:
            break
        gain += -16 - loudness
    raw.unlink()

    if chapters and chapters[0]["start"] > 0:
        chapters.insert(0, {"start": 0, "title": "Introduction"})
    (out / "chapters.json").write_text(json.dumps(chapters, ensure_ascii=False, indent=1))
    said = [e for e in events if e["do"] == "say"]
    words = sum(len(e["text"].split()) for e in said)
    spoken = sum(len(x) for _, x in placed) / SR
    lines = [
        f"length: {int(length // 60)} min {length % 60:.0f} s",
        f"loudness: {loudness} LUFS (target -16), spread {spread} LU, true peak {peak} dB (limit -1)",
        f"voice above music and sounds: {above:.0f} dB (at least 12, for the car)",
        f"pace: {words / spoken * 60:.0f} words a minute while speaking (170 to 215 is lively)",
        f"longest time without speech: {silence(placed, length):.1f} s",
    ]
    for e in said:
        note = json.loads((folder / f"{key(e, cast)}.json").read_text())
        if note["problems"]:
            lines.append(f'CHECK {e["who"]} "{e["text"][:60]}": {"; ".join(note["problems"])}')
    (out / "report.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


def silence(placed, length):
    spans = sorted((start, start + len(x) / SR) for start, x in placed)
    longest, end = 0.0, 0.0
    for start, stop in spans:
        longest, end = max(longest, start - end), max(end, stop)
    return max(longest, length - end)


def main():
    options = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options.add_argument("step", choices=("check", "voices", "mix"))
    options.add_argument("script", type=Path)
    options.add_argument("--takes", type=int, default=3, help="most tries for a line that comes out wrong")
    options.add_argument("--minutes", type=float, default=0, help="stop the voices after this time, to continue later")
    chosen = options.parse_args()
    cast = load_cast()
    try:
        events = parse(chosen.script, cast)
    except ScriptError as problem:
        sys.exit(str(problem))
    work = chosen.script.parent / "work"
    if chosen.step == "check":
        describe(events)
    elif chosen.step == "voices":
        sys.exit(0 if speak(events, cast, work / "voices", chosen.takes, chosen.minutes) else 3)
    else:
        said = [e for e in events if e["do"] == "say"]
        missing = [e["text"][:50] for e in said if not (work / "voices" / f"{key(e, cast)}.json").exists()]
        if missing:
            sys.exit(f"{len(missing)} lines have no voice yet, such as: {missing[0]}")
        mix(events, cast, work / "voices", work)


if __name__ == "__main__":
    main()
