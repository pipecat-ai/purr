"""The PR session's prompt: several lines, with a shell-style history.

``enter`` sends; ``shift+enter`` starts a new line where the terminal tells it from
``enter`` (tmux doesn't, unless set up to), and ``ctrl+j`` (a line feed) does in any
terminal, as does a ``\\`` at the end of the line, as in Claude Code.
Pasting keeps the lines. ↑/↓ (ctrl+p/n) on the first/last line go through what
you asked on this PR, ctrl+r searches everything you've asked on any PR, and
Emacs's keys move around and edit: ctrl+a/e, ctrl+b/f, alt+b/f, alt+</alt+>,
ctrl+k/u/w and alt+d kill, ctrl+y yanks, ctrl+_ undoes. The comment editor is
one of these too.

Typing ``/`` shows matching commands (see :mod:`purr.tui.commands`): ↑/↓ pick
one, tab or enter fills it in, and enter again runs it.

Once the agent's done, the empty prompt shows what you might ask next, dim, as
Claude Code does (see :mod:`purr.suggest`): tab or → takes it.
"""

from dataclasses import dataclass
from typing import Protocol

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Input, Label, OptionList
from textual.widgets.option_list import Option

from purr.chat import CHAT_NUMBER
from purr.models import PRRef
from purr.tui.editing import EmacsArea, EmacsInput
from purr.tui.switcher import short_name

NEWLINE_KEYS = ("shift+enter", "ctrl+j")
PLACEHOLDER = "Ask the agent about this PR…  (/ commands · shift+enter or ctrl+j: new line)"


class Completer(Protocol):
    """What the prompt asks while it shows suggestions (the PR session provides it)."""

    def active(self) -> bool: ...

    def move(self, step: int) -> None: ...

    def accept(self) -> str | None: ...


class PromptArea(EmacsArea):
    """Where you type to the PR's agent: several lines, and history newest last."""

    @dataclass
    class Submitted(Message):
        prompt: "PromptArea"
        text: str

    # Its own; Emacs's keys come with EmacsArea (ctrl+p/n are its history here).
    BINDINGS = [
        # What the footer shows while you type (enter and new lines come through _on_key).
        Binding("enter", "send", "Send"),
        Binding("shift+enter", "newline", "New line", key_display="⇧enter"),
        Binding("up,ctrl+p", "older", "History"),
        Binding("down,ctrl+n", "newer", "Newer", show=False),
    ]

    def __init__(self, *, placeholder: str = PLACEHOLDER, **kwargs):
        super().__init__(
            soft_wrap=True,
            tab_behavior="focus",
            show_line_numbers=False,
            placeholder=placeholder,
            **kwargs,
        )
        self._resting = placeholder  # what it says while empty, with no suggestion
        # What you might ask next, shown (as the placeholder) while it's empty. Not
        # TextArea's own `suggestion`, which it draws after the cursor and → inserts:
        # with both, taking it left a second copy there.
        self.suggested = ""
        self._history: list[str] = []
        self._position = 0  # len(history): the text being written
        self._draft = ""  # that text, while looking back
        self.completer: Completer | None = None

    async def _on_key(self, event: events.Key) -> None:
        if event.key in ("tab", "right") and self._take_suggestion():
            event.stop()
            event.prevent_default()
            return
        if event.key in ("tab", "enter") and self.completer and self.completer.active():
            choice = self.completer.accept()
            # Tab fills in the highlighted command; so does enter, unless that's
            # already what's typed (then it runs).
            if choice and (event.key == "tab" or choice != self.text.strip()):
                event.stop()
                event.prevent_default()
                self.set_text(choice + " ")
                return
        if event.key == "enter" or event.key in NEWLINE_KEYS:
            event.stop()
            event.prevent_default()
            self.action_send() if event.key == "enter" else self.action_newline()

    def action_send(self) -> None:
        """What's written goes; or, after a backslash, a new line (as in Claude Code)."""
        row, column = self.cursor_location
        if column and self.document.get_line(row)[column - 1] == "\\":
            self.delete((row, column - 1), (row, column))
            self.insert("\n")
        else:
            self.post_message(self.Submitted(self, self.text))

    def action_newline(self) -> None:
        self.insert("\n")

    def suggest(self, text: str) -> None:
        """What you might ask next, dim while the prompt's empty; "" for none."""
        self.suggested = text
        self.placeholder = f"{text}   (tab)" if text else self._resting

    def _take_suggestion(self) -> bool:
        """Tab (or →) on the empty prompt takes the suggestion, as in Claude Code."""
        if self.text or not self.suggested:
            return False
        self.set_text(self.suggested)
        return True

    def set_text(self, text: str) -> None:
        self.load_text(text)
        self.move_cursor(self.document.end)

    def set_history(self, history: list[str]) -> None:
        """What was asked, oldest first."""
        self._history = list(history)
        self._position = len(self._history)
        self._draft = ""

    def remember(self, text: str) -> None:
        """Add what was just sent, and go back to a fresh line."""
        if not self._history or self._history[-1] != text:
            self._history.append(text)
        self._position = len(self._history)
        self._draft = ""

    def action_older(self) -> None:
        if self.completer and self.completer.active():
            self.completer.move(-1)
        elif self.cursor_location[0] > 0:
            self.action_cursor_up()
        else:
            self._step(-1)

    def action_newer(self) -> None:
        if self.completer and self.completer.active():
            self.completer.move(1)
        elif self.cursor_location[0] < self.document.line_count - 1:
            self.action_cursor_down()
        else:
            self._step(1)

    def _step(self, step: int) -> None:
        position = min(max(self._position + step, 0), len(self._history))
        if position == self._position:
            return
        if self._position == len(self._history):
            self._draft = self.text
        self._position = position
        self.set_text(self._history[position] if position < len(self._history) else self._draft)


