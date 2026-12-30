import importlib.util
from pathlib import Path

import pytest

STUDIO = Path(__file__).parent.parent / "studio"
spec = importlib.util.spec_from_file_location("episode", STUDIO / "episode.py")
episode = importlib.util.module_from_spec(spec)
spec.loader.exec_module(episode)


def read(tmp_path, text):
    path = tmp_path / "script.txt"
    path.write_text(text)
    return episode.parse(path, episode.load_cast())


def test_reads_speech_and_directions(tmp_path):
    events = read(
        tmp_path, "// note\nNINA: Bonjour !\nHugo (coupe, téléphone): Allô ?\n## La suite\n[pause: 0.7]\n[final]\n"
    )
    assert [e["do"] for e in events] == ["say", "say", "sting", "chapter", "pause", "closing"]
    assert events[0]["who"] == "NINA" and not events[0]["cut"]
    assert events[1]["who"] == "HUGO" and events[1]["cut"] and events[1]["filter"] == "téléphone"
    assert events[3]["title"] == "La suite" and events[4]["seconds"] == 0.7


def test_sounds_have_a_level_and_a_place(tmp_path):
    bed, scene, effect = read(tmp_path, "[fond: energie, -3 dB]\n[décor: stop]\n[son: impact, gauche, attend]\n")
    assert bed["file"].endswith("energie.ogg") and bed["gain"] == -3
    assert scene["file"] is None
    assert effect["pan"] < 0 and effect["wait"]


def test_uses_the_sounds_beside_the_script(tmp_path):
    (tmp_path / "sons").mkdir()
    (tmp_path / "sons" / "gare.wav").write_bytes(b"")
    assert read(tmp_path, "[décor: gare]")[0]["file"] == str(tmp_path / "sons" / "gare.wav")


def test_reports_every_mistake_at_once(tmp_path):
    text = f"PAUL: Salut\nNINA: Il y a 24 satellites\nHUGO: {'a ' * 220}\n[son: licorne]\nbonjour\n[fond: energie\n"
    with pytest.raises(episode.ScriptError) as caught:
        read(tmp_path, text)
    assert [line.split(":")[0] for line in str(caught.value).splitlines()] == [f"line {n}" for n in range(1, 7)]


def test_changing_a_line_changes_only_its_own_voice(tmp_path):
    cast = episode.load_cast()
    before = [episode.key(e, cast) for e in read(tmp_path, "NINA: Un.\nHUGO: Deux.")]
    after = [episode.key(e, cast) for e in read(tmp_path, "NINA: Un.\nHUGO: Trois.")]
    assert before[0] == after[0] and before[1] != after[1]


def test_all_sounds_and_voices_are_there():
    assert len(list((STUDIO / "music").glob("*.ogg"))) == 5
    assert len(list((STUDIO / "sfx").glob("*.ogg"))) == 12
    for voice in episode.load_cast().values():
        assert (STUDIO / "voices" / voice["sample"]).exists() and voice["words"]
