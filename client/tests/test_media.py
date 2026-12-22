"""Where a session had an image or a file, swint sends what kind it was, its size and its sha256: never its bytes, its
name or its path."""

import base64
import hashlib
import json

import pytest

from swint import media
from swint.claude_code import Session

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00EXIF GPS 52.1N" + bytes(range(256)) * 960  # 245,775 bytes
B64 = base64.b64encode(PNG).decode()
SHA = hashlib.sha256(PNG).hexdigest()


def test_a_placeholder_says_kind_size_and_hash_only():
    assert media.from_base64("image/png", B64) == {"mime": "image/png", "bytes": len(PNG), "sha256": SHA}
    assert media.label([media.from_base64("image/png", B64)]) == "[Image: PNG, 240 KB]"
    assert media.from_url("data:image/png;base64," + B64) == media.from_base64("image/png", B64)
    assert media.label([media.item("application/pdf", b"x" * 3_000_000)]) == "[File: PDF, 2.9 MB]"
    assert media.label([media.item("image/jpeg", b"abc")]) == "[Image: JPEG, 3 bytes]"
    assert media.label([media.item("image/png")]) == "[Image: PNG]"  # the bytes are not there


@pytest.mark.parametrize(
    "url",
    ["file:///home/someone/Pictures/passport.png", "https://example.com/a.png?token=secret", "/home/someone/a.png", 5],
)
def test_of_any_other_url_nothing_is_kept(url):
    assert media.from_url(url) == {"mime": "application/octet-stream", "bytes": None, "sha256": None}
    assert media.label([media.from_url(url)]) == "[File]"


@pytest.mark.parametrize("kind", ["Image/PNG; name=a.png", "image/png\n[Image: fake]", "../../etc", None, 7])
def test_a_mime_type_that_does_not_look_like_one_is_not_sent(kind):
    assert media.item(kind)["mime"] in ("application/octet-stream", "image/png") and "\n" not in media.label(
        [media.item(kind)]
    )
    assert media.mime("Image/PNG") == "image/png" and media.mime("image/png; name=a.png") == "application/octet-stream"


def test_data_that_is_not_base64_gives_no_size():
    assert media.from_base64("image/png", None) == {"mime": "image/png", "bytes": None, "sha256": None}


# ---------- Claude Code, in the shape its transcripts have: an image that a tool returned, inside the tool's result

BASE = {"sessionId": "s1", "cwd": "/w", "isSidechain": False, "timestamp": "2026-12-17T10:00:03Z"}
IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": B64}}


def events(*content, capture="redacted"):
    s = Session(host="h", capture=capture)
    return [
        e for e in s.line({**BASE, "type": "user", "uuid": "u2", "message": {"role": "user", "content": list(content)}})
    ]


@pytest.mark.parametrize("capture", ["redacted", "full", "metadata"])
def test_claude_code_an_image_from_a_tool(capture):
    (e,) = events({"type": "tool_result", "tool_use_id": "t1", "content": [IMAGE]}, capture=capture)
    assert e["kind"] == "tool_result" and e["payload"]["media"] == [
        {"mime": "image/png", "bytes": len(PNG), "sha256": SHA}
    ]
    if capture != "metadata":
        assert e["payload"]["output"] == "[Image: PNG, 240 KB]"
    assert B64[:40] not in json.dumps(e) and "EXIF" not in json.dumps(e)


def test_claude_code_text_and_an_image_from_a_tool():
    text = {"type": "text", "text": "the screenshot:"}
    (e,) = events({"type": "tool_result", "tool_use_id": "t1", "content": [text, IMAGE]})
    assert e["payload"]["output"] == "the screenshot:\n[Image: PNG, 240 KB]" and len(e["payload"]["media"]) == 1


def test_claude_code_an_image_and_a_file_the_person_gave():
    pdf = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": B64}}
    linked = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png?token=secret"}}
    evs = events({"type": "text", "text": "look"}, IMAGE, pdf, linked)
    assert [e["payload"]["text"] for e in evs] == ["look", "[Image: PNG, 240 KB]", "[File: PDF, 240 KB]", "[Image]"]
    assert [e["payload"]["from"] for e in evs] == ["operator"] * 4
    assert "example.com" not in json.dumps(evs) and len({e["id"] for e in evs}) == 4
    assert "media" not in evs[0]["payload"] and evs[3]["payload"]["media"] == [
        {"mime": "image/*", "bytes": None, "sha256": None}
    ]


