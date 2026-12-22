"""Which folders of this machine an agent with a shell may see. Part of the sandbox, which is not
in use yet (docs/trust.md): nothing starts such an agent.

A list of what is allowed, written by the owner. Each folder is followed to where it really is and then compared with
what must stay out of reach. A folder that holds, is or lies in one of those is refused as a whole: hiding a part of it
would be easy to get wrong."""

import grp
import os
import pwd
import re
import stat
import tempfile
from pathlib import Path

from . import changes
from .client import CONFIG

NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
ACCESS = ("read", "changes")
MOUNTS = "/proc/self/mountinfo"
# on this machine's own disks or in its memory; anything else may be somebody else's
LOCAL = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "bcachefs", "tmpfs", "overlay"}
SYSTEM = (
    "/boot",
    "/dev",
    "/etc",
    "/proc",
    "/root",
    "/run",
    "/sys",
    "/var/lib/containerd",
    "/var/lib/docker",
    "/var/run",
)
# in every home folder
PRIVATE = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".config",
    ".claude",
    ".claude.json",
    ".codex",
    ".gemini",
    ".netrc",
    ".git-credentials",
    ".gitconfig",
    ".npmrc",
    ".pypirc",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".password-store",
    ".pki",
    ".mozilla",
    ".thunderbird",
    ".bash_history",
    ".zsh_history",
    ".python_history",
    ".psql_history",
    ".local/share/keyrings",
    ".local/state/swint",
    "snap",
)
SECRET = re.compile(
    r"\.env(\..+)?|\.netrc|\.npmrc|\.pypirc|\.git-credentials|id_(rsa|dsa|ecdsa|ed25519)(_sk)?"
    r"|.*\.(pem|key|p12|pfx|jks|keystore|kdbx|tfstate)"
    r"|credentials(\.(json|toml|yml|yaml))?|secrets?\.(json|toml|yml|yaml|env)|service[-_]account.*\.json",
    re.I,
)
HARMLESS = re.compile(r"\.env\.(example|sample|template|dist)", re.I)
LOOK = 2_000_000  # entries of a folder that are looked at


def need(ok, why):
    if not ok:
        raise ValueError(why)


def inside(path, top):
    return path == top or path.startswith(top.rstrip("/") + "/")


def mounts():
    """[(where, kind)] of everything mounted here, as this process sees it. The last one at a place is the one in
    use."""
    try:
        with open(MOUNTS, "rb") as f:
            lines = f.read().splitlines()
    except OSError:
        raise ValueError("sandbox: the list of mounted file systems cannot be read. It needs Linux") from None
    out = []
    for line in lines:
        left, _, right = line.partition(b" - ")
        where = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), left.split(b" ")[4])
        out.append((os.fsdecode(where), right.split(b" ")[0].decode()))
    return out


def mounted(path, all_):
    """(where, kind) of the file system that `path` is on. Asked by name, so that a network drive is not touched for
    it."""
    return max(((len(w), n, w, k) for n, (w, k) in enumerate(all_) if inside(path, w)), default=(0, 0, "/", "unknown"))[
        2:
    ]


def homes():
    """The home folders of the people of this machine, and of whoever runs this."""
    found = {str(Path.home())} | {
        p.pw_dir for p in pwd.getpwall() if p.pw_uid in (0, os.getuid()) or 1000 <= p.pw_uid < 60_000
    }
    return {h for h in map(os.path.normpath, found) if h.startswith("/") and h not in ("/", "//")}


def forbidden(more=()):
    """{path: what it is} of all that no agent may see, under the name it has and where that leads to. `more`: files and
    folders of this runner."""
    out = {p: "a folder of the system" for p in SYSTEM}
    for h in homes():
        out.update({os.path.join(h, x): "where keys and logins are kept" for x in PRIVATE})
    out.update({os.path.abspath(p): "swint's own" for p in (os.path.dirname(CONFIG), *more)})
    return {**{os.path.realpath(p): what for p, what in out.items()}, **out}


def same(path):
    """What a folder is, whatever it is called: one that is mounted in a second place is found with it."""
    try:
        s = os.stat(path)
        return s.st_dev, s.st_ino
    except OSError:
        return None


def ups(path):
    while True:
        yield path
        if path == "/":
            return
        path = os.path.dirname(path)


def mine_alone(gid):
    """Whether a group has nobody but this user in it, as on systems that give each user one of their own."""
    try:
        me, g = pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(gid)
    except KeyError:
        return False
    return (
        g.gr_name == me
        and set(g.gr_mem) <= {me}
        and not any(p.pw_gid == gid and p.pw_name != me for p in pwd.getpwall())
    )


def stops(seen, tool=False):
    """Why no agent may start with a folder in which this was found, or None. Tools may be git repositories, as nvm and
    pyenv are: their history is the tool's."""
    _, sockets, repos, whole = seen
    if sockets:
        return f"{changes.name(sockets[0])} is a socket, which would be a way out"
    if repos and not tool:
        return (
            f"{changes.name(repos[0])} is a git repository, with every branch and stash in it. List it by itself, "
            "and the agent gets a copy without those"
        )
    return (
        None if whole else f"it holds more than {LOOK:,} files, too many to look through for sockets and repositories"
    )