def _asked_in(ref: PRRef) -> str:
    """Where you asked it: a PR (``pipecat#123``), or a repo's chat (``pipecat chat``)."""
    if ref.number == CHAT_NUMBER:
        return f"{ref.repo.split('/')[-1]} chat"
    return short_name(ref)


def _one_line(text: str) -> str:
    return " ⏎ ".join(line for line in text.splitlines() if line.strip())


class HistorySearchScreen(ModalScreen[str | None]):
    """ctrl+r: find something you asked before, on any PR."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("up,ctrl+p", "move(-1)", "Newer", show=False),
        Binding("down,ctrl+n,ctrl+r", "move(1)", "Older", show=False),
    ]

    def __init__(self, prompts: list[tuple[PRRef, str]], query: str = ""):
        super().__init__()
        seen: set[str] = set()
        self._prompts = []  # newest first, each text once
        for ref, text in prompts:
            if text not in seen:
                seen.add(text)
                self._prompts.append((ref, text))
        self._query = query

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog", id="history"):
            yield Label("Search what you've asked", classes="hint")
            yield EmacsInput(value=self._query, placeholder="Type to search…", id="history-query")
            yield OptionList(id="history-items")
            yield Label("↑ ↓ choose · enter puts it in the prompt · esc cancel", classes="hint")

    def on_mount(self) -> None:
        self._show(self._query)

    @on(Input.Changed, "#history-query")
    def _typed(self, event: Input.Changed) -> None:
        self._show(event.value)

    def _show(self, query: str) -> None:
        words = query.lower().split()
        options = [
            Option(Text.assemble((f"{_asked_in(ref):<18}", "dim"), _one_line(text)), id=str(i))
            for i, (ref, text) in enumerate(self._prompts)
            if all(word in text.lower() for word in words)
        ]
        items = self.query_one(OptionList)
        items.set_options(options or [Option(Text("Nothing matches.", style="dim"), disabled=True)])
        items.highlighted = 0 if options else None

    def action_move(self, step: int) -> None:
        items = self.query_one(OptionList)
        items.action_cursor_down() if step > 0 else items.action_cursor_up()

    @on(Input.Submitted, "#history-query")
    @on(OptionList.OptionSelected, "#history-items")
    def _picked(self) -> None:
        option = self.query_one(OptionList).highlighted_option
        self.dismiss(self._prompts[int(option.id)][1] if option and option.id else None)

    def action_cancel(self) -> None:
        self.dismiss(None)
