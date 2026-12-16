"""The diff view's rows: a line for each file, then, if it's opened, its lines, numbered
and in their language's colors, a row for each stretch the diff leaves out around its
hunks, and what's said on each line, in a box (see purr.tui.boxes).
"""

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import NamedTuple

from rich.cells import cell_len
from rich.text import Text

from purr.diff import File, Gap, Line, gaps, mover
from purr.models import DraftComment, PRComment
from purr.tui.boxes import BOX_WIDTH, comment_box
from purr.tui.code import CACHED_FILES, TAB, code, colored_source, highlighted
from purr.tui.overview import VERDICTS, ago
from purr.tui.theme import Palette, palette


def file_line(file: File, opened: bool) -> Text:
    """``▸ src/bus.py  +22 −4``: a file in the diff, opened or not (and ``▌ 3 lines not
    pushed``, if the agent changed it)."""
    text = Text.assemble(
        ("▾ " if opened else "▸ ", "dim"),
        (file.path, "bold"),
        (f"  +{file.additions}", "green"),
        (f" −{file.deletions}", "red"),
        (f"  {file.note}" if file.note else "", "dim italic"),
    )
    if n := file.unpushed:
        text.append(f"  ▌ {n} line{'s' * (n != 1)} not pushed", palette().unpushed_bar)
    return text


# How a diff's lines start, colored as git does: a hunk's header, its +, - and git's notes.
LINE_STYLES = {"@@": "cyan", "+": "bold green", "-": "bold red", "\\": "dim"}


# What's said on the PR itself, not on a line: the first "file" of the view, its comments
# boxes like those on lines.
CONVERSATION = File("", ())


@dataclass(frozen=True)
class Said:
    """A comment, a box of its own: on a line, yours not posted yet (``mine``, from before
    comments went out as you saved them), one the agent proposes, or one in a review thread
    on GitHub (``thread``, to reply in; ``reply`` if it isn't the thread's first); or on
    the PR itself (no ``path``): a comment, or a review's text. ``yours`` if you wrote it,
    to change it or delete it there; ``kind`` says which GitHub has it as."""

    path: str
    line: int  # 0: on no line of this diff (outdated)
    side: str
    who: str
    text: str
    source: str  # "you", "agent", "github"
    key: str  # which it is, to open or close it
    resolved: bool = False
    mine: DraftComment | None = None
    start: int | None = None  # on several lines: the first (line is the last)
    thread: str = ""
    reply: bool = False
    yours: bool = False
    id: str = ""  # on GitHub
    at: str = ""  # when it was written (ISO)
    kind: str = ""  # on GitHub: "thread" (on lines), "comment" or "review" (on the PR)
    note: str = ""  # a review's state: "approved", ...


@dataclass(frozen=True)
class Row:
    """A line of the view: a file's, one of its diff lines, a comment's, or a note."""

    kind: str  # "file", "line", "said", "note", "gap"
    text: Text
    file: int  # which file it's in
    line: Line | None = None
    said: Said | None = None
    gap: Gap | None = None  # lines left out, which space shows (on a hunk's header, say)
    step: int = 0  # which of them: STEP more down (1), up (-1), or all that's left (0)

    def key(self) -> tuple:
        """What it shows, to find it again once the rows change (a comment by its key:
        rewriting it doesn't make it another)."""
        said = self.said.key if self.said else None
        gap = (self.gap.at, self.step) if self.gap else None
        return (self.kind, self.file, self.line, said, gap)


class _Around(NamedTuple):
    """A file's gaps, as shown: how many of their lines, from the top and from the bottom
    (by where they are), and the file as it is in the PR, once read (None until then)."""

    shown: Mapping[int, tuple[int, int]]
    source: str | None


STEP = 20  # lines a gap's ▼ or ▲ shows more of, as on GitHub
ARROWS = {1: "▼", -1: "▲", 0: "▲▼"}  # a gap's rows: down, up, or all of it
WHOLE = sys.maxsize  # shown from the top: all of a gap's lines (e)


