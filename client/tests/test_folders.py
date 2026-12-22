"""Which folders an owner may list for agents. Home folders, keys, the runner's own files and network drives are
refused, however they are named."""

import json
import os
import socket
import subprocess

import pytest

from swint import cli, folders, runner, runner_config
from swint.folders import Folders

from test_runner import config, place  # noqa: F401


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "homes" / "ana"
    for x in ("shop", ".ssh", ".nvm/bin", ".cargo/bin", ".config/swint", "papers/deep", ".claude"):
        (h / x).mkdir(parents=True)
    (h / ".cargo/credentials.toml").write_text("x")
    monkeypatch.setattr(folders, "homes", lambda: {str(h)})
    monkeypatch.setattr(folders, "CONFIG", h / ".config/swint/config.json")
    git(h / "shop", "init", "-q")
    git(h / "shop", "-c", "user.name=o", "-c", "user.email=o@x.test", "commit", "-q", "--allow-empty", "-m", "first")
    for x in (tmp_path, *h.parent.rglob("*")):
        if x.is_dir():
            x.chmod(0o755)  # whatever the umask is here
    return h


def git(at, *args):
    subprocess.run(
        ["git", "-C", str(at), *args],
        check=True,
        stdout=subprocess.DEVNULL,
        env={"PATH": os.environ["PATH"], "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"},
    )


def listed(path, access="read", own=(), **kw):
    return Folders({"paths": {"it": {"path": str(path), "access": access}}, **kw}, runner_config._steps, lambda: own)


def refuses(why, path, access="read", own=()):
    with pytest.raises(ValueError, match=why):
        listed(path, access, own)


def test_what_may_be_listed(home):
    f = Folders(
        {
            "tools": [str(home / ".nvm"), str(home / ".cargo/bin")],
            "paths": {
                "shop": {"path": str(home / "shop"), "access": "changes"},
                "papers": {"path": str(home / "papers"), "access": "read"},
            },
        },
        runner_config._steps,
    )
    assert f.check() == (
        [str(home / ".nvm"), str(home / ".cargo/bin")],
        {"shop": (str(home / "shop"), "changes", "copy"), "papers": (str(home / "papers"), "read", "folder")},
    )
    assert f.public() == {"shop": "changes", "papers": "read"}  # not where they are
    (home / "link").symlink_to(home / "papers")
    assert listed(home / "link").check()[1] == {"it": (str(home / "papers"), "read", "folder")}


@pytest.mark.parametrize(
    "bad, why",
    [
        ([], "tools and paths"),
        ({"path": {}}, "tools and paths"),
        ({"tools": "/x"}, "must be a list"),
        ({"tools": ["x"]}, "absolute path"),
        ({"tools": [1]}, "absolute path"),
        ({"paths": {"A b": {"path": "/x", "access": "read"}}}, "small letters"),
        ({"paths": {"a": {"path": "/x"}}}, "needs path and access"),
        ({"paths": {"a": {"path": "/x", "access": "write"}}}, "one of read, changes"),
        ({"paths": {"a": {"path": "/x", "access": ["read"]}}}, "one of read, changes"),
        ({"paths": {"a": {"path": "/x", "access": "read", "hide": []}}}, "nothing else"),
        ({"tools": ["/x/../etc"]}, "without .."),
        ({"tools": ["/x/"]}, "without .."),
        ({"tools": ["/x\n/y"]}, "absolute path"),
        ({"tools": ["/no/such/folder"]}, "is not a folder here"),
    ],
)
def test_a_list_that_is_wrong(home, bad, why):
    with pytest.raises(ValueError, match=why):
        Folders(bad, runner_config._steps)


def test_home_folders_and_keys(home):
    refuses("holds .*, where keys|is a home folder", home.parent)
    (home / ".cargo/credentials.toml").unlink()
    for x in (".ssh", ".config", ".claude"):
        refuses(f"holds {home}/", home)
        refuses("lies in .*, where keys and logins", home / x)
    (home / ".ssh/deep").mkdir()
    refuses("lies in .*/.ssh, where keys", home / ".ssh/deep")
    listed(home / ".cargo")
    (home / ".cargo/credentials.toml").write_text("x")
    refuses("holds .*/.cargo/credentials.toml, where keys", home / ".cargo")
    refuses("is the whole machine", "/")
    for x in ("/etc", "/proc", "/dev", "/run", "/etc/ssl"):
        refuses("lies in|network drive or another", x)


def test_an_empty_home_is_still_a_home(tmp_path, monkeypatch):
    (tmp_path / "bob").mkdir(mode=0o755)
    monkeypatch.setattr(folders, "homes", lambda: {str(tmp_path / "bob")})
    refuses("is a home folder", tmp_path / "bob")
    refuses("is a home folder, or holds one", tmp_path)


