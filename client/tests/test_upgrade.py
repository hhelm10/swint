"""`swint upgrade`: the way this swint was installed decides how, and it asks first."""

import argparse
import json
import subprocess
import sys

import pytest

from swint import cli, upgrade, watch, watches


class Dist:
    requires = ["cryptography>=48"]

    def __init__(self, d):
        self.d = d

    def read_text(self, name):
        return json.dumps(self.d) if self.d is not None else None


def installed(monkeypatch, d):
    monkeypatch.setattr(upgrade.metadata, "distribution", lambda name: Dist(d))
    monkeypatch.setattr(upgrade, "uv_tool", lambda: False)


def test_from_a_checkout_it_pulls_first(monkeypatch, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "client").mkdir()
    installed(monkeypatch, {"url": f"file://{tmp_path}/client", "dir_info": {}})
    where, todo = upgrade.steps()
    assert "after a pull" in where and todo == [
        ["git", "-C", str(tmp_path), "pull", "--ff-only"],
        [sys.executable, "-m", "pip", "install", "-q", "--upgrade", str(tmp_path / "client")],
    ]


def test_from_a_folder_that_is_no_checkout(monkeypatch, tmp_path):
    installed(monkeypatch, {"url": f"file://{tmp_path}", "dir_info": {}})
    where, todo = upgrade.steps()
    assert "not a git checkout" in where and todo == [
        [sys.executable, "-m", "pip", "install", "-q", "--upgrade", str(tmp_path)]
    ]


def test_from_git_and_from_the_index(monkeypatch):
    installed(
        monkeypatch,
        {"url": "https://github.com/hhelm10/swint.git", "vcs_info": {"vcs": "git"}, "subdirectory": "client"},
    )
    assert upgrade.steps()[1] == [
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "-q",
            "--force-reinstall",
            "--no-deps",
            "swint @ git+https://github.com/hhelm10/swint.git#subdirectory=client",
        ]
    ]
    installed(monkeypatch, None)
    assert upgrade.steps()[1] == [[sys.executable, "-m", "pip", "install", "-q", "--upgrade", "swint"]]
    monkeypatch.setattr(upgrade, "uv_tool", lambda: True)
    assert upgrade.steps()[1] == [["uv", "tool", "upgrade", "swint"]]


def test_it_asks_runs_and_starts_the_watches_again(monkeypatch, capsys):
    installed(monkeypatch, None)
    ran, stopped, begun = [], [], []
    monkeypatch.setattr(upgrade.subprocess, "run", lambda c, **k: ran.append(c) or subprocess.CompletedProcess(c, 0))
    monkeypatch.setattr(upgrade, "version", lambda: "0.1.0")
    d = {
        "run": "cx-1",
        "kind": "codex",
        "session": "s",
        "name": "rev",
        "swarm_shown": "swint-dev",
        "allow": [],
        "at": 1,
    }
    monkeypatch.setattr(watches, "every", lambda: [(d, 5), ({**d, "run": "cx-2", "name": "old"}, None)])
    monkeypatch.setattr(watches, "stop", stopped.append)
    monkeypatch.setattr(watches, "start", lambda x: begun.append(x) or (6, None))
    monkeypatch.setattr(watches, "pid_of", lambda run: 6)
    with pytest.raises(SystemExit, match="Add -f"):  # nobody is there to answer
        cli.main(["upgrade"])
    assert ran == []
    cli.main(["-f", "upgrade"])
    out = capsys.readouterr().out
    assert ran == [[sys.executable, "-m", "pip", "install", "-q", "--upgrade", "swint"]] and "This runs:" in out
    assert "✓ swint is now 0.1.0" in out and "✓ rev is in swint-dev" in out
    assert stopped == ["cx-1"] and [x["run"] for x in begun] == ["cx-1"] and "at" not in begun[0]  # only the live one


def test_a_step_that_fails_changes_nothing_more(monkeypatch):
    installed(monkeypatch, None)
    monkeypatch.setattr(upgrade.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, 1))
    monkeypatch.setattr(watch, "started", lambda *a: pytest.fail("no watch is touched"))
    with pytest.raises(SystemExit, match="failed, so swint stays as it was"):
        upgrade.main(argparse.Namespace(force=True), cli.yes)


