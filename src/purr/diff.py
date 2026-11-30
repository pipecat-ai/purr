"""A PR's unified diff, read: its files, their lines, and where a comment on each goes.

GitHub places an inline comment by file, line and side: a line the PR adds or
keeps is on the ``RIGHT`` (its number in the PR's version), a line it deletes on
the ``LEFT`` (its number in the base). Only lines in the diff's hunks take one.

What the diff leaves out of a file, around its hunks, are its gaps (:func:`gaps`):
lines the PR doesn't change, which can be shown from the file as it is in the PR.

Commits on top of the PR move its lines: :func:`mover` says where one is now. The
lines they change are marked (:func:`mark_unpushed`): the PR's diff as it'll be once
they're pushed, with the agent's lines told apart from the PR's.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from fnmatch import fnmatch
from functools import lru_cache
from itertools import pairwise

# Generated files whose diff is noise: just their name and size.
GENERATED = ("*.lock", "package-lock.json", "pnpm-lock.yaml", "go.sum", "*.min.js", "*.svg")

_MARKS = {"+", "-", "\\"}  # how a hunk line starts, besides a space
_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_SPAN = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")  # with their lengths
_ADDED = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")  # where lines are now

# What git says about a file before its hunks, as a short note.
_NOTES = {
    "new file mode": "new file",
    "deleted file mode": "deleted",
    "rename from ": "renamed from ",
    "Binary files": "binary",
}


@dataclass(frozen=True)
class Line:
    """A line of a file's diff: ``kind`` is how it starts (``+``, ``-``, `` ``, ``@@``,
    or ``\\`` for git's "no newline" note); ``old``/``new`` are its numbers."""

    kind: str
    text: str  # as in the diff, its +/-/space included
    old: int | None = None
    new: int | None = None
    outside: bool = False  # from a gap, shown around the hunks: not one to comment on
    unpushed: bool = False  # the agent's: one it added or removed, not pushed yet

    def target(self) -> tuple[int, str] | None:
        """Where a comment on it goes: (line, side); None if it can't take one."""
        if self.kind == "-" and self.old:
            return self.old, "LEFT"
        if self.kind in ("+", " ") and self.new:
            return self.new, "RIGHT"
        return None


@dataclass(frozen=True)
class File:
    path: str
    lines: tuple[Line, ...]
    note: str = ""  # "new file", "deleted", "renamed from x", "binary"

    @property
    def additions(self) -> int:
        return sum(line.kind == "+" for line in self.lines)

    @property
    def deletions(self) -> int:
        return sum(line.kind == "-" for line in self.lines)

    @property
    def unpushed(self) -> int:
        """How many of its lines the agent changed, not pushed yet."""
        return sum(line.unpushed for line in self.lines)

    @property
    def generated(self) -> bool:
        name = self.path.rpartition("/")[2]
        return any(fnmatch(name, pattern) for pattern in GENERATED)


@dataclass(frozen=True)
class Gap:
    """Lines a file's diff leaves out: before the hunk whose header is ``file.lines[at]``,
    or after the last hunk (``at`` is ``len(file.lines)``). From ``first`` to ``last`` in
    the PR's version (``last`` None: to the end of the file, which the diff doesn't say);
    in the base, each is ``offset`` lines earlier."""

    at: int
    first: int
    last: int | None
    offset: int

    def lines(self, source: list[str]) -> list[Line]:
        """Its lines, from the file as it is in the PR (``source``, a line each)."""
        last = len(source) if self.last is None else min(self.last, len(source))
        return [
            Line(" ", f" {source[new - 1]}", new - self.offset, new, outside=True)
            for new in range(self.first, last + 1)
        ]


@lru_cache(maxsize=64)
def gaps(file: File) -> tuple[Gap, ...]:
    """What the file's diff leaves out, around its hunks. Nothing for a file the PR adds or
    deletes (all of it is in the diff), or one with no hunks (binary, only renamed)."""
    if not file.lines or file.note.startswith(("new file", "deleted", "binary")):
        return ()
    found: list[Gap] = []
    old = new = 0  # the last line numbers seen, in the base and the PR
    for index, line in enumerate(file.lines):
        if line.kind == "@@" and (hunk := _HUNK.match(line.text)):
            old_start, new_start = int(hunk[1]), int(hunk[2])
            if new_start > new + 1:
                found.append(Gap(index, new + 1, new_start - 1, new_start - old_start))
        old, new = line.old or old, line.new or new
    if file.lines[-1].kind != "\\":  # git says when the file ends without a newline
        found.append(Gap(len(file.lines), new + 1, None, new - old))
    return tuple(found)


@lru_cache(maxsize=16)  # a PR's pane redraws often, from the same diff
def parse(diff: str) -> tuple[File, ...]:
    """The files in a ``git diff``, in order."""
    lines = diff.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("diff --git ")]
    return tuple(_file(lines[start:end]) for start, end in pairwise([*starts, len(lines)]))