class Folders:
    """The `sandbox` section of runner.json. `steps(path)` yields all that decides what a path leads to, with its lstat;
    `own()` lists files and folders of the runner."""

    def __init__(self, d, steps, own=tuple):
        need(
            isinstance(d, dict) and not set(d) - {"tools", "paths"},
            "sandbox may have tools and paths, and nothing else",
        )
        self.tools, self.paths, self.steps, self.own = d.get("tools", []), d.get("paths", {}), steps, own
        need(
            isinstance(self.tools, list)
            and len(self.tools) <= 50
            and isinstance(self.paths, dict)
            and len(self.paths) <= 50,
            "sandbox: tools must be a list and paths an object, of at most 50 each",
        )
        for n, p in self.paths.items():
            need(
                len(n) <= 64 and NAME.fullmatch(n),
                "sandbox: the name of a path must be small letters, digits and dashes",
            )
            need(
                isinstance(p, dict) and set(p) == {"path", "access"} and p["access"] in ACCESS,
                f"sandbox: {n} needs path and access, which is one of {', '.join(ACCESS)}, and nothing else",
            )
        for p in (*self.tools, *(x["path"] for x in self.paths.values())):
            need(
                isinstance(p, str) and os.path.isabs(p) and p.isprintable() and os.path.normpath(p) == p,
                f"sandbox: {str(p)[:200]!r} must be an absolute path, without .. and without a / at its end",
            )
        self.check()

    def check(self):
        """Asked again before every start. Returns ([tool], {name: (path, access, how)}), each path where it really is.
        `how`: "copy" for a git repository, whatever its access: the agent gets the copy that `changes.give` makes,
        without stashes and other branches. "folder": the folder itself, read only."""
        known = self._known()
        tools = [self._one(p, f"the tool {p}", *known) for p in self.tools]
        found = {n: (self._one(p["path"], n, *known), p["access"]) for n, p in self.paths.items()}
        seen, paths = [(f"the tool {p}", p) for p in tools], {}
        for n, (p, access) in found.items():
            for m, q in seen:
                need(not inside(p, q) and not inside(q, p), f"sandbox: {n} and {m} lie in each other")
            seen.append((n, p))
            need(
                not any(changes.is_git(x) for x in p.split("/")),
                f"sandbox: {n} lies in git's own folder. List the repository",
            )
            copy = access == "changes" or os.path.lexists(os.path.join(p, ".git"))
            if copy:
                try:
                    with changes.Repository(p) as repo:
                        repo.check()
                        if access == "changes":
                            repo.lands()
                except changes.Cannot as e:
                    raise ValueError(f"sandbox: {n} cannot be listed for {access}: {e}") from None
            paths[n] = p, access, "copy" if copy else "folder"
        return tools, paths

    def _known(self):
        all_, no = mounts(), forbidden(self.own())
        ids = {i: p for p in no for i in [same(p)] if i}
        above = {i: p for p in no if os.path.lexists(p) for u in list(ups(p))[1:] for i in [same(u)] if i}
        at_home = {i: h for h in homes() for u in ups(os.path.realpath(h)) for i in [same(u)] if i}
        return all_, no, ids, above, at_home

    def system(self):
        """{where an agent sees it: where it really is} of the machine's own programs, looked through like the owner's
        tools. /opt is left out if something in it must not be seen; the others are needed."""
        known, out = self._known(), {}
        for p in (
            "/usr",
            "/opt",
            *(f"/{x}" for x in ("bin", "sbin", "lib", "lib32", "lib64", "libx32") if not os.path.islink(f"/{x}")),
        ):
            if not os.path.isdir(p):
                continue
            try:
                real = self._one(p, p, *known)
                why = stops(look(real), True)
                need(not why, f"sandbox: {p}: {why}")
                out[p] = real
            except ValueError:
                if p != "/opt":
                    raise
        return out

    def ready(self):
        """`check`, and then a look at everything in the folders that an agent would see as they are. For the moment
        before a start: it can take seconds."""
        tools, paths = self.check()
        for what, p, tool in [(f"the tool {p}", p, True) for p in tools] + [
            (n, p, False) for n, (p, _, how) in paths.items() if how == "folder"
        ]:
            why = stops(look(p), tool)
            need(not why, f"sandbox: {what}: {why}")
        return tools, paths

    def _one(self, path, what, all_, no, ids, above, at_home):
        def local(p):
            where, kind = mounted(p, all_)
            need(
                kind in LOCAL,
                f"sandbox: {what} is on {where}, a network drive or another file system ({kind}) that is not this "
                "machine's own",
            )

        for p in reversed(list(ups(path))):  # from the top, so that nothing behind a network drive is asked
            local(p)
            if os.path.islink(p):
                local(os.path.realpath(p))
        real = os.path.realpath(path)
        local(real)
        need(os.path.isdir(real), f"sandbox: {what} is not a folder here")
        need(real != "/", f"sandbox: {what} is the whole machine")
        need(real.isprintable(), f"sandbox: {what} leads to a path that cannot be shown")
        for p, kind in sorted(no.items()):
            need(not inside(real, p), f"sandbox: {what} lies in {p}, {kind}")
            need(not inside(p, real) or not os.path.lexists(p), f"sandbox: {what} holds {p}, {kind}")
        need(
            same(real) not in at_home,
            f"sandbox: {what} is a home folder, or holds one. List the folders in it that are needed",
        )
        need(same(real) not in above, f"sandbox: {what} holds {above.get(same(real))}, under another name")
        for u in ups(real):
            need(same(u) not in ids, f"sandbox: {what} lies in {ids.get(same(u))}, under another name")
        inner = next((w for w, _ in all_ if w != real and inside(w, real)), None)
        need(not inner, f"sandbox: something else is mounted inside {what}, at {inner}")
        steps = list(self.steps(path))
        for n, (at, s) in enumerate(steps):  # or somebody could put another folder in its place after this
            group, anyone = s.st_mode & stat.S_IWGRP and not mine_alone(s.st_gid), s.st_mode & stat.S_IWOTH
            fixed = stat.S_ISLNK(s.st_mode) or s.st_mode & stat.S_ISVTX and n < len(steps) - 1
            need(
                s.st_uid in (os.getuid(), 0) and (fixed or not group and not anyone),
                f"sandbox: {what}: {at} can be changed by other users (owner {s.st_uid}, mode "
                f"{stat.S_IMODE(s.st_mode):04o})",
            )
        return real

    def notes(self):
        """What the owner should know about the folders before an agent sees them."""
        tools, paths = self.check()
        out = ["sandbox: unfinished. No run starts an agent in it yet"]
        for n, p, how in [(p, p, "tool") for p in tools] + [(n, p, how) for n, (p, _, how) in paths.items()]:
            seen = look(p)
            secrets, why = seen[0], how != "copy" and stops(seen, how == "tool")
            if how == "copy":
                out.append(
                    f"{n}: a git repository, so the agent gets a copy of the files that git tracks. What was ever "
                    "committed on the branch that is checked out, it can read"
                )
                if paths[n][1] == "changes":
                    with tempfile.TemporaryDirectory() as t:
                        dirty = changes.uncommitted(p, os.path.join(t, "git"))
                    out.append(
                        f"{n}: at the end of a run, the work is added to this repository as a new branch, swint/... "
                        ". Its other branches and its files stay as they are, and nothing is pushed. Listing it as "
                        "changes allows that"
                    )
                    if dirty:
                        out.append(
                            f"{n}: {len(dirty)} file{'s' if len(dirty) > 1 else ''} with uncommitted changes "
                            f"{'are' if len(dirty) > 1 else 'is'} not included: an agent begins with the last commit"
                        )
            if secrets:
                some = ", ".join(changes.name(x) for x in secrets[:5]) + (
                    f" and {len(secrets) - 5} more" if len(secrets) > 5 else ""
                )
                gets = "gets those that git tracks" if how == "copy" else "can read them"
                out.append(f"{n}: these look like secrets, and the agent {gets}: {some}. There may be others")
            if why:
                out.append(f"{n}: no agent will start with this folder: {why}")
        return out

    def public(self):
        """For the console: names and access, never where a folder is."""
        return {n: p["access"] for n, p in self.paths.items()}