def test_a_watch_recorded_with_an_id_is_shown_by_its_name_again(monkeypatch, capsys):
    begun = []
    d = {"run": "cc-1", "kind": "claude", "session": "s", "name": "Orchestrator", "allow": [], "at": 1}
    d |= {"swarm": "orchestrator-fleet", "swarm_name": None, "swarm_shown": "orchestrator-fleet"}
    monkeypatch.setattr(watches, "every", lambda: [(d, 5)])
    monkeypatch.setattr(watches, "stop", lambda run: None)
    monkeypatch.setattr(watches, "start", lambda x: begun.append(x) or (6, None))
    monkeypatch.setattr(watches, "pid_of", lambda run: 6)
    monkeypatch.setattr(upgrade, "shown_names", lambda: {"orchestrator-fleet": "swint-dev"})
    upgrade.restart(lambda q, force: True, True)
    assert begun[0]["swarm_shown"] == "swint-dev" and begun[0]["swarm_name"] is None  # the batches stay the same
    assert "✓ Orchestrator is in swint-dev" in capsys.readouterr().out


def test_a_pull_that_worked_and_an_install_that_failed(monkeypatch, tmp_path):
    installed(monkeypatch, {"url": f"file://{tmp_path}/client", "dir_info": {}})
    monkeypatch.setattr(upgrade, "checkout", lambda path: tmp_path)
    ran = []
    monkeypatch.setattr(
        upgrade.subprocess, "run", lambda c, **k: ran.append(c) or subprocess.CompletedProcess(c, int(c[0] != "git"))
    )
    monkeypatch.setattr(watches, "every", lambda: pytest.fail("no watch is touched"))
    with pytest.raises(SystemExit) as e:
        upgrade.main(argparse.Namespace(force=True), cli.yes)
    said = str(e.value.code)
    assert len(ran) == 2 and f"Already done: `git -C {tmp_path} pull --ff-only`" in said
    assert (
        "pip install" in said.split("Already done")[0]
        and "stays as it was" not in said
        and "running watches keep the current version" in said
    )


@pytest.mark.parametrize(
    "url, windows, path",
    [
        ("file:///home/ada/swint/client", False, "/home/ada/swint/client"),
        ("file:///home/ada/my%20code/client", False, "/home/ada/my code/client"),
        ("file:///C:/Users/Ada/swint/client", True, "C:\\Users\\Ada\\swint\\client"),
        ("file:///c:/Users/Ada%20Lovelace/swint", True, "c:\\Users\\Ada Lovelace\\swint"),
        ("file://localhost/C:/swint", True, "C:\\swint"),
        ("file://server/share/swint/client", True, "\\\\server\\share\\swint\\client"),
    ],
)
def test_a_folder_as_each_system_names_it(monkeypatch, url, windows, path):
    real = upgrade.local
    assert real(url, windows) == path
    installed(monkeypatch, {"url": url, "dir_info": {}})
    monkeypatch.setattr(upgrade, "local", lambda u: real(u, windows))  # as on that system
    monkeypatch.setattr(upgrade, "checkout", lambda p: None)
    assert upgrade.steps()[1] == [[sys.executable, "-m", "pip", "install", "-q", "--upgrade", path]]


A, B = "a" * 40, "b" * 40
GIT = {"url": "ssh://git@github.com/hhelm10/swint.git", "subdirectory": "client"}


def test_a_git_install_follows_the_branch_it_came_from(monkeypatch):
    installed(monkeypatch, {**GIT, "vcs_info": {"vcs": "git", "commit_id": A, "requested_revision": "main"}})
    assert upgrade.source() == ("git", GIT["url"], "client", "main") and upgrade.installed_commit() == A
    assert upgrade.steps()[1][0][-1] == "swint @ git+ssh://git@github.com/hhelm10/swint.git@main#subdirectory=client"


def ls_remote(monkeypatch, out, code=0):
    asked = []

    def run(c, **k):
        asked.append(c)
        return subprocess.CompletedProcess(c, code, out, "fatal: could not read from remote repository")

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    return asked


def git(*args, cwd):
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t"}
    env |= {"GIT_COMMITTER_EMAIL": "t@example.com", "HOME": str(cwd), "PATH": "/usr/bin:/bin"}
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=env, check=True)
    return r.stdout.strip()


