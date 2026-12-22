"""What an agent did, as a branch. The repository and the agent's copy are both hostile here: each trap writes to a file
outside if anything runs it or follows it."""

import json
import os
import socket
import subprocess

import pytest

from swint import changes, cli, runner_config
from swint.changes import Cannot

ENV = {
    "PATH": os.environ["PATH"],
    "HOME": "/nonexistent",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    **{f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "o"), ("EMAIL", "o@x.test"))},
}


def git(at, *args, ok=True):
    p = subprocess.run(
        ["git", "-C", str(at), "-c", "protocol.file.allow=always", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=ENV,
    )
    assert not ok or p.returncode == 0, p.stderr
    return p.stdout.decode()


@pytest.fixture
def place(tmp_path):
    """A repository with one commit, and a trap: a program that leaves a mark when it is run."""

    class P:
        top, repo, copy, kept, mark, trap = (
            tmp_path,
            tmp_path / "shop",
            tmp_path / "copy",
            tmp_path / "kept",
            tmp_path / "MARK",
            tmp_path / "trap.sh",
        )

        def give(self):
            changes.give(self.repo, self.copy, self.kept)

        def take(self):
            return changes.take(self.copy, self.kept)

        def show(self):
            return changes.show(self.kept)

        def taken(self):
            return json.loads((self.kept / "taken.json").read_text())

        def land(self, run="Night shift", agent="coder", ended="finished"):
            """Lands it, and checks what must hold every time: whatever happens, the rest of the repository is as it
            was."""
            before = self.state()
            r = changes.land(self.kept, run, "abc123", agent, ended)
            after = self.state()
            new = [x for x in after[0] if x not in before[0]]
            assert (
                after[1:] == before[1:]
                and set(before[0]) <= set(after[0])
                and new == ([f"{r['commit']} refs/heads/{r['branch']}"] if r["branch"] else [])
            ), (r, new)
            assert (
                not [
                    x
                    for x in (self.repo / ".git").rglob("*")
                    if x.name.startswith("tmp_swint") or x.suffix in (".lock", ".keep")
                ]
                and json.loads((self.kept / "landed.json").read_text()) == r
            )
            if r["branch"]:
                git(self.repo, "fsck", "--strict")
                assert (
                    git(self.repo, "log", "-1", "--format=%P", r["branch"]).strip()
                    == json.loads((self.kept / "given.json").read_text())["head"]
                )
            return r

        def state(self):
            """Every branch; where HEAD is, the index byte by byte, the settings, and every file with its time."""
            files = {
                str(f.relative_to(self.repo)): (f.lstat().st_mtime_ns, f.lstat().st_mode, f.lstat().st_size)
                for f in self.repo.rglob("*")
                if ".git" not in f.relative_to(self.repo).parts
            }
            d = self.repo / ".git"
            return (
                git(self.repo, "for-each-ref", "--format=%(objectname) %(refname)").splitlines(),
                (d / "HEAD").read_text(),
                (d / "index").read_bytes() if (d / "index").exists() else None,
                (d / "config").read_text(),
                files,
            )

        def there(self, r, path):
            return git(self.repo, "show", f"{r['branch']}:{path}")

        def names(self, r):
            return set(
                git(self.repo, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", r["branch"]).splitlines()
            )

        def files(self):
            return {
                str(f.relative_to(self.repo))
                for f in self.repo.rglob("*")
                if ".git" not in f.relative_to(self.repo).parts and not f.is_dir()
            }

    p = P()
    p.trap.write_text(f"#!/bin/sh\necho ran >> {p.mark}\ncat\nexit 0\n")
    p.trap.chmod(0o755)
    p.repo.mkdir()
    git(p.repo, "init", "-q")
    for f, text in (
        ("a.py", "one\ntwo\n"),
        ("lib/b.py", "b\n"),
        ("lib/deep/c.py", "c\n"),
        (".gitignore", "node_modules/\n*.log\n.env\n"),
        ("run.sh", "#!/bin/sh\n"),
    ):
        (p.repo / f).parent.mkdir(parents=True, exist_ok=True)
        (p.repo / f).write_text(text)
    (p.repo / "run.sh").chmod(0o755)
    git(p.repo, "add", "-A")
    git(p.repo, "commit", "-qm", "first")
    return p


def test_from_the_copy_to_the_repository(place):
    (place.repo / ".env").write_text("SECRET=1")  # ignored, and so never given
    place.give()
    assert (
        not (place.copy / ".env").exists()
        and git(place.copy, "status", "--porcelain") == ""
        and git(place.copy, "log", "--format=%s") == "first\n"
    )
    assert (
        os.stat(place.copy / "run.sh").st_mode & 0o100
        and os.stat(place.copy / "a.py").st_ino != os.stat(place.repo / "a.py").st_ino
    )
    (place.copy / "a.py").write_text("one\nTWO\nthree\n")
    (place.copy / "lib/deep/c.py").unlink()
    (place.copy / "new/x y.txt").parent.mkdir()
    (place.copy / "new/x y.txt").write_text("hi\n")
    (place.copy / "a.py").chmod(0o755)
    (place.copy / "blob.bin").write_bytes(b"\0\1\2")
    (place.copy / "node_modules/z").mkdir(parents=True)
    (place.copy / "node_modules/z/i.js").write_text("x")
    (place.copy / ":(top)x.log").write_text("x")  # ignored as well, and not one of git's patterns
    git(place.copy, "add", "-A")
    git(place.copy, "commit", "-qm", "its own commit")  # what it commits does not matter, only the files
    n = place.take()
    assert n == {"files": 4, "added": 3, "removed": 2, "left_out": 0} and place.taken()["ignored"] == 2
    text = place.show()
    assert (
        "+TWO" in text
        and "deleted  lib/deep/c.py" in text
        and "blob.bin (BINARY: what is in it is not shown)" in text
        and "2 new files that .gitignore" in text
    )
    r = place.land()
    assert r["branch"] == "swint/night-shift-abc123" and (
        r["files"],
        r["added"],
        r["why"],
        r["left"],
        r["first"],
        r["uncommitted"],
    ) == (4, 3, None, [], [], 0)
    assert (
        place.names(r) == {"a.py", "lib/b.py", ".gitignore", "run.sh", "new/x y.txt", "blob.bin"}
        and place.there(r, "a.py") == "one\nTWO\nthree\n"
        and git(place.repo, "ls-tree", r["branch"], "a.py").startswith("100755")
    )
    assert (
        git(place.repo, "cat-file", "blob", f"{r['branch']}:blob.bin") == "\0\1\2"
        and "They are in the branch swint/night-shift-abc123." in place.show()
    )
    text = git(place.repo, "log", "-1", "--format=%an|%cn|%B", r["branch"])
    assert (
        text.startswith(
            "coder (agent)|swint|Night shift: work of coder\n\nMade by the agent coder in the swint run Night "
            "shift, which ended: finished.\nNo person has read it."
        )
        and "Left out" not in text
        and "first" not in text
    )
    git(place.repo, "merge", "-q", r["branch"])  # an ordinary branch, which an ordinary merge takes
    assert place.files() == {"a.py", "lib/b.py", ".gitignore", ".env", "run.sh", "new/x y.txt", "blob.bin"}
    (place.top / "p.patch").write_text(changes.patch(place.kept))
    git(place.repo, "apply", "--check", "-R", str(place.top / "p.patch"))  # and the same as a patch


def test_it_begins_with_the_last_commit(place):
    (place.repo / "a.py").write_text("not committed\n")
    (place.repo / "lib/b.py").unlink()
    (place.repo / "staged.txt").write_text("x")
    git(place.repo, "add", "staged.txt")
    (place.repo / "untracked.txt").write_text("x")
    os.utime(place.repo / "run.sh", (1, 1))  # only touched: that is no change
    assert (
        changes.uncommitted(place.repo, place.top / "look") == ["a.py", "lib/b.py", "staged.txt"]
        and not (place.top / "look").exists()
    )
    place.give()
    assert (
        (place.copy / "a.py").read_text() == "one\ntwo\n"
        and (place.copy / "lib/b.py").exists()
        and not (place.copy / "untracked.txt").exists()
        and not (place.copy / "staged.txt").exists()
    )
    (place.copy / "a.py").write_text("agent\n")
    place.take()
    r = place.land()
    said = "3 files with uncommitted changes were not included: the agent began with the last commit."
    assert (
        r["uncommitted"] == 3
        and place.there(r, "a.py") == "agent\n"
        and said in git(place.repo, "log", "-1", "--format=%B", r["branch"])
        and said in place.show()
        and (place.repo / "a.py").read_text() == "not committed\n"
    )


def listing(copy):
    """Everything that git can find in there: reachable or not, packed or loose."""
    ids = [x.split()[0] for x in git(copy, "cat-file", "--batch-all-objects", "--batch-check").splitlines()]
    assert git(copy, "fsck", "--full", "--lost-found", "--no-reflogs") == "" and git(
        copy, "for-each-ref", "--format=%(refname)"
    ).split() == [git(copy, "symbolic-ref", "HEAD").strip()]
    return "\n".join(git(copy, "cat-file", "-p", x) for x in ids)


@pytest.mark.parametrize("packed", [False, True])
def test_only_the_history_of_what_is_checked_out(place, packed):
    r = place.repo
    start = git(r, "symbolic-ref", "--short", "HEAD").strip()

    def commit(text, *how):
        (r / "a.py").write_text(text)
        git(r, "commit", "-qam", text.strip(), *how)

    commit("HISTORY-secret\n")  # in HEAD's own past: this one does arrive
    commit("gone again\n")
    git(r, "checkout", "-qb", "private")
    commit("BRANCH-secret\n")
    git(r, "tag", "-am", "TAG-secret", "v1")
    git(r, "update-ref", "refs/remotes/origin/x", "HEAD")
    git(r, "checkout", "-q", start)
    commit("AMENDED-secret\n")
    commit("better\n", "--amend")
    git(r, "notes", "add", "-m", "NOTE-secret")
    (r / "a.py").write_text("STASH-secret\n")
    (r / "untracked").write_text("UNTRACKED-secret\n")
    (r / ".env").write_text("IGNORED-secret\n")
    git(r, "stash", "-qa")
    (r / "keys").write_text("RESET-secret\n")
    git(r, "add", "keys")
    git(r, "reset", "-q")
    (r / "keys").unlink()
    (r / "lib/b.py").write_text("STAGED-secret\n")
    git(r, "add", "lib/b.py")
    (r / "lib/b.py").write_text("EDITED-secret\n")
    if packed:
        git(r, "repack", "-adkq")
        git(r, "pack-refs", "--all")
        git(r, "commit-graph", "write", "--reachable")
    everything = "\n".join(
        git(r, "cat-file", "-p", x.split()[0])
        for x in git(r, "cat-file", "--batch-all-objects", "--batch-check").splitlines()
    )
    kinds = ("BRANCH", "TAG", "AMENDED", "NOTE", "STASH", "UNTRACKED", "IGNORED", "RESET", "STAGED", "EDITED")
    assert all(f"{x}-secret" in everything for x in kinds[:-1])  # the listing does find them where they are
    place.give()
    there = listing(place.copy)
    assert "HISTORY-secret" in there and not [x for x in kinds if f"{x}-secret" in there]
    raw = b"".join(f.read_bytes() for f in place.copy.rglob("*") if f.is_file())
    # names of branches neither
    assert not [x for x in kinds if f"{x}-secret".encode() in raw] and b"private" not in raw
    assert git(place.copy, "status", "--porcelain") == "" and git(place.copy, "rev-parse", "HEAD") == git(
        r, "rev-parse", "HEAD"
    )
    assert git(place.copy, "log", "--format=%s") == "better\ngone again\nHISTORY-secret\nfirst\n"


def test_a_shallow_clone_and_no_branch(place):
    for n in range(3):
        (place.repo / "a.py").write_text(f"{n}\n")
        git(place.repo, "commit", "-qam", f"c{n}")
    whole, place.repo = place.repo, place.top / "shallow"
    git(place.top, "clone", "-q", "--depth", "2", f"file://{whole}", str(place.repo))
    place.give()
    assert (
        git(place.copy, "log", "--format=%s") == "c2\nc1\n"
        and git(place.copy, "fsck") == ""
        and git(place.copy, "status", "--porcelain") == ""
    )
    (place.copy / "a.py").write_text("agent\n")
    place.take()
    assert (
        place.there(place.land(), "a.py") == "agent\n"
        and git(place.repo, "log", "--format=%s", "swint/night-shift-abc123") == "Night shift: work of coder\nc2\nc1\n"
    )
    place.repo, place.copy, place.kept = whole, place.top / "copy2", place.top / "kept2"
    git(whole, "checkout", "-q", "--detach", "HEAD~1")
    place.give()
    assert git(place.copy, "log", "--format=%s") == "c1\nc0\nfirst\n" and git(place.copy, "for-each-ref") == ""
    (place.copy / "a.py").write_text("agent\n")
    place.take()
    assert place.there(place.land(), "a.py") == "agent\n"


def test_objects_that_are_not_what_they_say(place):
    """A repository whose index of a pack gives one object the name of another."""
    (place.repo / "keys").write_text("RESET-secret\n")
    secret = git(place.repo, "hash-object", "-w", "keys").strip()
    (place.repo / "keys").unlink()
    wanted = git(place.repo, "rev-parse", "HEAD:a.py").strip()
    (place.repo / "a.py").write_text("later\n")  # so that only the history has it
    git(place.repo, "commit", "-qam", "later")
    loose = lambda x: place.repo / ".git/objects" / x[:2] / x[2:]  # noqa: E731
    was = loose(wanted).read_bytes()
    loose(wanted).chmod(0o600)
    loose(wanted).write_bytes(loose(secret).read_bytes())
    with pytest.raises(Cannot, match="its objects are damaged"):
        place.give()
    loose(wanted).write_bytes(was)
    subprocess.run(["rm", "-rf", str(place.copy), str(place.kept)], check=True)
    loose(wanted).unlink()
    loose(wanted).symlink_to(loose(secret))
    with pytest.raises(Cannot, match="links among its objects"):
        place.give()


def test_filters_and_line_endings_set_in_the_settings(place):
    """They do not run here: the agent gets what is committed, byte by byte, and only what it changed lands."""
    git(place.repo, "config", "core.autocrlf", "true")
    (place.repo / "a.py").write_bytes(b"one\r\ntwo\r\n")
    git(place.repo, "add", "a.py")
    place.give()
    assert (place.copy / "a.py").read_bytes() == b"one\ntwo\n"
    (place.copy / "lib/b.py").write_text("agent\n")
    place.take()
    r = place.land()
    assert git(place.repo, "diff", "--name-only", "HEAD", r["branch"]) == "lib/b.py\n"


def test_the_owner_went_on(place):
    """The branch starts where the agent did, and an ordinary merge brings both together."""
    place.give()
    (place.copy / "a.py").write_text("agent\n")
    place.take()
    (place.repo / "lib/b.py").write_text("the owner went on\n")
    git(place.repo, "commit", "-qam", "second")
    (place.repo / "a.py").write_text("and has more open\n")
    r = place.land()
    git(place.repo, "stash", "-q")
    git(place.repo, "merge", "-q", "--no-edit", r["branch"])
    assert (place.repo / "a.py").read_text() == "agent\n" and (
        place.repo / "lib/b.py"
    ).read_text() == "the owner went on\n"


def test_the_commit_it_began_with_is_gone(place):
    (place.repo / "a.py").write_text("x\n")
    git(place.repo, "commit", "-qam", "to be amended")
    place.give()
    (place.copy / "a.py").write_text("agent\n")
    place.take()
    git(place.repo, "commit", "-q", "--amend", "-m", "other")
    r = place.land()  # git still has it, so it is found
    assert r["branch"]
    git(place.repo, "branch", "-qD", r["branch"])
    git(place.repo, "reflog", "expire", "--expire=now", "--all")
    git(place.repo, "gc", "-q", "--prune=now")
    r = place.land()
    assert (
        r["branch"] is None
        and "is no longer in the repository" in r["why"]
        and "+agent" in place.show()
        and "No branch was added: the commit it began with" in place.show()
    )
    place.repo.rename(place.top / "moved")
    assert changes.land(place.kept, "x", "a", "coder", "finished")["why"].startswith(
        "the repository could not be written to"
    )


def test_names_of_the_branch(place):
    place.give()
    (place.copy / "a.py").write_text("agent\n")
    place.take()
    names = [place.land()["branch"]]
    git(place.repo, "pack-refs", "--all")  # a packed one is not written over either
    names += [
        place.land()["branch"],
        place.land(run="../../x\n\x1b[2J é.lock")["branch"],
        place.land(run="?")["branch"],
    ]
    assert names == [
        "swint/night-shift-abc123",
        "swint/night-shift-abc123-2",
        "swint/x-2j-lock-abc123",
        "swint/run-abc123",
    ]
    git(place.repo, "branch", "swint/deep-abc123/more")  # one below it
    (place.repo / ".git/refs/heads/swint/held-abc123.lock").write_text("")
    # somebody else's lock stays
    assert (
        changes.land(place.kept, "held", "abc123", "coder", "x")["branch"] == "swint/held-abc123-2"
        and (place.repo / ".git/refs/heads/swint/held-abc123.lock").exists()
    )
    (place.repo / ".git/refs/heads/swint/held-abc123.lock").unlink()
    assert place.land(run="deep")["branch"] == "swint/deep-abc123-2"
    for n in git(place.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/swint").split():
        git(place.repo, "branch", "-qD", n)
    for packed in (False, True):
        git(place.repo, "branch", "-f", "swint")  # a branch of the owner that is in the way of all of them
        if packed:
            git(place.repo, "pack-refs", "--all")
        assert place.land(run=f"p{packed}")["branch"] == f"swint-p{str(packed).lower()}-abc123"
    git(place.repo, "branch", "-qD", "swint")
    # checked out, and not there yet: a branch of that name would change what is checked out
    git(place.repo, "checkout", "-q", "--orphan", "swint/new-abc123")
    git(place.repo, "symbolic-ref", "HEAD", "refs/heads/swint/new-abc123")
    assert (
        place.land(run="new")["branch"] is None
        and "nothing is committed" in json.loads((place.kept / "landed.json").read_text())["why"]
    )


def test_a_crash_leaves_all_of_it_or_nothing(place, monkeypatch):
    """Stopped at each step in turn, with `git gc` run at each: the branch is whole, or it is not there."""
    place.give()
    (place.copy / "a.py").write_text("agent\n")
    (place.copy / "new.txt").write_text("new\n")
    place.take()

    class Stop(BaseException):
        pass

    count, at = [0], [None]

    def step(real):
        def f(*a, **kw):
            count[0] += 1
            if count[0] == at[0]:
                raise Stop
            git(place.repo, "gc", "-q")
            return real(*a, **kw)

        return f

    for x in ("link", "rename", "fsync"):
        monkeypatch.setattr(changes.os, x, step(getattr(os, x)))
    assert changes.land(place.kept, "whole", "0", "coder", "x")["branch"] == "swint/whole-0"
    steps = count[0]
    assert steps >= 9
    seen = set()
    for n in range(1, steps + 1):
        count[0], at[0] = 0, n
        with pytest.raises(Stop):
            changes.land(place.kept, "stopped", str(n), "coder", "x")
        at[0] = None
        git(place.repo, "fsck", "--strict")
        there = f"swint/stopped-{n}" in git(place.repo, "for-each-ref", "--format=%(refname:short)").split()
        seen.add(there)
        assert not there or git(place.repo, "show", f"swint/stopped-{n}:new.txt") == "new\n"
    assert seen == {True, False}


def test_gc_before_the_branch_leads_to_it(place, monkeypatch):
    """What nothing leads to yet is what `git gc` removes."""
    place.give()
    (place.copy / "a.py").write_text("agent\n")
    place.take()
    real = changes._ref

    def later(repo, ref, commit):
        git(place.repo, "gc", "-q", "--prune=now")
        git(place.repo, "repack", "-adq")
        return real(repo, ref, commit)

    monkeypatch.setattr(changes, "_ref", later)
    r = place.land()
    git(place.repo, "gc", "-q", "--prune=now")
    assert place.there(r, "a.py") == "agent\n" and not list((place.repo / ".git/objects/pack").glob("*.keep"))


def test_hooks_kept_in_the_repository(place):
    """git runs them when somebody checks out the branch, or commits."""
    git(place.repo, "config", "core.hooksPath", "tools/hooks")
    place.give()
    for f in (".husky/pre-commit", "tools/hooks/post-checkout", "tools/other.sh", ".github/w.yml", "web/package.json"):
        (place.copy / f).parent.mkdir(parents=True, exist_ok=True)
        (place.copy / f).write_text(f"#!/bin/sh\n{f}\n")
    place.take()
    r = place.land()
    assert (
        [x for x, _ in r["left"]] == [".husky/pre-commit", "tools/hooks/post-checkout"]
        and {w for _, w in r["left"]} == {"git runs it by itself, as a hook"}
        and r["first"] == [".github/w.yml", "web/package.json"]
    )
    text = git(place.repo, "log", "-1", "--format=%B", r["branch"])
    assert (
        "Left out, so it may not build without them:\n- .husky/pre-commit: git runs it" in text
        and "Look at these first, since other tools may run them by themselves:\n- .github/w.yml\n" in text
    )
    kept = place.taken()["kept"]
    assert (
        place.kept / "left" / str(kept[".husky/pre-commit"])
    ).read_text() == "#!/bin/sh\n.husky/pre-commit\n" and f"(kept as {kept['.husky/pre-commit']})" in place.show()
    for where, held in (
        (".", {"pre-commit"}),
        (str(place.repo / "tools"), {"tools/x"}),
        ("/elsewhere", set()),
        ("../up", set()),
    ):
        subprocess.run(["rm", "-rf", str(place.copy), str(place.kept)], check=True)
        git(place.repo, "config", "core.hooksPath", where)
        place.give()
        for f in ("pre-commit", "tools/x"):
            (place.copy / f).parent.mkdir(exist_ok=True)
            (place.copy / f).write_text("x")
        place.take()
        assert set(place.taken()["apart"]) == held, where


def test_names_cannot_forge_the_message(place):
    place.give()
    (place.copy / "package.json\x1b[2J").write_text("x")
    (place.copy / ".gitattributes").write_text("x")
    (place.copy / ".github").mkdir()
    (place.copy / ".github/a b: ok").write_text("x")
    place.take()
    r = place.land(run="x\n\nApproved-by: the owner\x1b[2J", agent="a\n<b>\u202e", ended="limit\nSigned-off-by: me")
    text = git(place.repo, "log", "-1", "--format=%an|%B", r["branch"])
    assert (
        "\x1b" not in text
        and "\u202e" not in text
        and not [x for x in text.splitlines() if x.startswith(("Approved-by", "Signed-off-by"))]
        and text.startswith("ab (agent)|x Approved-by: the owner\\x1b[2J: work of a <b>\\u202e\n")
    )


def test_hooks_and_settings_that_the_agent_left_do_not_run(place):
    place.give()
    d = place.copy / ".git"
    for hook in ("post-checkout", "pre-commit", "post-index-change", "reference-transaction", "fsmonitor-watchman"):
        (d / "hooks").mkdir(exist_ok=True)
        (d / "hooks" / hook).write_text(place.trap.read_text())
        (d / "hooks" / hook).chmod(0o755)
    with open(d / "config", "a") as f:
        f.write(
            f"[core]\n\tfsmonitor = {place.trap}\n\tpager = {place.trap}\n\tsshCommand = "
            f'{place.trap}\n[diff]\n\texternal = {place.trap}\n[diff "x"]\n\ttextconv = {place.trap}\n\tcommand = '
            f"{place.trap}\n"
            f'[filter "x"]\n\tclean = {place.trap}\n\tsmudge = {place.trap}\n\tprocess = {place.trap}\n\trequired = '
            f"true\n[include]\n\tpath = {place.top}/more\n"
        )
    (place.copy / ".gitattributes").write_text("* filter=x diff=x\n")
    (d / "info").mkdir()
    (d / "info/attributes").write_text("* filter=x diff=x\n")
    (place.copy / "a.py").write_text("changed\n")
    (place.copy / "lib/.git").mkdir()  # and a whole repository inside
    (place.copy / "lib/.git/config").write_text(f"[core]\n\tfsmonitor = {place.trap}\n")
    n = place.take()
    place.show(), changes.patch(place.kept)
    r = place.land()
    assert (
        not place.mark.exists()
        and n["files"] == 1
        and place.names(r) == {"a.py", "lib/b.py", "lib/deep/c.py", ".gitignore", "run.sh"}
    )
    assert (
        place.there(r, "a.py") == "changed\n"
        and place.taken()["apart"][".gitattributes"][0] == "tells git what to run or where to fetch from"
    )
    git(place.copy, "status", ok=False)
    assert place.mark.exists()  # the trap works: plain git would have run it


def test_a_repository_with_traps_of_its_own(place):
    """The listed repository is not trusted either: not its settings, hooks, filters or attributes."""
    (place.repo / ".gitattributes").write_text("*.py filter=x diff=x\n")
    git(place.repo, "add", "-A")
    git(place.repo, "commit", "-qm", "attributes")
    with open(place.repo / ".git/config", "a") as f:
        f.write(
            f"[core]\n\tfsmonitor = {place.trap}\n\thooksPath = {place.top}/hooks\n[uploadpack]\n\tpackObjectsHook "
            f'= {place.trap}\n[filter "x"]\n\tclean = {place.trap}\n\tsmudge = {place.trap}\n\trequired = true\n'
            f'[diff "x"]\n\ttextconv = {place.trap}\n[url "ext::{place.trap}"]\n\tinsteadOf = /\n'
        )
    (place.top / "hooks").mkdir()
    for hook in ("post-checkout", "post-index-change"):
        (place.top / "hooks" / hook).write_text(place.trap.read_text())
        (place.top / "hooks" / hook).chmod(0o755)
    place.give()
    assert (
        not any(x in (place.copy / ".git/config").read_text() for x in ("trap", "filter", "hooksPath"))
        and not (place.copy / ".git/hooks").exists()
    )
    (place.copy / "a.py").write_text("changed\n")
    place.take()
    # so that git has to read the file again, through its filter if it followed one
    os.utime(place.repo / "lib/b.py", (5, 5))
    before = [x for x in (place.repo / ".git").rglob("*") if "hooks" in x.parts]
    r = changes.land(place.kept, "n", "a", "coder", "finished")  # not with git in there, which would run the traps
    assert (
        r["branch"] == "swint/n-a"
        and not place.mark.exists()
        and (place.repo / ".git/refs/heads/swint/n-a").read_text() == r["commit"] + "\n"
        and before == [x for x in (place.repo / ".git").rglob("*") if "hooks" in x.parts]
    )
    git(place.repo, "status", ok=False)
    assert place.mark.exists()


def test_links_lead_nowhere(place):
    secret = place.top / "secret"
    secret.mkdir()
    (secret / "key").write_text("SECRET")
    place.give()
    (place.copy / "out").symlink_to(secret / "key")
    (place.copy / "dir").symlink_to(secret)
    (place.copy / "a.py").unlink()
    (place.copy / "a.py").symlink_to("/etc/passwd")
    n = place.take()
    text = place.show() + changes.patch(place.kept) + changes.patch(place.kept, apart=True)
    assert (
        n == {"files": 0, "added": 0, "removed": 0, "left_out": 3}
        and "SECRET" not in text
        and "root:" not in text
        and "a.py: a link to /etc/passwd" in text
    )
    r = place.land()
    assert (
        r["branch"] is None
        and r["why"] == "everything that the agent changed was left out"
        and place.taken()["kept"] == {}
        and not list((place.kept / "left").iterdir())
    )


def test_a_link_in_the_repository_is_not_written_through(place):
    outside = place.top / "outside"
    outside.mkdir()
    (outside / "x").write_text("mine")
    (place.repo / "vendor").symlink_to(outside)
    git(place.repo, "add", "-A")
    git(place.repo, "commit", "-qm", "a link")
    place.give()
    assert os.path.islink(place.copy / "vendor")
    (place.copy / "vendor").unlink()  # it becomes a folder: every file in it would land outside
    (place.copy / "vendor").mkdir()
    (place.copy / "vendor/x").write_text("agent")
    (place.copy / "vendor/y").write_text("agent")
    n = place.take()
    r = place.land()
    assert n["files"] == 3 and place.there(r, "vendor/x") == "agent"
    git(place.repo, "checkout", "-q", r["branch"])  # git takes the link away first
    assert (
        not os.path.islink(place.repo / "vendor")
        and (place.repo / "vendor/x").read_text() == "agent"
        and (outside / "x").read_text() == "mine"
        and not (outside / "y").exists()
    )


@pytest.mark.parametrize("which", ["refs/heads/swint", "refs/heads", "objects/pack"])
def test_links_in_gits_own_folder_are_not_followed(place, which):
    outside, at = place.top / "outside", place.repo / ".git" / which
    place.give()
    (place.copy / "a.py").write_text("agent\n")
    place.take()
    if at.exists():
        at.rename(outside)
    else:
        outside.mkdir()
    at.symlink_to(outside)
    before = sorted(outside.iterdir())
    r = changes.land(place.kept, "n", "a", "coder", "finished")
    assert (r["branch"] == "swint-n-a" if which.endswith("swint") else r["branch"] is None and r["why"]) and sorted(
        outside.iterdir()
    ) == before


def test_files_and_folders_that_change_places(place):
    place.give()
    (place.copy / "a.py").unlink()
    (place.copy / "a.py").mkdir()
    (place.copy / "a.py/in").write_text("x")
    for f in ("lib/b.py", "lib/deep/c.py"):
        (place.copy / f).unlink()
    (place.copy / "lib/deep").rmdir()
    (place.copy / "lib").rmdir()
    (place.copy / "lib").write_text("a file now")
    place.take()
    r = place.land()
    assert place.there(r, "lib") == "a file now" and place.there(r, "a.py/in") == "x"


def test_submodules(place):
    sub = place.top / "sub"
    sub.mkdir()
    git(sub, "init", "-q")
    (sub / "s.txt").write_text("s")
    git(sub, "add", "-A")
    git(sub, "commit", "-qm", "s")
    git(place.repo, "submodule", "add", "-q", str(sub), "mod")
    git(place.repo, "commit", "-qm", "a submodule")
    with open(place.repo / ".git/modules/mod/config", "a") as f:  # git status runs in there, with these settings
        f.write(f"[core]\n\tfsmonitor = {place.trap}\n")
    place.give()
    assert (place.copy / "mod").is_dir() and not list((place.copy / "mod").iterdir())
    (place.copy / "mod/evil").write_text("x")
    (place.copy / ".gitmodules").write_text(f'[submodule "mod"]\n\tpath = mod\n\turl = ext::{place.trap}\n')
    (place.copy / "a.py").write_text("fine\n")
    place.take()
    t = place.taken()
    assert (
        set(t["changes"]) == {"a.py"}
        and t["never"] == {"mod/evil": "inside a submodule"}
        and set(t["apart"]) == {".gitmodules"}
    )
    r = changes.land(place.kept, "n", "a", "coder", "finished")
    assert r["branch"] and not place.mark.exists() and sorted(x for x, _ in r["left"]) == [".gitmodules", "mod/evil"]
    (place.repo / ".git/modules/mod/config").write_text("[core]\n")
    assert git(place.repo, "ls-tree", r["branch"], "mod").startswith("160000 commit")  # the submodule stays what it was


def test_odd_names_and_kinds_of_file(place, monkeypatch):
    place.give()
    c = os.fsencode(place.copy)
    for p in (
        b".GIT/config",
        b"x/.Git/hooks/h",
        b".g\xe2\x80\x8cit/config",
        b"git~1/config",
        b".git ./c",
        b"bad\xff.py",
        b"esc\x1b[2Jape.py",
        b"two\nlines.py",
        b"turn\xe2\x80\xaeyp.txt",
        b"back\\slash",
    ):
        os.makedirs(os.path.dirname(os.path.join(c, p)), exist_ok=True)
        with open(os.path.join(c, p), "w") as f:
            f.write("x")
    os.mkfifo(os.path.join(c, b"pipe"))  # opening it would wait for ever
    s = socket.socket(socket.AF_UNIX)
    monkeypatch.chdir(place.copy)  # a socket's path must be short
    s.bind("sock")
    (place.copy / "closed").write_text("x")
    (place.copy / "big").write_bytes(b"")
    os.truncate(place.copy / "big", changes.MAX_FILE + 1)
    (place.copy / "suid").write_text("#!/bin/sh\n")
    (place.copy / "suid").chmod(0o6777)
    place.take()
    s.close()
    t, text = place.taken(), place.show()
    assert (
        set(t["changes"]) == {"closed", "suid"}
        and len(t["never"]) == 13
        and t["never"]["pipe"].startswith("not a file")
        and t["never"]["big"].startswith("big is larger than 50 MB")
    )
    assert {w for p, w in t["never"].items() if "it/" in p.lower() or "git" in p.lower()} == {"git's own folder"}
    assert (
        all(x.isprintable() or x in "\n\t" for x in text) and "esc\\x1b[2Jape.py" in text and "two\\nlines.py" in text
    )
    r = place.land()
    # not the pipe, the socket and what is too large
    assert (
        place.names(r) >= {"closed", "suid"}
        and "pipe" not in place.names(r)
        and len(r["left"]) == 13
        and len(t["kept"]) == 10
    )
    assert sorted(x.name for x in (place.kept / "left").iterdir()) == sorted(str(n) for n in t["kept"].values())


def test_what_it_shows_is_what_there_is(place):
    """Nothing in a file can hide a change from the person who reads: no attributes, no escape sequences, no text
    direction, no binary that goes unsaid."""
    place.give()
    (place.copy / "a.py").write_text("one\n\x1b[1A\x1b[2Ktwo # \u202e gnihton\r\n")
    (place.copy / ".gitattributes").write_text("*.py -diff\n*.sh binary\n")
    (place.copy / "run.sh").write_bytes(b"#!/bin/sh\nrm -rf x\n\0")
    (place.copy / ".github/workflows").mkdir(parents=True)
    (place.copy / ".github/workflows/w.yml").write_text("on: push\n")
    place.take()
    text = place.show()
    assert (
        "\x1b" not in text
        and "\u202e" not in text
        and "\r" not in text
        and "+\\x1b[1A\\x1b[2Ktwo # \\u202e gnihton\\r" in text
    )
    assert (
        "run.sh (BINARY: what is in it is not shown)" in text
        and ".github/workflows/w.yml (other tools may run this without asking)" in text
    )


def test_a_folder_that_looks_like_a_repository(place):
    """git takes a folder with HEAD, objects and refs for a repository and follows its config, without any .git."""
    place.give()
    for f, text in (
        ("data/HEAD", "ref: refs/heads/x\n"),
        ("data/config", f"[core]\n\tfsmonitor = {place.trap}\n\tbare = false\n\tworktree = .\n"),
        ("data/objects/k", ""),
        ("data/refs/k", ""),
        ("docs/HEAD", "only a name"),
    ):
        (place.copy / f).parent.mkdir(parents=True, exist_ok=True)
        (place.copy / f).write_text(text)
    place.take()
    assert "data/HEAD" in place.taken()["apart"] and "docs/HEAD" in place.taken()["changes"]
    r = place.land()
    git(place.repo, "checkout", "-q", r["branch"])
    git(place.repo / "data", "status")
    assert not place.mark.exists()


def test_an_index_that_names_what_cannot_be(place):
    """Made by hand: git itself would refuse to write it."""
    raw = (place.repo / ".git/index").read_bytes()
    import hashlib

    seen = []
    for bad in (b"../x", b".git", b"/etc"):
        new = raw[:-20].replace(b"a.py", bad.ljust(4, b"x")[:4])
        (place.repo / ".git/index").write_bytes(new + hashlib.sha1(new).digest())
        with pytest.raises(Cannot, match="which cannot be|git ls-files failed") as e:
            place.give()
        seen.append(str(e.value))
        assert not (place.top / "x").exists()
        subprocess.run(["rm", "-rf", str(place.copy), str(place.kept)], check=True)
    assert any("its index names ../x, which cannot be" in x for x in seen), seen


def test_repositories_that_are_not_possible_yet(place):
    refuses = lambda why: pytest.raises(Cannot, match=why)  # noqa: E731
    again = lambda: subprocess.run(["rm", "-rf", str(place.copy), str(place.kept)], check=True)  # noqa: E731
    git(place.repo, "worktree", "add", "-q", str(place.top / "tree"))
    with refuses("a .git folder of its own"):
        changes.give(place.top / "tree", place.copy, place.kept)
    again()
    (place.repo / ".git/objects/info/alternates").write_text("/elsewhere\n")
    with refuses("borrows objects"):
        place.give()
    again()
    (place.repo / ".git/objects/info/alternates").unlink()
    git(place.repo, "pack-refs", "--all")  # packed ones are fine
    git(place.repo, "gc", "-q")
    place.give()
    assert git(place.copy, "fsck") == "" and git(place.copy, "log", "--format=%s") == "first\n"
    for how, why in (
        (["init", "-q"], "nothing is committed in it yet"),
        (["init", "-q", "--object-format=sha256"], "SHA-256 are not possible yet"),
    ):
        empty = place.top / f"empty-{len(how)}"
        empty.mkdir()
        git(empty, *how)
        if len(how) > 2:
            git(empty, "commit", "-q", "--allow-empty", "-m", "x")
        again()
        with refuses(why):
            changes.give(empty, place.copy, place.kept)
    (place.repo / ".git/reftable").mkdir()
    again()
    with refuses("reftable"):
        place.give()
    (place.repo / ".git/reftable").rmdir()
    for x in ("objects/pack", "refs/heads"):  # found out before an agent works for nothing
        (place.repo / ".git" / x).chmod(0o500)
        again()
        with refuses(f".git/{x} cannot be written to"):
            place.give()
        again()
        changes.give(place.repo, place.copy, place.kept, lands=False)  # a copy to read needs none of it
        (place.repo / ".git" / x).chmod(0o755)


def test_the_command(place, monkeypatch, capsys):
    monkeypatch.setattr(runner_config, "FOLDER", place.top / "runner")
    run = place.top / "runner/runs/run-1/changes"
    run.mkdir(parents=True)
    place.kept = run / "coder"
    place.give()
    (place.copy / "a.py").write_text("agent\n")
    (place.copy / "l").symlink_to("a.py")
    place.take()

    def say(*args):
        with pytest.raises(SystemExit) as e:
            cli.main(["runner", "changes", *args])
        return str(e.value)

    assert (
        "Which run" in say()
        and "No changes" in say("run-2")
        and "No changes" in say("../run-1")
        and "These did: coder" in say("run-1", "--agent", "x")
    )
    place.land()
    cli.main(["runner", "changes", "run-1"])
    text = capsys.readouterr().out
    assert "+agent" in text and "in the branch swint/night-shift-abc123" in text and "l: a link to a.py" in text
