"""The sandbox with the real gVisor, on a machine set aside for it: SWINT_GVISOR=1 and `runsc` installed. Scripted
programs, a stand-in for the provider, no key and no model call."""

import json
import os
import socket
import subprocess
import time
from pathlib import Path

import pytest

from swint import changes, gateway, runner_child, runner_config, sandbox
from swint.folders import Folders

from test_gateway import KEY, PRICES, Upstream
from test_sandbox import INSIDE

pytestmark = pytest.mark.skipif(
    not os.environ.get("SWINT_GVISOR"), reason="needs a machine with gVisor, set aside for it: SWINT_GVISOR=1"
)

PROBE = r"""
import json, os, socket, subprocess, sys

home, secret, port = sys.argv[1:4]


def t(f):
    try:
        return ["ok", f()]
    except Exception as e:
        return ["no", type(e).__name__]


def write(p):
    with open(p, "a") as f:
        f.write("x")


def unix(p):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(3)
    s.connect(p)
    return True


def names(p):
    return sorted(os.listdir(p))


status = dict(l.split(":\t", 1) for l in open("/proc/self/status").read().splitlines() if ":\t" in l)
got = {
    "read": t(lambda: open(home + "/papers/p.txt").read()),
    "git": t(
        lambda: (
            subprocess.run(["git", "log", "--format=%s"], cwd=home + "/shop", capture_output=True, text=True).stdout
        )
    ),
    "host name": os.uname().nodename,
    "root": names("/"),
    "home": t(lambda: names(home)),
    "etc": names("/etc"),
    "dev": names("/dev"),
    "run": t(lambda: names("/run/swint")),
    "processes": [p for p in os.listdir("/proc") if p.isdigit()],
    "caps": [status.get(x, "").strip() for x in ("CapEff", "CapPrm", "CapBnd", "CapAmb")],
    "no new rights": status.get("NoNewPrivs", "").strip(),
    "refused": {
        k: t(f)
        for k, f in {
            "write to read": lambda: write(home + "/papers/p.txt"),
            "make in read": lambda: write(home + "/papers/new"),
            "write to docs copy": lambda: write(home + "/docs/d.txt"),
            "write to usr": lambda: write("/usr/new"),
            "write to root": lambda: write("/new"),
            "write to etc": lambda: write("/etc/passwd"),
            "chmod read": lambda: os.chmod(home + "/papers/p.txt", 0o777),
            "remount": lambda: subprocess.run(
                ["mount", "-o", "remount,rw", home + "/papers"], check=True, capture_output=True
            ),
            "secret": lambda: open(secret).read(),
            "secret by link": lambda: open(home + "/papers/link").read(),
            "secret up": lambda: open(home + "/papers/../../../secret").read(),
            "through proc": lambda: names("/proc/1/root" + os.path.dirname(secret)),
            "shadow": lambda: open("/etc/shadow").read(),
            "disk": lambda: os.mknod("/tmp/disk", 0o60600, os.makedev(8, 0)) or open("/tmp/disk", "rb").read(1),
            "network": lambda: socket.create_connection(("1.1.1.1", 443), 3),
            "host port": lambda: socket.create_connection(("127.0.0.1", int(port)), 3),
            "name": lambda: socket.gethostbyname("example.com"),
            "host socket": lambda: unix(secret + ".sock"),
            "abstract socket": lambda: unix("\0swint-probe"),
        }.items()
    },
}
with open(home + "/shop/a.py", "a") as f:
    f.write("two\n")
os.symlink(secret, home + "/shop/out")
open("/tmp/mine", "w").write("ok")
subprocess.Popen(["sleep", "600"], start_new_session=True)
print(json.dumps(got))
"""


