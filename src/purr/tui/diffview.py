"""The diff (``d``): a PR's diff in the PR list's place, to read line by line, ask
about and comment on, next to the PR's conversation (see DiffPane.fit);
``esc`` or ``d`` closes it.

Files start opened: ``space`` opens or closes the one the cursor's in. ``e`` opens all
of them (the conversation too); again, shows them whole (the lines around the changes
too); again, closes them. ``n``/``p`` go to the next or previous change (a file, or an
opened file's hunk).
``shift+↑``/``shift+↓`` (or ``ctrl+space`` and moving) select lines;
``enter`` asks the agent about them (or the line under the cursor), in the PR's
conversation. ``c`` writes a comment on them, or rewrites yours under the cursor,
and ``x`` removes it.

Yours go to GitHub as you save them. The comments the agent proposes show too,
and the PR's review threads on GitHub: each in a box under its line, which ``space``
closes to a line (resolved threads start that way) and opens again.

Lines added and removed have a green or red background, under their code in its
language's colors (see purr.tui.code). With commits the agent made that aren't pushed
yet, the diff is the PR as it'll be once they are, and the lines they changed have a
blue one, with a bar beside them; ``u`` shows only those, and the hunks they're in.
Where a hunk starts, and the lines left out, a band across the row (grey, a little
toward the text) shows them at a glance. The hunk the cursor's in is a little lighter
(darker, in a light theme), to the end. The rows are laid out in purr.tui.diffrows.

What the diff leaves out around its hunks (see purr.diff.gaps) has rows, as on GitHub
(see purr.tui.diffrows._expanders): ``space`` on ``▼`` shows 20 more of those lines down
from the hunk above, on ``▲`` (the next hunk's header) 20 more up from it, and on a row
for the last 20 or fewer, all of them, from the file as it is in the PR. ``e`` shows them
all, and hides them again. They can be asked about, not commented on: GitHub takes
comments only on the diff's lines.

The code is a column as wide as the diff's widest line (80 to 120 columns), in the
middle of a view wider than that. With the room, the files are in a tree at its left
(see purr.tui.filelist): a click goes to one. ``tab`` goes to the conversation, and
back.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache, partial
from typing import TYPE_CHECKING, cast

from rich.color import Color as RichColor
from rich.segment import Segment
from rich.style import Style
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.color import Color
from textual.containers import Horizontal, Vertical
from textual.geometry import Size
from textual.message import Message
from textual.screen import ModalScreen
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Label

from purr.diff import File, Gap, Line, gaps, mover, parse
from purr.jobs import PurrError, Request
from purr.messages import (
    DeleteGitHubComment,
    DropProposedComment,
    EditGitHubComment,
    EditPRComment,
    EditProposedComment,
    GetFile,
    GetReviewThreads,
    PostLineComment,
    PostPRComment,
    PRDiff,
    RemoveComment,
    ReplyToThread,
    SaveComment,
)
from purr.models import PR, DraftComment, PRRef, Quote
from purr.tui.boxes import BOX_WIDTH
from purr.tui.code import colored_source
from purr.tui.dialogs import ConfirmScreen
from purr.tui.diffrows import (
    CONVERSATION,
    INDENT,
    STEP,
    WHOLE,
    Row,
    Said,
    color_ahead,
    first_opened,
    moved,
    rows,
    said,
    widest,
)
from purr.tui.filelist import FileList
from purr.tui.keyhelp import KEYS
from purr.tui.keys import pane_keys
from purr.tui.prompt import PromptArea
from purr.tui.scrolling import glide_to, going_to
from purr.tui.theme import palette
from purr.tui.working import Working
from purr.unpushed import mark_unpushed, only_unpushed

if TYPE_CHECKING:
    from purr.tui.app import PurrApp


def _diff_title(pr: PR, diff: PRDiff, only: bool = False) -> str:
    """``Diff #6756``, and what's in it that isn't on GitHub yet, if anything (``only``
    that)."""
    if not diff.unpushed:
        return f"Diff #{pr.number}"
    if only:
        return f"Diff #{pr.number} · only what's not pushed yet"
    if not diff.commits:
        return f"Diff #{pr.number} · rebased, not pushed yet"
    commits = f"{diff.commits} commit{'s' * (diff.commits != 1)}"
    return f"Diff #{pr.number} · with {commits} not pushed yet"


def _files(diff: PRDiff, only: bool = False) -> tuple[File, ...]:
    """The diff's files, the lines the agent changed marked (if it changed any); ``only``
    those, and the hunks they're in."""
    files = parse(diff.diff)
    if diff.unpushed:
        agents = diff.moved if diff.agents is None else diff.agents
        marked = mark_unpushed(files, agents, diff.pr_changes)
        files = only_unpushed(marked) if only else marked
    color_ahead(files)  # they all start open (in a thread: see DiffPane.show)
    return files


_SELECT = Binding.Group("Select", compact=True)


