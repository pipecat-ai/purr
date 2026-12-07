"""The chat worker: each repo's chat (see purr.chat), a run at a time per repo."""

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from pathlib import Path

from loguru import logger
from pipecat.workers.base_worker import BaseWorker

from purr.chat import (
    ChatAgent,
    ChatCallbacks,
    PRFilter,
    chat_ref,
    details_text,
    file_matches,
    pr_lines,
)
from purr.git import GitRepos
from purr.github import GitHub
from purr.jobs import Done, handles
from purr.messages import (
    CHAT_WORKER,
    AskRepo,
    ChatHistory,
    ChatMessage,
    ChatProgress,
    ChatShowPRs,
    ClearChat,
    GetChat,
    StopChat,
)
from purr.models import PR, GHState
from purr.store import Store

STOPPED = "Stopped by you"


@dataclass
class _ChatRun:
    """A chat's run under way: what you write meanwhile goes in its inbox."""

    repo: str
    prompt: str
    inbox: "asyncio.Queue[str]" = field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None
    session_id: str = ""
    id: int | None = None  # in the store's runs, once it's there (``recorded``)
    recorded: asyncio.Event = field(default_factory=asyncio.Event)
    stopped: bool = False  # you stopped it (esc)


def _unread(inbox: "asyncio.Queue[str]") -> list[str]:
    unread = []
    while not inbox.empty():
        unread.append(inbox.get_nowait())
    return unread


