"""What an agent changed in its copy of a git repository, as a new branch in that repository. Part of the
sandbox, which is not in use yet (docs/trust.md): nothing starts it.

Neither the listed repository nor what an agent leaves behind is trusted. git runs programs that a repository names,
even for `git status`, so here it only ever runs on a git folder of our own, with settings of our own, outside of both.
Files are read and written by walking down folder by folder without following a link. In the repository it only adds
objects and one branch: nothing that is checked out changes, and nothing is pushed or run."""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata

# bytes of a file, of all that is copied, of all that changed; changed files; files looked at
MAX_FILE, MAX_ALL, MAX_TAKEN, MAX_CHANGED, MAX_SEEN = 50 * 2**20, 2 * 2**30, 200 * 2**20, 20_000, 2_000_000
FILE, PROGRAM, LINK, MODULE = "100644", "100755", "120000", "160000"  # as git calls them
DOWN = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
SETTINGS = (".gitattributes", ".gitmodules", ".lfsconfig")  # these tell git what to run or where to fetch from
# what other tools may run without being asked
ITSELF = (
    ".envrc",
    ".vscode",
    ".idea",
    ".devcontainer",
    ".github",
    ".gitlab-ci.yml",
    ".circleci",
    ".pre-commit-config.yaml",
    "package.json",
    ".claude",
    ".cursor",
    ".mcp.json",
)
HOOKS = (
    "applypatch-msg",
    "pre-applypatch",
    "post-applypatch",
    "pre-commit",
    "pre-merge-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "pre-rebase",
    "post-checkout",
    "post-merge",
    "pre-push",
    "pre-auto-gc",
    "post-rewrite",
    "reference-transaction",
    "post-index-change",
    "fsmonitor-watchman",
    "sendemail-validate",
)
AGENT = (
    "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n[user]\n\tname = agent\n\temail = "
    "agent@localhost\n"
)


class Cannot(ValueError):
    """Why it is not done. Safe to show: names in it are escaped."""


def need(ok, why):
    if not ok:
        raise Cannot(why)


def plain(text):
    """Text of an agent, harmless in a terminal: no escape sequences, and no characters that hide or turn around what
    stands there."""
    return "".join(
        c
        if c in "\n\t" or c.isprintable()
        else "\\x%02x" % (ord(c) - 0xDC00)
        if 0xDC80 <= ord(c) <= 0xDCFF
        else c.encode("unicode_escape").decode()
        for c in text
    )


def name(path):
    return plain(path).replace("\n", "\\n").replace("\t", "\\t")


# ---------- files, without following a link


def is_git(part):
    """Whether git, on some system, could take this name for its own folder."""
    s = (
        "".join(c for c in unicodedata.normalize("NFKC", part) if unicodedata.category(c) != "Cf")
        .lower()
        .split(":")[0]
        .rstrip(" .")
    )
    return s == ".git" or re.fullmatch(r"git~\d+", s) is not None


def odd(path):
    """Why a path cannot be used, or None."""
    parts = path.split("/")
    if not path or len(os.fsencode(path)) > 4000 or any(p in ("", ".", "..") for p in parts):
        return "not a path inside the repository"
    if any(is_git(p) for p in parts):
        return "git's own folder"
    if not all(c.isprintable() for c in path) or "\\" in path:
        return "a name with characters that cannot be shown or that mislead"
    return None


def down(root, parts):
    """A descriptor of the folder, reached without a link. The caller closes it."""
    fd = os.dup(root)
    for p in parts:
        try:
            deeper = os.open(p, DOWN, dir_fd=fd)
        finally:
            os.close(fd)
        fd = deeper
    return fd


