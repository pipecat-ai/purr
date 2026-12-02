"""What the agent committed in a PR's worktree and isn't pushed yet, in the PR's diff.

The diff is the PR as it'll be once the commits are pushed: from the base to what's
checked out there. The lines the commits changed are marked (``Line.unpushed``), so the
agent's are told apart from the PR's. They're read from two diffs with no context: how
the commits change the PR's files (``moved``), and how the PR changes its base
(``pr_changes``). After a rebase, the PR is the PR replayed where the diff starts (see
``GitRepos.replayed``), so the base's latest isn't taken for the agent's.

- A line the commits add is the agent's: one the diff adds, or one of the base's it
  keeps (the agent put back what the PR removed).
- A line of the base the diff removes is the agent's if the PR kept it.
- A line the PR added that the commits remove isn't in the diff at all: neither the base
  nor what's checked out has it. It's put back, as a removed line before what took its
  place, so a change to the PR reads as one: ``-`` the PR's line, ``+`` the agent's.

Where the diff has no hunk for what the agent changed (it took a change of the PR's back,
so that part is as in the base), it gets one of its own, and a file of its own if the
diff doesn't have the file.
"""

from collections.abc import Callable
from dataclasses import replace
from itertools import pairwise

from purr.diff import Changed, File, Hunk, Line, mover, no_context

# Where the base's lines are in the PR (0: it changed them).
_Kept = Callable[[str, int], int]


def mark_unpushed(files: tuple[File, ...], moved: str, pr_changes: str) -> tuple[File, ...]:
    """The PR's files as they'll be once the agent's commits are pushed (``files``), the
    lines the commits changed marked, and the PR's lines they removed put back (see the
    module's docstring). With no ``pr_changes`` (git couldn't tell), only the lines they
    add are marked."""
    agents = no_context(moved)
    prs = no_context(pr_changes)
    kept = mover(pr_changes) if pr_changes else None

    def mark(file: File) -> File:
        added = agents[file.path].new_lines() if file.path in agents else set()
        lines = tuple(_marked(file.path, line, added, kept) for line in file.lines)
        return _put_back(replace(file, lines=lines), agents.get(file.path), prs.get(file.path))

    shown = {file.path for file in files}
    lost = (_lost(path, agents[path], prs.get(path)) for path in agents if path not in shown)
    return (*map(mark, files), *(file for file in lost if file.lines))


def _marked(path: str, line: Line, added: set[int], kept: _Kept | None) -> Line:
    """The line, marked if it's the agent's: one its commits add, or one they remove that
    the PR kept."""
    if line.kind in ("+", " ") and line.new in added:
        return replace(line, unpushed=True)
    if line.kind == "-" and kept is not None and kept(path, line.old or 0):
        return replace(line, unpushed=True)
    return line


def _lost(path: str, agents: Changed, prs: Changed | None) -> File:
    """A file the diff doesn't have: the agent took the PR's changes to it back, or
    deleted the file the PR added."""
    return _put_back(File(path, (), "deleted" if agents.deleted else ""), agents, prs)


def _put_back(file: File, agents: Changed | None, prs: Changed | None) -> File:
    """The file with the PR's lines the agent's commits removed put back: in the diff's
    hunk where they were, or in one of their own between its hunks."""
    if agents is None or prs is None:
        return file
    starts = [i for i, line in enumerate(file.lines) if line.kind == "@@"]
    hunks = [list(file.lines[a:b]) for a, b in pairwise([*starts, len(file.lines)])]
    before: dict[int, list[list[Line]]] = {}  # hunks of their own, by the hunk they precede
    added_by_pr = prs.new_lines()
    for change in agents.hunks:
        at = change.new if change.new_len else change.new + 1  # what took their place
        removed = _removed(change, added_by_pr)
        if (k := _hunk_at(hunks, at)) is not None:
            _insert(hunks[k], at, removed)
        elif removed or change.added:  # as in the base: a hunk of its own
            k = next((k for k, hunk in enumerate(hunks) if _first_new(hunk) > at), len(hunks))
            shift = _shift(hunks[k - 1]) if k else 0
            before.setdefault(k, []).append(_own_hunk(change, at, shift, removed))
    ordered = [part for k, hunk in enumerate(hunks) for part in [*before.get(k, []), hunk]]
    ordered += before.get(len(hunks), [])
    return replace(file, lines=tuple(line for part in ordered for line in part))


def _removed(change: Hunk, added_by_pr: set[int]) -> list[Line]:
    """The lines the PR added that the agent's change removes."""
    mine = (text for n, text in enumerate(change.removed, change.old) if n in added_by_pr)
    return [Line("-", text, unpushed=True) for text in mine]


def _own_hunk(change: Hunk, at: int, shift: int, removed: list[Line]) -> list[Line]:
    """A hunk for the agent's change where the diff has none: the PR's lines it removed,
    then the base's it put back (from ``at`` on; in the base, ``shift`` lines up)."""
    back = [
        Line(" ", f" {text[1:]}", new - shift, new, unpushed=True)
        for new, text in enumerate(change.added, at)
    ]
    n = len(back)
    return [Line("@@", f"@@ -{at - shift},{n} +{at},{n} @@"), *removed, *back]


def _hunk_at(hunks: list[list[Line]], at: int) -> int | None:
    """Which hunk has the line ``at`` (or ends just before it), if one does."""
    for k, hunk in enumerate(hunks):
        numbers = [line.new for line in hunk if line.new]
        if numbers and numbers[0] <= at <= numbers[-1] + 1:
            return k
    return None


def _insert(hunk: list[Line], at: int, lines: list[Line]) -> None:
    """``lines`` into the hunk, before its line ``at`` (or at its end)."""
    where = next((i for i, line in enumerate(hunk) if line.new and line.new >= at), len(hunk))
    hunk[where:where] = lines


def _first_new(hunk: list[Line]) -> int:
    """The hunk's first line's number in what's checked out (0 if it has none)."""
    return next((line.new for line in hunk if line.new), 0)


def _shift(hunk: list[Line]) -> int:
    """How many lines further down what's checked out is than the base, after the hunk."""
    olds = [line.old for line in hunk if line.old]
    news = [line.new for line in hunk if line.new]
    return (news[-1] if news else 0) - (olds[-1] if olds else 0)


def only_unpushed(files: tuple[File, ...]) -> tuple[File, ...]:
    """Only what isn't pushed yet: the files the agent changed, each with only the hunks
    it changed (what's around them is the PR's, as it'll be)."""
    return tuple(_unpushed_hunks(file) for file in files if file.unpushed)


def _unpushed_hunks(file: File) -> File:
    starts = [i for i, line in enumerate(file.lines) if line.kind == "@@"]
    hunks = [file.lines[a:b] for a, b in pairwise([*starts, len(file.lines)])]
    kept = (line for hunk in hunks if any(line.unpushed for line in hunk) for line in hunk)
    return replace(file, lines=tuple(kept))
