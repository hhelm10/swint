"""`swint key` against a stand-in for the providers. The keys here are made up."""

import json
import os
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from swint import cli, gateway, keys, runner_config

pytest.importorskip("cryptography")
from test_runner import config, place  # noqa: E402, F401

OR, OTHER, AI = (
    "sk-or-v1-" + "a1b2" * 12 + "WXYZ",
    "sk-or-v1-" + "c3d4" * 12 + "QRST",
    "sk-proj-" + "e5f6" * 12 + "LMNO",
)
INFO = {
    "label": "sk-or-v1-a1b...XYZ",
    "limit": 5,
    "limit_remaining": 4.2,
    "limit_reset": "monthly",
    "usage": 0.8,
    "is_management_key": False,
    "effective_budget": None,
}


@pytest.fixture
def up(monkeypatch):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            h.seen.append(
                (
                    self.path,
                    self.headers["Authorization"]
                    or self.headers["x-goog-api-key"]
                    or (self.headers["x-api-key"], self.headers["anthropic-version"]),
                )
            )
            body = json.dumps(
                {"data": h.info} if self.path.startswith("/or/") else {"object": "list", "data": [{"id": "m"}]}
            ).encode()
            self.send_response(h.status)
            if h.status == 302:
                self.send_header("Location", "/stolen")
            self.end_headers()
            self.wfile.write(body)

    h = HTTPServer(("127.0.0.1", 0), H)
    h.seen, h.status, h.info = [], 200, dict(INFO)
    threading.Thread(target=h.serve_forever, args=(0.05,), daemon=True).start()
    monkeypatch.setitem(gateway.PROVIDERS, "openrouter", f"http://127.0.0.1:{h.server_port}/or")
    monkeypatch.setitem(gateway.PROVIDERS, "openai", f"http://127.0.0.1:{h.server_port}/ai")
    monkeypatch.setitem(gateway.PROVIDERS, "anthropic", f"http://127.0.0.1:{h.server_port}/an")
    monkeypatch.setitem(gateway.PROVIDERS, "google", f"http://127.0.0.1:{h.server_port}/go")
    yield h
    h.shutdown()
    h.server_close()


@pytest.fixture
def here(place, up, monkeypatch, capsys):  # noqa: F811
    """Runs `swint key`, and checks each time that no key is in what it says."""
    monkeypatch.setattr(runner_config, "KEYS", place / "cfg" / "keys.env")
    monkeypatch.setattr(runner_config, "SETUP", place / "runner.json")

    def run(*args, stdin=None, typed=None, answer="no"):
        monkeypatch.setattr(
            sys,
            "stdin",
            type("In", (), {"isatty": lambda s: typed is not None, "readline": lambda s: (stdin or "") + "\n"})(),
        )
        monkeypatch.setattr(keys.getpass, "getpass", lambda q: typed)
        monkeypatch.setattr("builtins.input", lambda q: print(q) or answer)
        code = 0
        try:
            cli.main(["key", *args])
        except SystemExit as e:
            code = e.code
        c = capsys.readouterr()
        said = c.out + c.err + (code if isinstance(code, str) else "")
        for k in (OR, OTHER, AI):
            assert k not in said and k[:16] not in said and k[-5:] not in said
        return code in (0, None), said

    run.file, run.place, run.up = place / "cfg" / "keys.env", place, up

    def write(listed=None, **kw):
        (place / "runner.json").write_text(json.dumps(config(place, listed, **kw)))
        (place / "runner.json").chmod(0o600)

    run.config = write
    return run


MODELS = {"models": {"openrouter:a/b": {"input": 1, "output": 2}}}


def test_add_list_remove(here):
    here.config({"gateway": True}, gateway=MODELS)  # neither a file nor a variable is named
    ok, said = here("add", "openrouter", typed=f" {OR} ")
    assert (
        ok
        and f"added a key for openrouter: …{OR[-4:]}, accepted by openrouter; limit $5.00 monthly, $4.20 left, used "
        "$0.80 so far"
        in said
    )
    assert "live runs of survey use it" in said and "needs no restart" in said and "warning" not in said
    assert (
        here.up.seen == [("/or/key", f"Bearer {OR}")]
        and stat.S_IMODE(here.file.stat().st_mode) == 0o600
        and stat.S_IMODE(here.file.parent.stat().st_mode) == 0o700
    )
    assert runner_config.load().gateway.keys() == {"openrouter": ("openrouter", OR)} and "no key for" not in " ".join(
        runner_config.load().live_notes({})
    )
    ok, said = here("list")
    assert (
        ok
        and f"…{OR[-4:]}" in said
        and f"added {time.strftime('%Y-%m-%d')}" in said
        and "$4.20 left" in said
        and "openai" not in said
    )
    ok, said = here("add", "openrouter", stdin=OTHER)
    assert (
        ok and f"replaced the key …{OR[-4:]} of openrouter: …{OTHER[-4:]}" in said and OR not in here.file.read_text()
    )
    ok, said = here("remove", "openrouter")
    assert (
        ok
        and "live runs of survey cannot call models of openrouter" in said
        and here.file.read_text() == ""
        and runner_config.load().gateway.keys() == {}
    )
    assert here("remove", "openrouter") == (False, "there is no key for openrouter here") and here("list")[
        1
    ].startswith("no keys here")
    assert "Add it with: swint key add openrouter" in " ".join(runner_config.load().live_notes({}))


