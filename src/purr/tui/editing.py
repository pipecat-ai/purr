"""A text box with Emacs's keys, for everywhere Purr has you write.

The prompt, the comment editor and the file editor are each one of these. Besides
Textual's own keys (the arrows, home/end, shift to select, ctrl+z undo, ctrl+x/c/v
cut, copy and paste), the ones from Emacs and readline: ctrl+a/e the start and end
of the line, ctrl+b/f and alt+b/f a character or a word, ctrl+p/n a line up or
down, alt+</alt+> the start and end of the text, ctrl+k/u/w and alt+d kill, ctrl+y
yanks what was killed, ctrl+_ undoes. ctrl+space sets the mark: moving then selects
from it (ctrl+w kills what's selected), until you type, or esc or ctrl+g, which let
go of it (and of a shift selection), before they do anything else. alt+y, right after
ctrl+y, swaps what it yanked for what was killed before. What's killed in one box can
be yanked in any other (:class:`KillRing`).

The one-line boxes (the searches, the repo to watch) are :class:`EmacsInput`: Textual's
own keys, which have some of Emacs's (ctrl+a/e), and the same killing and yanking:
ctrl+k/u/w and alt+d kill, ctrl+y and alt+y yank.
"""

import re

from textual.binding import Binding
from textual.widgets import Input, TextArea
from textual.widgets.text_area import Edit, EditResult, Location, Selection


class KillRing:
    """What was killed, in every box, newest last: Emacs's kill ring, shared as its
    buffers share it.

    Kills in a row, with nothing between, make one entry (ctrl+k ctrl+k: the line and
    its break; a kill back goes in front). ctrl+y yanks the entry it points at, the
    newest; alt+y, right after a yank, swaps what that put in for the entry before,
    and further back each time, round to the newest. ctrl+y then yanks that one too,
    until the next kill.
    """

    SIZE = 120  # Emacs's kill-ring-max

    def __init__(self) -> None:
        self.entries: list[str] = []
        self.back = 0  # where ctrl+y yanks from: how far back from the newest
        self.last: tuple = ()  # the last kill or yank, and the box as it left it
        self.yanked_at: object = None  # where the last yank's text starts, for alt+y

    def kill(self, text: str, backward: bool, joined: bool) -> None:
        self.back = 0
        if joined and self.entries:
            newest = self.entries[-1]
            self.entries[-1] = text + newest if backward else newest + text
        else:
            self.entries = [*self.entries, text][-self.SIZE :]

    def current(self) -> str:
        return self.entries[-1 - self.back]

    def further_back(self) -> str:
        self.back = (self.back + 1) % len(self.entries)
        return self.current()


KILLS = KillRing()


class Killing:
    """Killing and yanking, the same in either box; each says how it reads and edits."""

    def _kill(self, to) -> None:
        """Delete from the cursor to ``to``, into the kill ring."""
        here = self._at()
        if to == here:
            return
        joined = KILLS.last == ("kill", self._as_left())
        text = self._cut(*sorted((here, to)))
        KILLS.kill(text, backward=to < here, joined=joined)
        KILLS.last = ("kill", self._as_left())

    def action_yank(self) -> None:
        if KILLS.entries:
            self._yank(KILLS.current())

    def action_yank_pop(self) -> None:
        """Right after a yank: what it put in, for what was killed before (Emacs's alt+y)."""
        if KILLS.last == ("yank", self._as_left()):
            self._cut(KILLS.yanked_at, self._at())
            self._yank(KILLS.further_back())

    def _yank(self, text: str) -> None:
        KILLS.yanked_at = self._at()
        self._put(text)
        KILLS.last = ("yank", self._as_left())

    # What each box says: where the cursor is, how it's left (to tell a kill or yank
    # right after another), and how text comes out and goes in at the cursor.
    def _at(self): ...
    def _as_left(self) -> tuple: ...
    def _cut(self, start, end) -> str: ...
    def _put(self, text: str) -> None: ...


