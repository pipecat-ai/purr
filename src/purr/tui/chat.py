"""The repo chat, under the PR list: a conversation about the repo's PRs (see purr.chat).

It shows just the conversation, what you wrote and what the agent answered: its tool
calls show in the list instead (the PRs it found), and its working line says it's at it.
"""

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical

from purr.chat import chat_ref
from purr.messages import AskRepo, ClearChat, GetChat, StopChat
from purr.tui.entries import render_entry
from purr.tui.keyhelp import KEYS
from purr.tui.keys import pane_keys
from purr.tui.prompt import PromptArea
from purr.tui.transcript import Transcript
from purr.tui.working import Working

if TYPE_CHECKING:
    from purr.tui.app import PurrApp

SHOWN = {"user", "text", "error", "stopped"}  # the entries the chat shows
PLACEHOLDER = "Ask about this repo's PRs, like which ones are about Daily  (g)"


@dataclass
class ChatState:
    """A repo's chat, as the TUI has it: its entries (None until read), and since when its
    agent's at work (None: it isn't)."""

    entries: list[dict] | None = None
    since: float | None = None


class RepoChat(Vertical):
    """The transcript (only once there's something in it), the working line and the
    prompt, for the repo shown."""

    BINDINGS = [
        KEYS,
        # Its agent at work: esc stops it, as in Claude Code; else back to the list.
        Binding("escape", "leave", "Back"),
        Binding("pageup", "page(-1)", "Page up", show=False, priority=True),
        Binding("pagedown", "page(1)", "Page down", show=False, priority=True),
        *pane_keys(["switch_pane", "switch_back"], switch_pane="PR"),
    ]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.repo: str | None = None
        self._states: dict[str, ChatState] = {}
        self._wrote = False  # anything in the transcript yet (for the blank lines)

    @property
    def purr_app(self) -> "PurrApp":
        return cast("PurrApp", self.app)

    def compose(self) -> ComposeResult:
        yield Transcript(id="chat-transcript", wrap=True, markup=False, min_width=20)
        yield Working(id="chat-working")
        yield PromptArea(id="chat-prompt", placeholder=PLACEHOLDER)

    def on_mount(self) -> None:
        self.border_title = "Ask"
        transcript = self.query_one(Transcript)
        transcript.can_focus = False  # tab goes from the prompt to the PR's pane
        transcript.display = False

    def _state(self, repo: str) -> ChatState:
        return self._states.setdefault(repo, ChatState())

    async def show(self, repo: str) -> None:
        """The repo's chat: read the first time, then kept up to date by its events."""
        self.repo = repo
        self.border_title = f"Ask about {repo}"
        state = self._state(repo)
        if state.entries is None:
            await self._load(repo, state)
        if self.repo != repo:
            return  # another repo meanwhile
        self.redraw()
        asked = await self.purr_app.purr.store.prompts(chat_ref(repo))
        if self.repo == repo:
            self.query_one(PromptArea).set_history([text for _, text in reversed(asked)])

    async def _load(self, repo: str, state: ChatState) -> None:
        history = await self.purr_app.try_request(GetChat(repo=repo))
        if history is None or state.entries is not None:
            return  # couldn't, or its events came first
        state.entries = history.entries
        if history.working and state.since is None:
            state.since = time.monotonic()

    def redraw(self) -> None:
        """The repo's conversation, written again."""
        state = self._state(self.repo) if self.repo else ChatState()
        transcript = self.query_one(Transcript)
        transcript.clear()
        self._wrote = False
        for entry in state.entries or []:
            self._write(entry)
        transcript.display = self._wrote
        self._show_working(state)

    def append(self, repo: str, entry: dict) -> None:
        """A live entry for some repo's chat; written if it's the one shown."""
        state = self._state(repo)
        if state.entries is None:
            return  # not read yet: it comes with the rest
        state.entries.append(entry)
        if repo == self.repo:
            self._write(entry)

    def _write(self, entry: dict) -> None:
        if entry.get("kind") not in SHOWN or not (renderable := render_entry(entry)):
            return
        transcript = self.query_one(Transcript)
        if self._wrote:
            transcript.write(Text(""))
        transcript.write(renderable)
        transcript.display = self._wrote = True
        transcript.scroll_end(animate=False)

    def set_working(self, repo: str, working: bool) -> None:
        state = self._state(repo)
        state.since = (state.since or time.monotonic()) if working else None
        if repo == self.repo:
            self._show_working(state)

    def _show_working(self, state: ChatState) -> None:
        working = self.query_one(Working)
        working.start(state.since) if state.since is not None else working.stop()

    @property
    def working(self) -> bool:
        return bool(self.repo and self._state(self.repo).since is not None)

    def focus_prompt(self) -> None:
        self.query_one(PromptArea).focus()

    # -- What you do here ---------------------------------------------------------------

    @on(PromptArea.Submitted)
    async def _send(self, event: PromptArea.Submitted) -> None:
        text, repo = event.text.strip(), self.repo
        if not text or not repo:
            return
        event.prompt.clear()
        event.prompt.remember(text)
        if text == "/clear":
            await self._clear(repo)
            return
        if await self.purr_app.try_request(AskRepo(repo=repo, text=text)) is None:
            event.prompt.set_text(text)  # it didn't go: it's yours to send again
            return
        self.append(repo, {"kind": "user", "text": text})
        self.set_working(repo, True)  # at once, before its agent says so

    async def _clear(self, repo: str) -> None:
        """/clear: a new conversation, the next time you write."""
        await self.purr_app.try_request(ClearChat(repo=repo))
        self._state(repo).entries = []
        if repo == self.repo:
            self.redraw()

    async def action_leave(self) -> None:
        """esc: stop its agent at work, or else back to the list."""
        if self.working and self.repo:
            await self.purr_app.try_request(StopChat(repo=self.repo))
            return
        self.purr_app.main.repo.focus_main()

    def action_page(self, step: int) -> None:
        self.query_one(Transcript).page(step)

    async def action_repo(self, action: str) -> None:
        await self.purr_app.main.repo.run_action(action)