class DiffView(ScrollView, can_focus=True):
    """The diff's lines, a cursor on one, and a selection; long lines scroll sideways.

    ``shift+↑``/``shift+↓`` select, as in most editors; ``ctrl+space`` sets a mark that
    moving selects from, as in Emacs. ``esc`` (or ``ctrl+g``) lets the selection go.
    """

    _on_comment = False  # the cursor's on a comment (the footer says what r does there)

    class NeedsFiles(Message):
        """Gaps' lines are wanted, and they come from the files as they are in the PR: read
        them (into ``sources``), then :meth:`reveal` more of the one gap ``at`` (the first
        file's, ``step`` as its row's), or, with none, :meth:`reveal_all`."""

        def __init__(self, files: Sequence[int], at: int | None = None, step: int = 0):
            super().__init__()
            self.files, self.at, self.step = files, at, step

    class Placed(Message):
        """The cursor's on a row: another one, or the rows were laid out again."""

    COMPONENT_CLASSES = {"diff-view--cursor", "diff-view--selected"}
    TAKES_OVER = {"next_alert", "command_palette"}  # the app's ctrl+n/p: they move here
    DEFAULT_CSS = """
    DiffView { width: 1fr; height: 1fr; }
    DiffView > .diff-view--cursor { background: $accent 15%; color: $accent; }
    DiffView > .diff-view--selected { background: $accent 10%; }
    """
    BINDINGS = [
        Binding("up,k,ctrl+p", "move(-1)", "Up", show=False),
        Binding("down,j,ctrl+n", "move(1)", "Down", show=False),
        Binding("pageup,alt+v", "page(-1)", "Page up", show=False),  # alt+v, ctrl+v: as in Emacs
        Binding("pagedown,ctrl+v", "page(1)", "Page down", show=False),
        Binding("home", "move(-1000000)", "Top", show=False),
        Binding("end", "move(1000000)", "Bottom", show=False),
        Binding("shift+up", "select(-1)", "Select up", key_display="⇧↑", group=_SELECT),
        Binding("shift+down", "select(1)", "Select down", key_display="⇧↓", group=_SELECT),
        Binding("ctrl+space,ctrl+@", "mark", "Mark", show=False),
        Binding("escape,ctrl+g", "unselect", "Unselect"),  # only while selecting
        Binding("space", "toggle_here", "Open/close"),
    ]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.load(())

    def load(self, files: Sequence[File]) -> None:
        """Another diff: nothing opened, said or selected yet."""
        self.files = files
        self._widest = widest(files)  # the code's column: this wide, as files open or not
        self.opened: set[int] = set()
        self.comments: list[Said] = []
        self.shut: set[str] = set()  # the comments shown as a line (resolved ones, at first)
        self._known: set[str] = set()  # the comments seen so far
        self.cursor = 0
        self._here = (0, 0)  # the rows the cursor's on: its row, or a comment's box
        self._hunk: tuple[int, int] | None = None  # the rows of the hunk it's in, if any
        self._anchor: int | None = None
        self.marking = False  # the anchor's a mark (ctrl+space): moving keeps selecting
        self._rows: list[Row] = []
        self._strips: dict[int, Strip] = {}
        # The gaps' lines shown, by (file, where it is): how many from its top, its bottom.
        self.revealed: dict[tuple[int, int], tuple[int, int]] = {}
        self.sources: dict[str, str] = {}  # the files as they are in the PR, once read

    def show(self, comments: list[Said], opened: set[int] | None = None) -> None:
        """Lay the rows out again: other comments, other files opened. The cursor stays
        on the line it was on (or its file); a selection goes."""
        here = self.current()
        self.comments = comments
        new = [c for c in comments if c.key not in self._known]
        self.shut |= {c.key for c in new if c.resolved}
        self._known |= {c.key for c in new}
        if opened is not None:
            self.opened = opened
        self._laid_out_at = self._box_width()
        self._rows = rows(
            self.files, self.opened, comments, self.shut, self._laid_out_at,
            revealed=self.revealed, sources=self.sources,
        )  # fmt: skip
        self._strips.clear()
        width = max((row.text.cell_len for row in self._rows), default=0)
        self.virtual_size = Size(width, len(self._rows))
        self.anchor, self.marking = None, False
        self._place(self._find(here))  # where you're looking stays: no jump to the cursor
        self.refresh_bindings()  # what e does next

    def _box_width(self) -> int:
        """Comments' boxes: the same width, all of them, as wide as the view leaves for one
        under the code (BOX_WIDTH at most)."""
        room = self.size.width - len(INDENT) - 2  # past the line numbers, a scrollbar
        return max(40, min(BOX_WIDTH, room)) if self.size.width else BOX_WIDTH

    def on_resize(self) -> None:
        """Wider or narrower (z, the terminal): the boxes laid out again, to fit."""
        if self._rows and self._box_width() != self._laid_out_at:
            self.show(self.comments)

    def current(self) -> Row | None:
        return self._rows[self.cursor] if 0 <= self.cursor < len(self._rows) else None

    def _find(self, row: Row | None) -> int:
        """Where a row is now; if it's gone (a comment removed), the row now where it was,
        if that's in the same file, else the file's."""
        if row is None:
            return 0
        same = next((i for i, r in enumerate(self._rows) if r.key() == row.key()), None)
        if same is not None:
            return same
        here = min(self.cursor, len(self._rows) - 1)
        return here if here >= 0 and self._rows[here].file == row.file else self._file_row(row.file)

    def _file_row(self, file: int) -> int:
        return next((i for i, r in enumerate(self._rows) if r.file == file), 0)

    # -- Opening and closing -------------------------------------------------------

    def toggle(self, file: int) -> None:
        self.show(self.comments, self.opened ^ {file})
        self._move_to(self._file_row(file))

    def action_toggle_here(self) -> None:
        """Open or close the comment under the cursor, or the gap (lines left out), or else
        the file it's in."""
        row = self.current()
        if row and row.said:
            self.toggle_said(row.said)
        elif row and row.gap:
            self.expand(row)
        elif row:
            self.toggle(row.file)

    def expand(self, row: Row) -> None:
        """More of a gap's lines, as its row says (see diffrows._expanders); the file's read
        first, the first time."""
        if row.gap is None:
            return
        if self.files[row.file].path in self.sources:
            self.reveal(row.file, row.gap.at, row.step)
        else:
            self.post_message(self.NeedsFiles([row.file], row.gap.at, row.step))

    def reveal(self, file: int, at: int, step: int = 0) -> None:
        """STEP more of the gap's lines, down from its top (``step`` 1) or up from its
        bottom (-1), or all of them (0), its row staying where it is on the screen. With
        all of them shown, the cursor's on the first that came in, where the row was."""
        where = self._gap_row(file, at, step)
        on_screen = (self.cursor if where is None else where) - round(self.scroll_offset.y)
        down, up = self.revealed.get((file, at), (0, 0))
        more = {1: (down + STEP, up), -1: (down, up + STEP)}
        self.revealed[(file, at)] = more.get(step, (WHOLE, up))
        self.show(self.comments)
        first = next(gap.first for gap in gaps(self.files[file]) if gap.at == at) + down
        now = self._gap_row(file, at, step)
        now = self._gap_row(file, at) if now is None else now  # what's left, in one
        now = self._line_row(file, first) if now is None else now
        if now is None:  # read, the file ends with the last hunk
            self.notify("That's the end of the file.")
            return
        self._place(now)
        # Once the view's taken its new height (until then, it can't scroll that far).
        self.call_after_refresh(self.scroll_to, y=max(now - on_screen, 0), animate=False)

    def _gap_row(self, file: int, at: int, step: int | None = None) -> int | None:
        """Where a gap's row is (the one for ``step``), if it has one."""
        found = (
            i
            for i, r in enumerate(self._rows)
            if r.gap and (r.file, r.gap.at) == (file, at) and step in (None, r.step)
        )
        return next(found, None)

    def _line_row(self, file: int, new: int) -> int | None:
        """Where a line shown from a gap is, by its number in the PR."""
        found = (
            i
            for i, r in enumerate(self._rows)
            if r.file == file and r.line and r.line.outside and r.line.new == new
        )
        return next(found, None)

    def toggle_said(self, said: Said) -> None:
        self.shut ^= {said.key}
        self.show(self.comments)
        self._move_to(next(i for i, r in enumerate(self._rows) if r.said == said))

    def toggle_all(self) -> None:
        """Open every file; with all of them open, show them whole (every gap's lines, the
        files read first); whole, close them all, and hide the gaps' lines again."""
        everything = set(range(len(self.files)))
        if self.opened != everything:
            self.show(self.comments, everything)
        elif hidden := self._hidden():
            if unread := sorted({f for f, _ in hidden if self.files[f].path not in self.sources}):
                self.post_message(self.NeedsFiles(unread))
            else:
                self.reveal_all()
        else:
            self.revealed = {}
            self.show(self.comments, set())

    def e_does(self) -> str:
        """What e does next, for the key bar."""
        if self.opened != set(range(len(self.files))):
            return "Open all"
        return "Whole files" if self._hidden() else "Close all"

    def reveal_all(self) -> None:
        """Every gap's lines: the files whole."""
        everything = ((i, gap.at) for i, file in enumerate(self.files) for gap in gaps(file))
        self.revealed = dict.fromkeys(everything, (WHOLE, 0))
        self.show(self.comments)

    def _hidden(self) -> set[tuple[int, int]]:
        """The gaps with lines not shown yet, as (file, where it is). (Whole, one whose file
        couldn't be read counts as shown.)"""
        return {
            (i, gap.at)
            for i, file in enumerate(self.files)
            for gap in gaps(file)
            if self._left_out(i, gap)
        }

    def _left_out(self, file: int, gap: Gap) -> bool:
        down, up = self.revealed.get((file, gap.at), (0, 0))
        source = self.sources.get(self.files[file].path)
        size = gap.size_in(_split(source)) if source is not None else gap.size
        return down < WHOLE and (size is None or down + up < size)

    # -- Moving and selecting ------------------------------------------------------

    def next_change(self, step: int) -> None:
        """The cursor to the next (or previous) change: a file's line or, in an opened file,
        a hunk's ``@@`` line; brought near the top, with what follows it in view."""
        starts = [i for i, row in enumerate(self._rows) if _starts_a_change(row)]
        later = [i for i in starts if (i - self.cursor) * step > 0]
        if not later:
            return
        self._go(min(later) if step > 0 else max(later), glide=True)
        top, height = round(going_to(self)), self.size.height
        if not top <= self.cursor < top + height // 2:  # not in the view's upper half
            glide_to(self, self.cursor - 1)

    def action_move(self, step: int) -> None:
        """Up or down a row; a comment's box is one, however many lines it takes."""
        first, last = self._unit(self.cursor)
        self._go(last + step if step > 0 else first + step, glide=True)

    def _unit(self, index: int) -> tuple[int, int]:
        """The rows moved over together: a comment's box (its rows are together), else the
        row itself."""
        said = self._rows[index].said if 0 <= index < len(self._rows) else None
        first = last = index
        while said and first > 0 and self._rows[first - 1].said == said:
            first -= 1
        while said and last + 1 < len(self._rows) and self._rows[last + 1].said == said:
            last += 1
        return first, last

    def action_page(self, step: int) -> None:
        self._go(self.cursor + step * max(self.size.height - 1, 1), glide=True)

    def action_select(self, step: int) -> None:
        """Select up or down a line of code (over comments), in the file the cursor's in."""
        if self.anchor is None:
            self.anchor = self.cursor
        self._move_to(self._next_line(step), glide=True)

    def _next_line(self, step: int) -> int:
        """The next line of code that way, in the cursor's file; where it is, if none."""
        here = self.current()
        rows = range(self.cursor + step, -1 if step < 0 else len(self._rows), step)
        lines = (i for i in rows if self._rows[i].line and here and self._rows[i].file == here.file)
        return next(lines, self.cursor)

    def action_mark(self) -> None:
        """Set the mark here (moving selects from it), or let it go."""
        self.marking = self.anchor is None
        self.anchor = self.cursor if self.marking else None
        self.refresh()

    @property
    def anchor(self) -> int | None:
        """Where the selection starts (the cursor's its other end); None: there's none."""
        return self._anchor

    @anchor.setter
    def anchor(self, line: int | None) -> None:
        if (line is None) != (self._anchor is None):
            self.refresh_bindings()  # esc: unselect while selecting, else close
        self._anchor = line

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        # Nothing selected, esc is the pane's: it closes the diff.
        return self.anchor is not None if action == "unselect" else True

    def action_unselect(self) -> None:
        self.anchor, self.marking = None, False
        self.refresh()

    def to_file(self, path: str) -> None:
        """The cursor on a file's line, in view, if the diff has it."""
        index = next((i for i, file in enumerate(self.files) if file.path == path), None)
        if index is not None:
            self._go(self._file_row(index))

    def _go(self, index: int, *, glide: bool = False) -> None:
        """Move, letting a selection go, unless it's from a mark."""
        if not self.marking:
            self.anchor = None
        self._move_to(index, glide=glide)

    def _move_to(self, index: int, *, glide: bool = False) -> None:
        """The cursor to a row (a box's first, if it's in one), and all of it into view:
        gliding there, for keys that move it (see purr.tui.scrolling)."""
        self._place(index)
        self._into_view(*self._here, glide=glide)

    def _place(self, index: int) -> None:
        """The cursor on a row (a box's first, if it's in one), wherever the view is."""
        index = min(max(index, 0), max(len(self._rows) - 1, 0))
        self._here = self._unit(index)
        self.cursor = self._here[0]
        self._hunk = _hunk_around(self._rows, self.cursor)
        self.refresh()
        on_comment = bool(self._rows and self._rows[self.cursor].said)
        if on_comment != self._on_comment:  # r: reply on a comment, review elsewhere
            self._on_comment = on_comment
            self.refresh_bindings()
        self.post_message(self.Placed())

    def jump_to(self, file: int) -> None:
        """A file opened, the cursor on its line, at the top of the view (a click in the
        list of files)."""
        if file not in self.opened:
            self.show(self.comments, self.opened | {file})
        if not self.marking:
            self.anchor = None
        self._place(self._file_row(file))
        # Once the file's rows are in the view's size: before, it can't scroll that far.
        self.call_after_refresh(glide_to, self, self.cursor)

    # The mouse wheel scrolls; the cursor comes along, so keys act where you look.
    def on_mouse_scroll_down(self) -> None:
        self.call_after_refresh(self._cursor_in_view)

    def on_mouse_scroll_up(self) -> None:
        self.call_after_refresh(self._cursor_in_view)

    def _cursor_in_view(self) -> None:
        """After the wheel: an out of view cursor onto the first (or last) row in view."""
        top, height = round(self.scroll_offset.y), self.size.height
        bottom = min(top + height, len(self._rows)) - 1
        if self.cursor < top:
            first, last = self._unit(top)
            self._place(first if first >= top else last + 1)
        elif height and self._here[1] > bottom:
            self._place(self._unit(bottom)[0])

    def _into_view(self, first: int, last: int, *, glide: bool = False) -> None:
        top, height = going_to(self), self.size.height
        if first < top:
            y = first
        elif height and last >= top + height:
            y = min(first, last - height + 1)
        else:
            return
        glide_to(self, y) if glide else self.scroll_to(y=y, animate=False)

    def outside_selected(self) -> bool:
        """Whether what's selected (or the line under the cursor) has lines from a gap,
        which GitHub takes no comments on."""
        return any(line.outside for line in self.selected())

    def selected(self) -> list[Line]:
        """The diff lines selected (those of the cursor's file), or else the one under it."""
        row = self.current()
        if row is None:
            return []
        if self.anchor is None:
            return [row.line] if row.line and _quotable(row.line) else []
        low, high = sorted((self.anchor, self.cursor))
        chosen = (r.line for r in self._rows[low : high + 1] if r.file == row.file)
        return [line for line in chosen if line and _quotable(line)]

    def quote(self) -> Quote | None:
        """What's selected, as a quote of the diff; None if it isn't on a line of it (one
        of the PR's the agent removed, put back, has no number of its own)."""
        row, lines = self.current(), self.selected()
        targets = [target for line in lines if (target := line.target())]
        if row is None or not targets:
            return None
        (start, start_side), (end, side) = targets[0], targets[-1]
        text = "\n".join(line.text for line in lines)
        return Quote(self.files[row.file].path, start, start_side, end, side, text)

    def on_click(self, event: events.Click) -> None:
        """A click puts the cursor on a line (shift: selects up to it); on a file's line, it
        opens or shuts the file, and on a gap's, its lines."""
        offset = event.get_content_offset(self)
        index = self.scroll_offset.y + offset.y if offset else len(self._rows)
        if index >= len(self._rows):
            return
        if event.shift and self.anchor is None:
            self.anchor = self.cursor
        (self._move_to if event.shift else self._go)(index)
        row = self._rows[index]
        if row.kind == "file" and not event.shift:
            self.toggle(row.file)
        elif row.gap and not event.shift:
            self.expand(row)

    # -- Drawing ---------------------------------------------------------------------

    def wanted(self) -> int:
        """The columns the code wants: its widest line and a little room, CODE_LEAST at
        least (room for comments' boxes) and CODE_WIDTH at most (wider lines scroll
        sideways)."""
        widest = max(self._widest, self.virtual_size.width, CODE_LEAST)
        return min(widest + COLUMN_ROOM, CODE_WIDTH)

    def column(self) -> int:
        """How wide the code is drawn: as it wants (see wanted), in the middle of a view
        wider than that. Lines wider than the view scroll sideways, from its left edge."""
        return min(self.size.width, self.wanted())

    def render_line(self, y: int) -> Strip:
        index = self.scroll_offset.y + y
        width = self.size.width
        if index >= len(self._rows):
            return Strip.blank(width, self.rich_style)
        # The view's colors under the line's own, green or red behind a line added or
        # removed (lighter in the cursor's hunk); the cursor's, or the selection's, across
        # the whole column, faint, and a bar in the cell before the row.
        style = self.rich_style + self._behind(index) + self._highlight(index)
        x, column = self.scroll_offset.x, self.column()
        row = self._strip(index).apply_style(style).crop_extend(x, x + column - LEAD, style)
        row = Strip.join([self._lead(index, style), row])
        if column == width:
            return row
        left = (width - column) // 2
        right = width - left - column
        blank = self.rich_style
        return Strip.join([Strip.blank(left, blank), row, Strip.blank(right, blank)])

    def _behind(self, index: int) -> Style:
        """Behind a row: green or red, if it's a line added or removed (see _changed), and
        a little lighter (darker, in a light theme) in the hunk the cursor's in."""
        changed = _changed(self._rows[index])
        first, last = self._hunk or (1, 0)
        color = changed.bgcolor or self.rich_style.bgcolor
        if not first <= index <= last or color is None:
            return changed
        return Style(bgcolor=_lifted(color, self.app.current_theme.dark))

    def _highlight(self, index: int) -> Style:
        first, last = self._here  # the cursor's row, or its box
        if first <= index <= last:
            return self._background("diff-view--cursor")
        if self._marked(index):
            return self._background("diff-view--selected")
        return Style()

    def _marked(self, index: int) -> bool:
        """Under the cursor (its row, or its box), or selected: what selected() takes,
        from where you started to the cursor, both in."""
        first, last = self._here
        if first <= index <= last:
            return True
        ends = sorted((self.anchor, self.cursor)) if self.anchor is not None else (1, 0)
        return ends[0] <= index <= ends[1]

    def _lead(self, index: int, style: Style) -> Strip:
        """The cell before a row: a bar on what enter or c would take (the cursor's row,
        its box, or what's selected); else blank."""
        if not self._marked(index):
            return Strip.blank(LEAD, style)
        bar = Style(color=self.get_component_rich_style("diff-view--cursor").color)
        return Strip([Segment(CURSOR_BAR, style + bar)], LEAD)

    def _strip(self, index: int) -> Strip:
        if index not in self._strips:
            text = self._rows[index].text
            self._strips[index] = Strip(list(text.render(self.app.console, end="")))
        return self._strips[index]

    def _background(self, component: str) -> Style:
        return Style(bgcolor=self.get_component_rich_style(component).bgcolor)


