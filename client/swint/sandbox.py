"""Starts a program of an agent in gVisor, where it sees the machine's own programs, the folders its owner listed and
nothing else. Not in use yet (docs/trust.md): no run starts it.

There is no way around the sandbox here: if its program `runsc` is missing or anything about the folders is not as it
should be, nothing starts."""

import json
import os
import shutil
import stat
import subprocess

from . import changes
from .changes import Cannot, need

PLACES = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ETC = (
    "/etc/ssl/certs",
    "/etc/ssl/openssl.cnf",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/alternatives",
    "/etc/localtime",
)
# the host's have the names of people and machines
WRITTEN = {
    "passwd": "agent:x:0:0::/tmp:/bin/bash\n",
    "group": "agent:x:0:\n",
    "hosts": "127.0.0.1 localhost\n",
    "nsswitch.conf": "passwd: files\ngroup: files\nhosts: files\n",
}
SETS = ("bounding", "effective", "inheritable", "permitted", "ambient")
# made by gVisor, none of them the host's
OWN = [
    {"destination": "/proc", "type": "proc", "source": "proc"},
    *({"destination": x, "type": "tmpfs", "source": "tmpfs"} for x in ("/dev", "/tmp")),
]


GATE, PORT = "/run/swint", 4517  # where the gateway's socket is inside, and the port that stands for it there
PASS = r'''"""Runs a program, and passes what it sends to one port on to the gateway's socket.
There is no other way out of here."""
import os, signal, socket, sys, threading
to, port, command = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
listen = socket.socket()
listen.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listen.bind(("127.0.0.1", port))
listen.listen(256)
child = os.fork()
if not child:
    listen.close()
    try:
        os.execvp(command[0], command)
    except OSError as e:
        print(f"{command[0]}: {e.strerror}", file=sys.stderr, flush=True)
        os._exit(127)
for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(s, lambda n, _: os.kill(child, n))


def pipe(a, b):
    heard = True
    try:
        while True:
            some = a.recv(65536)
            if not some:
                break
            try:
                if heard:
                    b.sendall(some)
            except OSError:                                # read on, or the answer that is there already would be lost
                heard = False
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def one(c):
    with c, socket.socket(socket.AF_UNIX) as g:
        try:
            g.connect(to)
        except OSError:
            return
        t = threading.Thread(target=pipe, args=(c, g), daemon=True)
        t.start()
        pipe(g, c)
        t.join()


def serve():
    while True:
        threading.Thread(target=one, args=(listen.accept()[0],), daemon=True).start()


threading.Thread(target=serve, daemon=True).start()
while True:                                                # also whatever its programs left behind
    pid, how = os.wait()
    if pid == child:
        os._exit(os.WEXITSTATUS(how) if os.WIFEXITED(how) else 128 + os.WTERMSIG(how))
'''


def bind(source, to, write=False):
    return {
        "destination": to,
        "type": "bind",
        "source": source,
        "options": ["rbind", "rw" if write else "ro", "nosuid", "nodev"],
    }


def config(root, command, env, cwd, mounts):
    """What runsc is told. Every mount is in `mounts` or OWN. The user inside is root only by name: outside it is
    whoever runs the runner, and inside it has no capability."""
    return {
        "ociVersion": "1.0.2",
        "hostname": "agent",
        "root": {"path": root, "readonly": True},
        "process": {
            "user": {"uid": 0, "gid": 0},
            "args": list(command),
            "env": [f"{k}={v}" for k, v in {"PATH": PLACES, "HOME": "/tmp", "LANG": "C.UTF-8", **env}.items()],
            "cwd": cwd,
            "noNewPrivileges": True,
            "capabilities": {x: [] for x in SETS},
        },
        "mounts": OWN + sorted(mounts, key=lambda m: m["destination"]),  # a folder before what lies in it
        "linux": {"namespaces": [{"type": x} for x in ("pid", "ipc", "uts", "mount", "network")]},
    }