def said(
    mine: Sequence[DraftComment],
    proposed: Sequence[dict],
    threads: Sequence[dict] = (),
    proposed_at: str = "",
    conversation: Sequence[PRComment] = (),
) -> list[Said]:
    """Your comments, the agent's proposed ones (``proposed_at``), the PR's review threads
    on GitHub, and what's said on the PR itself."""
    yours = [_yours(comment) for comment in mine]
    theirs = [
        Said(str(c["path"]), int(c["line"]), "RIGHT", "agent", str(c.get("body") or ""),
             "agent", f"agent:{i}", at=proposed_at)
        for i, c in enumerate(proposed)
        if c.get("path") and c.get("line")
    ]  # fmt: skip
    on_github = [said for thread in threads if thread.get("path") for said in _thread(thread)]
    return yours + theirs + on_github + [_on_pr(comment) for comment in conversation]


def moved(comments: Sequence[Said], changes: str) -> list[Said]:
    """What's said on lines of the PR as on GitHub, on those lines where they are after the
    commits not pushed yet (``changes``, a diff with no context): on none (outdated) if the
    commits changed them. Those on the base's lines (LEFT) stay put."""
    where = mover(changes)

    def move(said: Said) -> Said:
        if not said.path or said.side != "RIGHT" or not said.line:
            return said
        line = where(said.path, said.line)
        start = where(said.path, said.start) if said.start and line else 0
        return replace(said, line=line, start=start or None)

    return [move(said) for said in comments]


def _on_pr(comment: PRComment) -> Said:
    """A comment on the PR itself, or a review's text."""
    return Said("", 0, "", comment.author, comment.body, "github", f"pr:{comment.id}",
                yours=comment.mine, id=comment.id, at=comment.at, kind=comment.kind,
                note=VERDICTS.get(comment.state, ""))  # fmt: skip


def _yours(comment: DraftComment) -> Said:
    start = comment.start_line if comment.start_line != comment.line else None
    where = (comment.path, comment.line, comment.side)
    key = f"you:{comment.id}"
    return Said(*where, "you", comment.body, "you", key, mine=comment, start=start,
                at=comment.created_at)  # fmt: skip


def _thread(thread: dict) -> list[Said]:
    """A review thread on GitHub: a box for each of its comments, in order."""
    where = (str(thread["path"]), int(thread.get("line") or 0), str(thread.get("side") or "RIGHT"))
    return [
        Said(*where, comment.get("author") or "?", comment.get("body") or "", "github",
             f"github:{thread.get('id')}:{i}", resolved=bool(thread.get("resolved")),
             thread=str(thread.get("id")), reply=i > 0, yours=bool(comment.get("by_user")),
             id=str(comment.get("id") or ""), at=str(comment.get("at") or ""), kind="thread")
        for i, comment in enumerate(thread["comments"])
    ]  # fmt: skip


def rows(
    files: Sequence[File],
    opened: set[int],
    comments: Sequence[Said],
    shut: set[str] = frozenset(),
    width: int = BOX_WIDTH,
    *,
    revealed: Mapping[tuple[int, int], tuple[int, int]] | None = None,
    sources: Mapping[str, str] | None = None,
) -> list[Row]:
    """The view's lines: each file's, then, if it's opened, its lines and their comments
    (those in ``shut`` as a line each; the others in boxes ``width`` wide), and the rows of
    each gap around its hunks, with as many of its lines as ``revealed`` says (by (file,
    where the gap is): how many from its top, and from its bottom), from ``sources`` (the
    files as they are in the PR, by path)."""
    out: list[Row] = []
    for index, file in enumerate(files):
        on_file = [c for c in comments if c.path == file.path]
        out.append(Row("file", _file_text(file, index in opened, on_file), index))
        if index in opened:
            shown = {at: n for (i, at), n in (revealed or {}).items() if i == index}
            around = _Around(shown, (sources or {}).get(file.path))
            out += _file_rows(index, file, on_file, shut, width, around)
    return out


def _file_text(file: File, opened: bool, comments: list[Said]) -> Text:
    if not file.path:  # the conversation
        text = Text.assemble(("▾ " if opened else "▸ ", "dim"), ("Conversation", "bold"))
        text.append("  on the PR" if comments else "  nothing said on the PR yet", style="dim")
        text.append("  · c writes on it", style="dim")
    else:
        text = file_line(file, opened)
    if comments:
        text.append(f"  ✎ {len(comments)}", style="yellow")
    return text


