#!/usr/bin/env python3
"""An upgrade from one version of the client to the next, with processes that keep running through it. Not in CI.

    python3 scripts/upgrade-test.py --prepare WHEELHOUSE      # once, with the network: hatchling, cryptography
    python3 scripts/upgrade-test.py WHEELHOUSE [--old REF] [--new REF] [--keep]
    python3 scripts/upgrade-test.py WHEELHOUSE --git [--new REF] [--keep]  # a git install: same version, new commit

Everything else runs without the network (PIP_NO_INDEX=1, PIP_FIND_LINKS=WHEELHOUSE), in a folder of its own, with a
HOME of its own, against an API stand-in on 127.0.0.1 with a certificate made for the test. It:

1. builds the client of --old (default origin/main) as it is, and of --new (default HEAD) with a version made strictly
   higher than --old's, both as wheels;
2. installs the old one in a new venv;
3. starts a foreground watch of a made-up Claude Code session, and a stand-in for an old `swint runner`: a process that
   has loaded what the runner loads at its start, and nothing more;
4. runs `swint upgrade -f`, which installs the higher version from the wheelhouse, and checks that the installed version
   changed;
5. checks that the old watch still sends what the session writes after the upgrade, and that the old runner can still
   import what it had not loaded yet: it reads a config with a `sandbox` section, so runner_config imports `folders`
   (runner_config.py, `from . import folders`) from the new files.

With --git, the client of --new is installed from a git repository of the test's own, as `pip install "swint @ git+..."`
does. `swint upgrade -f` must then say that it is up to date; after a new commit with the same version, it must install
that commit, as pip notes it. The watch and the runner are checked as above.

It changes nothing outside its folder and calls nothing outside this machine. Exit status 0 if all held."""

import argparse
import http.server
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SESSION = "5e55a0e0-0000-4000-8000-00000000c0de"


def run(*args, **kw):
    kw.setdefault("check", True)
    return subprocess.run([str(a) for a in args], **kw)


def tools(folder):
    """A Python with pip, for building and downloading: the system's may have none."""
    run(sys.executable, "-m", "venv", folder)
    return folder / "bin" / "python"


def prepare(wheelhouse):
    """What the build and the install need, from the package index: the only step that uses the network."""
    wheelhouse.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as t:
        py = tools(Path(t) / "tools")
        run(py, "-m", "pip", "download", "-q", "-d", wheelhouse, "pip", "hatchling>=1.26", "cryptography>=42")
    print(f"ready: {wheelhouse}")


def source(ref, into):
    """The client folder of a git ref, without the checkout's other files."""
    into.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", ROOT, "archive", ref, "client"], check=True, capture_output=True).stdout
    run("tar", "-x", "-C", into, input=archive)
    return into / "client"


def version_of(client):
    m = re.search(r'^__version__ = "([^"]+)"$', (client / "swint" / "__init__.py").read_text(), re.M)
    return m[1]


def higher(v):
    """The same version with its last number one higher: 0.1.0.dev2 -> 0.1.0.dev3, 0.1.0 -> 0.1.1."""
    m = re.search(r"(\d+)(?!.*\d)", v)
    return v[: m.start()] + str(int(m[1]) + 1) + v[m.end() :]


def wheel(py, client, wheelhouse, env):
    run(py, "-m", "pip", "wheel", "-q", "--no-deps", "-w", wheelhouse, client, env=env)  # hatchling from the wheelhouse