def test_the_file_that_the_config_names(here):
    f = here.place / "models.env"
    f.write_text("# mine\nexport OR_KEY='old'\nOTHER=1\nOR_KEY_2=x\n")
    f.chmod(0o640)  # as it was, the runner would refuse it
    here.config({"gateway": True}, gateway={**MODELS, "env_file": str(f), "keys": {"openrouter": "OR_KEY"}})
    assert here("add", "openrouter", stdin=OR)[0]
    lines = f.read_text().splitlines()
    assert (
        lines[:3] == ["# mine", "OTHER=1", "OR_KEY_2=x"]
        and lines[-1] == f"OR_KEY={OR}"
        and len(lines) == 5
        and stat.S_IMODE(f.stat().st_mode) == 0o600
    )
    assert not here.file.exists() and runner_config.load().gateway.keys()["openrouter"][1] == OR
    f.write_text(f"OR_KEY={OR}\n")
    assert "added by hand" in here("list")[1]


def test_designs_have_the_same_key(here):
    allowed = {"live": True, "max_usd": 1, "max_minutes": 60, "max_agents": 5, **MODELS}
    here.config(designs=allowed)
    assert here("add", "openrouter", stdin=OR)[0] and runner_config.load().designs.keys() == {
        "openrouter": ("openrouter", OR)
    }
    own = here.place / "own.env"
    here.config(
        {"gateway": True},
        gateway=MODELS,
        designs={**allowed, "env_file": str(own), "connections": {"openrouter": "MINE"}},
    )
    ok, said = here("add", "openrouter", stdin=OTHER)
    assert (
        ok
        and "live runs of survey, designs use it" in said
        and own.read_text().endswith(f"MINE={OTHER}\n")
        and here.file.read_text().count(OTHER) == 1
    )
    here.config(designs={**allowed, "connections": {"main": "MAIN"}})
    assert "designs still finds no key" in here("add", "openrouter", stdin=OR)[1]


def test_when_nothing_uses_it_yet(here):
    ok, said = here("add", "openrouter", stdin=OR)
    assert ok and "there is no" in said and here.file.exists()
    here.config({"gateway": True}, gateway=MODELS)
    ok, said = here("add", "openai", stdin=AI)
    assert (
        ok
        and "accepted by openai; openai does not tell the limit of a key" in said
        and '"openai:MODEL"' in said
        and "restart the runner" in said
        and here.up.seen[-1][0] == "/ai/models"
    )
    assert runner_config.read_env(here.file) == {"OPENROUTER_API_KEY": OR, "OPENAI_API_KEY": AI}


def test_a_key_without_a_limit(here):
    here.up.info["limit"] = here.up.info["limit_remaining"] = None
    ok, said = here("add", "openrouter", stdin=OR)
    assert ok and "NO LIMIT" in said and "warning: give it a spending limit" in said
    here.up.info["effective_budget"] = {"limit": 3}
    assert "a budget set at openrouter applies" in here("add", "openrouter", stdin=OR)[1]


def test_what_is_not_saved(here):
    for provider, key in (
        ("openrouter", ""),
        ("openrouter", "sk-or-short"),
        ("openrouter", OR + " x"),
        ("openrouter", AI),
        ("openai", OR),
        ("openai", "sk-ant-" + "x" * 40),
        ("openrouter", OR + "é"),
    ):
        ok, said = here("add", provider, stdin=key)
        assert not ok and "key" in said and not here.up.seen, said
    here.up.status = 401
    assert here("add", "openrouter", stdin=OR) == (False, "openrouter doesn't accept this key.")
    here.up.status, here.up.info["is_management_key"] = 200, True
    assert "can't call models" in here("add", "openrouter", typed=OR, answer="yes")[1]
    assert not here.file.exists()
    here.up.info["is_management_key"] = False
    here.config({"gateway": True}, gateway=MODELS)
    (here.place / "env").write_text(f"MINE={OR}\n")  # the template has it too: the runner would refuse to start
    ok, said = here("add", "openrouter", stdin=OR)
    assert not ok and "Take it out there first" in said and not here.file.exists()


