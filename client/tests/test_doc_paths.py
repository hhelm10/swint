"""Every file of ours that a doc names exists: a path under client/swint/, and any *.py.

A name with a slash is looked up from the root of the repository, from the doc's own folder, and as the end of a path
in the repository; a bare file name only needs to exist somewhere in it. Addresses on the web are not checked."""

import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}
# named on purpose, but not in this repository
ELSEWHERE = {
    "run.py": "the reader's own runner program (docs/runner-protocol.md)",
    "test_who_signs.py": "in the console's repository (docs/trust.md)",
}
NAMED = re.compile(r"(?<![\w./:-])((?:[\w.-]+/)*[\w-]+\.py|client/swint/[\w./-]*[\w/])(?![\w-])")


def files():
    out = []
    for at, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith(".")]
        out += [Path(at, n).relative_to(ROOT).as_posix() for n in names]
    return out


if not (ROOT / "docs").is_dir():  # an installed client, without the rest of the repository
    pytest.skip("not in the repository", allow_module_level=True)

ALL = files()
NAMES = {p.rsplit("/", 1)[-1] for p in ALL}
DIRS = {p.rsplit("/", i)[0] for p in ALL for i in range(1, p.count("/") + 1)}
DOCS = sorted(p for p in ALL if p.endswith(".md"))


def exists(name, doc):
    name = name.rstrip("/").rstrip(".")
    if "/" not in name:
        return name in NAMES or name in ELSEWHERE
    here = Path(doc).parent.as_posix()
    tries = {name, os.path.normpath(f"{here}/{name}").replace(os.sep, "/")}
    return bool(tries & (set(ALL) | DIRS)) or any(p.endswith("/" + name) for p in ALL)


def missing(doc):
    text = (ROOT / doc).read_text(encoding="utf-8")
    return sorted({m for m in NAMED.findall(text) if not exists(m, doc)})


@pytest.mark.parametrize("doc", DOCS)
def test_the_files_a_doc_names_exist(doc):
    assert missing(doc) == []


def test_it_notices_a_file_that_is_gone(tmp_path):
    assert NAMED.findall("see client/swint/gone.py, hook.py and https://x.org/a.py") == [
        "client/swint/gone.py",
        "hook.py",
    ]
    assert not exists("client/swint/gone.py", "docs/trust.md") and not exists("nowhere_at_all.py", "docs/trust.md")
    assert exists("client/swint/hook.py", "docs/trust.md") and exists("swint/hook.py", "docs/trust.md")