class Api(http.server.BaseHTTPRequestHandler):
    """Takes every call and answers it as accepted. Keeps what was sent."""

    got = []

    def _answer(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        try:
            Api.got.append((self.path, json.loads(self.rfile.read(n) or b"{}")))
        except ValueError:
            Api.got.append((self.path, None))
        self._answer({})

    def do_GET(self):
        Api.got.append((self.path, None))
        self._answer({})

    def log_message(self, *a):
        pass


def api(folder):
    cert, key = folder / "api.pem", folder / "api.key"
    run(
        "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cert,
        capture_output=True,
    )  # fmt: skip
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, cert


def said(text):
    """Whether the API stand-in got an event with this text."""
    return any(text in json.dumps(body) for _, body in Api.got if body)


def wait(what, until, seconds=60):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if until():
            return True
        time.sleep(0.5)
    sys.exit(f"FAILED: {what}, after {seconds} s")


def line(n, text):
    return json.dumps(
        {
            "type": "user",
            "uuid": f"00000000-0000-4000-8000-{n:012d}",
            "sessionId": SESSION,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "cwd": "/w",
            "isSidechain": False,
            "message": {"role": "user", "content": text},
        }
    )


# A stand-in for `swint runner` of the old version: it loads what the runner loads at its start (cli.py, `runner`),
# then waits. After the upgrade it reads a config with a `sandbox` section, as a runner does at its next start or
# check, so that runner_config imports `folders`, which it had not loaded.
OLD_RUNNER = r"""
import json, os, sys, time
from pathlib import Path
import swint
from swint import cli, runner, runner_config, template, runner_child, commands
place, go = Path(sys.argv[1]), Path(sys.argv[2])
assert "swint.folders" not in sys.modules
print(json.dumps({"loaded": swint.__version__}), flush=True)
while not go.exists():
    time.sleep(0.2)
d = json.loads((place / "runner.json").read_text())
s = runner_config.Setup(d)
f = sys.modules["swint.folders"]
print(json.dumps({"after": swint.__version__, "sandbox": s.sandbox is not None, "folders": f.__file__}), flush=True)
"""


def runner_config(place, pin):
    """The smallest runner.json that lists one template, with a sandbox section."""
    work = place / "work"
    work.mkdir(mode=0o700)
    t = json.loads((ROOT / "spec" / "examples" / "parallel-search.template.json").read_text())
    (work / "t.json").write_text(json.dumps(t))
    (work / "run.py").write_text("#!/usr/bin/env python3\n")
    (work / "run.py").chmod(0o700)
    env = place / "env"
    env.write_text("# no keys\n")
    env.chmod(0o600)
    d = {
        "name": "upgrade-test",
        "project": "p1",
        "pins": [pin],
        "trust_console_launches": False,
        "max_running": 1,
        "max_usd_per_day": 1.0,
        "templates": [
            {
                "file": str(work / "t.json"),
                "command": [str(work / "run.py")],
                "cwd": str(work),
                "env_file": str(env),
                "live": False,
                "max_usd": 0.5,
                "max_minutes": 5,
            }
        ],
        "sandbox": {},
    }
    (place / "runner.json").write_text(json.dumps(d))
    (place / "runner.json").chmod(0o600)


def git(repo, *args):
    return run(
        "git",
        "-C",
        repo,
        "-c",
        "user.name=upgrade test",
        "-c",
        "user.email=test@example.invalid",
        *args,
        capture_output=True,
        text=True,
    ).stdout.strip()


def noted(py, env):
    """The commit that pip noted for the installed swint."""
    code = (
        "import importlib.metadata as m, json; print(json.loads(m.distribution('swint').read_text('direct_url.json'))"
    )
    code += ".get('vcs_info', {}).get('commit_id'))"
    return run(py, "-c", code, env=env, capture_output=True, text=True).stdout.strip()


def from_git(a, top, offline, procs):
    """The test with a git install: up to date first, then a new commit with the same version."""
    repo = top / "repo"
    source(a.new, repo)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    first = git(repo, "rev-parse", "HEAD")
    version = version_of(repo / "client")
    venv = top / "venv"
    run(sys.executable, "-m", "venv", venv)
    py, swint = venv / "bin" / "python", venv / "bin" / "swint"
    # localhost: an older pip refuses a file: URL without a host
    run(py, "-m", "pip", "install", "-q", f"swint @ git+file://localhost{repo}@main#subdirectory=client", env=offline)
    assert noted(py, offline) == first, "FAILED: pip noted no commit"
    env, watch, standin, go, transcript = started(top, offline, procs, py, swint, version)

    r = run(swint, "upgrade", "-f", env=env, capture_output=True, text=True, check=False)
    assert r.returncode == 0 and f"Already up to date (commit {first[:7]})" in r.stdout, f"FAILED: {r.stdout}{r.stderr}"
    print(f"✓ up to date at {first[:7]}")

    (repo / "client" / "README.md").write_text((repo / "client" / "README.md").read_text() + "\nA new commit.\n")
    git(repo, "commit", "-q", "-am", "second, with the same version")
    second = git(repo, "rev-parse", "HEAD")
    r = run(swint, "upgrade", "-f", env=env, capture_output=True, text=True, check=False)
    print(r.stdout.strip())
    assert r.returncode == 0, f"FAILED: swint upgrade: {r.stdout}{r.stderr}"
    assert noted(py, env) == second, f"FAILED: still at {noted(py, env)[:7]}, expected {second[:7]}"
    assert f"(commit {second[:7]}, as the repository has it)" in r.stdout, "FAILED: the commit was not checked"
    print(f"✓ installed commit: {first[:7]} -> {second[:7]}, version {version} both times")
    checked(watch, standin, go, transcript, version, venv)


def started(top, offline, procs, py, swint, old):
    """A foreground watch of a made-up session, and the stand-in for an old runner, both of the installed version."""
    server, cert = api(top)
    url = f"https://127.0.0.1:{server.server_address[1]}"
    claude = top / "claude"
    transcript = claude / "projects" / "-w" / f"{SESSION}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(line(1, "before the upgrade") + "\n")
    env = {
        **offline,
        "SWINT_URL": url,
        "SWINT_API_KEY": "swint_test_upgrade-test-not-a-key",
        "SWINT_CA": str(cert),
        "CLAUDE_CONFIG_DIR": str(claude),
    }
    log = open(top / "watch.log", "w")
    watch = subprocess.Popen(
        [swint, "-t", "claude", SESSION, "-r", "--foreground"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    procs.append(watch)
    wait("the old watch sent the session", lambda: said("before the upgrade"))
    place, go = top / "runner", top / "go"
    place.mkdir(mode=0o700)
    runner_config(place, "swint-control-v2:" + "0" * 64)
    standin = subprocess.Popen(
        [py, "-c", OLD_RUNNER, place, go], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    procs.append(standin)
    loaded = json.loads(standin.stdout.readline() or "{}")
    assert loaded.get("loaded") == old, f"FAILED: the old runner loaded {loaded}"
    return env, watch, standin, go, transcript


def checked(watch, standin, go, transcript, old, venv):
    """That the old watch still sends, and that the old runner imports what it had not loaded, from the new files."""
    with open(transcript, "a") as f:
        f.write(line(2, "after the upgrade") + "\n")
    wait("the old watch sent what came after the upgrade", lambda: said("after the upgrade"))
    assert watch.poll() is None, "FAILED: the old watch ended"
    print("✓ the foreground watch of the old version still sends")
    go.touch()
    out, _ = standin.communicate(timeout=60)
    last = out.strip().splitlines()[-1] if out.strip() else ""
    try:
        after = json.loads(last)
    except ValueError:
        sys.exit(f"FAILED: the old runner, after the upgrade:\n{out}")
    assert after["after"] == old and after["sandbox"] and str(venv) in after["folders"], after
    print(f"✓ the old runner imported folders after the upgrade, from {after['folders']}")
    print("all held")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("wheelhouse", type=Path)
    p.add_argument("--prepare", action="store_true", help="fill the wheelhouse from the package index, and stop")
    p.add_argument("--old", default="origin/main")
    p.add_argument("--new", default="HEAD")
    p.add_argument("--keep", action="store_true", help="keep the test's folder")
    p.add_argument("--git", action="store_true", help="a git install of --new, then a new commit with the same version")
    a = p.parse_args()
    wheelhouse = a.wheelhouse.resolve()
    if a.prepare:
        return prepare(wheelhouse)
    os.umask(0o077)  # the runner refuses files and folders that others may change
    top = Path(tempfile.mkdtemp(prefix="swint-upgrade-"))
    procs = []
    try:
        home = top / "home"
        home.mkdir()
        offline = {**os.environ, "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(wheelhouse), "HOME": str(home)}
        offline["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        built = top / "wheels"
        built.mkdir()
        for k in ("SWINT_URL", "SWINT_API_KEY", "SWINT_CA", "SWINT_CONFIG", "SWINT_STATE", "SWINT_SPOOL"):
            offline.pop(k, None)

        if a.git:
            return from_git(a, top, offline, procs)
        old_src, new_src = source(a.old, top / "old"), source(a.new, top / "new")
        old = version_of(old_src)
        new = higher(old)
        for f, pattern, to in (
            (new_src / "swint" / "__init__.py", r'^__version__ = "[^"]+"$', f'__version__ = "{new}"'),
            (new_src / "pyproject.toml", r'^version = "[^"]+"$', f'version = "{new}"'),
        ):
            text = f.read_text()
            assert re.search(pattern, text, re.M), f"no version in {f.name}"
            f.write_text(re.sub(pattern, to, text, flags=re.M))
        print(f"old {a.old}: {old}; new {a.new}: {new}")
        builder = tools(top / "tools")
        run(builder, "-m", "pip", "install", "-q", "--upgrade", "pip", env=offline)  # the wheelhouse's
        for client in (old_src, new_src):
            wheel(builder, client, built, offline)
        made = sorted(x.name for x in built.glob("swint-*.whl"))
        assert made == [f"swint-{old}-py3-none-any.whl", f"swint-{new}-py3-none-any.whl"], made
        offline["PIP_FIND_LINKS"] = f"{built} {wheelhouse}"

        venv = top / "venv"
        run(sys.executable, "-m", "venv", venv)
        py, swint = venv / "bin" / "python", venv / "bin" / "swint"
        run(py, "-m", "pip", "install", "-q", f"swint=={old}", env=offline)

        env, watch, standin, go, transcript = started(top, offline, procs, py, swint, old)

        r = run(swint, "upgrade", "-f", env=env, capture_output=True, text=True, check=False)
        print(r.stdout.strip())
        assert r.returncode == 0, f"FAILED: swint upgrade: {r.stdout}{r.stderr}"
        now = run(py, "-c", "import swint; print(swint.__version__)", env=env, capture_output=True, text=True)
        assert now.stdout.strip() == new != old, f"FAILED: installed {now.stdout.strip()}, expected {new}"
        print(f"✓ installed version: {old} -> {new}")

        checked(watch, standin, go, transcript, old, venv)
    finally:
        for proc in procs:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGINT) if proc is procs[0] else proc.terminate()
                    proc.wait(15)
                except (OSError, subprocess.TimeoutExpired):
                    proc.kill()
        if a.keep:
            print(f"kept: {top}")
        else:
            shutil.rmtree(top, ignore_errors=True)


if __name__ == "__main__":
    main()