def test_claude_code_a_result_without_media_is_as_before():
    (e,) = events({"type": "tool_result", "tool_use_id": "t1", "content": "a\nb"})
    assert e["payload"] == {"call_id": "t1", "is_error": False, "output": "a\nb"}


# ---------- Codex, with the item shapes of its source (codex-rs/protocol: models.rs, user_input.rs, items.rs)

PATH = "/home/someone/Pictures/passport scan.png"
URL = "data:image/png;base64," + B64


@pytest.fixture
def new_codex(tmp_path, monkeypatch):
    import shutil

    from test_codex import HERE

    shutil.copytree(HERE / "new", tmp_path / "codex")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    return tmp_path / "codex"


@pytest.fixture
def old_codex(tmp_path, monkeypatch):
    import shutil

    from test_codex import HERE

    shutil.copytree(HERE / "old", tmp_path / "codex")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    return tmp_path / "codex"


def rewrite(home, id, edit):
    from test_codex import path_of

    p = path_of(home, id)
    lines = [json.loads(x) for x in p.read_text().splitlines()]
    for d in lines:
        edit(d)
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def test_codex_a_local_image_the_person_pasted_leaves_no_path(new_codex):
    from test_codex import NEW, sent

    def edit(d):
        p = d.get("payload", {})
        if p.get("type") == "message" and p.get("role") == "user" and p["content"][0]["text"].startswith("RUN"):
            # local_image_content_items: the tag with the path, the image, the closing tag, then what was typed
            p["content"] = [
                {"type": "input_text", "text": f'<image name=[Image #1] path="{PATH}">'},
                {"type": "input_image", "image_url": URL, "detail": "original"},
                {"type": "input_text", "text": "</image>"},
                {"type": "input_text", "text": f"Codex could not read the local image at `{PATH}`: gone"},
                {"type": "input_text", "text": p["content"][0]["text"]},
            ]
        if p.get("type") == "item_completed" and p["item"]["type"] == "UserMessage":
            if p["item"]["content"][0]["text"].startswith("RUN"):
                p["item"]["content"] = [
                    {"type": "local_image", "path": PATH},
                    {"type": "image", "image_url": URL, "detail": "high"},
                    {"type": "image", "file_id": "file_123"},
                    *p["item"]["content"],
                ]

    rewrite(new_codex, NEW["talk"], edit)
    events = sent(new_codex, NEW["talk"]).events
    whole = json.dumps(events)
    assert "passport" not in whole and "/home/someone" not in whole and B64[:40] not in whole
    (asked,) = [e for e in events if e["kind"] == "message" and "RUN" in str(e["payload"]["text"])]
    assert asked["payload"]["text"] == "RUN echo hello from the shell\n[Image: PNG]\n[Image: PNG, 240 KB]\n[Image]"
    assert asked["payload"]["media"] == [
        {"mime": "image/png", "bytes": None, "sha256": None},  # known by its name's ending only; the file isn't read
        {"mime": "image/png", "bytes": len(PNG), "sha256": SHA},
        {"mime": "image/*", "bytes": None, "sha256": None},
    ]


