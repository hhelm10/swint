"""What the sandbox is told to show, against a stand-in for gVisor's runsc that writes down how it was called. The real
one is tried in test_gvisor.py, on a machine that has it."""

import json
import os
import stat
import subprocess
import sys

import pytest

from swint import changes, folders, gateway, runner_config, sandbox
from swint.changes import Cannot
from swint.folders import Folders

from test_folders import git, home  # noqa: F401
from test_gateway import KEY, PRICES, Upstream

STAND_IN = (
    f"#!{sys.executable}\n"
    + r"""
import json, os, sys

here = os.path.dirname(os.path.abspath(__file__))
if sys.argv[1:] == ["--version"]:
    print("runsc version release-1")
    sys.exit(0)
at = next(a for a in sys.argv if a.startswith("--bundle=")).split("=", 1)[1]
c = json.load(open(at + "/config.json"))
json.dump(
    {
        "argv": sys.argv[1:],
        "env": dict(os.environ),
        "config": c,
        "mode": os.stat(at + "/config.json").st_mode & 0o777,
        "at": at,
    },
    open(here + "/called.json", "w"),
)
do = os.path.join(here, "do.py")
if os.path.exists(do):
    exec(open(do).read(), {"mounts": {m["destination"]: m for m in c["mounts"]}, "root": c["root"]["path"]})
"""
)


@pytest.fixture
def box(home, tmp_path, monkeypatch):  # noqa: F811
    # seconds each time
    monkeypatch.setattr(
        folders, "look", lambda p, f=folders.look: ([], [], [], True) if p in ("/usr", "/opt") else f(p)
    )
    (home / "shop/a.py").write_text("one\n")
    git(home / "shop", "add", "-A")
    git(home / "shop", "-c", "user.name=o", "-c", "user.email=o@x.test", "commit", "-qm", "first")
    (tmp_path / "bin").mkdir(mode=0o755)
    (tmp_path / "bin").chmod(0o755)
    (tmp_path / "bin/runsc").write_text(STAND_IN)
    (tmp_path / "bin/runsc").chmod(0o755)
    (home / "docs").mkdir(mode=0o755)
    git(home, "init", "-q", "docs")
    git(home / "docs", "-c", "user.name=o", "-c", "user.email=o@x.test", "commit", "-q", "--allow-empty", "-m", "first")
    (home / "papers/p.txt").write_text("p")

    class B:
        bin, at, kept = tmp_path / "bin", tmp_path / "box", tmp_path / "kept"
        list = {
            "tools": [str(home / ".nvm")],
            "paths": {
                "shop": {"path": str(home / "shop"), "access": "changes"},
                "docs": {"path": str(home / "docs"), "access": "read"},
                "papers": {"path": str(home / "papers"), "access": "read"},
            },
        }

        def make(self, **kw):
            self.box = sandbox.Box(
                Folders(kw.pop("list", self.list), runner_config._steps),
                self.at,
                self.kept,
                runner_config._safe,
                str(self.bin),
            )
            return self.box

        def run(self, command=("/usr/bin/true",), env=None, do="", **kw):
            (self.bin / "do.py").write_text(do)
            box = self.make(**kw)
            assert box.start(list(command), env, {"SWINT_RUNNER_MARK": "m1"}).wait(20) == 0
            return json.loads((self.bin / "called.json").read_text())

    return B()


