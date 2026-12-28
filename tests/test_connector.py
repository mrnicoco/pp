import json

import pytest

from app.connector import TOOLS, VERSIONS, Tools, answer


@pytest.fixture
def ask(library):
    tools = Tools(library, library.episode, lambda episode_id: f"https://podcast.test/upload#{episode_id}")

    def ask(method, params=None, **changes):
        return answer({"jsonrpc": "2.0", "id": 1, "method": method, "params": params} | changes, tools)

    return ask


@pytest.fixture
def call(ask):
    """Call a tool. Returns (value, whether it failed)."""

    def call(name, **arguments):
        result = ask("tools/call", {"name": name, "arguments": arguments})["result"]
        return json.loads(result["content"][0]["text"]), result["isError"]

    return call


@pytest.mark.parametrize("asked, given", [(VERSIONS[1], VERSIONS[1]), ("1999-01-01", VERSIONS[0]), ([], VERSIONS[0])])
def test_initialize(ask, asked, given):
    result = ask("initialize", {"protocolVersion": asked})["result"]
    assert result["protocolVersion"] == given
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] and result["instructions"]


def test_ping_and_unknown_method(ask):
    assert ask("ping") == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert ask("resources/list")["error"]["code"] == -32601


def test_every_listed_tool_exists_and_says_what_it_does(ask):
    listed = ask("tools/list")["result"]["tools"]
    assert listed == TOOLS
    for tool in listed:
        assert callable(getattr(Tools, tool["name"]))
        assert set(tool["inputSchema"]["required"]) <= set(tool["inputSchema"]["properties"])
        assert "readOnlyHint" in tool["annotations"]
    assert [t["name"] for t in listed if t["annotations"].get("destructiveHint")] == ["delete_episode"]


def test_notifications_and_responses_get_no_answer(ask):
    assert answer({"jsonrpc": "2.0", "method": "notifications/initialized"}, None) is None
    assert answer({"jsonrpc": "2.0", "method": "tools/call", "params": [1]}, None) is None
    assert answer({"jsonrpc": "2.0", "id": 1, "result": {}}, None) is None


@pytest.mark.parametrize("message", [None, [], "ping", 5, {}, {"id": 1, "method": "ping"}])
def test_invalid_messages(message):
    assert answer(message, None)["error"]["code"] == -32600


@pytest.mark.parametrize(
    "method, params",
    [
        ("initialize", ["x"]),
        ("tools/call", "x"),
        ("tools/call", {}),
        ("tools/call", {"name": ["list_episodes"]}),
        ("tools/call", {"name": "list_episodes", "arguments": "x"}),
        ("tools/call", {"name": "list_episodes", "arguments": [{}]}),
        ("tools/call", {"name": "list_episodes", "arguments": 3}),
    ],
)
def test_malformed_params(ask, method, params):
    assert ask(method, params)["error"]["code"] == -32602


def test_tool_problems_are_explained(call):
    assert call("__init__") == ({"error": "There is no tool named __init__."}, True)
    assert call("episode_status") == ({"error": "Missing: id."}, True)
    assert call("list_episodes", x=1) == ({"error": "Unknown: x."}, True)
    assert call("episode_status", id="../show") == ({"error": "That episode doesn't exist."}, True)


def test_create_gives_commands_and_an_upload_page(call, library):
    made, failed = call("create_episode", title="Été", description="b", audio_format="flac", cover_format="png")
    assert not failed
    audio, cover = (link["url"] for link in library.private.links.values())
    assert made["upload_commands"] == [
        f"curl --fail --show-error --upload-file YOUR_AUDIO_FILE '{audio}'",
        f"curl --fail --show-error --upload-file YOUR_COVER_FILE '{cover}'",
    ]
    assert made["upload_page_for_user"].endswith(made["id"])


def test_create_from_an_address_gives_no_upload_page(call):
    made, _ = call("create_episode", title="a", description="b", audio_format="mp3", audio_url="https://a.test/a.mp3")
    assert set(made) == {"id", "status"}


def test_edit_list_and_delete(call, make_episode):
    episode = make_episode(published_at="2026-01-01T00:00:00+00:00")
    changed, _ = call("update_episode", id=episode["id"], title="Neuf")
    assert changed["title"] == "Neuf" and changed["audio"] == episode["audio"]
    assert "links" not in changed
    assert [e["title"] for e in call("list_episodes")[0]["episodes"]] == ["Neuf"]
    assert call("delete_episode", id=episode["id"]) == ({"deleted": "Neuf"}, False)
    assert call("list_episodes")[0] == {"episodes": []}