def _file_rows(
    index: int, file: File, comments: list[Said], shut: set[str], width: int, around: _Around
) -> list[Row]:
    if not file.path:  # the conversation: its comments, oldest first
        return [row for comment in comments for row in _said_rows(index, comment, shut, width)]
    if file.generated:
        return [Row("note", Text("  generated, not shown", style="dim"), index)]
    out: list[Row] = []
    numbered = _numbered_lines(file, palette())
    left_out = {gap.at: gap for gap in gaps(file)}
    under: dict[tuple[int, str], list[Said]] = {}
    for comment in comments:
        under.setdefault((comment.line, comment.side), []).append(comment)
    for at, line in enumerate(file.lines):
        if gap := left_out.get(at):  # its header: the gap's rows, with it
            out += _gap_rows(index, file, gap, Row("line", numbered[at], index, line), around)
        else:
            out.append(Row("line", numbered[at], index, line))
        for comment in under.get(line.target(), ()):
            out += _said_rows(index, comment, shut, width)
    if end := left_out.get(len(file.lines)):  # after the last hunk: its row, then its lines
        out += _gap_rows(index, file, end, None, around)
    placed = {line.target() for line in file.lines}
    for comment in (c for c in comments if (c.line, c.side) not in placed):
        out += _said_rows(index, comment, shut, width, where=True)
    return out


def _gap_rows(index: int, file: File, gap: Gap, header: Row | None, around: _Around) -> list[Row]:
    """A gap's rows (see _expanders), and its lines shown: from its top, above them; from
    its bottom, under them. With all of them shown, its hunk's header (``header``) is a
    line again. Once the file's read, nothing after a last hunk that ends it."""
    source = around.source.splitlines() if around.source is not None else None
    size = gap.size_in(source) if source is not None else gap.size
    if size == 0 and source is not None:
        return []  # the last hunk is the end of the file
    down, up = around.shown.get(gap.at, (0, 0)) if source is not None else (0, 0)
    if size is not None:
        down = min(down, size)
        up = min(up, size - down)
    top = _gap_lines(index, file, gap, around.source, 0, down)
    bottom = _gap_lines(index, file, gap, around.source, size - up, None) if up else []
    if size is not None and down + up == size:
        return [*top, *bottom, *([header] if header else [])]
    left = None if size is None else size - down - up
    return [*top, *_expanders(index, gap, header.line if header else None, left), *bottom]


def _gap_lines(
    index: int, file: File, gap: Gap, source: str | None, start: int, end: int | None
) -> list[Row]:
    """A gap's lines shown, from its ``start``-th to before its ``end``-th."""
    if source is None or start == end:
        return []
    words = colored_source(file.path, source, palette().code)
    lines = gap.lines(source.splitlines(), start, end)
    return [Row("line", _numbered(line, words[line.new - 1]), index, line) for line in lines]


def _expanders(index: int, gap: Gap, header: Line | None, left: int | None) -> list[Row]:
    """A gap's rows, as on GitHub: ``▼`` for STEP more lines down from above it, ``▲`` for
    STEP more up from the hunk under it (with its header). One for all that's left, once
    that's STEP at most; at the top of the file, only ``▲``; after the last hunk, ``▼``."""

    def row(step: int) -> Row:
        line = header if step <= 0 else None
        return Row("gap", _gap_text(line, step, left), index, line, gap=gap, step=step)

    if left is not None and left <= STEP:
        return [row(0)]
    if header is None:
        return [row(1)]
    return [row(-1)] if gap.first == 1 else [row(1), row(-1)]


def _gap_text(header: Line | None, step: int, left: int | None) -> Text:
    """``▲  20 of 397 lines (space)  @@ -398,21 +398,30 @@ class Service:``, what's left
    out first (a long header runs off a narrow pane); ``▲▼  12 lines (space)`` for all of
    them; after the last hunk, until the file's read, ``▼  more of the file (space)``. The
    arrows over the line numbers, as on GitHub, bold on a shade of their own."""
    arrow = ARROWS[step]
    chip = f"bold {LINE_STYLES['@@']} on {palette().expander}"
    text = Text().append(f"{arrow:^{len(INDENT) - 2}}", chip).append("  ")
    if left is None:
        text.append("more of the file")
    elif step == 0:
        text.append(f"{left} line{'s' if left != 1 else ''}")
    else:
        text.append(f"{STEP} of {left} lines")
    text.append(" (space)", "dim")
    if header:
        text.append("  ").append(header.text.expandtabs(TAB), LINE_STYLES["@@"])
    return text


def color_ahead(files: Sequence[File]) -> None:
    """Color the files' lines before they're laid out, as many as the caches keep. In a
    thread: Pygments takes about a second for a 50-file diff, and every file starts open."""
    colors = palette()
    for file in files[:_NUMBERED]:
        _numbered_lines(file, colors)
    for file in files[_NUMBERED:CACHED_FILES]:
        highlighted(file, colors.code)