def strange(c, binds, gate=None):
    """Everything in a config that is not on this short list. `binds`: {where: (source, "ro" or "rw")} of what the owner
    listed."""
    out = []

    def same(what, is_, should):
        if is_ != should:
            out.append(f"{what}: {is_!r}")

    same("keys", set(c), {"ociVersion", "hostname", "root", "process", "mounts", "linux"})
    same("root", c["root"].get("readonly"), True), same("root keys", set(c["root"]), {"path", "readonly"})
    p = c["process"]
    same("process", set(p), {"user", "args", "env", "cwd", "noNewPrivileges", "capabilities"})
    same("user", p["user"], {"uid": 0, "gid": 0}), same("noNewPrivileges", p["noNewPrivileges"], True)
    same(
        "capabilities",
        p["capabilities"],
        {x: [] for x in ("bounding", "effective", "inheritable", "permitted", "ambient")},
    )
    # none joined by a path; no devices, no seccomp or sysctl of ours
    same("linux", c["linux"], {"namespaces": [{"type": x} for x in ("pid", "ipc", "uts", "mount", "network")]})
    system = {
        "/usr",
        "/opt",
        "/bin",
        "/sbin",
        "/lib",
        "/lib32",
        "/lib64",
        "/libx32",
        "/etc/ssl/certs",
        "/etc/ssl/openssl.cnf",
        "/etc/ld.so.cache",
        "/etc/ld.so.conf",
        "/etc/ld.so.conf.d",
        "/etc/alternatives",
        "/etc/localtime",
    }
    same("mounts at one place", len({m["destination"] for m in c["mounts"]}), len(c["mounts"]))
    for m in c["mounts"]:
        to = m["destination"]
        if to == "/proc":
            same(to, m, {"destination": "/proc", "type": "proc", "source": "proc"})
        elif gate and to == "/run/swint":
            same(
                to,
                m,
                {"destination": to, "type": "bind", "source": gate, "options": ["rbind", "ro", "nosuid", "nodev"]},
            )
        elif to in ("/dev", "/tmp"):
            same(to, m, {"destination": to, "type": "tmpfs", "source": "tmpfs"})
        else:
            source, how = (os.path.realpath(to), "ro") if to in system else binds.get(to, (None, None))
            same(
                to,
                m,
                {"destination": to, "type": "bind", "source": source, "options": ["rbind", how, "nosuid", "nodev"]},
            )
    same("not shown", set(binds) - {m["destination"] for m in c["mounts"]}, set())
    return out


def test_what_runsc_is_told(box, home):  # noqa: F811
    d = box.run(["/usr/bin/env", "x y"], {"A": "1"})
    c, copies = d["config"], str(box.at / "copies")
    binds = {
        str(home / ".nvm"): (str(home / ".nvm"), "ro"),
        str(home / "shop"): (copies + "/shop", "rw"),
        str(home / "docs"): (copies + "/docs", "ro"),
        str(home / "papers"): (str(home / "papers"), "ro"),
    }
    assert strange(c, binds) == []
    assert (
        c["process"]["args"] == ["/usr/bin/env", "x y"]
        and c["process"]["cwd"] == str(home / "shop")
        and c["process"]["env"] == [f"PATH={sandbox.PLACES}", "HOME=/tmp", "LANG=C.UTF-8", "A=1"]
    )
    assert d["argv"] == [
        "--rootless",
        "--network=none",
        "--host-uds=none",
        f"--root={box.at}/state",
        "run",
        f"--bundle={box.at}",
        "agent",
    ]
    # nothing of the runner's own environment
    assert set(d["env"]) - {"LC_CTYPE"} == {"PATH", "SWINT_RUNNER_MARK"} and d["mode"] == 0o600
    assert stat.S_IMODE(os.stat(box.at).st_mode) == 0o700
    # and the list above does catch what must never be there
    for change in (
        lambda c: c["mounts"].append(sandbox.bind("/dev", "/host-dev")),
        lambda c: c["mounts"][0].update(type="bind", source="/proc"),
        lambda c: c["linux"].update(devices=[{"path": "/dev/kvm"}]),
        lambda c: c["linux"]["namespaces"].pop(),
        lambda c: c["linux"]["namespaces"][4].update(path="/proc/1/ns/net"),
        lambda c: c["process"]["capabilities"]["effective"].append("CAP_SYS_ADMIN"),
        lambda c: c["process"].update(noNewPrivileges=False),
        lambda c: c["root"].update(readonly=False),
        lambda c: c.update(hooks={}),
        lambda c: c.update(annotations={"dev.gvisor.flag.network": "host"}),
        lambda c: next(m for m in c["mounts"] if m["destination"] == "/usr")["options"].__setitem__(1, "rw"),
        lambda c: next(m for m in c["mounts"] if m["destination"].endswith("papers")).update(options=["rbind"]),
    ):
        worse = json.loads(json.dumps(c))
        change(worse)
        assert strange(worse, binds)