class EmacsArea(Killing, TextArea):
    """A :class:`TextArea` with Emacs's keys too (see the module)."""

    BINDINGS = [
        Binding("ctrl+p", "cursor_up", "Up a line", show=False),
        Binding("ctrl+n", "cursor_down", "Down a line", show=False),
        Binding("ctrl+a", "line_start", "Start of the line", show=False),
        Binding("ctrl+b", "cursor_left", "Back a character", show=False),
        Binding("ctrl+f", "cursor_right", "Forward a character", show=False),
        Binding("alt+b", "cursor_word_left", "Back a word", show=False),
        Binding("alt+f", "cursor_word_right", "Forward a word", show=False),
        Binding("alt+less_than_sign", "text_start", "Start of the text", show=False),
        Binding("alt+greater_than_sign", "text_end", "End of the text", show=False),
        Binding("ctrl+k", "kill_line", "Kill to the end of the line", show=False),
        Binding("ctrl+u", "kill_line_start", "Kill to the start of the line", show=False),
        Binding("ctrl+w,alt+backspace", "kill_word_left", "Kill a word back", show=False),
        Binding("alt+d", "kill_word_right", "Kill a word forward", show=False),
        Binding("ctrl+y", "yank", "Yank what was killed", show=False),
        Binding("alt+y", "yank_pop", "Yank what was killed before", show=False),
        Binding("ctrl+underscore", "undo", "Undo", show=False),
        Binding("ctrl+space,ctrl+@", "mark", "Mark", show=False),
        Binding("escape,ctrl+g", "unselect", "Unselect"),  # only with a selection
    ]
    TAKES_OVER = {"next_alert", "command_palette"}  # the app's ctrl+n/p: lines, here

    # On the class: TextArea moves the cursor while it's being made, before __init__ ends.
    _marking = False  # ctrl+space: moving selects, from where it was pressed

    # -- The mark: ctrl+space, then moving selects; esc or ctrl+g lets go -------------

    def action_mark(self) -> None:
        self._marking = True
        self.selection = Selection.cursor(self.cursor_location)

    def action_unselect(self) -> None:
        self._marking = False
        self.selection = Selection.cursor(self.cursor_location)

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        # With nothing selected, esc and ctrl+g are the screen's (leave, close, cancel).
        if action == "unselect":
            return self._marking or not self.selection.is_empty
        return True

    def watch_selection(self, old: Selection, new: Selection) -> None:
        if old.is_empty != new.is_empty:
            self.refresh_bindings()  # the footer: esc Unselect, or what esc does otherwise

    def edit(self, edit: Edit) -> EditResult:
        self._marking = False  # typing (or killing) ends it, as in Emacs
        return super().edit(edit)

    # Textual's own signature: some of its actions (cut) pass every argument by position.
    def move_cursor(
        self,
        location: Location,
        select: bool = False,
        center: bool = False,
        record_width: bool = True,
    ) -> None:
        super().move_cursor(location, select or self._marking, center, record_width)

    # Textual's left and right, which go to the selection's edge rather than past it
    # unless they select: with the mark set, they do. (Its other moves go through
    # move_cursor.)
    def action_cursor_left(self, select: bool = False) -> None:
        super().action_cursor_left(select or self._marking)

    def action_cursor_right(self, select: bool = False) -> None:
        super().action_cursor_right(select or self._marking)

    # -- Moving and killing, as in Emacs ------------------------------------------------

    def action_line_start(self) -> None:
        """Its very start (Textual's ctrl+a stops at the first non-blank, as home does)."""
        self.move_cursor((self.cursor_location[0], 0))

    def action_text_start(self) -> None:
        self.move_cursor((0, 0))

    def action_text_end(self) -> None:
        self.move_cursor(self.document.end)

    def action_kill_line(self) -> None:
        """To the end of the line; at its end, the line break."""
        row, column = self.cursor_location
        end = self.get_cursor_line_end_location()
        if end == (row, column) and row + 1 < self.document.line_count:
            end = (row + 1, 0)
        self._kill(end)

    def action_kill_line_start(self) -> None:
        self._kill(self.get_cursor_line_start_location())

    def action_kill_word_left(self) -> None:
        """A word back; with something selected (the mark set), that (Emacs's ctrl+w)."""
        selected = not self.selection.is_empty
        self._kill(self.selection.start if selected else self.get_cursor_word_left_location())

    def action_kill_word_right(self) -> None:
        self._kill(self.get_cursor_word_right_location())

    def _at(self) -> Location:
        return self.cursor_location

    def _as_left(self) -> tuple:
        return (self, self.text, self.cursor_location)

    def _cut(self, start: Location, end: Location) -> str:
        return self.delete(start, end).replaced_text

    def _put(self, text: str) -> None:
        self.insert(text)


class EmacsInput(Killing, Input):
    """An :class:`Input` that kills and yanks as Emacs does (see the module)."""

    BINDINGS = [
        Binding("ctrl+k", "kill_line", "Kill to the end", show=False),
        Binding("ctrl+u", "kill_line_start", "Kill to the start", show=False),
        Binding("ctrl+w,alt+backspace", "kill_word_left", "Kill a word back", show=False),
        Binding("alt+d", "kill_word_right", "Kill a word forward", show=False),
        Binding("ctrl+y", "yank", "Yank what was killed", show=False),
        Binding("alt+y", "yank_pop", "Yank what was killed before", show=False),
    ]

    # Emacs's words: to the end of the next one, or the start of the last (Textual's
    # alt+backspace deletes forward, and its own word right stops at the next start).
    _NEXT_WORD = re.compile(r"\W*\w+")
    _LAST_WORD = re.compile(r"\w+\W*$")

    def action_kill_line(self) -> None:
        self._kill(len(self.value))

    def action_kill_line_start(self) -> None:
        self._kill(0)

    def action_kill_word_left(self) -> None:
        """A word back; with something selected, that (Emacs's ctrl+w)."""
        if not self.selection.is_empty:
            self._kill(self.selection.start)  # the cursor's at its end
            return
        word = self._LAST_WORD.search(self.value[: self.cursor_position])
        self._kill(word.start() if word else 0)

    def action_kill_word_right(self) -> None:
        word = self._NEXT_WORD.match(self.value, self.cursor_position)
        self._kill(word.end() if word else len(self.value))

    def _at(self) -> int:
        return self.cursor_position

    def _as_left(self) -> tuple:
        return (self, self.value, self.cursor_position)

    def _cut(self, start: int, end: int) -> str:
        text = self.value[start:end]
        self.delete(start, end)
        return text

    def _put(self, text: str) -> None:
        self.insert_text_at_cursor(text)
