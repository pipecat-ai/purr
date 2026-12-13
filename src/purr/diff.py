"""A PR's unified diff, read: its files, their lines, and where a comment on each goes.

GitHub places an inline comment by file, line and side: a line the PR adds or
keeps is on the ``RIGHT`` (its number in the PR's version), a line it deletes on
the ``LEFT`` (its number in the base). Only lines in the diff's hunks take one.

What the diff leaves out of a file, around its hunks, are its gaps (:func:`gaps`):
lines the PR doesn't change, which can be shown from the file as it is in the PR.

Commits on top of the PR move its lines: :func:`mover` says where one is now, from a
diff with no context (read by :func:`no_context`).
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from fnmatch import fnmatch
from functools import lru_cache
from itertools import pairwise

# Generated files whose diff is noise: just their name and size.
GENERATED = ("*.lock", "package-lock.json", "pnpm-lock.yaml", "go.sum", "*.min.js", "*.svg")

_MARKS = {"+", "-", "\\"}  # how a hunk line starts, besides a space
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")  # starts and lengths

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
        return generated(self.path)


def generated(path: str) -> bool:
    """Whether the file is generated (a lock file, say): see GENERATED."""
    name = path.rpartition("/")[2]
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

    @property
    def size(self) -> int | None:
        """How many lines it is; None after the last hunk, until the file's read."""
        return None if self.last is None else self.last - self.first + 1

    def lines(self, source: list[str], start: int = 0, end: int | None = None) -> list[Line]:
        """Its lines, from the file as it is in the PR (``source``, a line each): all of
        them, or from its ``start``-th to before its ``end``-th."""
        news = range(self.first, self.first + self.size_in(source))[start:end]
        return [
            Line(" ", f" {source[new - 1]}", new - self.offset, new, outside=True) for new in news
        ]

    def size_in(self, source: list[str]) -> int:
        """How many lines it is, in the file as it is in the PR (``source``)."""
        last = len(source) if self.last is None else min(self.last, len(source))
        return max(last - self.first + 1, 0)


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
            old_start, new_start = int(hunk[1]), int(hunk[3])
            if new_start > new + 1:
                found.append(Gap(index, new + 1, new_start - 1, new_start - old_start))
            old, new = old_start - 1, new_start - 1  # its lines start there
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
            old, new = int(hunk[1]), int(hunk[3])
            parsed.append(Line("@@", text))
            continue
        kind = text[:1] if text[:1] in _MARKS else " "  # an empty line: context
        in_old, in_new = kind in ("-", " "), kind in ("+", " ")
        parsed.append(Line(kind, text, old if in_old else None, new if in_new else None))
        old += in_old
        new += in_new
    return parsed


@dataclass
class Hunk:
    """A hunk of a diff with no context: ``old_len`` lines from ``old`` on replaced by
    ``new_len`` from ``new`` on (none: after line ``old``, or ``new``)."""

    old: int
    old_len: int
    new: int
    new_len: int
    removed: list[str] = field(default_factory=list)  # as the diff has them, - first
    added: list[str] = field(default_factory=list)  # + first


@dataclass
class Changed:
    """How a diff with no context changes a file: its hunks, in order."""

    hunks: list[Hunk] = field(default_factory=list)
    created: bool = False
    deleted: bool = False

    def new_lines(self) -> set[int]:
        """The lines it adds, by their numbers after it."""
        return {n for hunk in self.hunks for n in range(hunk.new, hunk.new + hunk.new_len)}


@lru_cache(maxsize=16)
def no_context(changes: str) -> dict[str, Changed]:
    """What ``changes`` (a ``git diff -U0``) changes, by path. (Cached: don't change it.)"""
    found: dict[str, Changed] = {}
    file, hunk = Changed(), None
    for text in changes.splitlines():
        if text.startswith("diff --git "):
            file, hunk = found.setdefault(_new_path(text), Changed()), None
        elif hunk is None:  # the file's header: what git says about it
            file.created |= text.startswith("new file mode")
            file.deleted |= text.startswith("deleted file mode")
        if span := _HUNK.match(text):  # git leaves out a length of 1
            old, old_len, new, new_len = (int(n) if n else 1 for n in span.groups())
            hunk = Hunk(old, old_len, new, new_len)
            file.hunks.append(hunk)
        elif hunk is not None and text[:1] in ("-", "+"):
            (hunk.removed if text[0] == "-" else hunk.added).append(text)
    return found


def mover(changes: str, *, back: bool = False) -> Callable[[str, int], int]:
    """Where a line of a file is after ``changes`` (a ``git diff -U0`` of it), by its
    number before them: 0 if they changed that line, or deleted the file. ``back``: where
    it was before them, by its number after (0 if they changed it, or made the file)."""
    changed = no_context(changes)

    def moved(path: str, line: int) -> int:
        file = changed.get(path)
        if file is None:
            return line
        if file.created if back else file.deleted:
            return 0
        shift = 0
        for first, length, other in _spans(file, back):
            if line < first + (length == 0):  # lines added go after line ``first``
                break
            if line < first + length:
                return 0
            shift += other - length
        return line + shift

    return moved


def _spans(file: Changed, back: bool) -> list[tuple[int, int, int]]:
    """Its hunks, as (first line, how many, how many in their place), one way or back."""
    if back:
        return [(hunk.new, hunk.new_len, hunk.old_len) for hunk in file.hunks]
    return [(hunk.old, hunk.old_len, hunk.new_len) for hunk in file.hunks]
