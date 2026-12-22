"""`swint upgrade`: installs the newest swint the way this one was installed, then starts the watches that run here
again, so that they run the new version too. It says what it runs before, and runs nothing without a yes."""

import json
import os
import re
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

REPO = "https://github.com/hhelm10/swint.git"


COMMIT = re.compile(r"[0-9a-f]{40}")


def _noted():
    """What pip noted of where this swint came from (PEP 610), read from disk: after a reinstall, the new one."""
    try:
        d = json.loads(metadata.distribution("swint").read_text("direct_url.json") or "{}")
    except (metadata.PackageNotFoundError, ValueError):
        d = {}
    return d if isinstance(d, dict) else {}


def installed_commit():
    """The commit that a git install came from, or None."""
    v = _noted().get("vcs_info")
    c = v.get("commit_id") if isinstance(v, dict) else None
    return c if isinstance(c, str) and COMMIT.fullmatch(c) else None


def source():
    """Where this swint came from, as pip noted it (PEP 610): ("dir", path), ("git", url, subdirectory, revision) or
    ("index",). The revision is the branch or tag it was installed from, or "" for the repository's default branch."""
    d = _noted()
    url = d.get("url") if isinstance(d.get("url"), str) else ""
    if "vcs_info" in d and isinstance(d["vcs_info"], dict) and d["vcs_info"].get("vcs") == "git":
        rev = d["vcs_info"].get("requested_revision")
        return ("git", url, d.get("subdirectory") or "", rev if isinstance(rev, str) else "")
    if url.startswith("file://") and isinstance(d.get("dir_info"), dict):
        return ("dir", Path(local(url)))
    return ("index",)


def local(url, windows=None):
    """The path of a file:// URL on this system. On Windows with its drive letter, or a share's host (UNC)."""
    parts = urlsplit(url)
    path = unquote(parts.path)
    if not (os.name == "nt" if windows is None else windows):
        return path
    host = parts.netloc if parts.netloc.lower() != "localhost" else ""
    if host:
        return str(PureWindowsPath(f"//{host}{path}"))
    return str(PureWindowsPath(path[1:] if re.match(r"/[A-Za-z]:", path) else path))


def uv_tool():
    """Whether `uv tool install` made the environment that runs this, which has no pip of its own."""
    return bool(shutil.which("uv")) and Path(sys.prefix).parent.name == "tools" and "uv" in Path(sys.prefix).parts


def checkout(path):
    """The top of the git checkout that holds `path`, or None."""
    try:
        r = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=20
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def _names(rev):
    """The refs that `rev` may stand for, in the order git itself takes them (a tag before a branch of the same name),
    each tag peeled first: an annotated tag names a tag object, and `^{}` the commit it points to."""
    if not rev:
        return ["HEAD"]
    if rev.startswith("refs/"):
        return [rev + "^{}", rev] if rev.startswith("refs/tags/") else [rev]
    return [f"refs/tags/{rev}^{{}}", f"refs/tags/{rev}", f"refs/heads/{rev}"]


class Ambiguous(ValueError):
    """A revision's name that stands for two different commits."""


