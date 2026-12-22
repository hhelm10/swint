#!/usr/bin/env python3
"""Finds links that lead nowhere, in every file that git tracks.

- In Markdown: links `[text](target)`, with the part after `#` checked against the headings of the file it names.
- Everywhere: names of files under docs/, and the top Markdown files, as code comments and texts write them
  (`docs/runner.md`, `PROTOCOL.md`), and in docs/ also bare names such as `runner.md`.
- With --web, also every https link `[text](https://...)` in Markdown, with one request each. Without it, nothing leaves this machine.

The migrations are left out: they stay as they were written, and may name notes that are gone.

    python3 scripts/check-links.py [--web]

It prints each link that leads nowhere, and exits with 1 if there was one."""

import http.client
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = ("server/swint_server/migrations/",)
LINK = re.compile(r"(?<!!)\[[^\]\n]*\]\(([^)\s]+)\)")
NAMED = re.compile(r"(?<![\w/.-])((?:docs/)?[\w.-]+\.md)(?:#([\w-]+))?")


def files():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [f for f in out.splitlines() if not f.startswith(SKIP) and (ROOT / f).is_file()]


def slug(heading):
    """The id that GitHub gives a heading."""
    text = re.sub(r"[`*_]|\[([^\]]*)\]\([^)]*\)", r"\1", heading.strip().lower())
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


ANCHORS = {}


def anchors(path, cache=ANCHORS):
    if path not in cache:
        found, fence = set(), False
        for line in path.read_text(encoding="utf-8").splitlines():
            fence ^= line.startswith("```")
            m = not fence and re.match(r"#{1,6} (.+)", line)
            if m:
                found.add(slug(m.group(1)))
        cache[path] = found
    return cache[path]


def check(source, target, anchor, where):
    """Why this link leads nowhere, or None."""
    path = (source.parent / target).resolve() if target else source
    if not path.exists():
        return f"{where}: no such file {target}"
    if anchor and path.suffix == ".md" and anchor not in anchors(path):
        return f"{where}: no heading #{anchor} in {path.relative_to(ROOT)}"
    return None


def named(f, source, text):
    """Names of Markdown files, as comments and texts write them. Only the repository's own are meant: in docs/ a bare name
    is a file beside it, elsewhere only a top file such as PROTOCOL.md counts."""
    for n, line in enumerate(text.splitlines(), 1):
        for m in NAMED.finditer(line):
            name, anchor = m.group(1), m.group(2)
            if name.startswith("docs/") or (ROOT / name).exists():
                yield check(ROOT / "x", name, anchor, f"{f}:{n}")
            elif f.startswith("docs/"):
                yield check(source, name, anchor, f"{f}:{n}")


def main(web):
    wrong, outside = [], {}
    for f in files():
        source = ROOT / f
        try:
            text = source.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if f.endswith(".md"):
            fence = False
            for n, line in enumerate(text.splitlines(), 1):
                fence ^= line.lstrip().startswith("```")
                for m in [] if fence else LINK.finditer(line):
                    target = m.group(1)
                    if re.match(r"[a-z]+:", target):
                        if target.startswith("https://"):
                            outside.setdefault(target, f"{f}:{n}")
                        continue
                    path, _, anchor = target.partition("#")
                    wrong.append(check(source, path, anchor, f"{f}:{n}"))
        wrong.extend(named(f, source, text))
    if web:
        for url, where in sorted(outside.items()):
            wrong.append(fetched(url, where))
    wrong = sorted({w for w in wrong if w})
    print("\n".join(wrong) or f"no link leads nowhere ({'with' if web else 'without'} the web)")
    return 1 if wrong else 0


def fetched(url, where):
    for method in ("HEAD", "GET"):
        try:
            try:
                r = urllib.request.Request(url, method=method, headers={"User-Agent": "link-check"})
            except ValueError:
                return None  # a pattern in a text or test, not a link
            with urllib.request.urlopen(r, timeout=20):
                return None
        except urllib.error.HTTPError as e:
            if method == "GET" or e.code not in (403, 405, 429):
                return None if e.code in (401, 403, 429) else f"{where}: {url} answers {e.code}"
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            if method == "GET":
                return f"{where}: {url} can't be reached ({getattr(e, 'reason', e)})"
    return None


if __name__ == "__main__":
    sys.exit(main("--web" in sys.argv[1:]))