def test_codex_images_from_a_tool_and_from_image_generation(new_codex):
    from test_codex import NEW, sent

    def edit(d):
        p = d.get("payload", {})
        if p.get("type") == "function_call_output" and p.get("call_id") == "call_3":
            # what view_image gives back: one image, no text, no path
            p["output"] = [{"type": "input_image", "image_url": "data:application/octet-stream;base64," + B64}]

    rewrite(new_codex, NEW["tool"], edit)
    from test_codex import path_of

    p = path_of(new_codex, NEW["tool"])
    lines = p.read_text().splitlines()
    first = json.loads(lines[-1])
    made = {
        "timestamp": first["timestamp"],
        "type": "response_item",
        "payload": {"id": "ig_123", "type": "image_generation_call", "status": "completed", "result": B64},
    }
    viewed = {
        "timestamp": first["timestamp"],
        "type": "event_msg",
        "payload": {
            "type": "item_completed",
            "thread_id": NEW["tool"],
            "turn_id": "t",
            "item": {"type": "ImageView", "id": "call_9", "path": "file://" + PATH, "environment_id": "local"},
        },
    }
    p.write_text("\n".join([*lines, json.dumps(made), json.dumps(viewed)]) + "\n")
    events = sent(new_codex, NEW["tool"]).events
    whole = json.dumps(events)
    assert "passport" not in whole and B64[:40] not in whole
    (viewed_result,) = [e for e in events if e["kind"] == "tool_result" and e["payload"]["call_id"] == "call_3"]
    assert viewed_result["payload"]["media"] == [{"mime": "image/png", "bytes": len(PNG), "sha256": SHA}]
    assert viewed_result["payload"]["output"] == "[Image: PNG, 240 KB]"  # its type from its first bytes
    (generated,) = [e for e in events if e["kind"] == "tool_result" and e["payload"]["call_id"] == "ig_123"]
    assert (
        generated["payload"]["media"][0]["sha256"] == SHA and generated["payload"]["output"] == "[Image: PNG, 240 KB]"
    )


def test_codex_the_older_format_lists_images_beside_the_text(old_codex):
    from test_codex import OLD, sent

    def edit(d):
        p = d.get("payload", {})
        if p.get("type") == "user_message" and p["message"].startswith("RUN"):
            p.update(images=[URL], local_images=[PATH], file_ids=["file_1"])

    rewrite(old_codex, OLD["talk"], edit)
    events = sent(old_codex, OLD["talk"]).events
    assert "passport" not in json.dumps(events)
    (asked,) = [e for e in events if e["kind"] == "message" and "RUN" in str(e["payload"]["text"])]
    assert [m["mime"] for m in asked["payload"]["media"]] == ["image/png", "image/png", "image/*"]
    assert asked["payload"]["text"].endswith("[Image: PNG, 240 KB]\n[Image: PNG]\n[Image]")


# ---------- OpenCode, with the shapes of its API (Session.Message.User.files, Tool.FileContent)


def test_opencode_files_of_the_person_and_of_a_tool():
    from swint import opencode

    sid = "ses_" + "a" * 26
    s = opencode.Session(sid, log=lambda m: None)
    user = {
        "id": "msg_" + "0" * 26,
        "type": "user",
        "time": {"created": 1797713305591},
        "text": "what is this?",
        "files": [
            {
                "data": B64,
                "mime": "image/png",
                "source": {"type": "uri", "uri": "file://" + PATH},
                "name": "passport.png",
            }
        ],
    }
    tool = {
        "type": "tool",
        "id": "c1",
        "name": "read",
        "state": {
            "status": "completed",
            "input": {},
            "content": [
                {"type": "text", "text": "read it"},
                {"type": "file", "uri": "file://" + PATH, "mime": "image/png", "name": "passport.png"},
                {"type": "file", "uri": URL, "mime": "image/png", "name": None},
            ],
        },
        "time": {"created": 1797713306174, "completed": 1797713307406},
    }
    answer = {
        "id": "msg_" + "1" * 26,
        "type": "assistant",
        "time": {"created": 1797713306000, "completed": 1797713307500},
        "content": [tool],
    }
    events = s.message(user, sid) + s.message(answer, sid)
    whole = json.dumps(events)
    assert "passport" not in whole and "/home/someone" not in whole and B64[:40] not in whole
    (asked,) = [e for e in events if e["kind"] == "message"]
    assert asked["payload"]["text"] == "what is this?\n[Image: PNG, 240 KB]"
    assert asked["payload"]["media"] == [{"mime": "image/png", "bytes": len(PNG), "sha256": SHA}]
    (result,) = [e for e in events if e["kind"] == "tool_result"]
    assert result["payload"]["output"] == "read it\n[Image: PNG]\n[Image: PNG, 240 KB]"
    assert [m["bytes"] for m in result["payload"]["media"]] == [None, len(PNG)]


# ---------- what each capture level actually sends: the placeholder in all three, as SECURITY.md says