@lru_cache(maxsize=32)
def _split(source: str) -> list[str]:
    """A file's lines (e asks how many a gap has, each time the key bar's drawn)."""
    return source.splitlines()


def _quotable(line: Line) -> bool:
    """A line of the diff to ask about: one with a number, or one of the PR's the agent
    removed (put back, with none)."""
    return bool(line.target()) or line.unpushed


def _starts_a_change(row: Row) -> bool:
    """A file's line, or a hunk's: where n and p go."""
    return row.kind == "file" or _starts_a_hunk(row)


def _starts_a_hunk(row: Row) -> bool:
    """A hunk's ``@@`` (lines left out above it, or not)."""
    return row.line is not None and row.line.kind == "@@"


def _past_a_hunks_start(row: Row) -> bool:
    """A line of a hunk after its ``@@``, or a comment under one: not a file's line, nor a
    gap's or the lines it shows."""
    in_a_hunk = row.kind in ("line", "said") and not (row.line and row.line.outside)
    return in_a_hunk and not _starts_a_hunk(row)


def _hunk_around(rows: Sequence[Row], index: int) -> tuple[int, int] | None:
    """The rows of the hunk a row's in, from its ``@@`` to what's next (another hunk, the
    lines left out after it, the next file); None if it's in none."""
    first = index
    while 0 <= first < len(rows) and _past_a_hunks_start(rows[first]):
        first -= 1
    if not (0 <= first < len(rows) and _starts_a_hunk(rows[first])):
        return None
    last = first
    while last + 1 < len(rows) and _past_a_hunks_start(rows[last + 1]):
        last += 1
    return first, last