def find(safe, where=PLACES):
    """The path of a runsc that works and that nobody else can change."""
    at = shutil.which("runsc", path=where)
    need(at, "gVisor is not installed here (its program runsc), and without it no agent with a shell starts")
    safe(at, "gVisor's program")
    try:
        p = subprocess.run(
            [at, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"PATH": PLACES},
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Cannot(f"gVisor's program {at} does not run: {type(e).__name__}") from None
    need(p.returncode == 0 and p.stdout.startswith(b"runsc version"), f"gVisor's program {at} does not work")
    return at


class Box:
    """The sandbox of one agent. `at`: a folder for it that does not exist yet; `kept`: where our own git folder goes,
    for the patch of what it changes, which stays after `close`."""

    def __init__(self, folders, at, kept, safe, where=PLACES):
        self.folders, self.at, self.kept, self.safe, self.where = folders, os.path.abspath(at), str(kept), safe, where
        self.copies, self.p, self.changing, self.gateway = {}, None, None, None

    def start(self, command, env=None, mark=None, gateway=None, **how):
        """Starts it, or raises and starts nothing. `env` is what the program sees, `mark` what the runner finds its
        processes by. `gateway(path)` makes this run's gateway on a socket there; without it there is no way out at all,
        as in a dry run. Returns the process of runsc, which ends with the code of the program."""
        need(self.p is None and not os.path.lexists(self.at), "this sandbox was used before")
        runsc = find(self.safe, self.where)
        os.makedirs(self.at, 0o700)
        try:
            for x in ("rootfs", "rootfs/etc", "rootfs/swint", "state", "copies", "stores", "gate"):
                os.mkdir(os.path.join(self.at, x), 0o700)
            listed = self.folders.check()
            self._copy(listed[1])  # can take a while, so the folders are asked about after it
            system, (tools, paths) = self.folders.system(), self.folders.ready()
            need((tools, paths) == listed, "the listed folders changed while the sandbox was made")
            mounts = (
                [bind(real, p) for p, real in system.items()]
                + [bind(os.path.realpath(p), p) for p in ETC if os.path.exists(p)]
                + [bind(p, p) for p in tools]
            )
            mounts += [bind(self.copies.get(n, p), p, access == "changes") for n, (p, access, _) in paths.items()]
            command, env = list(command), dict(env or {})
            if gateway:
                need(os.path.isfile("/usr/bin/python3"), "the way to the gateway needs /usr/bin/python3")
                self.gateway = gateway(os.path.join(self.at, "gate", "gateway")).start()
                mounts.append(bind(os.path.join(self.at, "gate"), GATE))
                command = ["/usr/bin/python3", "-I", "-S", "/swint/pass.py", f"{GATE}/gateway", str(PORT), *command]
                env.update(SWINT_GATEWAY_URL=f"http://127.0.0.1:{PORT}", SWINT_GATEWAY_TOKEN=self.gateway.token)
            c = config(self._root(mounts), command, env, paths[self.changing][0] if self.changing else "/tmp", mounts)
            need(
                not self.gateway
                or not any(
                    key and key in x
                    for _, key in self.gateway.connections.values()
                    for x in (*c["process"]["env"], *command)
                ),
                "the program was to be given a key of the gateway",
            )
            with open(
                os.open(os.path.join(self.at, "config.json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as f:
                json.dump(c, f)
            self.p = subprocess.Popen(
                [
                    runsc,
                    "--rootless",
                    "--network=none",
                    f"--host-uds={'open' if self.gateway else 'none'}",
                    f"--root={self.at}/state",
                    "run",
                    f"--bundle={self.at}",
                    "agent",
                ],
                env={"PATH": PLACES, **(mark or {})},
                cwd=self.at,
                start_new_session=True,
                **{"stdin": subprocess.DEVNULL, **how},
            )
        except BaseException:
            self.close()
            if self.changing and os.path.isdir(self.kept):  # nothing ran, so there is no change to keep
                shutil.rmtree(self.kept)
            raise
        return self.p

    def _copy(self, paths):
        to_change = [n for n, (_, access, _) in paths.items() if access == "changes"]
        need(len(to_change) < 2, "more than one repository to change is not possible yet")
        need(not to_change or not os.path.lexists(self.kept), "there are changes of an earlier sandbox in that place")
        self.changing = to_change[0] if to_change else None
        for n, (p, access, how) in paths.items():
            if how == "copy":
                self.copies[n] = os.path.join(self.at, "copies", n)
                changes.give(
                    p,
                    self.copies[n],
                    self.kept if n == self.changing else os.path.join(self.at, "stores", n),
                    access == "changes",
                )

    def _root(self, mounts):
        """The empty root: links such as /bin to usr/bin, a few files of our own, and a place for each mount."""
        root = os.path.join(self.at, "rootfs")
        for x in ("bin", "sbin", "lib", "lib32", "lib64", "libx32"):
            if os.path.islink(f"/{x}"):
                os.symlink(os.readlink(f"/{x}"), os.path.join(root, x))
        for x, text in WRITTEN.items():
            with open(os.path.join(root, "etc", x), "w") as f:
                f.write(text)
        with open(os.path.join(root, "swint", "pass.py"), "w") as f:
            f.write(PASS)
        for m in OWN + mounts:
            at = root + m["destination"]
            if m["type"] == "bind" and not os.path.isdir(m["source"]):
                os.makedirs(os.path.dirname(at), exist_ok=True)
                open(at, "a").close()
            else:
                os.makedirs(at, exist_ok=True)
        return root

    def take(self):
        """What it changed, once it has ended: see changes.take. None if it had nothing to change."""
        need(self.p is not None and self.p.poll() is not None, "the agent has not ended")
        return changes.take(self.copies[self.changing], self.kept) if self.changing else None

    def close(self):
        """Removes all of it but `kept`. The program must have ended."""
        need(self.p is None or self.p.poll() is not None, "the agent has not ended")

        if self.gateway:
            self.gateway.close()
            self.gateway = None

        def again(_, path, __):  # an agent may have left folders that cannot be opened
            for x in (os.path.dirname(path), path):
                if stat.S_ISDIR(os.lstat(x).st_mode):
                    os.chmod(x, 0o700)
            shutil.rmtree(path) if stat.S_ISDIR(os.lstat(path).st_mode) else os.unlink(path)

        if os.path.lexists(self.at):
            shutil.rmtree(self.at, onerror=again)