def placeholders_only(events, capture):
    """Each event with media: the placeholder's three fields and nothing else, the text shaped by the capture level,
    and nothing of the bytes, the name or the path anywhere in what is sent."""
    with_media = [e for e in events if "media" in e["payload"]]
    assert with_media
    for e in with_media:
        assert all(set(m) == {"mime", "bytes", "sha256"} for m in e["payload"]["media"])
        text = e["payload"].get("text", e["payload"].get("output"))
        if capture == "metadata":
            assert isinstance(text, dict) and set(text) == {"chars"}  # only its length
        else:
            assert isinstance(text, str) and text.endswith("]")  # the placeholder's line
    whole = json.dumps(events)
    assert B64[:40] not in whole and "passport" not in whole and "/home/someone" not in whole and "EXIF" not in whole
    return with_media


@pytest.mark.parametrize("capture", ["redacted", "full", "metadata"])
def test_each_capture_level_claude_code(capture):
    evs = events({"type": "tool_result", "tool_use_id": "t1", "content": [IMAGE]}, capture=capture)
    evs += events({"type": "text", "text": "look"}, IMAGE, capture=capture)
    sent = placeholders_only(evs, capture)
    assert [m["sha256"] for e in sent for m in e["payload"]["media"]] == [SHA, SHA]  # a known file can be recognized


@pytest.mark.parametrize("capture", ["redacted", "full", "metadata"])
def test_each_capture_level_codex(old_codex, capture):
    from test_codex import OLD, sent

    def edit(d):
        p = d.get("payload", {})
        if p.get("type") == "user_message" and p["message"].startswith("RUN"):
            p.update(images=[URL], local_images=[PATH], file_ids=["file_1"])

    rewrite(old_codex, OLD["talk"], edit)
    (asked,) = placeholders_only(sent(old_codex, OLD["talk"], capture=capture).events, capture)
    assert asked["payload"]["media"][0] == {"mime": "image/png", "bytes": len(PNG), "sha256": SHA}


@pytest.mark.parametrize("capture", ["redacted", "full", "metadata"])
def test_each_capture_level_opencode(capture):
    from swint import opencode

    sid = "ses_" + "a" * 26
    s = opencode.Session(sid, capture=capture, log=lambda m: None)
    user = {
        "id": "msg_" + "0" * 26,
        "type": "user",
        "time": {"created": 1797713305591},
        "text": "what is this?",
        "files": [
            {
                "data": B64,
                "mime": "image/png",
                "source": {"type": "uri", "uri": "file://" + PATH},
                "name": "passport.png",
            }
        ],
    }
    (asked,) = placeholders_only(s.message(user, sid), capture)
    assert asked["payload"]["media"] == [{"mime": "image/png", "bytes": len(PNG), "sha256": SHA}]


@pytest.mark.parametrize(
    "url, size, digest",
    [
        ("data:text/plain,A%20B", 3, hashlib.sha256(b"A B").hexdigest()),
        ("data:,%00%FF", 2, hashlib.sha256(b"\x00\xff").hexdigest()),
        ("data:text/plain;base64,YQ%3D%3D", 1, hashlib.sha256(b"a").hexdigest()),
        ("data:,a+b", 3, hashlib.sha256(b"a+b").hexdigest()),
        ("data:;base64,", 0, hashlib.sha256(b"").hexdigest()),  # an empty file is one
        ("data:;base64,!!!!", None, None),
        ("data:;base64,YQ==junk", None, None),
        ("data:;base64x,YQ==", 4, hashlib.sha256(b"YQ==").hexdigest()),  # not the marker: the text as it is
    ],
)
def test_a_data_url_is_read_as_rfc_2397_has_it(url, size, digest):
    m = media.from_url(url)
    assert (m["bytes"], m["sha256"]) == (size, digest)


@pytest.mark.parametrize("data", ["!!!!", "YQ==junk", "YQ", "Y Q = =x", "\u00e9\u00e9\u00e9\u00e9"])
def test_base64_is_read_strictly(data):
    assert media.from_base64("image/png", data) == {"mime": "image/png", "bytes": None, "sha256": None}


def test_base64_may_be_broken_over_lines():
    assert media.from_base64("image/png", "YW\nJj \r\n")["bytes"] == 3 and media.from_base64("x/y", "")["bytes"] == 0
