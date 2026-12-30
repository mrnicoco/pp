# The studio: from a script to an episode

Makes the audio of an episode: two AI voices, the theme, scenes and sound effects, mixed for a car.

```
studio/setup.sh                                        # once per machine, about 10 GB
PY=~/.nicoco-studio/root/envs/t/bin/python
$PY studio/episode.py check  my-episode/script.txt     # finds mistakes, estimates the length
$PY studio/episode.py voices my-episode/script.txt     # slow, and continues where it stopped
$PY studio/episode.py mix    my-episode/script.txt     # episode.wav, chapters.json, report.txt in my-episode/work
```

It needs Linux, ffmpeg, 16 GB of memory, and access to `conda.anaconda.org`, `pypi.org`,
`files.pythonhosted.org` and `huggingface.co` with its download servers. `voices` stops by itself with
`--minutes 8`, for a tool that limits how long a command may run. Its exit code is 3 while lines are left.

## The script

One line per event, in the order of listening. `//` starts a comment.

| Line | What it does |
| --- | --- |
| `NINA: Et il a raison !` | Speech, at most 420 characters. Numbers in letters |
| `HUGO (coupe): Eh bien non !` | Speech that starts before the other one has finished |
| `HUGO (téléphone): Allô ?` | Speech on a phone. `(hall)` puts it in a large room |
| `[générique]` | The opening theme. Speech comes back on its last chord, 16 seconds later |
| `## Titre` | The sting, and a new chapter. `[virgule]` and `[chapitre: Titre]` do one of the two |
| `[fond: energie, -3 dB]` | A music bed until `[fond: stop]` or the next sting. Also `mystere` |
| `[décor: espace]` | The sound of a place until `[décor: stop]`. Also `vent`, `machine` |
| `[son: impact, gauche]` | An effect, without waiting. `droite`, `attend` and a level also work |
| `[pause: 0.7]` | Silence, in seconds |
| `[final]` | Last line. The closing theme starts under the last words and ends the episode |

Effects: `passage`, `montee`, `impact`, `clic`, `donnees`, `horloge`, `radio`, `coeur`, `idee`. A WAV or FLAC file in
a folder `sons` beside the script can be used by its name too, as an effect or as a scene.

## Where the sounds come from

The music and effects are the Offscreen projects `nicoco-show-theme` and `nicoco-show-sons`, with a copy in
`offscreen/`. After a change there, save it in the copy and run `studio/sounds.sh`, which renders the files again.

`voices/` holds a sample of each voice, which all episodes imitate. The voices don't belong to real people: they were
designed from a description with Qwen3-TTS. `voices/cast.json` gives their names, places and descriptions.