@pytest.mark.parametrize("status", [500, 403, 302, None])
def test_when_the_provider_cannot_say(here, status, monkeypatch):
    here.up.status = status
    if status is None:
        monkeypatch.setitem(gateway.PROVIDERS, "openrouter", "http://127.0.0.1:1/or")
    ok, said = here("add", "openrouter", stdin=OR)
    assert not ok and "nothing was saved. --unchecked saves it anyway" in said and not here.file.exists()
    ok, said = here("add", "openrouter", typed=OR, answer="no")
    assert not ok and not here.file.exists()
    ok, said = here("add", "openrouter", typed=OR, answer="yes")
    assert ok and "NOT checked" in said and "not checked" in here("list")[1]
    assert (
        here("add", "openrouter", "--unchecked", stdin=OTHER)[0]
        and runner_config.read_env(here.file)["OPENROUTER_API_KEY"] == OTHER
    )
    assert "/stolen" not in [p for p, _ in here.up.seen]


def test_a_key_of_anthropic(here):
    key = "sk-ant-api03-" + "a1B2" * 20
    # these manage an account, or belong to a person's sign-in
    for wrong in ("sk-ant-admin01-" + "a1B2" * 20, "sk-ant-oat01-" + "a1B2" * 20, OR):
        assert not here("add", "anthropic", stdin=wrong)[0]
    assert not here("add", "openai", stdin=key)[0] and not here.up.seen and not here.file.exists()
    ok, said = here("add", "anthropic", stdin=key)
    assert (
        ok
        and here.up.seen == [("/an/models", (key, "2026-10-21"))]
        and runner_config.read_env(here.file)["ANTHROPIC_API_KEY"] == key
    )
    assert "does not tell the limit" in said and "workspace" in said


def test_a_key_of_google(here):
    key = "AQ.Ab8" + "a1B2" * 12
    assert not here("add", "google", stdin=OR)[0] and not here.up.seen
    here.up.status = 400  # how Google refuses a key
    ok, said = here("add", "google", stdin=key)
    assert not ok and "google doesn't accept this key" in said and not here.file.exists()
    here.up.status = 200
    ok, said = here("add", "google", stdin=key)
    assert (
        ok
        and here.up.seen[-1] == ("/go/models", key)
        and runner_config.read_env(here.file)["GEMINI_API_KEY"] == key
        and "spend cap" in said
    )


def test_a_key_on_the_command_line(here):
    for args in (
        ("add", "openrouter", OR),
        ("add", OR),
        (OR,),
        ("add", "openrouter", f"--key={OR}"),
        ("add", "openrouter", "--key", OR),
        ("list", OR),
        ("add", "openrouter", f"--unchecked={OR}"),
    ):
        ok, said = here(*args, stdin=OTHER)
        assert not ok and said and not here.file.exists(), args
    assert (
        "make a new one" in here("add", "openrouter", OR)[1]
        and "One of: openrouter, openai, anthropic, google" in here("add", "mistral")[1]
    )


def test_files_others_could_change(here):
    here.file.parent.mkdir()
    here.file.parent.chmod(0o777)
    ok, said = here("add", "openrouter", stdin=OR)
    assert not ok and "can be changed by other users" in said and list(here.file.parent.iterdir()) == []


def test_folders_made_on_a_machine_with_a_loose_umask(here, monkeypatch):
    monkeypatch.setattr(runner_config, "KEYS", here.place / "home" / ".config" / "swint" / "keys.env")
    old = os.umask(0o002)
    try:
        assert here("add", "openrouter", stdin=OR)[0]
    finally:
        os.umask(old)
    assert {stat.S_IMODE(p.stat().st_mode) for p in list(runner_config.KEYS.parents)[:3]} == {0o700}


def test_a_terminal_that_cannot_hide(here, monkeypatch):
    def bare(q):
        keys.warnings.warn("x", keys.getpass.GetPassWarning)
        raise AssertionError("typed in sight")

    monkeypatch.setattr(sys, "stdin", type("In", (), {"isatty": lambda s: True})())
    monkeypatch.setattr(keys.getpass, "getpass", bare)
    with pytest.raises(SystemExit, match="cannot hide"):
        cli.main(["key", "add", "openrouter"])


def test_other_commands_still_refuse_what_they_do_not_know():
    p = subprocess.run(
        [sys.executable, "-m", "swint.cli", "status", "--odd"],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": os.getcwd()},
    )
    assert p.returncode == 2 and "unrecognized arguments: --odd" in p.stderr