# Columns left after the code's widest line, before the view's middle is worked out.
COLUMN_ROOM = 2
LEAD = 1  # of them, the one before every row: a bar there on the cursor's, or the selection
CURSOR_BAR = "▌"
CODE_LEAST = 80  # the code's columns at least: room for comments' boxes under it
CODE_WIDTH = 120  # the code's columns at most, beside the PR's conversation

# How much lighter (darker, in a light theme) the rows of the cursor's hunk are.
HUNK_LIFT = 0.05


@lru_cache(maxsize=32)
def _lifted(color: RichColor, dark: bool) -> RichColor:
    lifted = Color.from_rich_color(color)
    return (lifted.lighten(HUNK_LIFT) if dark else lifted.darken(HUNK_LIFT)).rich_color


def _targets(files: Sequence[File]) -> set[tuple[str, int, str]]:
    """Where a comment on the files' lines can be: (path, line, side)."""
    return {(f.path, *target) for f in files for line in f.lines if (target := line.target())}


def _changed(row: Row) -> Style:
    """Green behind a line the diff adds, red behind one it removes, blue behind one the
    agent changed, not pushed yet (the theme's); a band behind where a hunk starts, and the
    lines left out (a gap's row), so you see them without the cursor's there."""
    colors = palette()
    if row.kind == "gap" or _starts_a_hunk(row):
        return Style(bgcolor=colors.band)
    if row.kind != "line" or row.line is None:
        return Style()
    if row.line.unpushed:  # one it put back, the base's, too
        return Style(bgcolor=colors.unpushed)
    if row.line.kind not in ("+", "-"):
        return Style()
    return Style(bgcolor=colors.added if row.line.kind == "+" else colors.removed)