def test_the_root_holds_nothing_of_the_host(box):
    d = box.run()
    root = box.at / "rootfs"
    assert {p.name for p in (root / "etc").iterdir() if p.is_file() and p.stat().st_size} == {
        "passwd",
        "group",
        "hosts",
        "nsswitch.conf",
    }
    assert os.uname().nodename not in "".join(p.read_text() for p in (root / "etc").iterdir() if p.is_file()) and all(
        (root / m["destination"][1:]).exists() for m in d["config"]["mounts"]
    )


def test_the_work_comes_back(box, home):  # noqa: F811
    box.run(
        do=f"open(mounts[{str(home / 'shop')!r}]['source'] + '/a.py', 'a').write('two\\n')\nos = __import__('os'); "
        f"d = mounts[{str(home / 'shop')!r}]['source'] + '/shut'; os.mkdir(d); open(d + '/x', 'w').close(); "
        "os.chmod(d, 0)"
    )
    assert box.box.take()["added"] == 1 and (home / "shop/a.py").read_text() == "one\n"
    box.box.close()
    assert not box.at.exists() and "+two" in changes.show(box.kept)  # the patch is still there when the sandbox is gone
    with pytest.raises(Cannot, match="earlier sandbox"):
        box.make().start(["/usr/bin/true"])
    r = changes.land(box.kept, "n", "a", "coder", "finished")
    assert (
        r["branch"] == "swint/n-a"
        and (home / "shop/.git/refs/heads/swint/n-a").read_text() == r["commit"] + "\n"
        and (home / "shop/a.py").read_text() == "one\n"
    )