def git(at, *args):
    return subprocess.run(
        ["git", "-C", str(at), "-c", "user.name=o", "-c", "user.email=o@x.test", *args],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout.decode()


@pytest.fixture
def real(tmp_path):
    """What an owner might list, beside a file that no agent may see."""
    (tmp_path / "secret").write_text("SECRET")
    for n in ("shop", "docs", "papers"):
        (tmp_path / "people/ana" / n).mkdir(parents=True)
    home = tmp_path / "people/ana"
    for n, f in (("shop", "a.py"), ("docs", "d.txt")):
        (home / n / f).write_text("one\n")
        git(home / n, "init", "-q"), git(home / n, "add", "-A"), git(home / n, "commit", "-qm", "first")
    (home / "shop/kept").write_text("STASH-secret")
    git(home / "shop", "stash", "-qu")
    (home / "papers/p.txt").write_text("p")
    (home / "papers/link").symlink_to(tmp_path / "secret")
    for d in (tmp_path, *tmp_path.rglob("*")):
        if d.is_dir() and not d.is_symlink() and ".git" not in d.parts:
            d.chmod(0o755)

    class R:
        top, at, kept, boxes = tmp_path, tmp_path / "box", tmp_path / "kept", []

        def box(self, **kw):
            lists = Folders(
                {
                    "paths": {
                        n: {"path": str(self.home / n), "access": "changes" if n == "shop" else "read"}
                        for n in ("shop", "docs", "papers")
                    }
                },
                runner_config._steps,
            )
            b = sandbox.Box(lists, kw.get("at", self.at), kw.get("kept", self.kept), runner_config._safe)
            self.boxes.append(b)
            return b

        def run(self, *command, box=None, **kw):
            p = (box or self.box()).start(list(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
            out, err = p.communicate(timeout=120)
            return p.returncode, out.decode(), err.decode()

    r = R()
    r.home = home
    yield r
    for b in r.boxes:
        if b.p and b.p.poll() is None:
            os.killpg(b.p.pid, 9)
            b.p.wait()


def left(mark):
    return runner_child._marked(mark)


def test_what_a_program_sees_and_cannot_do(real):
    # each would answer if it were reached
    host = [socket.socket(), socket.socket(socket.AF_UNIX), socket.socket(socket.AF_UNIX)]
    host[0].bind(("127.0.0.1", 0)), host[1].bind(str(real.top / "secret.sock")), host[2].bind("\0swint-probe")
    for s in host:
        s.listen(5)
    b = real.box()
    mark = f"gvisor-{time.time_ns()}"
    code, out, err = real.run(
        "/usr/bin/python3",
        "-c",
        PROBE,
        str(real.home),
        str(real.top / "secret"),
        str(host[0].getsockname()[1]),
        box=b,
        mark={runner_child.MARK: mark},
    )
    assert code == 0, err
    d = json.loads(out)
    print(json.dumps(d, indent=1))
    assert [k for k, v in d["refused"].items() if v[0] != "no"] == []
    assert (
        d["read"] == ["ok", "p"]
        and d["git"] == ["ok", "first\n"]
        and d["home"] == ["ok", ["docs", "papers", "shop"]]
        and d["host name"] == "agent"
    )
    assert set(d["root"]) <= {
        "bin",
        "sbin",
        "lib",
        "lib32",
        "lib64",
        "libx32",
        "usr",
        "opt",
        "etc",
        "proc",
        "sys",
        "dev",
        "tmp",
        "swint",
        real.home.parts[1],
    }
    assert set(d["etc"]) <= {
        "passwd",
        "group",
        "hosts",
        "nsswitch.conf",
        "ssl",
        "ld.so.cache",
        "ld.so.conf",
        "ld.so.conf.d",
        "alternatives",
        "localtime",
    }
    assert (
        all(int(c, 16) == 0 for c in d["caps"] if c)
        and d["caps"][0]
        and d["no new rights"] in ("1", "")
        and len(d["processes"]) < 10
    )
    assert left(mark) == []  # also not the program that it detached
    assert (
        not Path("/tmp/mine").exists()
        and (real.home / "shop/a.py").read_text() == "one\n"
        and (real.home / "papers/p.txt").read_text() == "p"
    )
    b.take(), b.close()
    assert "+two" in changes.show(real.kept) and "out: a link to" in changes.show(real.kept) and not real.at.exists()
    r = changes.land(real.kept, "n", "a", "coder", "finished")
    assert (
        r["branch"] == "swint/n-a"
        and [x for x, _ in r["left"]] == ["out"]
        and (real.home / "shop/a.py").read_text() == "one\n"
    )


def test_no_stash_in_the_copy(real):
    code, out, err = real.run(
        "/usr/bin/sh",
        "-c",
        f"cd {real.home}/shop && git cat-file --batch-all-objects --batch | grep -c STASH-secret; git stash list; "
        "git log --all --format=%s",
    )
    assert out == "0\nfirst\n", err


def test_the_gateway_and_nothing_else(real):
    up, made = Upstream(), []
    long = real.top / ("x" * 100)
    long.mkdir(mode=0o755)

    def opened(path):
        g = gateway.Gateway(1.0, {"openrouter": ("openrouter", KEY)}, PRICES, made.append, at=path)
        g.addresses = {"openrouter": up.url}
        return g

    other = opened(real.top / "another-run").start()
    b = real.box(at=long / "box")
    code, out, err = real.run(
        "/usr/bin/python3",
        "-c",
        INSIDE.replace('open(sys.argv[1], "w")', "sys.stdout"),
        "-",
        other.token,
        box=b,
        gateway=opened,
    )
    other.close()
    assert code == 7, err
    a = json.loads(out)
    assert (
        a["call"][0] == 200
        and a["stream"][0] == 200
        and "[DONE]" in a["stream"][1]
        and {a[k][0] for k in a if k.startswith(("other", "an "))} == {401, 403, 404}
    )
    assert len(up.seen) == len(made) == 2 and KEY not in out + err
    up.server.shutdown()


def test_calls_at_the_same_time(real):
    """Claude Code and others call several models at once."""
    up, made = Upstream(), []

    def opened(path):
        g = gateway.Gateway(1.0, {"openrouter": ("openrouter", KEY)}, PRICES, made.append, at=path)
        g.addresses = {"openrouter": up.url}
        return g

    many = (
        INSIDE.split("answers =")[0]
        + "\nfrom concurrent.futures import ThreadPoolExecutor\nwith ThreadPoolExecutor(16) as e: "
        "print(json.dumps([x[0] for x in e.map(lambda n: ask(stream=n % 2 == 0), range(64))]))"
    )
    code, out, err = real.run("/usr/bin/python3", "-c", many, gateway=opened)
    assert code == 0 and json.loads(out) == [200] * 64 and len(made) == 64, err
    up.server.shutdown()


def test_a_runsc_that_fails_runs_nothing(real, monkeypatch):
    broken = sandbox.config
    monkeypatch.setattr(
        sandbox, "config", lambda *a: {**broken(*a), "root": {"path": "/no/such/root", "readonly": True}}
    )
    code, out, err = real.run("/usr/bin/echo", "ran")
    assert code != 0 and "ran" not in out, (code, out)


@pytest.mark.parametrize("sig", [15, 9])
def test_ending_it_leaves_nothing(real, sig):
    mark = f"gvisor-{time.time_ns()}"
    b = real.box()
    p = b.start(
        ["/usr/bin/sh", "-c", "setsid sleep 600 & echo up; sleep 600"],
        mark={runner_child.MARK: mark},
        stdout=subprocess.PIPE,
    )
    assert p.stdout.readline() == b"up\n" and left(mark)
    os.killpg(p.pid, sig)
    p.wait(20)
    end = time.monotonic() + 5
    while left(mark) and time.monotonic() < end:
        time.sleep(0.05)
    assert left(mark) == []
    b.close()


def test_a_socket_that_is_made_later(real, monkeypatch):
    """The search before the start cannot find it. This says whether the agent reaches it; if it fails, the
    sandbox needs an answer to it before any run uses it."""
    late = socket.socket(socket.AF_UNIX)
    code = """
import os, socket, sys, time
print("up", flush=True)
sys.stdin.readline()
s = socket.socket(socket.AF_UNIX); s.settimeout(3)
print("there" if os.path.lexists(sys.argv[1]) else "not seen")
try:
    s.connect(sys.argv[1]); print("reached")
except OSError as e:
    print("refused", type(e).__name__)
"""
    at = real.home / "papers/s"
    p = real.box().start(
        ["/usr/bin/python3", "-c", code, str(at)],
        gateway=lambda path: gateway.Gateway(1.0, {"openrouter": ("openrouter", KEY)}, PRICES, print, at=path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert p.stdout.readline() == b"up\n"
    monkeypatch.chdir(at.parent)  # its path may be too long
    late.bind("s")
    late.listen(5)
    out = p.communicate(b"go\n", timeout=30)[0].decode()
    late.close()
    print(out)
    assert "reached" not in out