class ChatWorker(BaseWorker):
    """Handles ``AskRepo``, ``GetChat``, ``StopChat`` and ``ClearChat``; sends each chat's
    transcript entries (``chat.message``), whether its agent's at work
    (``chat.progress``), and the PRs it found (``chat.show_prs``).

    Args:
        root: Where each repo's chat has its folder (``<owner>/<name>``).
    """

    def __init__(
        self,
        name: str = CHAT_WORKER,
        *,
        store: Store,
        agent: ChatAgent,
        repos: GitRepos,
        github: GitHub,
        root: Path,
    ):
        super().__init__(name)
        self._store = store
        self._agent = agent
        self._repos = repos
        self._github = github
        self._root = root
        self._runs: dict[str, _ChatRun] = {}  # repo -> its run under way

    async def stop(self) -> None:
        for run in list(self._runs.values()):
            if run.task:
                await self.cancel_task(run.task, timeout=5)
        self._runs.clear()
        await super().stop()

    def _cwd(self, repo: str) -> Path:
        path = self._root / repo
        path.mkdir(parents=True, exist_ok=True)
        return path

    # -- Jobs -------------------------------------------------------------------------

    @handles(GetChat)
    async def get_chat(self, request: GetChat) -> ChatHistory:
        working = request.repo in self._runs
        if not (session_id := await self._store.chat_session(request.repo)):
            return ChatHistory(working=working)
        history = partial(self._agent.history, session_id, self._cwd(request.repo))
        return ChatHistory(entries=await asyncio.to_thread(history), working=working)

    @handles(AskRepo)
    async def ask(self, request: AskRepo) -> Done:
        """To the run under way, which reads it at its next step; or a new run."""
        await self._store.add_prompt(chat_ref(request.repo), request.text)  # its history
        if run := self._runs.get(request.repo):
            run.inbox.put_nowait(request.text)
        else:
            self._launch(request.repo, request.text)
        return Done()

    @handles(StopChat)
    async def stop_chat(self, request: StopChat) -> Done:
        await self._stop(request.repo)
        return Done()

    @handles(ClearChat)
    async def clear_chat(self, request: ClearChat) -> Done:
        """Stop it, and the next message starts a new conversation."""
        await self._stop(request.repo)
        await self._store.set_chat_session(request.repo, None)
        return Done()

    async def _stop(self, repo: str) -> None:
        """Once it's recorded (stopped before, it'd never end), it's cut short."""
        if not (run := self._runs.get(repo)) or not run.task:
            return
        run.stopped = True
        await run.recorded.wait()
        run.task.cancel()
        await asyncio.wait({run.task}, timeout=10)

    # -- Runs -------------------------------------------------------------------------

    def _launch(self, repo: str, prompt: str) -> None:
        """A run, there at once (what you write next goes to it), recorded in its task."""
        run = _ChatRun(repo=repo, prompt=prompt)
        self._runs[repo] = run
        run.task = self.create_task(self._run(run), f"{self}::chat::{repo}")

    async def _run(self, run: _ChatRun) -> None:
        """Run the agent, and record what came of it. What it didn't read (from a Claude
        Code that can't take messages mid-run) goes as the next run; not if you stopped
        it."""
        unread: list[str] = []
        try:
            await self._record(run)
            await self._working(run.repo, True)
            await self._run_agent(run)
            unread = _unread(run.inbox)
        except asyncio.CancelledError:
            if not run.stopped:
                raise  # Purr is stopping: the run's "interrupted" next time
            asyncio.current_task().uncancel()  # you stopped it: it ends here, recorded
            await self._ended(run, STOPPED, {"kind": "stopped"})
        except Exception as e:
            logger.exception(f"The chat in {run.repo} failed")
            await self._ended(run, str(e) or type(e).__name__, {"kind": "error", "text": str(e)})
        finally:
            self._runs.pop(run.repo, None)
        await self._working(run.repo, False)
        if unread:
            self._launch(run.repo, "\n\n".join(unread))

    async def _record(self, run: _ChatRun) -> None:
        """The run in the store, in the repo chat's session (a new one, the first time)."""
        try:
            session_id = await self._store.chat_session(run.repo)
            if session_id is None:
                session_id = str(uuid.uuid4())
                await self._store.set_chat_session(run.repo, session_id)
            run.session_id = session_id
            ref = chat_ref(run.repo)
            run.id = await self._store.start_run(
                ref, kind="chat", review_id=None, session_id=session_id
            )
        finally:
            run.recorded.set()
        await self._store.run_started(run.id)
        await self._said(run, {"kind": "prompt", "text": run.prompt}, author="you")

    async def _run_agent(self, run: _ChatRun) -> None:
        cwd = self._cwd(run.repo)
        started = await asyncio.to_thread(self._agent.session_exists, run.session_id, cwd)
        result = await self._agent.run(
            repo=run.repo,
            cwd=cwd,
            session_id=run.session_id,
            resume=started,
            prompt=run.prompt,
            callbacks=self._callbacks(run),
            inbox=run.inbox,
        )
        if result.is_error:
            raise RuntimeError(result.error or "The agent session failed")
        await self._store.finish_run(run.id, result=result.metrics())

    async def _ended(self, run: _ChatRun, error: str, entry: dict) -> None:
        """A run that failed or that you stopped: recorded, and said in the chat."""
        if run.id is not None:  # not if recording it is what failed
            await self._said(run, entry)
            await self._store.finish_run(run.id, error=error)
        await self._show(run.repo, entry)

    async def _said(self, run: _ChatRun, entry: dict, *, author: str | None = None) -> None:
        assert run.id is not None
        await self._store.add_message(run.id, chat_ref(run.repo), entry, author=author)

    async def _show(self, repo: str, entry: dict) -> None:
        await self.send_bus_message(ChatMessage(source=self.name, repo=repo, message=entry))

    async def _working(self, repo: str, working: bool) -> None:
        await self.send_bus_message(ChatProgress(source=self.name, repo=repo, working=working))

    # -- What the agent's tools ask -----------------------------------------------------

    def _callbacks(self, run: _ChatRun) -> ChatCallbacks:
        return ChatCallbacks(
            on_message=partial(self._on_message, run),
            list_prs=partial(self._list_prs, run.repo),
            find_prs=partial(self._find_prs, run.repo),
            pr_details=partial(self._pr_details, run.repo),
            show_prs=partial(self._show_prs, run.repo),
        )

    async def _on_message(self, run: _ChatRun, entry: dict) -> None:
        if entry["kind"] in ("task_progress", "background"):
            return  # status for a PR's header and working line, which the chat hasn't
        await self._said(run, entry)
        await self._show(run.repo, entry)

    async def _open_prs(self, repo: str) -> list[PR]:
        return [pr for pr in await self._store.list_prs(repo=repo) if pr.gh_state == GHState.OPEN]

    async def _list_prs(self, repo: str, wanted: PRFilter) -> str:
        up_next = {str(pick.pr) for pick in await self._store.up_next(repo)}
        return pr_lines(await self._open_prs(repo), up_next, date.today(), wanted)

    async def _find_prs(self, repo: str, pattern: str) -> str:
        prs = await self._open_prs(repo)
        files = await asyncio.gather(*(self._repos.files_of(pr) for pr in prs))
        return file_matches(list(zip(prs, files, strict=True)), pattern)

    async def _pr_details(self, repo: str, numbers: list[int]) -> str:
        prs = [pr for pr in await self._open_prs(repo) if pr.number in numbers]
        if not prs:
            return "None of those is an open PR here."
        try:
            details = await self._github.pr_details([pr.ref for pr in prs])
        except Exception as e:
            return f"Couldn't read them from GitHub: {e}"
        return "\n\n".join(details_text(pr, details.get(pr.ref)) for pr in prs)

    async def _show_prs(self, repo: str, numbers: list[int], mark: bool) -> str:
        known = {pr.number for pr in await self._open_prs(repo)}
        shown = [n for n in numbers if n in known]
        event = ChatShowPRs(source=self.name, repo=repo, numbers=shown, mark=mark)
        await self.send_bus_message(event)
        unknown = [f"#{n}" for n in numbers if n not in known]
        if not shown:
            return "The list shows every PR again." if not numbers else "None of those is open."
        said = f"The list shows {len(shown)} PRs" + (", marked." if mark else ".")
        return said + (f" Not open, left out: {', '.join(unknown)}." if unknown else "")