def test_without_a_sandbox_nothing_starts(box, tmp_path, monkeypatch):
    """No way on without it: not when runsc is missing, broken, somebody else's or fails."""
    ran, real = [], subprocess.Popen
    monkeypatch.setattr(sandbox.subprocess, "Popen", lambda a, **kw: ran.append(a) or real(a, **kw))
    touch = ["/usr/bin/touch", str(tmp_path / "ran-outside")]
    runsc = box.bin / "runsc"

    def refuses(why):
        with pytest.raises(ValueError, match=why):
            box.make().start(touch)
        assert (
            not box.at.exists()
            and not box.kept.exists()
            and not (tmp_path / "ran-outside").exists()
            and not [a for a in ran if "run" in a]
        )

    os.rename(runsc, box.bin / "away")
    refuses("gVisor is not installed here")
    for text, why in (
        ("#!/bin/sh\nexit 1\n", "does not work"),
        ("#!/bin/sh\necho something else\n", "does not work"),
        ("#!/no/such/program\n", "does not run"),
    ):
        runsc.write_text(text)
        runsc.chmod(0o755)
        refuses(why)
    runsc.unlink()
    os.rename(box.bin / "away", runsc)
    runsc.chmod(0o777)
    refuses("gVisor's program .* can be changed by other users")
    runsc.chmod(0o755)
    monkeypatch.setattr(sandbox.Box, "_root", lambda *_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        box.make().start(touch)
    assert not box.at.exists() and not box.kept.exists()
    monkeypatch.undo()
    (box.bin / "do.py").write_text("raise SystemExit(128)")  # it fails only when it is to run the agent
    monkeypatch.setattr(folders, "look", lambda p: ([], [], [], True))
    b = box.make()
    assert b.start(touch).wait(20) == 128 and not (tmp_path / "ran-outside").exists()


def test_the_folders_are_asked_about_last(box, home, monkeypatch):  # noqa: F811
    """Copying takes a while. What changes in that time is found, and what is shown is what the last look returned."""
    give = changes.give

    def later(*a):
        give(*a)
        if not (home / "papers").is_symlink():  # there are two to copy
            (home / "papers").rename(home / "gone")
            (home / "papers").symlink_to(home / ".ssh")

    monkeypatch.setattr(changes, "give", later)
    with pytest.raises(ValueError, match="papers lies in .*/.ssh"):
        box.make().start(["/usr/bin/true"])
    (home / "papers").unlink()
    (home / "other").mkdir(mode=0o755)
    (home / "gone").rename(home / "papers")

    def elsewhere(*a):
        give(*a)
        if not (home / "papers").is_symlink():
            (home / "papers").rename(home / "gone")
            (home / "papers").symlink_to(home / "other")

    monkeypatch.setattr(changes, "give", elsewhere)
    with pytest.raises(Cannot, match="the listed folders changed"):
        box.make().start(["/usr/bin/true"])
    assert not box.at.exists()


def test_folders_of_the_system(box, home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        folders, "look", lambda p: ([], ["run/x.sock"], [], True) if p == "/opt" else ([], [], [], True)
    )
    f = Folders({}, runner_config._steps)
    # something in /opt would be a way out: then it is not shown at all
    assert "/opt" not in f.system() and "/usr" in f.system()
    monkeypatch.setattr(folders, "look", lambda p: ([], ["x.sock"], [], True))
    with pytest.raises(ValueError, match="/usr: x.sock is a socket"):
        f.system()
    with pytest.raises(ValueError, match="it and the tool .* lie in each other"):
        Folders(
            {"tools": [str(home / "papers/deep")], "paths": {"it": {"path": str(home / "papers"), "access": "read"}}},
            runner_config._steps,
        )


def test_two_to_change(box, home):  # noqa: F811
    two = {"paths": {n: {"path": str(home / n), "access": "changes"} for n in ("shop", "docs")}}
    with pytest.raises(Cannot, match="more than one repository"):
        box.make(list=two).start(["/usr/bin/true"])
    assert not box.at.exists()


INSIDE = r"""
import json, os, sys, urllib.request, urllib.error


def ask(path="/openrouter/v1/chat/completions", token=None, **body):
    req = urllib.request.Request(
        os.environ["SWINT_GATEWAY_URL"] + path,
        json.dumps(
            {"model": "lab/small", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}], **body}
        ).encode(),
        {"Authorization": "Bearer " + (token or os.environ["SWINT_GATEWAY_TOKEN"])},
    )
    try:
        r = urllib.request.urlopen(req, timeout=20)
        return [r.status, r.read().decode()]
    except urllib.error.HTTPError as e:
        return [e.code, e.read().decode()]


answers = {
    "call": ask(),
    "stream": ask(stream=True),
    "other token": ask(token=sys.argv[2]),
    "other model": ask(model="lab/large"),
    "other path": ask("/openrouter/v1/models"),
    "other provider": ask("/openai/v1/chat/completions"),
    "other token, long": ask(token=sys.argv[2], messages=["x" * 3000000]),
    "an address as path": ask("//example.com/v1/chat/completions"),
    "env": dict(os.environ),
}
json.dump(answers, open(sys.argv[1], "w"))
sys.exit(7)
"""
# the stand-in runs what the sandbox would run, with the places that it would see there
RUNS = r"""
import json, os, subprocess, sys

c = json.load(open(root + "/../config.json"))
args = [
    root + a if a == "/swint/pass.py" else a[len("/run/swint/") :] if a.startswith("/run/swint/") else a
    for a in c["process"]["args"]
]
# from the socket's folder, as its path may be too long out here
sys.exit(
    subprocess.run(
        args, cwd=mounts["/run/swint"]["source"], env=dict(x.split("=", 1) for x in c["process"]["env"])
    ).returncode
)
"""


@pytest.fixture
def opened(monkeypatch):
    """Makes the gateway of a run, with a stand-in for the provider behind it."""
    up, made = Upstream(), []
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        monkeypatch.setattr(sandbox, "PORT", s.getsockname()[1])

    def opened(path):
        g = gateway.Gateway(1.0, {"openrouter": ("openrouter", KEY)}, PRICES, made.append, at=path)
        g.addresses = {"openrouter": up.url}
        opened.gateway = g
        return g

    opened.up, opened.booked = up, made
    yield opened
    up.server.shutdown()


def test_the_way_to_the_gateway(box, home, tmp_path, opened):  # noqa: F811
    other = opened(tmp_path / "another-run").start()
    (box.bin / "do.py").write_text(RUNS)
    (tmp_path / "inside.py").write_text(INSIDE)
    long = tmp_path / ("x" * 100)
    long.mkdir()
    box.at = long / "box"  # longer than a socket's path may be
    b = box.make()
    p = b.start(
        ["/usr/bin/python3", str(tmp_path / "inside.py"), str(tmp_path / "answers"), other.token],
        {"B": "2"},
        {"SWINT_RUNNER_MARK": "m1"},
        opened,
    )
    cmdline = open(f"/proc/{p.pid}/cmdline").read()
    assert p.wait(60) == 7  # the program's own code
    other.close()
    a, d = json.loads((tmp_path / "answers").read_text()), json.loads((box.bin / "called.json").read_text())
    assert a["call"][0] == 200 and "hi" in a["call"][1] and a["stream"][0] == 200 and "[DONE]" in a["stream"][1]
    assert {k: a[k][0] for k in a if k.startswith(("other", "an "))} == {
        "other token": 401,
        "other token, long": 401,
        "other model": 403,
        "other path": 404,
        "other provider": 404,
        "an address as path": 404,
    }
    assert len(opened.up.seen) == len(opened.booked) == 2 and all(
        h["Authorization"] == f"Bearer {KEY}" for _, h, _ in opened.up.seen
    )
    # the key is nowhere but in the runner; the token is not among the arguments, which every user of the machine can
    # read
    files = b"".join(f.read_bytes() for f in box.at.rglob("*") if f.is_file() and not f.is_symlink())
    assert (
        KEY not in json.dumps([d, a]) + cmdline
        and KEY.encode() not in files
        and opened.gateway.token not in cmdline + " ".join(d["argv"])
    )
    binds = {
        x["destination"]: (x["source"], x["options"][1])
        for x in d["config"]["mounts"]
        if x["destination"].startswith(str(home))
    }
    assert (
        len(binds) == 4
        and strange(d["config"], binds, str(box.at / "gate")) == []
        and "--host-uds=open" in d["argv"]
        and "--network=none" in d["argv"]
    )
    assert (
        [x.name for x in (box.at / "gate").iterdir()] == ["gateway"]
        and stat.S_IMODE(os.stat(box.at / "gate/gateway").st_mode) == 0o600
        and opened.gateway.url is None
    )
    b.close()
    assert not box.at.exists() and b.gateway is None


def test_no_key_for_the_program(box, opened):
    with pytest.raises(Cannot, match="was to be given a key of the gateway"):
        box.make().start(["/usr/bin/true"], {"OPENROUTER_API_KEY": KEY}, gateway=opened)
    with pytest.raises(Cannot, match="was to be given a key of the gateway"):
        box.make().start(["/usr/bin/curl", f"x{KEY}"], gateway=opened)
    assert not box.at.exists() and not (box.bin / "called.json").exists()


@pytest.mark.parametrize(
    "command, code",
    [
        (["/usr/bin/sh", "-c", "exit 3"], 3),
        (["/usr/bin/sh", "-c", "kill -9 $$"], 137),
        (["/no/such/program"], 127),
        (["/usr/bin/sh", "-c", "(sleep 0.1; exit 5) & exit 4"], 4),
    ],
)
def test_how_the_program_ended(box, opened, command, code):
    (box.bin / "do.py").write_text(RUNS)
    b = box.make()
    assert b.start(command, gateway=opened, stderr=subprocess.DEVNULL).wait(20) == code
    b.close()


def test_the_other_commands_start_without_all_this():
    """Windows has none of these. What needs them is loaded only when it is used."""
    code = """
import os, socket, sys
for m in ("pwd", "grp", "fcntl"): sys.modules[m] = None
for x in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"): delattr(os, x)
del socket.AF_UNIX
import swint.cli, swint.gateway
"""
    p = subprocess.run(
        [sys.executable, "-c", code],
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(sandbox.__file__))},
    )
    assert p.returncode == 0, p.stderr.decode()