def test_the_newest_commit_of_a_branch_a_tag_or_the_default_branch(tmp_path):
    """Against a real repository: an annotated tag names a tag object, and the commit it points to is the one; a tag
    and a branch of the same name go as git takes them, the tag first."""
    repo = tmp_path / "r"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    git("commit", "-q", "--allow-empty", "-m", "one", cwd=repo)
    one = git("rev-parse", "HEAD", cwd=repo)
    git("tag", "-a", "v1", "-m", "release", cwd=repo)
    git("tag", "light", cwd=repo)
    git("commit", "-q", "--allow-empty", "-m", "two", cwd=repo)
    two = git("rev-parse", "HEAD", cwd=repo)
    git("branch", "both", one, cwd=repo)
    git("tag", "-a", "both", two, "-m", "same name", cwd=repo)
    url = f"git+file://localhost{repo}"
    assert git("rev-parse", "v1", cwd=repo) != one  # the tag object, which is no commit
    assert upgrade.newest(url, "v1") == one and upgrade.newest(url, "refs/tags/v1") == one
    assert upgrade.newest(url, "light") == one
    assert upgrade.newest(url, "main") == two and upgrade.newest(url, "refs/heads/main") == two
    assert upgrade.newest(url, "") == two
    with pytest.raises(upgrade.Ambiguous, match="both a branch and a tag"):
        upgrade.newest(url, "both")  # git checkout and pip take the branch, git rev-parse the tag: the person picks
    assert upgrade.newest(url, "refs/heads/both") == one and upgrade.newest(url, "refs/tags/both") == two
    assert upgrade.newest(url, "e" * 40) == "e" * 40  # pinned: nothing to ask
    with pytest.raises(OSError, match="no branch or tag gone"):
        upgrade.newest(url, "gone")


def test_when_ls_remote_fails(monkeypatch):
    asked = ls_remote(monkeypatch, "", code=128)
    with pytest.raises(OSError, match="could not read"):
        upgrade.newest("git+ssh://h/r.git", "main")
    assert asked[-1][-3:] == ["refs/tags/main^{}", "refs/tags/main", "refs/heads/main"]


def test_the_same_commit_is_already_up_to_date(monkeypatch, capsys):
    installed(monkeypatch, {**GIT, "vcs_info": {"vcs": "git", "commit_id": A, "requested_revision": "main"}})
    monkeypatch.setattr(upgrade, "newest", lambda url, rev: A)
    monkeypatch.setattr(upgrade, "broken", lambda: [])
    monkeypatch.setattr(upgrade.subprocess, "run", lambda c, **k: pytest.fail(f"nothing runs: {c}"))
    upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert capsys.readouterr().out.strip() == "Already up to date (commit aaaaaaa)."


@pytest.mark.parametrize("changed", [False, True])
def test_a_new_commit_at_the_same_version_is_installed_and_changed_dependencies_after_it(monkeypatch, capsys, changed):
    noted = {**GIT, "vcs_info": {"vcs": "git", "commit_id": A, "requested_revision": "main"}}
    installed(monkeypatch, noted)
    monkeypatch.setattr(upgrade, "newest", lambda url, rev: B)
    monkeypatch.setattr(upgrade, "version", lambda: "0.1.0")
    monkeypatch.setattr(upgrade, "restart", lambda yes, force: None)
    monkeypatch.setattr(upgrade.metadata, "requires", lambda name: ["cryptography>=48"])
    ran = []

    def run(c, **k):
        ran.append(c)
        if "--force-reinstall" in c:
            noted["vcs_info"]["commit_id"] = B
        if c[1] == "-c":  # what the new install depends on
            new = ["cryptography>=52"] if changed else ["cryptography>=48"]
            return subprocess.CompletedProcess(c, 0, json.dumps(new), "")
        return subprocess.CompletedProcess(c, 0, "", "")

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    upgrade.main(argparse.Namespace(force=True), cli.yes)
    out = capsys.readouterr().out
    installs = [c for c in ran if c[1:4] == ["-m", "pip", "install"]]
    assert installs[0][3:7] == ["install", "-q", "--force-reinstall", "--no-deps"]
    assert installs[1:] == ([[sys.executable, "-m", "pip", "install", "-q", "cryptography>=52"]] if changed else [])
    assert "Commit aaaaaaa is installed; bbbbbbb is the newest." in out
    assert "✓ swint is now 0.1.0 (commit bbbbbbb, as the repository has it)" in out


def test_when_git_cannot_say_it_installs_again(monkeypatch, capsys):
    installed(monkeypatch, {**GIT, "vcs_info": {"vcs": "git", "commit_id": A}})

    def gone(url, rev):
        raise OSError("offline")

    monkeypatch.setattr(upgrade, "newest", gone)
    monkeypatch.setattr(upgrade.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, 1, "", ""))
    with pytest.raises(SystemExit, match="failed"):
        upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert "Couldn't ask" in capsys.readouterr().out