def look(root, path):
    """(mode, content) of a file or a link, "folder", or None where nothing is, or only behind a link. Other things are
    refused."""
    *above, last = path.split("/")
    try:
        fd = down(root, above)
    except OSError:
        return None
    try:
        s = os.stat(last, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISDIR(s.st_mode):
            return "folder"
        if stat.S_ISLNK(s.st_mode):
            return LINK, os.fsencode(os.readlink(last, dir_fd=fd))
        need(stat.S_ISREG(s.st_mode), f"{name(path)} is not a file")
        # it may have become a pipe since
        f = os.open(last, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        with os.fdopen(f, "rb") as r:
            s = os.fstat(r.fileno())
            need(stat.S_ISREG(s.st_mode), f"{name(path)} is not a file")
            data = r.read(MAX_FILE + 1) if s.st_size <= MAX_FILE else None
        need(data is not None and len(data) <= MAX_FILE, f"{name(path)} is larger than {MAX_FILE // 2**20} MB")
        return (PROGRAM if s.st_mode & 0o100 else FILE), data
    except FileNotFoundError:
        return None
    finally:
        os.close(fd)


def folders(root, parts):
    """Like `down`, and makes the folders that are missing. One that exists as something else stops it."""
    fd = os.dup(root)
    for p in parts:
        try:
            try:
                os.mkdir(p, 0o777, dir_fd=fd)
            except FileExistsError:
                pass
            deeper = os.open(p, DOWN, dir_fd=fd)
        finally:
            os.close(fd)
        fd = deeper
    return fd


def put(root, path, mode, data):
    """Writes a file or a link in place of what is there, in one step."""
    *above, last = path.split("/")
    fd = folders(root, above)
    try:
        new = f".swint-{os.urandom(8).hex()}"
        if mode == LINK:
            os.symlink(data, os.fsencode(new), dir_fd=fd)
        else:
            f = os.open(
                new,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o777 if mode == PROGRAM else 0o666,
                dir_fd=fd,
            )
            with os.fdopen(f, "wb") as w:
                w.write(data)
                try:
                    was = os.stat(last, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    was = None
                if was and stat.S_ISREG(was.st_mode):  # who may read it stays as it was
                    may = was.st_mode & 0o777
                    os.fchmod(w.fileno(), may | (may & 0o444) >> 2 if mode == PROGRAM else may & ~0o111)
        try:
            os.replace(new, last, src_dir_fd=fd, dst_dir_fd=fd)
        except OSError:
            os.unlink(new, dir_fd=fd)
            raise
    finally:
        os.close(fd)


def walk(root):
    """(path, kind) of everything below, without .git at any depth. kind: "file", "link" or "other", which is never
    opened."""
    n, todo = 0, [()]
    while todo:
        parts = todo.pop()
        try:
            fd = down(root, parts)
        except OSError:
            continue
        try:
            with os.scandir(fd) as entries:
                for e in entries:
                    n += 1
                    need(n <= MAX_SEEN, f"more than {MAX_SEEN:,} files")
                    if e.name == ".git":
                        continue
                    if e.is_dir(follow_symlinks=False):
                        todo.append((*parts, e.name))
                    else:
                        yield (
                            "/".join((*parts, e.name)),
                            "link" if e.is_symlink() else "file" if e.is_file(follow_symlinks=False) else "other",
                        )
        finally:
            os.close(fd)


# ---------- our own git folder


class Store:
    """A git folder that neither the repository's settings nor an agent can reach. It holds what the agent was given and
    what came back."""

    def __init__(self, folder):
        self.folder, self.git = str(folder), shutil.which("git")
        need(self.git, "git is not installed")

    def run(self, *args, data=None, more=None, ok=(0,), to=subprocess.PIPE):
        env = {
            "PATH": os.defpath,
            "HOME": self.folder,
            "LC_ALL": "C",
            "GIT_DIR": self.folder,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            **(more or {}),
        }
        env = {k: v for k, v in env.items() if v is not None}
        p = subprocess.run(
            [
                self.git,
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.commitGraph=false",
                "-c",
                "core.multiPackIndex=false",
                "-c",
                "core.attributesFile=/dev/null",
                "-c",
                "core.excludesFile=/dev/null",
                *args,
            ],
            **({"input": data} if isinstance(data, bytes) else {"stdin": data or subprocess.DEVNULL}),
            stdout=to,
            stderr=subprocess.PIPE,
            env=env,
            cwd=self.folder,
        )
        need(
            p.returncode in ok,
            f"git {args[2] if args[0] == '--work-tree' else args[0]} failed: "
            f"{name(p.stderr.decode(errors='replace').strip()[:300])}",
        )
        return p.stdout

    def create(self):
        os.mkdir(self.folder, 0o700)
        self.run("init", "-q", "--bare", "--template=", self.folder)

    def commit(self, ref, gone, files, parent=None):
        """A tree under refs/swint/`ref`, from pairs of a path and (mode, content). They go in as data: git opens no
        file of the agent."""
        quote = lambda p: (
            b'"' + os.fsencode(p).replace(b"\\", b"\\\\").replace(b'"', b'\\"').replace(b"\n", b"\\n") + b'"'
        )

        def feed():
            yield b"commit refs/swint/%s\ncommitter swint <swint@localhost> 0 +0000\ndata 0\n" % ref.encode()
            if parent:
                yield b"from refs/swint/%s^0\n" % parent.encode()
            for p in gone:
                yield b"D %s\n" % quote(p)
            for p, (mode, data) in files:
                yield b"M %s inline %s\ndata %d\n%s\n" % (mode.encode(), quote(p), len(data), data)
            yield b"\ndone\n"

        with tempfile.TemporaryFile(dir=self.folder) as f:  # one file in memory at a time
            for x in feed():
                f.write(x)
            f.seek(0)
            self.run("fast-import", "--quiet", "--force", "--done", data=f)

    def content(self, ref, path):
        return self.run("cat-file", "blob", f"refs/swint/{ref}:{path}")

    def each(self, ids):
        """The content of each of these blobs, one at a time, checked against its id."""
        with tempfile.TemporaryFile(dir=self.folder) as ask, tempfile.TemporaryFile(dir=self.folder) as got:
            ask.write(b"".join(i.encode() + b"\n" for i in ids))
            ask.seek(0)
            self.run("cat-file", "--batch", data=ask, to=got)
            got.seek(0)
            for i in ids:
                about = got.readline().decode().split()
                need(len(about) == 3 and about[1] == "blob", "what was kept of it is damaged")
                data = got.read(int(about[2]))
                got.read(1)
                need(blob(data) == i == about[0], "what was kept of it is damaged")
                yield data

    def diff(self, a, b, *how):
        return self.run(
            "diff-tree",
            "-r",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            *how,
            f"refs/swint/{a}",
            f"refs/swint/{b}",
        ).decode(errors="surrogateescape")

    def keep(self, what, o):
        at = os.path.join(self.folder, what)
        with open(at + ".new", "w") as f:
            json.dump(o, f)
        os.replace(at + ".new", at)

    def kept(self, what):
        with open(os.path.join(self.folder, what)) as f:
            return json.load(f)


def blob(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class Repository:
    """The owner's repository, read as files. Its settings, hooks and attributes are never used."""

    def __init__(self, path):
        self.path = str(path)
        self.root = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            self.dot = os.open(".git", DOWN, dir_fd=self.root)
        except OSError:
            os.close(self.root)
            raise Cannot(
                "it is not a git repository with a .git folder of its own (a linked worktree or a submodule is not "
                "possible yet)"
            ) from None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        os.close(self.dot)
        os.close(self.root)

    def read(self, path):
        x = look(self.dot, path)
        return x[1] if x and x != "folder" and x[0] != LINK else None

    def at(self, ref):
        """What a branch leads to, or None. git may move it from its own file to the list of packed ones at any time."""
        text = (self.read(ref) or b"").decode(errors="replace").strip()
        return text or self.packed().get(ref)

    def head(self):
        """The commit that is checked out, or None before the first."""
        text = (self.read("HEAD") or b"").decode(errors="replace").strip()
        self.branch = None
        if text.startswith("ref: "):
            ref = self.branch = text[5:].strip()
            need(ref.startswith("refs/heads/") and not odd(ref), "its HEAD is not usable")
            text = self.at(ref)
            if not text:
                return None
        need(
            re.fullmatch(r"[0-9a-f]{40}", text),
            "its HEAD is not usable (repositories with SHA-256 are not possible yet)",
        )
        return text

    def check(self):
        need(look(self.dot, "reftable") is None, "it keeps its branches in a reftable, which is not possible yet")
        need(
            not (self.read("objects/info/alternates") or b"").strip(),
            "it borrows objects from another repository: run `git repack -a -d` there and remove "
            "objects/info/alternates first",
        )
        need(self.head(), "nothing is committed in it yet, and an agent begins with the last commit")

    def lands(self):
        """Whether a branch can be added here. Asked before an agent starts, so that its work never ends without a
        place."""
        for parts in (["objects", "pack"], ["refs", "heads"]):
            where = "/".join([".git", *parts])
            try:
                fd = down(self.dot, parts)
            except OSError:
                raise Cannot(f"{where} is not a folder of its own there, so no branch can be added") from None
            try:
                need(
                    os.access(".", os.W_OK | os.X_OK, dir_fd=fd),
                    f"{where} cannot be written to, so no branch can be added",
                )
            finally:
                os.close(fd)

    def packed(self):
        return {
            line[41:]: line[:40]
            for line in (self.read("packed-refs") or b"").decode(errors="surrogateescape").splitlines()
            if re.match(r"[0-9a-f]{40} ", line)
        }

    def taken(self, ref):
        """Whether this name cannot be given to a new branch: it is there, or another one lies above or below it."""
        ups = ["/".join(ref.split("/")[:n]) for n in range(3, len(ref.split("/")))]
        packed = self.packed()
        return (
            ref == self.branch
            or look(self.dot, ref) is not None
            or any(p == ref or p.startswith(ref + "/") or p in ups for p in packed)
            or any(look(self.dot, u) not in (None, "folder") for u in ups)
        )

    def hooks(self, store):
        """The folder in the repository that git takes hooks from, by its settings or the user's own: "" for its top,
        None if there is none. git only reads those settings here; no setting is followed."""
        for where in (("--file", os.path.join(os.path.realpath(self.path), ".git", "config")), ("--global",)):
            more = (
                {}
                if where[0] == "--file"
                else {
                    "HOME": os.path.expanduser("~"),
                    **({"XDG_CONFIG_HOME": os.environ["XDG_CONFIG_HOME"]} if "XDG_CONFIG_HOME" in os.environ else {}),
                    "GIT_CONFIG_GLOBAL": None,
                }
            )
            found = (
                store.run("config", *where, "--includes", "--get-all", "core.hooksPath", more=more, ok=(0, 1))
                .decode(errors="surrogateescape")
                .splitlines()
            )
            if found:
                top = os.path.realpath(self.path)
                at = os.path.normpath(os.path.join(top, found[-1]))
                return "" if at == top else os.path.relpath(at, top) if at.startswith(top + "/") else None
        return None

    def tracked(self, store):
        """{path: (mode, blob)} from its index, which is read with our own settings."""
        index = self.read("index")
        if index is None:
            return {}
        at = os.path.join(store.folder, "their-index")
        with open(at, "wb") as f:
            f.write(index)
        out = {}
        for row in store.run("ls-files", "-s", "-z", more={"GIT_INDEX_FILE": at}).split(b"\0")[:-1]:
            about, _, path = row.partition(b"\t")
            mode, id, _ = about.decode().split(" ")
            path = os.fsdecode(path)
            parts = path.split("/")
            need(
                path and not any(p in ("", ".", "..") or is_git(p) for p in parts),
                f"its index names {name(path)}, which cannot be",
            )
            out[path] = mode, id
        return out

    @contextlib.contextmanager
    def lent(self, store):
        """Lets git find the repository's objects from our own git folder, for as long as this lasts."""
        objects, at = (
            os.fsencode(os.path.join(os.path.realpath(self.path), ".git", "objects")),
            os.path.join(store.folder, "objects", "info", "alternates"),
        )
        need(b"\n" not in objects, "its path has a line break in it")
        with open(at, "wb") as f:
            f.write(objects + b"\n")
        try:
            yield
        finally:
            os.unlink(at)

    def changed(self, store):
        """Tracked files with changes that are not committed. Submodules are not looked into: git would run there, with
        their settings."""
        self.tracked(store)  # also puts the index where git reads it
        at, head = os.path.join(store.folder, "their-index"), self.head()
        if not os.path.exists(at):
            return []
        with self.lent(store):
            more, how = (
                {"GIT_INDEX_FILE": at},
                ("--name-only", "-z", "--ignore-submodules=all", "--no-ext-diff", "--no-textconv"),
            )
            tree = head or store.run("hash-object", "-t", "tree", "-w", "--stdin", data=b"").decode().strip()
            tree_at = ("--work-tree", os.path.realpath(self.path))
            # files that were only touched; this is our copy of the index
            store.run(*tree_at, "update-index", "-q", "--ignore-submodules", "--refresh", more=more, ok=(0, 1))
            found = store.run("diff-index", "--cached", *how, tree, "--", more=more) + store.run(
                *tree_at, "diff-files", *how, more=more
            )
        return sorted({os.fsdecode(p) for p in found.split(b"\0") if p})


# ---------- giving an agent its copy


def history(repo, store, head, to):
    """A git folder for the agent with the commit that is checked out and what it is made from, and nothing else: no
    other branch, no tag, no stash, and no object that git only still has lying around, such as a file that was added
    once and taken back. Our own git folder gets the same, as files of its own."""
    os.mkdir(to, 0o700)
    for x in ("refs", "objects", "objects/pack"):
        os.mkdir(os.path.join(to, x), 0o700)

    def write(what, text):
        with open(os.path.join(to, what), "w") as f:
            f.write(text)

    write("config", AGENT)
    if repo.branch:
        store.run("check-ref-format", repo.branch)
    write("HEAD", f"ref: {repo.branch}\n" if repo.branch else f"{head}\n")
    if repo.branch:
        write("packed-refs", f"{head} {repo.branch}\n")
    try:
        objects = down(repo.dot, ["objects"])
    except OSError:
        raise Cannot("its objects are not in its own .git folder") from None
    try:
        for path, kind in walk(objects):
            need(kind != "link", "there are links among its objects")
            need(not path.endswith(".promisor"), "it is a partial clone: fetch the rest first")
    finally:
        os.close(objects)
    ends = (repo.read("shallow") or b"").decode(errors="replace").split()  # where a shallow clone stops
    need(all(re.fullmatch(r"[0-9a-f]{40}", x) for x in ends), "its list of where the history ends is damaged")
    at, pack = os.path.join(store.folder, "shallow"), os.path.join(to, "objects", "pack", "pack")
    with repo.lent(store):
        if ends:
            with open(at, "w") as f:
                f.write("".join(x + "\n" for x in ends))
        try:
            ids = [x[:40] for x in store.run("rev-list", "--objects", head).decode(errors="replace").splitlines()]
        finally:
            if ends:
                os.unlink(at)
        made = (
            store.run("pack-objects", "-q", "--delta-base-offset", pack, data="".join(x + "\n" for x in ids).encode())
            .decode()
            .strip()
        )
    # git believed the repository about which object is which: now each is read and named by its content
    os.unlink(f"{pack}-{made}.idx")
    store.run("index-pack", f"{pack}-{made}.pack")
    with open(f"{pack}-{made}.idx", "rb") as f:
        there = {x.split(" ")[1] for x in store.run("show-index", data=f).decode().splitlines()}
    need(there == set(ids), "its objects are damaged: `git fsck` there says more")
    if there & set(ends):
        write("shallow", "".join(x + "\n" for x in ends if x in there))
        shutil.copyfile(os.path.join(to, "shallow"), at)
    os.makedirs(os.path.join(store.folder, "objects", "pack"), exist_ok=True)
    for x in (".pack", ".idx"):
        shutil.copyfile(f"{pack}-{made}{x}", os.path.join(store.folder, "objects", "pack", f"pack-{made}{x}"))
    store.run("update-ref", "refs/swint/given", head)


def uncommitted(path, folder):
    """Tracked files with changes that are not committed, which an agent would not get: for the owner, before a run.
    `folder` is a place for a git folder of our own, which is removed again."""
    store = Store(folder)
    store.create()
    try:
        with Repository(path) as repo:
            repo.check()
            return repo.changed(store)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def give(path, copy, folder, lands=True):
    """Makes the agent's own copy of the repository at `path` in `copy`: the commit that is checked out, its files and
    its history. `folder` is our own git folder for it, where the agent must never get to. Both must not exist yet.
    `lands`: whether its work is to become a branch there."""
    store = Store(folder)
    store.create()
    with Repository(path) as repo:
        repo.check()
        if lands:
            repo.lands()
        head, branch = repo.head(), repo.branch
        os.mkdir(copy, 0o700)
        copy = os.path.realpath(copy)
        history(repo, store, head, os.path.join(copy, ".git"))
        dirty, hooks = repo.changed(store), repo.hooks(store)
    files, modules, all_ = [], [], 0
    for row in store.run("ls-tree", "-r", "-l", "-z", head).split(b"\0")[:-1]:
        about, _, p = row.partition(b"\t")
        (mode, _, id, size), p = about.decode().split(), os.fsdecode(p)
        need(
            p and not any(x in ("", ".", "..") or is_git(x) for x in p.split("/")),
            f"its last commit names {name(p)}, which cannot be",
        )
        if mode == MODULE:
            modules.append(p)
            continue
        all_ += int(size)
        need(int(size) <= MAX_FILE, f"{name(p)} is larger than {MAX_FILE // 2**20} MB")
        need(all_ <= MAX_ALL, f"its files are larger than {MAX_ALL // 2**30} GB together")
        files.append((p, mode if mode in (PROGRAM, LINK) else FILE, id))
    root = os.open(copy, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for (p, mode, _), data in zip(files, store.each([id for _, _, id in files])):
            try:
                put(root, p, mode, data)
            except OSError:
                raise Cannot(f"{name(p)} lies where something else is") from None
        for p in modules:
            try:
                os.close(folders(root, p.split("/")))
            except OSError:
                raise Cannot(f"its submodule {name(p)} lies where something else is") from None
    finally:
        os.close(root)
    more = {"GIT_DIR": os.path.join(copy, ".git")}  # the index of the copy, before the agent has it
    store.run("read-tree", head, more=more)
    store.run("--work-tree", copy, "update-index", "-q", "--refresh", more=more, ok=(0, 1))
    store.keep(
        "given.json",
        {
            "repository": os.path.realpath(path),
            "head": head,
            "branch": branch,
            "files": {p: [m, b] for p, m, b in files},
            "modules": sorted(modules),
            "hooks": hooks,
            "uncommitted": dirty[:1000],
            "uncommitted_n": len(dirty),
        },
    )


# ---------- what came back


def ignored(store, given, paths):
    """Those of the new files that the repository's own .gitignore files leave out, as they were when the agent got its
    copy."""
    rules = os.path.join(store.folder, "rules")
    shutil.rmtree(rules, ignore_errors=True)
    os.mkdir(rules, 0o700)
    root = os.open(rules, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for p, (mode, _) in given.items():
            if p.split("/")[-1] == ".gitignore" and mode != LINK:
                put(root, p, FILE, store.content("given", p))
    finally:
        os.close(root)
    ask = [p for p in paths if not odd(p)]
    if not ask:
        return set()
    # with ./ no name is taken for one of git's patterns
    out = store.run(
        "--work-tree",
        rules,
        "check-ignore",
        "--no-index",
        "-z",
        "--stdin",
        data=b"".join(b"./" + os.fsencode(p) + b"\0" for p in ask),
        ok=(0, 1),
    )
    return {os.fsdecode(p[2:]) for p in out.split(b"\0") if p}


def above(paths):
    """Every folder that these paths lie in."""
    out = set()
    for p in paths:
        while "/" in p:
            p = p.rpartition("/")[0]
            if p in out:
                break
            out.add(p)
    return out


class Clash:
    """Whether a change can be made beside the others, or something stays where its folder or itself has to go."""

    def __init__(self, chosen, given):
        self.chosen, self.stays = chosen, {p for p in given if chosen.get(p, "") is not None}
        self.folders = above(self.stays)

    def __call__(self, path):
        if path in self.folders:
            return f"{name(path)} stays a folder"
        parts = path.split("/")
        for n in range(1, len(parts)):
            up = "/".join(parts[:n])
            if up in self.stays:
                return f"{name(up)} stays, and is no folder"
            if self.chosen.get(up) is not None:
                return f"{name(up)} becomes a file"
        return None


def held(path, new, all_, hooks=None):
    """Why a change is left out. `all_`: every file and folder there is now, in lowercase. `hooks`: where the repository
    keeps programs that git runs."""
    folder, _, last = path.lower().rpartition("/")
    if last in SETTINGS:
        return "tells git what to run or where to fetch from"
    if (
        path.lower().startswith(".husky/")
        or hooks
        and (path.lower() + "/").startswith(hooks.lower() + "/")
        or hooks == ""
        and path.lower() in HOOKS
    ):
        return "git runs it by itself, as a hook"
    if new and new[0] == LINK:
        return f"a link to {name(os.fsdecode(new[1]))[:200]}"
    if last == "head" and any((folder and folder + "/") + x in all_ for x in ("config", "objects", "refs")):
        return "makes its folder look like a git repository, whose settings git would follow"
    return None


def take(copy, folder):
    """Compares the agent's copy with what it was given, once the agent has ended. The result is kept in our own folder;
    git never looks into the copy."""
    store = Store(folder)
    o = store.kept("given.json")
    given, modules = {p: tuple(x) for p, x in o["files"].items()}, o["modules"]
    root, left, room = (
        os.open(copy, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC),
        os.path.join(store.folder, "left"),
        [MAX_TAKEN],
    )
    shutil.rmtree(left, ignore_errors=True)
    os.mkdir(left, 0o700)
    kept = {}

    def keep(p):
        """The original of what does not land, under a number, since its name may be a trap. Not for links, pipes, and
        what is too large."""
        try:
            x = look(root, p)
        except (Cannot, OSError):
            return
        if x and x != "folder" and x[0] != LINK and len(x[1]) <= room[0]:
            room[0] -= len(x[1])
            kept[p] = len(kept) + 1
            with open(os.path.join(left, str(kept[p])), "wb") as f:
                f.write(x[1])

    try:
        seen = dict(walk(root))
        skip, change, never, size = (
            ignored(store, given, [p for p in seen if p not in given]),
            {p: None for p in given if p not in seen},
            {},
            0,
        )
        for p, kind in sorted(seen.items()):
            if p in skip:
                continue
            x, why = None, None
            try:
                need(kind != "other", "not a file, but a pipe, socket or device")
                x = look(root, p)
                need(x and x != "folder", "changed while it was read")
            except Cannot as e:
                why = str(e)
            except OSError:
                why = "cannot be read"
            if x and given.get(p) == (x[0], blob(x[1])):
                continue
            why = (
                why
                or odd(p)
                or ("inside a submodule" if any(p == m or p.startswith(m + "/") for m in modules) else None)
            )
            if why:
                never[p] = why
                if kind == "file" and len(kept) < 1000:
                    keep(p)
                continue
            change[p], size = x, size + len(x[1])
            need(
                size <= MAX_TAKEN and len(change) <= MAX_CHANGED,
                f"it changed more than {MAX_CHANGED:,} files or {MAX_TAKEN // 2**20} MB",
            )
    except BaseException:
        os.close(root)
        raise
    for p in [p for p in change if odd(p)]:  # a file with a name that is never taken over, and which the agent deleted
        never[p] = odd(p)
        del change[p]
    now = [p for p in given if change.get(p, "") is not None] + list(change)
    all_ = {p.lower() for p in (*now, *above(now))}
    apart = {p: why for p, x in change.items() for why in [held(p, x, all_, o["hooks"])] if why}
    while True:  # what depends on something that is left out is left out with it
        clash = Clash({p: x for p, x in change.items() if p not in apart}, given)
        more = {p: why for p, x in clash.chosen.items() if x for why in [clash(p)] if why}
        if not more:
            break
        apart.update(more)
    for p in sorted(apart):
        if change[p]:
            keep(p)
    os.close(root)
    main = {p: x for p, x in change.items() if p not in apart}
    for ref, parent, L in (("taken", "given", main), ("apart", "taken", {p: change[p] for p in apart})):
        store.commit(ref, [p for p, x in L.items() if x is None], ((p, x) for p, x in L.items() if x), parent)
    store.keep(
        "taken.json",
        {
            "changes": {p: [x[0], blob(x[1])] if x else None for p, x in main.items()},
            "apart": {p: [why, [change[p][0], blob(change[p][1])] if change[p] else None] for p, why in apart.items()},
            "never": dict(sorted(never.items())[:1000]),
            "never_n": len(never),
            "ignored": len(skip),
            "kept": kept,
        },
    )
    return summary(folder)


def rows(store, a="given", b="taken"):
    """(path, lines added, lines removed) for each file; None for the lines of a binary one."""
    out = []
    for line in store.diff(a, b, "--numstat", "-z").split("\0"):
        if line:
            plus, minus, path = line.split("\t", 2)
            out.append((path, int(plus) if plus.isdigit() else None, int(minus) if minus.isdigit() else None))
    return out


def summary(folder):
    """Numbers only: this is what may leave the machine."""
    store = Store(folder)
    t, L = store.kept("taken.json"), rows(store)
    return {
        "files": len(t["changes"]),
        "added": sum(a or 0 for _, a, _ in L),
        "removed": sum(b or 0 for _, _, b in L),
        "left_out": len(t["apart"]) + t["never_n"],
    }


def patch(folder, apart=False):
    """The patch itself, as git writes it. Not safe for a terminal: see `show`."""
    return Store(folder).diff(*(("taken", "apart") if apart else ("given", "taken")), "-p", "--binary", "--full-index")


def left_out(t):
    return sorted([(p, why) for p, (why, _) in t["apart"].items()] + list(t["never"].items()))


def uncounted(o):
    n = o["uncommitted_n"]
    return (
        [
            f"{n} file{'s' if n > 1 else ''} with uncommitted changes {'were' if n > 1 else 'was'} not included: "
            "the agent began with the last commit."
        ]
        if n
        else []
    )


def looks_first(t):
    return sorted(p for p, x in t["changes"].items() if x and any(part.lower() in ITSELF for part in p.split("/")))


def show(folder):
    """What a person reads of it on this machine."""
    store, n = Store(folder), summary(folder)
    t, binary = store.kept("taken.json"), {p for p, a, _ in rows(store) + rows(store, "taken", "apart") if a is None}
    blind = lambda p: " (BINARY: what is in it is not shown)" if p in binary else ""
    o, landed = (
        store.kept("given.json"),
        store.kept("landed.json") if os.path.exists(os.path.join(store.folder, "landed.json")) else None,
    )
    out = [f"{n['files']} files changed, {n['added']} lines added, {n['removed']} removed, for {name(o['repository'])}"]
    if landed:
        out.append(
            f"They are in the branch {landed['branch']}. Nothing else changed there."
            if landed["branch"]
            else f"No branch was added: {landed['why']}."
        )
    out += uncounted(o)
    for p, x in sorted(t["changes"].items()):
        runs = (
            " (other tools may run this without asking)"
            if any(part.lower() in ITSELF for part in p.split("/")) and x
            else ""
        )
        out.append(
            f"  {'deleted' if x is None else 'program' if x[0] == PROGRAM else 'changed'}  {name(p)}{blind(p)}{runs}"
        )
    if t["apart"] or t["never"]:
        out += [
            "",
            "Left out, so it may not build without them. The originals are in "
            f"{name(os.path.join(store.folder, 'left'))}:",
        ]
        out += [
            f"  {name(p)}: {why}{blind(p)}" + (f" (kept as {t['kept'][p]})" if p in t["kept"] else "")
            for p, why in left_out(t)
        ] + ([f"  and {t['never_n'] - len(t['never'])} more"] if t["never_n"] > len(t["never"]) else [])
    if t["ignored"]:
        out += ["", f"{t['ignored']} new files that .gitignore leaves out were not taken."]
    # without the bytes of binary files: "Binary files differ"
    text = lambda a: plain(store.diff(*(("taken", "apart") if a else ("given", "taken")), "-p"))
    return "\n".join(out) + "\n\n" + text(False) + ("\nLeft out:\n\n" + text(True) if t["apart"] else "")


# ---------- landing


def _branch(repo, run, short, n):
    """A name for the new branch. `swint/...`, unless the owner has a branch called swint, which would be in the way."""
    slug = re.sub(r"[^a-z0-9]+", "-", run.lower()).strip("-")[:40].strip("-") or "run"
    above = "refs/heads/swint"
    top = (
        "swint-"
        if above == repo.branch or above in repo.packed() or look(repo.dot, above) not in (None, "folder")
        else "swint/"
    )
    return f"refs/heads/{top}{slug}-{short}" + (f"-{n}" if n > 1 else "")


def message(o, t, run, agent, ended):
    """The commit's text: who made it, what is not in it, and what to read first. Names come from the agent, and are
    escaped."""
    some = lambda L: [f"- {x}" for x in L[:50]] + ([f"- and {len(L) - 50} more"] if len(L) > 50 else [])  # noqa: E731
    line = lambda x: " ".join(plain(x).split())[:200]  # noqa: E731
    out = [
        f"{line(run)}: work of {line(agent)}",
        "",
        f"Made by the agent {line(agent)} in the swint run {line(run)}, which ended: {line(ended)}.",
        "No person has read it. Building or testing it runs it.",
        *uncounted(o),
    ]
    left, first = [f"{name(p)}: {why}" for p, why in left_out(t)], [name(p) for p in looks_first(t)]
    if left:
        out += [
            "",
            "Left out, so it may not build without them:",
            *some(left + [f"{t['never_n'] - len(t['never'])} others"] * (t["never_n"] > len(t["never"]))),
        ]
    if first:
        out += ["", "Look at these first, since other tools may run them by themselves:", *some(first)]
    return "\n".join(out) + "\n"


def _whole(repo, folder, commit, ids=()):
    """Whether git, in the repository itself, would find this commit with all its files. Asked from a new git folder of
    our own, which has nothing but what is there."""
    shutil.rmtree(folder, ignore_errors=True)
    probe = Store(folder)
    probe.create()
    try:
        with repo.lent(probe):
            need(probe.run("cat-file", "-t", commit).strip() == b"commit", "it is not a commit")
            found = {
                x.split()[2].decode()
                for x in (
                    row.partition(b"\t")[0] for row in probe.run("ls-tree", "-r", "-t", "-z", commit).split(b"\0")[:-1]
                )
                if x.split()[1] != b"commit"
            } | set(ids)
            lines = probe.run(
                "cat-file", "--batch-check", data="".join(x + "\n" for x in sorted(found)).encode()
            ).splitlines()
            return not any(x.endswith(b" missing") for x in lines)
    except Cannot:
        return False
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _add(fd, last, data, mode):
    """A new file that is whole on the disk before it has its name. An existing one stays: these are named by their
    content."""
    new = f"tmp_swint_{os.urandom(8).hex()}"  # git clears away what begins with tmp_
    f = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=fd)
    try:
        with os.fdopen(f, "wb") as w:
            shutil.copyfileobj(data, w)
            w.flush()
            os.fsync(w.fileno())
        try:
            os.link(new, last, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except FileExistsError:
            pass
    finally:
        os.unlink(new, dir_fd=fd)


def _ref(repo, ref, commit):
    """Adds the branch as git does: a lock beside it, then one rename. False if the name is taken, or somebody is at
    it."""
    *above, last = ref.split("/")
    for _ in range(5):  # git removes empty folders there at any time
        try:
            fd = folders(repo.dot, above)
        except NotADirectoryError:
            return False
        except FileNotFoundError:
            continue
        try:
            try:
                f = os.open(
                    last + ".lock",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o666,
                    dir_fd=fd,
                )
            except FileExistsError:
                return False
            except FileNotFoundError:
                continue
            done = False
            try:
                with os.fdopen(f, "w") as w:
                    w.write(commit + "\n")
                    w.flush()
                    os.fsync(w.fileno())
                if repo.taken(ref):  # asked while nobody else can add it
                    return False
                os.rename(last + ".lock", last, src_dir_fd=fd, dst_dir_fd=fd)
                done = True
                os.fsync(fd)
                return True
            finally:
                if not done:
                    os.unlink(last + ".lock", dir_fd=fd)
        finally:
            os.close(fd)
    return False


def land(folder, run, short, agent, ended):
    """Adds one branch with one commit to the owner's repository, from what `take` kept. `run`, `agent` and `ended` are
    for people; `short` is a piece of the run's id, small letters and digits. Neither the files there nor the branch
    that is checked out change. Returns {"branch": name or None, "why": why there is none, "commit", "left": [[path,
    why]], "first": [path], "uncommitted": n, and the numbers of `summary`}. No branch is no error: the work stays in
    `folder`."""
    need(re.fullmatch(r"[a-z0-9]{1,26}", short), "not a piece of a run's id")
    store = Store(folder)
    o, t = store.kept("given.json"), store.kept("taken.json")
    out = {
        "branch": None,
        "why": None,
        "commit": None,
        "left": [[name(p), why] for p, why in left_out(t)],
        "first": [name(p) for p in looks_first(t)],
        "uncommitted": o["uncommitted_n"],
        **summary(folder),
    }
    try:
        need(
            t["changes"],
            "everything that the agent changed was left out" if out["left"] else "the agent changed nothing",
        )
        out["branch"], out["commit"] = _land(store, o, message(o, t, run, agent, ended), agent, run, short)
    except Cannot as e:
        out["why"] = str(e)
    except OSError as e:
        out["why"] = f"the repository could not be written to ({e.strerror})"
    store.keep("landed.json", out)
    return out


def _land(store, o, text, agent, run, short):
    who = {
        "GIT_AUTHOR_NAME": re.sub(r"[^A-Za-z0-9 ._-]", "", agent)[:60].strip(" .") + " (agent)",
        "GIT_COMMITTER_NAME": "swint",
        **{f"GIT_{x}_EMAIL": "swint@localhost" for x in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{x}_DATE": f"{int(time.time())} +0000" for x in ("AUTHOR", "COMMITTER")},
    }
    probe = os.path.join(store.folder, "probe")
    with Repository(o["repository"]) as repo:
        repo.check()
        repo.lands()
        need(
            _whole(repo, probe, o["head"]),
            f"the commit it began with, {o['head'][:12]}, is no longer in the repository",
        )
        tree = store.run("rev-parse", "refs/swint/taken^{tree}").decode().strip()
        commit = store.run("commit-tree", tree, "-p", o["head"], data=text.encode(), more=who).decode().strip()
        ids = [
            x[:40]
            for x in store.run("rev-list", "--objects", commit, "^" + o["head"]).decode(errors="replace").splitlines()
        ]
        at = os.path.join(store.folder, "landing")
        shutil.rmtree(at, ignore_errors=True)
        os.mkdir(at, 0o700)
        made = (
            "pack-"
            + store.run(
                "pack-objects",
                "-q",
                "--delta-base-offset",
                os.path.join(at, "pack"),
                data="".join(x + "\n" for x in ids).encode(),
            )
            .decode()
            .strip()
        )
        packs = down(repo.dot, ["objects", "pack"])
        try:
            # while this is there, no `git gc` touches the pack, though no branch leads to it yet
            _add(packs, made + ".keep", io.BytesIO(b"swint\n"), 0o444)
            for x in (".pack", ".idx"):  # in this order: git looks for the .idx, and then the .pack must be there
                with open(os.path.join(at, made + x), "rb") as f:
                    _add(packs, made + x, f, 0o444)
            os.fsync(packs)
            try:
                need(_whole(repo, probe, commit, ids), "what was written there cannot be read again")
                ref = next(
                    (
                        r
                        for r in (_branch(repo, run, short, n) for n in range(1, 100))
                        if not repo.taken(r) and _ref(repo, r, commit)
                    ),
                    None,
                )
                need(ref, "there is no free name for a branch")
                need(
                    repo.at(ref) == commit and _whole(repo, probe, commit, ids),
                    f"the branch {ref[11:]} was added, but cannot be read",
                )
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(made + ".keep", dir_fd=packs)
        finally:
            os.close(packs)
    return ref[11:], commit