def test_links_are_followed_first(home, tmp_path):
    for n, to in enumerate((home / ".ssh", home, "/etc", "/proc/self/fd")):
        (tmp_path / f"l{n}").symlink_to(to)
        refuses("sandbox: it", tmp_path / f"l{n}")
    (home / "work").symlink_to(home)
    refuses("lies in .*/.ssh", home / "work/.ssh")
    (tmp_path / "keys").mkdir()
    (home / ".ssh").rmdir()
    (home / ".ssh").symlink_to(tmp_path / "keys")  # the keys are really elsewhere: both names count
    refuses("lies in .*/keys, where keys", tmp_path / "keys")


def test_the_runners_own_files(home, tmp_path):
    env = home / "shop/.env"
    env.write_text("K=v")
    refuses("holds .*/shop/.env, swint's own", home / "shop", own=[str(env)])
    refuses("lies in .*, swint's own", home / "papers/deep", own=[str(home / "papers")])


def mountinfo(tmp_path, monkeypatch, *rows):
    f = tmp_path / "mountinfo"
    f.write_text(
        "".join(
            f"{n} 1 8:{n} / {where} rw - {kind} dev rw\n" for n, (where, kind) in enumerate((("/", "ext4"), *rows), 1)
        )
    )
    monkeypatch.setattr(folders, "MOUNTS", str(f))


def test_network_drives(home, tmp_path, monkeypatch):
    drive = home / "papers"
    for kind in ("cifs", "nfs4", "fuse.sshfs", "9p", "something-new"):
        mountinfo(tmp_path, monkeypatch, (drive, kind))
        refuses(f"is on {drive}, a network drive or another file system \\({kind}\\)", drive)
        refuses("a network drive", drive / "deep")
        (home / "short").symlink_to(drive / "deep")
        refuses("a network drive", home / "short")  # by a link as well
        (home / "short").unlink()
    (home / "my drive").mkdir()
    mountinfo(tmp_path, monkeypatch, (str(home / "my drive").replace(" ", "\\040"), "cifs"))
    refuses("a network drive", home / "my drive")
    (home / "shop/data").mkdir()
    mountinfo(tmp_path, monkeypatch, (home / "shop/data", "cifs"))
    refuses("something else is mounted inside it, at .*/shop/data", home / "shop")
    # a local one too: it may be any folder of this machine
    mountinfo(tmp_path, monkeypatch, (home / "shop/data", "ext4"))
    refuses("something else is mounted inside", home / "shop")
    mountinfo(tmp_path, monkeypatch, (drive, "cifs"), (drive, "ext4"))
    listed(drive)  # the one mounted last is the one in use
    monkeypatch.setattr(folders, "MOUNTS", "/nonexistent")
    refuses("needs Linux", drive)


def test_a_folder_that_is_mounted_in_a_second_place(home, tmp_path, monkeypatch):
    """A bind mount has another path and no link to follow, but the same number. Played here, since mounting needs
    root."""
    real, twin = folders.same, tmp_path / "twin"
    (twin / "deep").mkdir(parents=True)
    for of, why in (
        (home / ".ssh", "lies in .*/.ssh, under another name"),
        (home, "is a home folder"),
        (home / ".config", "under another name"),
    ):
        monkeypatch.setattr(folders, "same", lambda p, of=of: real(of if str(p) == str(twin) else p))
        refuses(why, twin)
    monkeypatch.setattr(folders, "same", lambda p: real(home / ".ssh" if str(p) == str(twin) else p))
    refuses("lies in .*/.ssh, under another name", twin / "deep")


def test_folders_that_others_can_change(home, monkeypatch):
    (home / "papers").chmod(0o775)
    monkeypatch.setattr(folders, "mine_alone", lambda gid: False)
    refuses("can be changed by other users", home / "papers")
    monkeypatch.setattr(folders, "mine_alone", lambda gid: True)  # a group of one's own, as Ubuntu makes them
    listed(home / "papers")
    (home / "papers").chmod(0o777)
    refuses("can be changed by other users", home / "papers")
    refuses("can be changed by other users", home / "papers/deep")


def test_a_group_of_ones_own(monkeypatch):
    class G:
        gr_name, gr_mem = "ana", []

    class P:  # noqa: E301
        def __init__(self, name, gid):
            self.pw_name, self.pw_gid = name, gid

    people = [P("ana", 7), P("bob", 8)]
    monkeypatch.setattr(folders.pwd, "getpwuid", lambda _: people[0])
    monkeypatch.setattr(folders.pwd, "getpwall", lambda: people)
    monkeypatch.setattr(folders.grp, "getgrgid", lambda _: G)
    assert folders.mine_alone(7)
    for what, value in (("gr_mem", ["bob"]), ("gr_name", "staff")):
        with monkeypatch.context() as m:
            m.setattr(G, what, value)
            assert not folders.mine_alone(7)
    people.append(P("eve", 7))
    assert not folders.mine_alone(7)