def upgrading(
    monkeypatch,
    newest=B,
    lands=B,
    deps_fail=False,
    new_reqs=("cryptography>=52",),
    missing=(),
    old_reqs=("cryptography>=48",),
    fixed=True,
):
    """A git install at A, upgraded: `lands` is the commit the installer leaves, `old_reqs` and `new_reqs` what the
    installed and the new one depend on (None: it can't be read), `missing` what pip check says of swint until a
    dependency install worked (and after it too, unless `fixed`)."""
    broken = list(missing)
    noted = {**GIT, "vcs_info": {"vcs": "git", "commit_id": A, "requested_revision": "main"}}
    installed(monkeypatch, noted)
    monkeypatch.setattr(upgrade, "newest", lambda url, rev: newest)
    monkeypatch.setattr(upgrade, "version", lambda: "0.1.0")
    monkeypatch.setattr(upgrade.metadata, "requires", lambda name: list(old_reqs))
    restarted, ran = [], []
    monkeypatch.setattr(upgrade, "restart", lambda yes, force: restarted.append(1))

    def run(c, **k):
        ran.append(c)
        if c[1:4] == ["-m", "pip", "check"]:
            return subprocess.CompletedProcess(c, 1 if broken else 0, "".join(f"{m}\n" for m in broken), "")
        if "--force-reinstall" in c:
            noted["vcs_info"]["commit_id"] = lands
        if c[1] == "-c":
            if new_reqs is None:
                return subprocess.CompletedProcess(c, 1, "", "boom")
            return subprocess.CompletedProcess(c, 0, json.dumps(list(new_reqs)), "")
        if c[1:4] == ["-m", "pip", "install"] and "--no-deps" not in c:
            if not deps_fail and fixed:
                broken.clear()
            return subprocess.CompletedProcess(c, 1 if deps_fail else 0, "", "")
        return subprocess.CompletedProcess(c, 0, "", "")

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    return ran, restarted


def test_changed_dependencies_are_installed(monkeypatch, capsys):
    ran, restarted = upgrading(monkeypatch)
    upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert [sys.executable, "-m", "pip", "install", "-q", "cryptography>=52"] in ran and restarted == [1]
    assert "Its dependencies changed" in capsys.readouterr().out


def test_unreadable_dependencies_are_installed_through_pip(monkeypatch, capsys):
    ran, restarted = upgrading(monkeypatch, new_reqs=None)
    upgrade.main(argparse.Namespace(force=True), cli.yes)
    spec = "swint @ git+ssh://git@github.com/hhelm10/swint.git@main#subdirectory=client"
    assert [sys.executable, "-m", "pip", "install", "-q", spec] in ran and restarted == [1]


def test_a_failed_dependency_install_ends_it_and_the_next_upgrade_repairs(monkeypatch, capsys):
    ran, restarted = upgrading(monkeypatch, deps_fail=True, missing=["swint 0.1.0 requires cryptography>=52"])
    with pytest.raises(SystemExit, match="Installing its dependencies failed") as e:
        upgrade.main(argparse.Namespace(force=True), cli.yes)
    out = capsys.readouterr().out
    assert e.value.code != 0 and "✓" not in out and restarted == []
    # again, as it really is now: the new commit is installed, with its requirements (>=52) noted, and they are
    # missing. Its metadata doesn't change with the reinstall, and still the dependencies are installed
    ran, restarted = upgrading(
        monkeypatch,
        newest=A,
        lands=A,
        old_reqs=["cryptography>=52"],
        missing=["swint 0.1.0 requires cryptography>=52, which is not installed."],
    )
    upgrade.main(argparse.Namespace(force=True), cli.yes)
    out = capsys.readouterr().out
    assert "Already up to date" not in out and "Repair required" in out and "Repaired" in out
    assert [sys.executable, "-m", "pip", "install", "-q", "cryptography>=52"] in ran and restarted == [1]
    assert out.index("Repaired") < out.index("✓")


def test_a_repair_that_leaves_it_broken_is_an_error(monkeypatch, capsys):
    ran, restarted = upgrading(
        monkeypatch,
        newest=A,
        lands=A,
        old_reqs=["cryptography>=52"],
        missing=["swint 0.1.0 requires cryptography>=52, which is not installed."],
        fixed=False,
    )
    with pytest.raises(SystemExit, match="still not right") as e:
        upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert e.value.code != 0 and "✓" not in capsys.readouterr().out and restarted == []
    assert [sys.executable, "-m", "pip", "install", "-q", "cryptography>=52"] in ran


def test_no_dependencies_means_no_bare_pip_install(monkeypatch, capsys):
    ran, restarted = upgrading(monkeypatch, new_reqs=[])  # it depends on nothing any more
    upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert [sys.executable, "-m", "pip", "install", "-q"] not in ran and restarted == [1]