def look(top):
    """(files that look like secrets, sockets, git repositories, whether it got to the end) below a folder. By name
    only, without opening a file or following a link."""
    secrets, sockets, repos, n, todo = [], [], [], 0, [()]
    root = os.open(top, changes.DOWN)
    try:
        while todo:
            parts = todo.pop()
            try:
                fd = changes.down(root, parts)
            except OSError:  # an agent runs as the same user, so it cannot look there either
                continue
            try:
                names = set()
                with os.scandir(fd) as entries:
                    for e in entries:
                        n += 1
                        if n > LOOK:
                            return sorted(secrets), sorted(sockets), sorted(repos), False
                        path = "/".join((*parts, e.name))
                        if e.name in (".git", "HEAD", "objects", "refs"):
                            names.add(e.name)
                        if e.is_dir(follow_symlinks=False):
                            if e.name == ".git":
                                repos.append("/".join(parts) or ".")
                            todo.append((*parts, e.name))
                        elif (
                            not e.is_symlink()
                            and not e.is_file()
                            and stat.S_ISSOCK(e.stat(follow_symlinks=False).st_mode)
                        ):
                            sockets.append(path)
                        elif SECRET.fullmatch(e.name) and not HARMLESS.fullmatch(e.name):
                            secrets.append(path)
                # a bare repository, which has no .git folder
                if {"HEAD", "objects", "refs"} <= names and parts[-1:] != (".git",):
                    repos.append("/".join(parts) or ".")
            except OSError:
                pass
            finally:
                os.close(fd)
    finally:
        os.close(root)
    return sorted(secrets), sorted(sockets), sorted(repos), True