def unquoted(path: str) -> str:
    """A path as git writes it: as it is, or, with characters out of the ordinary (not
    ASCII, a quote, a tab), in quotes with C's escapes (``"caf\\303\\251.md"``)."""
    if not (path.startswith('"') and path.endswith('"')):
        return path
    escaped = path[1:-1].encode()  # octal escapes, or UTF-8 (core.quotePath=false)
    return escaped.decode("unicode_escape").encode("latin-1").decode(errors="replace")


def _new_path(header: str) -> str:
    """The file's path in the PR, from its ``diff --git a/x b/x`` line."""
    if header.endswith('"'):  # quoted (see unquoted)
        return unquoted('"' + header.rpartition(' "b/')[2])
    return header.rpartition(" b/")[2]


def _file(lines: list[str]) -> File:
    """A file from its part of the diff: the ``diff --git`` line, the header, the hunks."""
    path = _new_path(lines[0])
    first_hunk = next((i for i, line in enumerate(lines) if line.startswith("@@")), len(lines))
    note = " · ".join(filter(None, map(_note, lines[1:first_hunk])))
    return File(path, tuple(_hunks(lines[first_hunk:])), note)


def _note(line: str) -> str:
    for prefix, note in _NOTES.items():
        if line.startswith(prefix):
            return note + line.removeprefix(prefix) if note.endswith(" ") else note
    return ""


def _hunks(lines: list[str]) -> list[Line]:
    """Hunk lines, numbered: a context line is in both versions, an added one in the new,
    a deleted one in the old."""
    parsed, old, new = [], 0, 0
    for text in lines:
        if hunk := _HUNK.match(text):
            old, new = int(hunk[1]), int(hunk[2])
            parsed.append(Line("@@", text))
            continue
        kind = text[:1] if text[:1] in _MARKS else " "  # an empty line: context
        in_old, in_new = kind in ("-", " "), kind in ("+", " ")
        parsed.append(Line(kind, text, old if in_old else None, new if in_new else None))
        old += in_old
        new += in_new
    return parsed


def mover(changes: str) -> Callable[[str, int], int]:
    """Where a line of a file is after ``changes`` (a ``git diff -U0`` of it), by its
    number before them: 0 if they changed that line, or deleted the file."""
    spans: dict[str, list[tuple[int, int, int]]] = {}  # path -> (first, length, shift)
    gone: set[str] = set()
    path = ""
    for text in changes.splitlines():
        if text.startswith("diff --git "):
            path = _new_path(text)
        elif text.startswith("deleted file mode"):
            gone.add(path)
        elif span := _SPAN.match(text):  # git leaves out a length of 1
            first, length, now = int(span[1]), int(span[2] or 1), int(span[3] or 1)
            spans.setdefault(path, []).append((first, length, now - length))

    def moved(path: str, line: int) -> int:
        if path in gone:
            return 0
        shift = 0
        for first, length, more in spans.get(path, ()):
            if line < first + (length == 0):  # lines added go after line ``first``
                break
            if line < first + length:
                return 0
            shift += more
        return line + shift

    return moved


def mark_unpushed(files: tuple[File, ...], moved: str, pr_changes: str) -> tuple[File, ...]:
    """The PR's files as they'll be once the agent's commits are pushed, with the lines
    those commits changed marked: those they add (``moved``: how they change the PR's
    files, a diff with no context), and those of the base they remove that the PR kept
    (``pr_changes``: how the PR changes its base, the same way; none marked if it's
    empty, as git couldn't tell)."""
    added = _added(moved)
    kept = mover(pr_changes) if pr_changes else None

    def agents(path: str, line: Line) -> bool:
        if line.kind == "+":
            return line.new in added.get(path, ())
        return line.kind == "-" and kept is not None and kept(path, line.old or 0) != 0

    def mark(file: File) -> File:
        path = file.path
        marked = (replace(ln, unpushed=True) if agents(path, ln) else ln for ln in file.lines)
        return replace(file, lines=tuple(marked))

    return tuple(mark(file) for file in files)


def _added(changes: str) -> dict[str, set[int]]:
    """The lines ``changes`` (a ``git diff -U0``) adds to each file, by their numbers in
    it after them."""
    added: dict[str, set[int]] = {}
    path = ""
    for text in changes.splitlines():
        if text.startswith("diff --git "):
            path = _new_path(text)
        elif span := _ADDED.match(text):  # git leaves out a length of 1
            first, length = int(span[1]), int(span[2] or 1)
            added.setdefault(path, set()).update(range(first, first + length))
    return added


def only_unpushed(files: tuple[File, ...]) -> tuple[File, ...]:
    """Only what isn't pushed yet: the files the agent changed, each with only the hunks
    it changed (what's around them is the PR's, as it'll be)."""
    return tuple(_unpushed_hunks(file) for file in files if file.unpushed)


def _unpushed_hunks(file: File) -> File:
    starts = [i for i, line in enumerate(file.lines) if line.kind == "@@"]
    hunks = [file.lines[a:b] for a, b in pairwise([*starts, len(file.lines)])]
    kept = (line for hunk in hunks if any(line.unpushed for line in hunk) for line in hunk)
    return replace(file, lines=tuple(kept))