class CommentScreen(ModalScreen[str | None]):
    """Write a comment on a line: enter saves, shift+enter (or ctrl+j) starts a new line,
    esc cancels."""

    DEFAULT_CSS = """
    CommentScreen { align: center middle; }
    #comment { width: 84; }
    #comment-body { height: 6; margin: 1 0; }
    """
    BINDINGS = [Binding("escape,ctrl+g", "cancel", "Cancel")]  # ctrl+g: as in Emacs

    def __init__(self, heading: str, body: str = ""):
        super().__init__()
        self._heading = heading  # "Your comment on src/bus.py:42"
        self._body = body

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog", id="comment"):
            yield Label(self._heading, classes="hint")
            yield PromptArea(id="comment-body")
            yield Label(
                "enter saves · shift+enter or ctrl+j new line · esc cancels · Emacs keys: "
                "ctrl+a/e/b/f, alt+b/f, ctrl+k/y…",
                classes="hint",
            )

    def on_mount(self) -> None:
        body = self.query_one(PromptArea)
        body.placeholder = "What should the author know about this line?"
        body.set_text(self._body)
        body.focus()

    @on(PromptArea.Submitted)
    def _saved(self, event: PromptArea.Submitted) -> None:
        event.stop()
        self.dismiss(event.text.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


_CHANGES = Binding.Group("Changes", compact=True)  # files, and an opened file's hunks
# Lines of the PR GitHub has, but not where they are here (see DiffPane._on_github).
_ELSEWHERE = (
    "GitHub has these lines elsewhere: the PR was rebased here, and isn't pushed yet. Push "
    "it first (a), or ask the agent about them (enter)."
)


CONVERSATION_LEAST = 60  # the PR's conversation, beside the diff: at least this wide
DIFF_LEAST = 60  # the diff, however little room there is (the CSS's min-width)
PANE_EDGES = 2  # the diff's border


class DiffPane(Vertical):
    """A PR's diff, in place of the PR list (see the module's docstring). It says when
    you ask about lines of it (Asked) and when you close it (Closed); the repo view
    decides what that does."""

    @dataclass
    class Asked(Message):
        quote: Quote

    class Closed(Message):
        pass

    BINDINGS = [
        KEYS,
        Binding("enter", "ask", "Ask"),
        Binding("c", "comment", "Comment"),
        Binding("r", "reply", "Reply"),  # on a comment on GitHub; elsewhere, the repo's r
        Binding("x", "remove", "Delete"),
        Binding("e", "toggle_all", "All"),
        Binding("u", "only_unpushed", "Not pushed"),  # with commits not pushed yet
        Binding("n", "next_change(1)", "Next change", group=_CHANGES),
        Binding("p", "next_change(-1)", "Previous change", group=_CHANGES),
        Binding("escape,d", "close", "Close"),  # selecting, esc unselects: d, then
        *pane_keys(["approve", "merge"]),
        *pane_keys(["switch_pane"], switch_pane="Conversation"),  # tab or shift+tab: the PR's pane
    ]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.pr: PR | None = None
        self._diff = PRDiff(diff="")
        self._files: tuple[File, ...] = ()
        self._only = False  # only what's not pushed yet (u)
        self._threads: list[dict] = []  # the PR's review threads on GitHub, once read

    @property
    def purr_app(self) -> "PurrApp":
        return cast("PurrApp", self.app)

    def compose(self) -> ComposeResult:
        yield Working(id="diff-working")
        with Horizontal(id="diff-body"):
            yield FileList(id="diff-files")
            yield DiffView(id="diff")

    # -- Its width, and the list of files at its left -----------------------------------

    def fit(self) -> None:
        """As wide as the code wants (see DiffView.wanted), and the list of files at its
        left (with two files or more), the PR's conversation keeping CONVERSATION_LEAST
        columns beside it. Short of
        that, the list goes first (n and p still go through the files), then the code
        narrows: its lines scroll sideways."""
        files, view = self.query_one(FileList), self.view
        room = cast(Widget, self.parent).size.width - CONVERSATION_LEAST
        code = PANE_EDGES + view.styles.scrollbar_size_vertical + view.wanted()
        several = len(view.files) > 2  # the conversation, and two files at least
        listed = files.styles.width.value if files.styles.width and several else 0
        files.display = bool(listed) and code + listed <= room
        width = int(max(min(code + listed * files.display, room), DIFF_LEAST))
        if self.styles.width is None or self.styles.width.value != width:
            self.styles.width = width

    @on(DiffView.Placed)
    def _placed(self, event: DiffView.Placed) -> None:
        view, here = self.view, self.view.current()
        self.query_one(FileList).sync(view.files, view.comments, here.file if here else 0)
        self.fit()

    @on(FileList.OptionSelected, "#diff-files")
    def _to_file(self, event: FileList.OptionSelected) -> None:
        event.stop()  # the repo view's are its list's: a PR asked about
        self.view.jump_to(int(event.option.id or 0))
        self.view.focus()

    @property
    def view(self) -> DiffView:
        return self.query_one(DiffView)

    def getting(self, pr: PR) -> None:
        """The PR's diff on its way: the pane at once, empty, a line moving till it's in
        (a rebase fetches the base first; a diff git can't make comes from GitHub). Not
        called loading: that's Textual's, and anything there makes the mouse a spinner."""
        self.pr, self._diff, self._threads, self._only = pr, PRDiff(diff=""), [], False
        self._files = ()
        self.border_title = f"Diff #{pr.number}"
        self.query_one(FileList).reset()
        self.view.load(())
        self.view.show([])
        self.query_one(Working).start(time.monotonic(), doing="Getting the diff")

    def loaded(self) -> None:
        """The diff's in (or the pane's closed): the line stops."""
        self.query_one(Working).stop()

    async def show(self, pr: PR, diff: PRDiff) -> None:
        """The PR's diff at its head (with what the agent committed that's not pushed yet),
        with what's been said on it: first, on the PR itself (the conversation), then file
        by file. Read in a thread: a big diff takes a while, and the line keeps moving."""
        self.pr, self._diff, self._threads, self._only = pr, diff, [], False
        files = await asyncio.to_thread(_files, diff)
        if self._diff is not diff:
            return  # another came meanwhile
        self.loaded()
        self._files = (CONVERSATION, *files)
        self.border_title = _diff_title(pr, diff)
        self.view.load(self._files)
        comments = await self._comments()
        self.view.show(comments, first_opened(self._files, comments))
        self.refresh_bindings()  # u, with commits not pushed yet
        self._read_threads()

    async def update(self, pr: PR, diff: PRDiff) -> None:
        """The PR's diff again, if it changed (the agent committed, or pushed): the same
        files open (and those the agent changed), the cursor on the file it was in."""
        if self.pr is None or pr.ref != self.pr.ref or diff == self._diff:
            return
        self.pr, self._diff = pr, diff
        self._only = self._only and bool(diff.unpushed)  # pushed: nothing left to show
        await self._lay_out()

    async def _lay_out(self) -> None:
        """The diff's files again (all of them, or only what's not pushed yet): the same
        files open, and those the agent changed; the cursor on the file it was in."""
        assert self.pr is not None
        diff = self._diff
        files = (CONVERSATION, *await asyncio.to_thread(_files, diff, self._only))
        comments = await self._comments(files)  # first: what follows happens at once
        if self._diff is not diff:
            return  # another came meanwhile
        self.loaded()  # it came while the pane was waiting for it
        view = self.view
        opened = {file.path for i, file in enumerate(view.files) if i in view.opened}
        here = view.current()
        path = view.files[here.file].path if here else ""
        self._files = files
        self.border_title = _diff_title(self.pr, diff, self._only)
        self.refresh_bindings()
        view.load(files)
        view.show(comments, {i for i, f in enumerate(files) if f.path in opened or f.unpushed})
        view.to_file(path)

    @on(DiffView.NeedsFiles)
    def _needs_files(self, event: DiffView.NeedsFiles) -> None:
        work = self._read_files(event.files, event.at, event.step)
        self.run_worker(work, group="file", exclusive=True)

    async def _read_files(self, wanted: Sequence[int], at: int | None, step: int = 0) -> None:
        """The files as they are in the PR (from Purr's clone: a moment), all at once, then
        the gap's lines (``at``, in the first), or every gap's. One that can't be read stays
        as it is."""
        pr, files = self.pr, self.view.files
        if pr is None:
            return
        paths = [files[file].path for file in wanted]
        read = await asyncio.gather(*(self._file_text(pr, path) for path in paths))
        texts = {path: text for path, text in zip(paths, read, strict=True) if text is not None}
        # Colored off the event loop, so laying them out takes a moment, not seconds.
        style = palette().code
        await asyncio.to_thread(lambda: [colored_source(*item, style) for item in texts.items()])
        if self.pr is not pr or self.view.files is not files:
            return  # another diff now: these aren't its files
        self.view.sources |= texts
        if at is None:
            self.view.reveal_all()
        elif paths[0] in self.view.sources:
            self.view.reveal(wanted[0], at, step)

    async def _file_text(self, pr: PR, path: str) -> str | None:
        """A file as it is in the PR; None (and a warning) if it can't be read."""
        try:
            request = GetFile(pr=pr.ref, path=path, commit=self._diff.unpushed)
            return (await self.purr_app.bus.request(request)).text
        except PurrError as e:
            self.notify(str(e), severity="warning")
            return None

    async def reload(self) -> None:
        """What's been said changed (yours, the agent's proposal)."""
        if self.pr:
            self.view.show(await self._comments())

    def _read_threads(self) -> None:
        """The PR's review threads on GitHub, read (again) in the background."""
        self.run_worker(self._load_threads(), group="threads", exclusive=True)

    async def _load_threads(self) -> None:
        """The PR's review threads on GitHub (a request away): their files open as they come,
        unless all of them are resolved."""
        assert self.pr is not None
        ref = self.pr.ref
        try:
            reply = await self.purr_app.bus.request(GetReviewThreads(pr=ref))
        except PurrError as e:
            self.notify(str(e), severity="warning")
            return
        if not self._still(ref):
            return  # another PR's diff now: these aren't its threads
        self._threads = reply.threads
        comments = await self._comments()
        if not self._still(ref):
            return
        open_on = {c.path for c in comments if c.source == "github" and not c.resolved}
        on = {i for i, file in enumerate(self._files) if file.path in open_on}
        self.view.show(comments, self.view.opened | on)

    def _still(self, ref: PRRef) -> bool:
        """Whether it's still this PR's diff: an answer can come after you've moved on."""
        return self.pr is not None and self.pr.ref == ref

    async def _comments(self, files: Sequence[File] | None = None) -> list[Said]:
        """Yours on this commit, those the agent proposes posting, the PR's threads, and
        what's said on the PR itself (with its details): showing only what's not pushed
        yet, those on its lines (of ``files``, those shown)."""
        found = await self._all_comments()
        if not self._only:
            return found
        shown = _targets(files or self._files)
        return [c for c in found if not c.path or (c.path, c.line, c.side) in shown]

    async def _all_comments(self) -> list[Said]:
        assert self.pr is not None
        store = self.purr_app.purr.store
        head = self.pr.head_sha
        mine = [c for c in await store.draft_comments(self.pr.ref) if c.head_sha == head]
        actions = await store.pending_actions(self.pr.ref)
        proposed = actions[0].payload.get("comments") or [] if actions else []
        at = actions[0].created_at if actions else ""
        details = self.purr_app.details.get(self.pr)
        conversation = details.conversation if details else ()
        found = said(mine, proposed, self._threads, at, conversation)
        return moved(found, self._diff.moved) if self._diff.moved else found

    async def action_repo(self, action: str) -> None:
        await self.purr_app.main.repo.run_action(action)

    # What works on the diff's lines: not while it's on its way (nothing there yet).
    _ON_LINES = {"ask", "comment", "reply", "remove", "toggle_all", "only_unpushed", "next_change"}

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in self._ON_LINES and not self._files:
            return False
        if parameters == ("approve",):
            return bool(self.purr_app.main.repo.a_does())
        if action == "reply":  # on a comment on GitHub; elsewhere r reviews (the repo's)
            row = self.view.current()
            return bool(row and row.said and row.said.source == "github")
        if action == "only_unpushed":
            return bool(self._diff.unpushed)
        return True

    def action_reply(self) -> None:
        """r on a comment on GitHub: your answer, starting with its words quoted (as
        GitHub's quote reply does), posted when you save it: in its thread, or on the PR."""
        row = self.view.current()
        if not (self.pr and row and row.said):
            return
        said = row.said
        quote = quoted(said.text)
        if said.path:
            heading = f"Your reply on GitHub, to {said.who} on {said.path}:{said.line}"
            self._write(CommentScreen(heading, quote), partial(self._reply, said))
        else:
            heading = f"Your comment on the PR, to {said.who}"
            self._write(CommentScreen(heading, quote), partial(self._on_pr, said))

    def action_close(self) -> None:
        self.post_message(self.Closed())

    def action_toggle_all(self) -> None:
        self.view.toggle_all()

    async def action_only_unpushed(self) -> None:
        """Only the lines the agent changed, not pushed yet, and the hunks they're in; or
        all of the diff again."""
        self._only = not self._only
        await self._lay_out()

    def action_next_change(self, step: int) -> None:
        self.view.next_change(step)

    def action_ask(self) -> None:
        """On a comment's box, write on it (a shut one opens); else ask the agent about the
        lines selected, or the one under the cursor."""
        row = self.view.current()
        if row and row.said and self.view.anchor is None:
            self._write_on(row.said)
        elif quote := self.view.quote():
            self.post_message(self.Asked(quote))
        else:
            self.notify("Ask about lines of the diff: move to one (shift+↑/↓ select several).")

    def _write_on(self, said: Said) -> None:
        """The editor, on what's said here (see _editing): yours, rewritten; the agent's
        proposed comment, rewritten (approving posts yours); one on GitHub, changed there
        if it's yours, else answered (in its thread, or on the PR) when you save it."""
        if said.key in self.view.shut:
            self.view.toggle_said(said)
            return
        heading, body, save = self._editing(said)
        self._write(CommentScreen(heading, body), partial(save, said))

    def _editing(self, said: Said) -> tuple[str, str, Callable[[Said, str], Awaitable[None]]]:
        """What the editor says, what it starts with, and what saving it does."""
        if not said.path:  # on the PR itself
            if said.kind == "comment" and said.yours:
                heading = "Your comment on the PR (saving changes it there)"
                return heading, said.text, self._edit_pr_comment
            return f"Your comment on the PR, to {said.who}", f"@{said.who} ", self._on_pr
        where = f"{said.path}:{said.line}"
        if said.source == "you":
            return f"Your comment on {where}", said.text, self._rewrite_mine
        if said.source == "agent":
            return f"The agent's proposed comment on {where}", said.text, self._rewrite_proposed
        if said.yours and said.id:
            heading = f"Your comment on GitHub, on {where} (saving changes it there)"
            return heading, said.text, self._edit_on_github
        return f"Your reply on GitHub, to {said.who} on {where}", "", self._reply

    async def _rewrite_mine(self, said: Said, text: str) -> None:
        """One of yours from before comments went as you saved them, rewritten."""
        assert self.pr is not None and said.mine is not None
        mine = said.mine
        job = SaveComment(pr=self.pr.ref, path=mine.path, line=mine.line, side=mine.side,
                          body=text, head_sha=self.pr.head_sha, comment_id=mine.id)  # fmt: skip
        await self._request(job)

    async def _rewrite_proposed(self, said: Said, text: str) -> None:
        assert self.pr is not None
        index = int(said.key.partition(":")[2])
        await self._request(EditProposedComment(pr=self.pr.ref, index=index, body=text))

    async def _edit_on_github(self, said: Said, text: str) -> None:
        assert self.pr is not None
        await self._request(EditGitHubComment(pr=self.pr.ref, comment_id=said.id, body=text))
        self.notify("Changed on GitHub")
        self._read_threads()

    async def _edit_pr_comment(self, said: Said, text: str) -> None:
        assert self.pr is not None
        if await self._request(EditPRComment(pr=self.pr.ref, comment_id=said.id, body=text)):
            self.notify("Changed on GitHub")
        await self._reread_conversation()

    async def _on_pr(self, said: Said | None, text: str) -> None:
        """Your comment on the PR itself, posted now."""
        assert self.pr is not None
        if await self._request(PostPRComment(pr=self.pr.ref, body=text)):
            self.notify("Posted on GitHub")
        await self._reread_conversation()

    async def _reread_conversation(self) -> None:
        """What's said on the PR, read again (with its details), and shown, opened."""
        assert self.pr is not None
        await self.purr_app.main.repo.refresh_details(self.pr)
        self.view.show(await self._comments(), self.view.opened | {0})

    async def _reply(self, said: Said, text: str) -> None:
        assert self.pr is not None
        await self._request(ReplyToThread(pr=self.pr.ref, thread_id=said.thread, body=text))
        self.notify("Replied on GitHub")
        self._read_threads()

    def action_comment(self) -> None:
        """On the conversation, a comment on the PR; else one on the lines selected (or the
        one under the cursor, or someone's comment's): posted on GitHub when you save it.
        On a comment of yours not posted yet (from before), it's rewritten."""
        row = self.view.current()
        said = row.said if row else None
        if row and not self.view.files[row.file].path:
            self._write(CommentScreen("Your comment on the PR (posted when you save it)"),
                        partial(self._on_pr, None))  # fmt: skip
        elif why := self._no_comments_here(said):
            self.notify(why)
        elif said and said.mine:
            screen = CommentScreen(f"Your comment on {_mine_text(said.mine)}", said.mine.body)
            self._write(screen, partial(self._rewrite_mine, said))
        elif (quote := self._quoted(row)) and not (on_github := self._on_github(quote)):
            self.notify(_ELSEWHERE)
        elif quote and on_github:
            heading = f"Your comment on {_where_text(quote)} (posted when you save it)"
            self._write(CommentScreen(heading), partial(self._post_on_lines, on_github))
        else:
            self.notify("Comments go on lines of the diff (or the conversation, at the top).")

    def _no_comments_here(self, said: Said | None) -> str:
        """Why GitHub won't take a comment on what's selected, if it won't."""
        if not (said and said.mine) and any(line.unpushed for line in self.view.selected()):
            return (
                "That's the agent's, not pushed yet, and GitHub takes comments only on lines "
                "it has. Push it first (a), or ask the agent about it (enter)."
            )
        if self.view.outside_selected():
            return (
                "GitHub takes comments only on the diff's lines, not those shown around "
                "them. enter asks the agent about them."
            )
        return ""

    def _write(self, screen: "CommentScreen", save: Callable[[str], Awaitable[None]]) -> None:
        """The comment editor; what saving it does, with what was written."""

        async def saved(body: str | None) -> None:
            if body:
                await save(body)

        self.app.push_screen(screen, saved)

    def _on_github(self, quote: Quote) -> Quote | None:
        """Where the quoted lines are on GitHub: with commits not pushed yet, the PR's lines
        are numbered as they'll be, and GitHub has them where they are now. None if it
        doesn't have them (the agent changed them, or the base's, after a rebase)."""
        diff = self._diff
        if not diff.unpushed:
            return quote
        back = mover(diff.moved, back=True)

        def there(line: int, side: str) -> int:
            if side == "LEFT":  # the base's: as on GitHub, unless rebased
                return line if diff.same_base else 0
            return back(quote.path, line)

        start, end = there(quote.start, quote.start_side), there(quote.end, quote.side)
        return replace(quote, start=start, end=end) if start and end else None

    async def _post_on_lines(self, quote: Quote, body: str) -> None:
        assert self.pr is not None
        job = PostLineComment(
            pr=self.pr.ref, path=quote.path, line=quote.end, side=quote.side,
            start_line=quote.start, start_side=quote.start_side, body=body,
            head_sha=self.pr.head_sha,
        )  # fmt: skip
        if await self._request(job):
            self.notify("Posted on GitHub")
        self._read_threads()

    def _quoted(self, row: Row | None) -> Quote | None:
        """What a comment would be on: the selection, or the line of the comment under the
        cursor."""
        if row and row.said and row.said.line and self.view.anchor is None:
            line, side = row.said.line, row.said.side
            return Quote(row.said.path, line, side, line, side, "")
        return self.view.quote()

    async def action_remove(self) -> None:
        """x on a comment: yours on GitHub deleted there (once you've said so), one the
        agent proposes left out of its proposal, one of yours not posted yet dropped."""
        row = self.view.current()
        said = row.said if row else None
        if not (self.pr and said):
            self.notify("x deletes a comment of yours: move to one first.")
        elif said.mine:
            await self._request(RemoveComment(pr=self.pr.ref, comment_id=said.mine.id))
        elif said.source == "agent":
            index = int(said.key.partition(":")[2])
            await self._request(DropProposedComment(pr=self.pr.ref, index=index))
        elif said.yours and said.id and said.kind in ("thread", "comment"):
            self._delete(said)
        else:
            self.notify("x deletes a comment of yours (or one the agent proposes).")

    def _delete(self, said: Said) -> None:
        """Your comment on GitHub, deleted there, once you've said so."""
        assert self.pr is not None
        job = DeleteGitHubComment(pr=self.pr.ref, comment_id=said.id, on_line=bool(said.path))

        async def answered(yes: bool | None) -> None:
            if not yes:
                return
            if await self._request(job):
                self.notify("Deleted on GitHub")
            if said.path:
                self._read_threads()
            else:
                await self._reread_conversation()

        question = ConfirmScreen("Delete your comment on GitHub?", "It can't be brought back.")
        self.app.push_screen(question, answered)

    async def _request(self, job: Request) -> bool:
        """Whether it was done (if not, saying why)."""
        try:
            await self.purr_app.bus.request(job)
        except PurrError as e:
            self.notify(str(e), severity="warning")
            return False
        finally:
            await self.reload()
        return True


def quoted(text: str) -> str:
    """``> `` before each of its lines, as a reply quoting it starts; then room to answer."""
    lines = text.strip().splitlines() or [""]
    return "\n".join(f"> {line}".rstrip() for line in lines) + "\n\n"


def _where_text(quote: Quote) -> str:
    """``src/bus.py:404–412`` (``, deleted`` if it's on deleted lines)."""
    lines = f"{quote.start}–{quote.end}" if quote.start != quote.end else str(quote.end)
    deleted = ", deleted" if quote.side == "LEFT" and quote.start_side == "LEFT" else ""
    return f"{quote.path}:{lines}{deleted}"


def _mine_text(mine: DraftComment) -> str:
    first = mine.start_line or mine.line
    lines = f"{first}–{mine.line}" if first != mine.line else str(mine.line)
    return f"{mine.path}:{lines}"