def test_only_repositories_for_changes_and_none_in_another(home):
    refuses("cannot be listed for changes: it is not a git repository", home / "papers", "changes")
    with pytest.raises(ValueError, match="b and a lie in each other"):
        Folders(
            {
                "paths": {
                    "a": {"path": str(home / "papers"), "access": "read"},
                    "b": {"path": str(home / "papers/deep"), "access": "read"},
                }
            },
            runner_config._steps,
        )


def test_it_is_asked_again(home, tmp_path):
    f = listed(home / "papers/deep")
    (home / "papers/deep").rmdir()
    (home / "papers/deep").symlink_to(home / ".ssh")
    with pytest.raises(ValueError, match="lies in .*/.ssh"):
        f.check()


def test_what_the_owner_is_told(home, monkeypatch):
    p = home / "papers"
    for x in (".env", ".env.example", "deep/server.pem", "deep/notes.txt", "id_ed25519"):
        (p / x).write_text("x")
    (p / "away").symlink_to(home / ".ssh")
    monkeypatch.chdir(p)
    s = socket.socket(socket.AF_UNIX)
    s.bind("sock")
    f = Folders(
        {
            "paths": {
                "papers": {"path": str(p), "access": "read"},
                "shop": {"path": str(home / "shop"), "access": "changes"},
            }
        },
        runner_config._steps,
    )
    said = f.notes()
    with pytest.raises(ValueError, match="papers: sock is a socket, which would be a way out"):
        f.ready()
    s.close()
    (p / "sock").unlink()
    f.ready()
    assert (
        "papers: these look like secrets, and the agent can read them: .env, deep/server.pem, id_ed25519. There may "
        "be others" in said
    )
    assert (
        any("papers: no agent will start with this folder: sock is a socket" in x for x in said)
        and any(x.startswith("shop: a git repository, so the agent gets a copy") for x in said)
        and "unfinished" in said[0]
    )
    assert any("added to this repository as a new branch" in x for x in said) and not any(
        "uncommitted" in x for x in said
    )
    (home / "shop/new.py").write_text("x")
    git(home / "shop", "add", "new.py")
    assert "shop: 1 file with uncommitted changes is not included: an agent begins with the last commit" in f.notes()
    monkeypatch.setattr(folders, "LOOK", 2)
    with pytest.raises(ValueError, match="more than 2 files, too many to look through"):
        f.ready()


def test_a_repository_to_read(home):
    """Never the folder itself: its .git has every branch and stash."""
    assert listed(home / "shop").ready()[1] == {"it": (str(home / "shop"), "read", "copy")}
    refuses("lies in git's own folder", home / "shop/.git")
    refuses("lies in git's own folder", home / "shop/.git/refs")
    git(home, "init", "-q", "papers/deep")  # one further down
    with pytest.raises(
        ValueError, match="it: deep is a git repository, with every branch and stash in it. List it by itself"
    ):
        listed(home / "papers").ready()
    subprocess.run(["rm", "-rf", str(home / "papers/deep/.git")], check=True)
    git(home, "init", "-q", "--bare", "papers/deep/shop.git")
    with pytest.raises(ValueError, match="deep/shop.git is a git repository"):
        listed(home / "papers").ready()
    with pytest.raises(ValueError, match="it: . is a git repository"):
        listed(home / "papers/deep/shop.git").ready()
    (home / "papers/.git").write_text("gitdir: /elsewhere\n")
    refuses("cannot be listed for read: it is not a git repository with a .git folder of its own", home / "papers")
    git(home, "init", "-q", ".nvm")  # a tool may be one
    Folders({"tools": [str(home / ".nvm")]}, runner_config._steps).ready()


def test_in_the_runners_config(home, place, monkeypatch, capsys):  # noqa: F811
    assert runner.Setup(config(place)).sandbox is None  # off unless the owner writes it
    path = place / "runner.json"
    say = lambda where: path.write_text(
        json.dumps(config(place, sandbox={"paths": {"it": {"path": str(where), "access": "read"}}}))
    )  # noqa: E731
    say(home / "papers")
    path.chmod(0o600)
    assert "sandbox" not in json.dumps(runner_config.load(path).public())  # swint is told nothing of it yet
    cli.main(["runner", "--check", "--config", str(path)])
    out = capsys.readouterr().out
    assert "folders for agents: it (read); tools: none" in out and "note: sandbox: unfinished" in out
    (place / "keys").mkdir(mode=0o755)
    (place / "keys").chmod(0o755)
    os.rename(place / "env", place / "keys/env")
    (place / "env").symlink_to(place / "keys/env")  # the env file is a link: where it leads to is out of reach too
    say(place / "keys")
    with pytest.raises(ValueError, match="holds .*/keys/env, swint's own"):
        runner_config.load(path)
    (place / "conf").mkdir()
    (place / "conf").chmod(0o755)
    os.rename(path, place / "conf/other.json")  # a config with another name
    path = place / "conf/other.json"
    say(place / "conf")
    with pytest.raises(ValueError, match="other.json, swint's own"):
        runner_config.load(path)
