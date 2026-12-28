"""The tools Claude can use, over MCP's Streamable HTTP transport.

Every request stands alone: there are no sessions, so a restart of the server
goes unnoticed.
"""

import json

from app.library import AUDIO_FORMATS, COVER_FORMATS, LANGUAGES, UPLOAD_MINUTES, InvalidInput

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

INSTRUCTIONS = """\
Publishes episodes of the user's podcast to Apple Podcasts. The show is PUBLIC.

To publish an episode:
1. Produce the audio in the conversation: stereo, 48 kHz, 24-bit WAV or FLAC when possible. Lossless files are
   converted to 256 kbps AAC and their volume is adjusted. MP3 or M4A is published as it is, and must be stereo and
   at least 128 kbps.
2. Include a short spoken mention that the episode was made with AI. Apple requires it. A written mention is added to
   the description automatically, so don't write one.
3. Make a square cover, 3000 x 3000 pixels, JPG or PNG, without transparency. Without one, the show's cover is used.
4. Call create_episode, then upload each file with the commands it returns. If the upload is blocked by network
   settings, give the user the upload page link instead.
5. Call publish_episode, then episode_status until it says published or failed.

Episodes are in French unless the user asks for English. Write titles under 80 characters that say what the episode is
about, without the show's name or an episode number. Write descriptions of one to three short paragraphs of plain text.
Only use text, music and sounds that the user has the right to publish. Ask before deleting an episode."""

ID = {"type": "string", "description": "The episode's id, from create_episode or list_episodes."}
TITLE = {"type": "string", "maxLength": 250}
DESCRIPTION = {"type": "string", "maxLength": 3500, "description": "Plain text. Blank lines separate paragraphs."}
CHAPTERS = {
    "type": "array",
    "description": "In order. The first normally starts at 0.",
    "items": {
        "type": "object",
        "properties": {"start": {"type": "number", "description": "Seconds."}, "title": {"type": "string"}},
        "required": ["start", "title"],
    },
}


def tool(name, title, description, properties, required, **hints):
    return {
        "name": name,
        "title": title,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
        "annotations": {"title": title, "openWorldHint": False, **hints},
    }


TOOLS = [
    tool(
        "create_episode",
        "Create an episode",
        "Create an episode and get links to upload its audio and cover. Nothing is public until publish_episode.",
        {
            "title": TITLE,
            "description": DESCRIPTION,
            "language": {"type": "string", "enum": list(LANGUAGES), "default": "fr"},
            "audio_format": {"type": "string", "enum": list(AUDIO_FORMATS)},
            "cover_format": {
                "type": "string",
                "enum": list(COVER_FORMATS),
                "description": "Leave out to use the show's cover.",
            },
            "chapters": CHAPTERS,
            "audio_url": {
                "type": "string",
                "description": "An https address to fetch the audio from, instead of uploading it. Up to 500 MB.",
            },
        },
        ["title", "description", "audio_format"],
        readOnlyHint=False,
        destructiveHint=False,
    ),
    tool(
        "publish_episode",
        "Publish an episode",
        "Process the uploaded files and add the episode to the public feed. Takes a few minutes.",
        {"id": ID},
        ["id"],
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
    ),
    tool(
        "episode_status",
        "Check an episode",
        "Get an episode's details and whether it is waiting for files, processing, published or failed.",
        {"id": ID},
        ["id"],
        readOnlyHint=True,
    ),
    tool("list_episodes", "List episodes", "List all episodes, newest first.", {}, [], readOnlyHint=True),
    tool(
        "update_episode",
        "Edit an episode",
        "Change an episode's title, description or chapters. Leave out what stays the same.",
        {"id": ID, "title": TITLE, "description": DESCRIPTION, "chapters": CHAPTERS},
        ["id"],
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
    ),
    tool(
        "delete_episode",
        "Delete an episode",
        "Permanently delete an episode and its files. Only when the user asked to delete it.",
        {"id": ID},
        ["id"],
        readOnlyHint=False,
        destructiveHint=True,
    ),
]


def summary(episode):
    keys = ("id", "title", "status", "error", "language", "published_at", "description", "chapters")
    result = {key: episode[key] for key in keys if episode.get(key)}
    if episode.get("audio"):
        result["audio"] = episode["audio"]
    return result


class Tools:
    def __init__(self, library, start_publishing, upload_page):
        self.library = library
        self.start_publishing = start_publishing
        self.upload_page = upload_page

    def call(self, name, given):
        if name not in {t["name"] for t in TOOLS}:
            raise InvalidInput(f"There is no tool named {name}.")
        definition = next(t for t in TOOLS if t["name"] == name)["inputSchema"]
        unknown = set(given) - set(definition["properties"])
        missing = set(definition["required"]) - set(given)
        if unknown or missing:
            names = ", ".join(sorted(unknown or missing))
            raise InvalidInput(f"{'Unknown' if unknown else 'Missing'}: {names}.")
        return getattr(self, name)(**given)

    def create_episode(self, **given):
        episode, uploads = self.library.create(**given)
        result = {"id": episode["id"], "status": episode["status"]}
        if uploads:
            result["upload_commands"] = [
                f"curl --fail --show-error --upload-file YOUR_{kind.upper()}_FILE '{url}'"
                for kind, url in uploads.items()
            ]
            result["upload_page_for_user"] = self.upload_page(episode["id"])
            result["links_expire_after_minutes"] = UPLOAD_MINUTES
        return result

    def publish_episode(self, id):
        return summary(self.start_publishing(id))

    def episode_status(self, id):
        return summary(self.library.episode(id))

    def list_episodes(self):
        keys = ("id", "title", "status", "language", "published_at")
        return {"episodes": [{k: e[k] for k in keys if e.get(k)} for e in self.library.episodes()]}

    def update_episode(self, id, **changes):
        return summary(self.library.update(id, **changes))

    def delete_episode(self, id):
        return {"deleted": self.library.delete(id)["title"]}


def answer(message, tools):
    """Handle one JSON-RPC message. Returns None when no answer is due."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return failure(None, -32600, "Invalid request")
    if "id" not in message or "method" not in message:
        return None
    request_id, method, params = message["id"], message["method"], message.get("params") or {}
    if not isinstance(params, dict):
        return failure(request_id, -32602, "params must be an object")
    if method == "initialize":
        asked = params.get("protocolVersion")
        result = {
            "protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "podcast", "title": "Podcast publisher", "version": "1.0.0"},
            "instructions": INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name, given = params.get("name"), params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(given, dict):
            return failure(request_id, -32602, "name must be a string and arguments an object")
        try:
            value, failed = tools.call(name, given), False
        except InvalidInput as error:
            value, failed = {"error": str(error)}, True
        text = json.dumps(value, ensure_ascii=False, indent=1)
        result = {"content": [{"type": "text", "text": text}], "isError": failed}
    else:
        return failure(request_id, -32601, f"Method not found: {method}")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def failure(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