_NUMBERED = 64


@lru_cache(maxsize=_NUMBERED)
def _numbered_lines(file: File, colors: Palette) -> tuple[Text, ...]:
    """Each of the file's lines numbered and colored: made once for each file and theme,
    not each time the rows are laid out again (a comment, a file or a gap opened)."""
    colored = highlighted(file, colors.code)
    return tuple(_numbered(line, words) for line, words in zip(file.lines, colored, strict=True))


def _numbered(line: Line, words: Text | None = None) -> Text:
    """A diff line with its numbers (in the base, and in the PR's version), a bar after
    them if the agent changed it (not pushed yet): its +, - or space, then its code, in
    ``words``' colors if it has them (its language's). A hunk's header and git's notes,
    as git colors them. (The green, red or blue behind a line is the view's: see
    DiffView.render_line.)"""
    gutter = Text(f"{line.old or '':>5}{line.new or '':>5}", style="dim")
    gutter.append("▌ " if line.unpushed else "  ", palette().unpushed_bar)
    style = LINE_STYLES.get(line.kind, "")
    if line.kind not in ("+", "-", " "):
        return gutter.append(line.text.expandtabs(TAB), style)
    # The code bright, as a list's titles are: what's read here (the theme's own text
    # color reads dimmed on the green and red). What its language marks, colored.
    words = words.copy() if words is not None else Text(code(line))
    words.stylize_before(palette().name)
    return gutter.append(line.text[:1], style).append_text(words)


INDENT = " " * 12  # under the code, past the line numbers


def widest(files: Sequence[File]) -> int:
    """How wide the files' lines are: their longest, numbered (each file's, opened or not).
    (A comment's box takes the width there is: see DiffView._box_width.)"""
    longest = (cell_len(line.text.expandtabs(TAB)) for f in files for line in f.lines)
    return len(INDENT) + max(longest, default=0)


_COLORS = {"you": "yellow", "agent": "magenta", "github": "cyan"}


def _said_rows(
    index: int, said: Said, shut: set[str], width: int, *, where: bool = False
) -> list[Row]:
    """A comment under its line: in a box, or (shut) a line saying who and how it starts."""
    texts = [_shut_line(said, where)] if said.key in shut else _box(said, where, width)
    return [Row("said", text, index, said=said) for text in texts]


def _title(said: Said, where: bool) -> str:
    """Who wrote it and when, and what else to know: ``alice · 3h ago · reply · resolved``,
    ``agent, proposed · now``, ``you · lines 4–9`` (and where, if it isn't on a line here)."""
    title = "agent, proposed" if said.source == "agent" else said.who
    title += " (you)" if said.yours else ""
    notes = [ago(said.at)] if said.at else []
    notes += [f"lines {said.start}–{said.line}"] if said.start else []
    notes += [said.note] if said.note else []
    notes += ["reply"] if said.reply else []
    notes += ["resolved"] if said.resolved else []
    notes += [_where(said)] if where else []
    return " · ".join([title, *notes])


def _where(said: Said) -> str:
    return f"line {said.line}, not in the diff" if said.line else "outdated"


def _shut_line(said: Said, where: bool) -> Text:
    """A shut box: its top line, who wrote it and when, and how it starts."""
    color = _COLORS[said.source]
    return Text.assemble(
        (f"{_indent(said)}╶─ ▸ ", color),
        (_title(said, where), f"bold {color}"),
        (" ─ ", color),
        (_short(said.text), "dim" if said.resolved else ""),
        (" ─╴", color),
    )


def _short(text: str, width: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _box(said: Said, where: bool, width: int) -> list[Text]:
    """The comment in a box (see purr.tui.boxes): its title (who wrote it, when) on the
    top border, all of it in its color (yours, the agent's, GitHub's), resolved or not."""
    title = f"▾ {_title(said, where)}"
    return comment_box(title, said.text, _COLORS[said.source], width, _indent(said))


def _indent(said: Said) -> str:
    """On a line, under the code (a reply too: its title says so); on the PR, none."""
    return INDENT if said.path else ""


def first_opened(files: Sequence[File], comments: Sequence[Said]) -> set[int]:
    """The files opened at first: every one, and the conversation if something's in it."""
    commented = {c.path for c in comments}
    return {i for i, file in enumerate(files) if file.path or file.path in commented}