def newest(url, rev):
    """The commit that `rev` (a branch, a tag, a full ref, or the default branch) names in the repository at `url` now,
    from `git ls-remote`, asked for each ref it may stand for by its whole name. A revision that is itself a commit
    names that one. Raises OSError if git can't say."""
    if COMMIT.fullmatch(rev):
        return rev
    names = _names(rev)
    try:
        r = subprocess.run(
            ["git", "ls-remote", "--", url.removeprefix("git+"), *names],
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise OSError(str(e)) from None
    if r.returncode:
        raise OSError((r.stderr.strip().splitlines() or ["git ls-remote failed"])[-1][:200])
    refs = dict(reversed(x.split("\t", 1)) for x in r.stdout.splitlines() if "\t" in x)
    if rev and not rev.startswith("refs/"):
        tag = refs.get(f"refs/tags/{rev}^{{}}") or refs.get(f"refs/tags/{rev}")
        branch = refs.get(f"refs/heads/{rev}")
        if tag and branch and tag != branch:  # git and pip don't agree on which one such a name means
            raise Ambiguous(
                f"{rev} is both a branch and a tag of {url.removeprefix('git+')}, at different commits. Install swint "
                f"again from the one you mean, by its whole name: @refs/heads/{rev} or @refs/tags/{rev}."
            )
    for name in names:
        if COMMIT.fullmatch(refs.get(name, "")):
            return refs[name]
    raise OSError(f"{url} has no branch or tag {rev or 'HEAD'}")


def head(path):
    """The commit that the git checkout holding `path` is at, or None. pip notes none for a folder, and installs one
    again each time, so a folder install is never "up to date"."""
    try:
        r = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 and COMMIT.fullmatch(r.stdout.strip()) else None


def steps():
    """What upgrading runs here, in order, and where it comes from as the person reads it."""
    s = source()
    if s[0] == "dir":
        top = checkout(s[1])
        install = (
            ["uv", "tool", "install", "--reinstall", str(s[1])]
            if uv_tool()
            else [sys.executable, "-m", "pip", "install", "-q", "--upgrade", str(s[1])]
        )
        if top is None:
            return f"{s[1]}, as it is now (not a git checkout)", [install]
        return f"{s[1]}, after a pull of the git checkout {top}", [
            ["git", "-C", str(top), "pull", "--ff-only"],
            install,
        ]
    if s[0] == "git":
        url = s[1] or f"git+{REPO}"
        url = url if url.startswith("git+") else f"git+{url}"
        spec = f"swint @ {url}" + (f"@{s[3]}" if s[3] else "") + (f"#subdirectory={s[2]}" if s[2] else "")
        where = url + (f" ({s[3]})" if s[3] else "")
        if uv_tool():
            return where, [["uv", "tool", "install", "--reinstall", spec]]
        # pip keeps what is there while the version is the same, so the reinstall is forced. Without the dependencies,
        # which are installed after it only where they changed
        return where, [[sys.executable, "-m", "pip", "install", "-q", "--force-reinstall", "--no-deps", spec]]
    if uv_tool():
        return "the Python package index", [["uv", "tool", "upgrade", "swint"]]
    return "the Python package index", [[sys.executable, "-m", "pip", "install", "-q", "--upgrade", "swint"]]


def version():
    """The version that is installed now, as a new Python sees it: this one still has the old one loaded."""
    try:
        r = subprocess.run(
            [sys.executable, "-c", "import swint; print(swint.__version__)"],
            capture_output=True,
            text=True,
            timeout=60,
            cwd="/",
        )
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def shown_names():
    """Swarm id -> name as shown, for watches recorded before swint said the name of a swarm given by its id."""
    from . import control, menu

    try:
        said = control.get("/v1/swarms/mine")["swarms"]
        return {
            x["id"]: menu.plain(x["name"], 80) for x in said if isinstance(x.get("name"), str) and x["name"].strip()
        }
    except Exception:  # only for what is shown
        return {}


def restart(yes, force):
    """Starts each watch that runs in the background again, from its record. The new process runs the new version."""
    from . import watch, watches

    running = [d for d, pid in watches.every() if pid and not d.get("here")]
    if not running:
        return
    n = len(running)
    names = ", ".join(d["name"] for d in running)
    if not yes(
        f"{n} watch{'es' if n != 1 else ''} still run{'' if n != 1 else 's'} the old version ({names}). Restart them?",
        force,
    ):
        print("They go on with the old version until they are stopped.")
        return
    names = shown_names()
    for d in running:
        d = {k: d[k] for k in d if k not in ("at", "ready", "why", "key")}
        if d.get("swarm") and not d.get("swarm_name") and names.get(d["swarm"]):  # shown by its name from now on
            d["swarm_shown"] = names[d["swarm"]]
        watches.stop(d["run"])
        # the same command as before runs the hooks, so a harness that asked to trust them does not ask again
        watch.started(d, watches.start(d)[1])


def _after(done):
    """What a failed step leaves, if steps before it were done: such as a checkout that is newer than the swint that
    runs, and the watches that run that swint."""
    if not done:
        return ""
    steps = "; ".join("`" + " ".join(c) + "`" for c in done)
    return f". Already done: {steps}. swint wasn't reinstalled, and running watches keep the current version."


def requires(fresh=False):
    """What swint depends on, as installed: in a new Python if `fresh`, as this one still has the old one loaded."""
    if not fresh:
        try:
            return sorted(metadata.requires("swint") or [])
        except metadata.PackageNotFoundError:
            return None
    try:
        r = subprocess.run(
            [
                sys.executable,
                "-c",
                "import importlib.metadata as m, json; print(json.dumps(m.requires('swint') or []))",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            cwd="/",
        )
        return sorted(json.loads(r.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _short(commit):
    return commit[:7] if commit else "unknown"


def broken():
    """What pip says is missing or wrong among swint's own dependencies ([] if nothing), or None if it couldn't say:
    pip check ran out of time, failed in another way, or said that something is wrong without naming it. What it says
    about other packages doesn't count."""
    try:
        r = subprocess.run(
            [sys.executable, "-m", "pip", "check"],
            capture_output=True,
            text=True,
            timeout=120,
            cwd="/",
            env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode not in (0, 1) or not isinstance(r.stdout, str):
        return None
    lines = [x for x in r.stdout.splitlines() if x.strip()]
    if r.returncode == 1 and not lines:  # it failed, and said why only on stderr
        return None
    return [x for x in lines if x.lower().startswith("swint ")]


def _run(c):
    return subprocess.run(c, cwd="/", env={**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"}).returncode


def dependencies(old, spec, repair=False):
    """After a reinstall without dependencies: installs those that changed, or all of them where swint's own were
    broken (`repair`), or, where the new ones can't be read, the package again through pip. Then pip check must find
    nothing missing. Ends the program, before anything says it worked or a watch restarts, if not."""
    new = requires(fresh=True)
    if new is None:  # pip finds what is missing itself
        c, why = [sys.executable, "-m", "pip", "install", "-q", spec], "Couldn't read what it depends on now"
    elif new != old or repair:
        c = [sys.executable, "-m", "pip", "install", "-q", *new] if new else None
        why = "Its dependencies changed" if new != old else "Repair required: installing what it depends on"
    else:
        c = None
    if c:
        print(f"{why}. This runs:\n  " + " ".join(c), flush=True)
        if _run(c):
            sys.exit(
                "Installing its dependencies failed, so swint may not start, and running watches were left as they "
                "are. Run `swint upgrade` again; it repairs them."
            )
    still = broken()
    if still is None:
        sys.exit(
            "Couldn't verify what swint depends on: pip check gave no answer. swint may not start, and running watches "
            f"were left as they are. Run `{sys.executable} -m pip check` to see why, then `swint upgrade` again."
        )
    if still:
        sys.exit(f"What swint depends on is still not right: {still[0]}. Running watches were left as they are.")
    if repair:
        print("Repaired: what swint depends on is installed.")


def main(a, yes):
    import swint

    s, had, now, missing = source(), installed_commit(), None, None
    if s[0] == "git" and had:
        try:
            now = newest(s[1] or REPO, s[3])
        except Ambiguous as e:
            sys.exit(f"{e} Nothing was changed.")
        except OSError as e:
            print(f"Couldn't ask {s[1] or REPO} for its newest commit ({e}), so swint is installed again from it.")
        else:
            # uv installs what swint depends on itself, and has no pip to ask
            missing = (broken() if not uv_tool() else []) if now == had else []
            if missing is None:
                sys.exit(
                    f"Commit {_short(had)} is the newest, but couldn't verify what it depends on: pip check gave no "
                    f"answer. Run `{sys.executable} -m pip check` to see why. Nothing was changed."
                )
            if now == had and not missing:
                print(f"Already up to date (commit {_short(had)}).")
                return
            print(
                f"Commit {_short(had)} is installed, but what it depends on isn't: {missing[0]}. Repair required."
                if missing
                else f"Commit {_short(had)} is installed; {_short(now)} is the newest."
            )
    where, todo = steps()
    old = requires() if todo and "--no-deps" in todo[-1] else None
    print(f"swint {swint.__version__}, from {where}. This runs:")
    for c in todo:
        print("  " + " ".join(c), flush=True)
    if not yes("Upgrade?", a.force):
        sys.exit("Nothing was changed.")
    for i, c in enumerate(todo):
        try:
            code = _run(c)
        except OSError as e:
            sys.exit(f"Couldn't run {c[0]}: {e}" + _after(todo[:i]))
        if code:
            sys.exit(f"`{' '.join(c)}` failed" + (_after(todo[:i]) or ", so swint stays as it was."))
    if "--no-deps" in todo[-1]:
        dependencies(old, todo[-1][-1], repair=bool(missing))
    commit = installed_commit() or (head(s[1]) if s[0] == "dir" else None)
    if now and commit != now:
        sys.exit(
            f"Commit {_short(commit)} is installed, not {_short(now)}, the newest: the branch moved meanwhile, or the "
            "installer kept the old one. Running watches were left as they are. Run `swint upgrade` again."
        )
    checked = " (commit {}, as the repository has it)" if now else " (commit {})"
    print(f"✓ swint is now {version()}" + (checked.format(_short(commit)) if commit else ""))
    restart(yes, a.force)