def test_an_installer_that_keeps_the_old_commit_is_an_error(monkeypatch, capsys):
    ran, restarted = upgrading(monkeypatch, lands=A, new_reqs=["cryptography>=48"])
    with pytest.raises(SystemExit, match="Commit aaaaaaa is installed, not bbbbbbb") as e:
        upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert e.value.code != 0 and "✓" not in capsys.readouterr().out and restarted == []


def test_the_branch_stays_noted_for_the_next_upgrade(monkeypatch):
    upgrading(monkeypatch)
    upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert upgrade.source()[3] == "main" and upgrade.installed_commit() == B


def test_an_ambiguous_name_stops_before_anything_changes(monkeypatch, capsys):
    installed(monkeypatch, {**GIT, "vcs_info": {"vcs": "git", "commit_id": A, "requested_revision": "both"}})

    def two(url, rev):
        raise upgrade.Ambiguous("both is both a branch and a tag")

    monkeypatch.setattr(upgrade, "newest", two)
    monkeypatch.setattr(upgrade.subprocess, "run", lambda c, **k: pytest.fail(f"nothing runs: {c}"))
    with pytest.raises(SystemExit, match="Nothing was changed"):
        upgrade.main(argparse.Namespace(force=True), cli.yes)


@pytest.mark.parametrize(
    "answer, found",
    [
        (subprocess.CompletedProcess([], 0, "No broken requirements found.\n", ""), []),
        (subprocess.CompletedProcess([], 1, "foo 1.0 requires bar, which is not installed.\n", ""), []),  # not ours
        (subprocess.CompletedProcess([], 1, "swint 0.1 requires cryptography>=52, which is not installed.\n", ""), 1),
        (subprocess.CompletedProcess([], 2, "", "ERROR: something"), None),
        (subprocess.CompletedProcess([], 1, "", "ERROR: no answer on stdout"), None),
        (subprocess.TimeoutExpired(["pip"], 120), None),
        (OSError("no python"), None),
    ],
    ids=["clean", "unrelated", "ours", "exit 2", "stderr only", "timeout", "cannot run"],
)
def test_what_pip_check_says_of_swint(monkeypatch, answer, found):
    def run(c, **k):
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    got = upgrade.broken()
    assert (len(got) if found == 1 else got) == found


def test_an_unknown_first_check_is_no_up_to_date(monkeypatch, capsys):
    ran, restarted = upgrading(monkeypatch, newest=A, lands=A)
    monkeypatch.setattr(upgrade, "broken", lambda: None)
    with pytest.raises(SystemExit, match="couldn't verify") as e:
        upgrade.main(argparse.Namespace(force=True), cli.yes)
    out = capsys.readouterr().out
    assert e.value.code != 0 and "Already up to date" not in out and restarted == []
    assert not [c for c in ran if "--force-reinstall" in c]  # nothing was changed


def test_an_unknown_check_after_a_repair_is_no_success(monkeypatch, capsys):
    ran, restarted = upgrading(
        monkeypatch,
        newest=A,
        lands=A,
        old_reqs=["cryptography>=52"],
        missing=["swint 0.1.0 requires cryptography>=52, which is not installed."],
    )
    answers = iter([["swint 0.1.0 requires cryptography>=52, which is not installed."], None])
    monkeypatch.setattr(upgrade, "broken", lambda: next(answers))
    with pytest.raises(SystemExit, match="Couldn't verify") as e:
        upgrade.main(argparse.Namespace(force=True), cli.yes)
    out = capsys.readouterr().out
    assert e.value.code != 0 and "Repaired" not in out and "✓" not in out and restarted == []
    assert [sys.executable, "-m", "pip", "install", "-q", "cryptography>=52"] in ran


def test_an_unknown_check_after_an_upgrade_is_no_success(monkeypatch, capsys):
    ran, restarted = upgrading(monkeypatch)
    monkeypatch.setattr(upgrade, "broken", lambda: None)
    with pytest.raises(SystemExit, match="Couldn't verify"):
        upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert "✓" not in capsys.readouterr().out and restarted == []


def test_a_uv_tool_is_not_asked_through_pip(monkeypatch, capsys):
    installed(monkeypatch, {**GIT, "vcs_info": {"vcs": "git", "commit_id": A, "requested_revision": "main"}})
    monkeypatch.setattr(upgrade, "uv_tool", lambda: True)
    monkeypatch.setattr(upgrade, "newest", lambda url, rev: A)
    monkeypatch.setattr(upgrade, "broken", lambda: pytest.fail("pip check asked in a uv tool"))
    upgrade.main(argparse.Namespace(force=True), cli.yes)
    assert "Already up to date" in capsys.readouterr().out
