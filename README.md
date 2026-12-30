# Nicoco Show publisher

Publishes a podcast made with Claude to Apple Podcasts. It fits in Oracle's
Always Free account, and its server can also be at Akamai Cloud.

- **Oracle Object Storage** serves the feed, audio and covers to listeners.
- **A small server** receives new episodes, prepares the files and updates the
  feed. Listeners don't depend on it.
- **A connector** lets Claude create, publish, edit and delete episodes from any
  chat. An upload page does the same by hand.

Lossless stereo audio is published as 256 kbps AAC, close to Apple's loudness
target. Stereo MP3 and AAC of at least 128 kbps are published unchanged.

To set it up or update it, see [setup/README.md](setup/README.md). The podcast's
title, author and description are in `show.json`.

## Make an episode

[studio/](studio/README.md) turns a script into a finished episode: two AI voices, the
theme, scenes and sound effects, mixed at Apple's loudness.

## Develop

Needs Python 3.12 or later, and ffmpeg.

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest ruff
.venv/bin/ruff check .
.venv/bin/python -m pytest
```
