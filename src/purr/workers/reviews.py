"""The review worker: one Claude review session per PR, in its own worktree."""

import asyncio
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from loguru import logger
from pipecat.bus import BusMessage
from pipecat.workers.base_worker import BaseWorker

from purr.git import GitError, GitRepos
from purr.github import GitHub, GitHubError
from purr.jobs import Busy, Done, Failed, Invalid, NotFound, PurrError, handles
from purr.messages import (
    REVIEW_WORKER,
    ActionPending,
    ActionResolved,
    AnswerPermission,
    ChooseReviewSkill,
    ListRepoSkills,
    ListReviewSkills,
    MessageSent,
    PermissionAnswered,
    PermissionRequest,
    PermissionResolved,
    PRListUpdated,
    RepoSkills,
    Rereview,
    Rereviewing,
    ReviewFailed,
    ReviewFinished,
    ReviewOpened,
    ReviewProgress,
    ReviewSkills,
    ReviewStarted,
    ReviewStopped,
    SaidOnGitHub,
    SendMessage,
    SessionMessage,
    SetModel,
    SkillChosen,
    SkillQuestion,
    StartReview,
    StopAgent,
)
from purr.models import (
    PR,
    ActionKind,
    ActionStatus,
    Depth,
    Finding,
    GHState,
    Outcome,
    PendingAction,
    PRComment,
    PRHead,
    Priority,
    PRRef,
    PRState,
    Remark,
    Review,
    ReviewPlan,
    ReviewStatus,
)
from purr.review.agent import (
    RESUME_PROMPT,
    AgentResult,
    PermissionAnswer,
    Refused,
    ReviewAgent,
    ReviewCallbacks,
    authors,
    base_note,
    base_summary,
    describe_background,
    describe_tool_use,
    dropped_note,
    news_note,
    pushed_prompt,
    quote_note,
    replies_note,
    rereview_prompt,
    review_prompt,
    set_aside_note,
    thought_headline,
    tools_note,
)
from purr.review.plan import runs_skill
from purr.review.questions import questions_in
from purr.review.skills import repo_skills, review_skills
from purr.review.tools import TOOLS_VERSION
from purr.store import Store
from purr.workers.slots import Slots

STOPPED = "Stopped by you"  # a first review you stopped: its error
STOP_AHEAD = 180  # seconds a stop before a run waits for it: the lead's planning, at most
# The runs that start from the PR against its base, as it is now (see _compared).
_COMPARED = ("review", "rereview")
_OWN = ("review", "resume")  # a review's own runs; the others follow it up
_WAITED_ON = ("pushed", "message")  # you wait on these: they don't queue behind reviews


def _repo(repo: str) -> str:
    if not repo:
        raise Invalid("Which repo?")
    return repo


def rereviewable(pr: PR | None, review: Review | None) -> bool:
    """Whether the PR's review can look at its new commits: a finished review, in a
    session, of a PR assigned to you whose head moved on since."""
    return bool(
        pr
        and pr.assigned_to_me
        and review
        and review.status == ReviewStatus.FINISHED
        and review.session_id
        and review.head_sha != pr.head_sha
    )


def _uses_skill(kind: str, plan: ReviewPlan) -> bool:
    """Whether a run uses the repo's review skill: its process (deep) or its bar (full);
    not a quick review or re-review."""
    return not (kind in _COMPARED and plan.depth == Depth.QUICK)


def _started_with(run: "_Run") -> str | None:
    """The repo skill a review starts with, as a slash command: a deep one's, which runs
    the skill's process. A full one holds the PR to its bar instead (see runs_skill)."""
    return run.skill if runs_skill(run.plan) else None


@dataclass
class _Run:
    """One run of the agent on a PR, as it was launched (see ReviewWorker._launch)."""

    pr: PR  # as it was before the run
    review: Review
    kind: str  # what it's recorded as: review, resume, rereview, pushed or message
    plan: ReviewPlan
    prompt: str
    resume: bool
    skill: str | None  # the repo's review skill it uses: its process, or its bar
    id: int = 0  # the store's, once it's recorded
    plugin: Path | None = None  # the repo's skills and agents, if they loaded
    submitted: dict = field(default_factory=dict)  # the agent's summary and findings
    superseded: list[PendingAction] = field(default_factory=list)  # a new review's: back if stopped
    inbox: asyncio.Queue[str] = field(default_factory=asyncio.Queue)  # what you write meanwhile
    # What's new on GitHub, passed on while it works (in the inbox): when its agent had
    # last looked before, to tell it again next turn if it ends before it reads it.
    news: dict[str, datetime] = field(default_factory=dict)
    stopped: bool = False  # by you (see ReviewWorker.stop_agent)
    recorded: asyncio.Event = field(default_factory=asyncio.Event)  # in the store, or not
    task: asyncio.Task = field(init=False)

    @property
    def ref(self) -> PRRef:
        return self.pr.ref

    @property
    def followup(self) -> bool:
        """After the review (a re-review, your message): if it fails, the review stands."""
        return self.kind not in _OWN

    @property
    def queued(self) -> bool:
        """It waits for one of the max_reviews slots (what you wait on doesn't)."""
        return self.kind not in _WAITED_ON


@dataclass
class _Ask:
    """A permission request from a PR's agent, for you (or your writing) to answer."""

    pr: PRRef
    rule: str | None  # the rule "always" would keep
    questions: list[dict] = field(default_factory=list)  # what the agent asks you, if it does
    answer: asyncio.Future[PermissionAnswer] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )


# What a new PR's proposal must say.
_NEW_PR_NEEDS = ("commit", "branch", "title")


class ReviewWorker(BaseWorker):
    """Runs reviews and follow-up turns, and records what they produce.

    What gets reviewed, how deep and when is up to the lead worker
    (:mod:`purr.workers.lead`); this one runs what it's asked to:

    - ``StartReview {pr, plan}`` starts a review following ``plan`` (a
      :class:`ReviewPlan`; a full review without one) and answers right away
      with its id; progress comes as events.
    - ``Rereview {pr, plan}`` has a finished review of a PR assigned to you
      look at its new commits, in the same session.
    - ``SendMessage {pr, text}`` says something in the PR's session.
    - ``StopAgent {pr}`` stops what the PR's agent is doing (see :meth:`stop_agent`).
    - At most ``max_reviews`` reviews (and re-reviews) run at once; the rest
      wait in line by the plan's priority, then in order, saying where they
      are. Your own messages in a PR's session don't wait.
    - On startup, reviews interrupted by the last shutdown are resumed.
    - When Claude Code wants to ask about something (its permissions decide,
      see :mod:`purr.review.policy`), a :class:`PermissionRequest` goes out,
      the PR needs you, and the agent waits for an ``AnswerPermission
      {request_id, allow, remember}`` job. ``remember`` (``repo`` or ``all``)
      keeps Claude Code's suggested rule (see :mod:`purr.review.rules`). When
      the agent asks you questions, the request has them, and the job's
      ``answers`` answer them (see :mod:`purr.review.questions`).
    - A full or deep review uses the repo's own review skill when it has one
      (see :mod:`purr.review.skills`): a deep one runs it, agents and all; a
      full one holds the PR to its bar. One clearly for reviewing PRs is chosen
      without asking (:class:`SkillChosen`); otherwise, if some skills may be,
      a :class:`SkillQuestion` asks you once and the review waits a while for
      a ``ChooseReviewSkill {repo, skill}`` answer. ``ListReviewSkills {repo}``
      lists them, for changing your mind.

    Stopping cancels running sessions; their reviews stay "running" in the
    store, which is how they get resumed next time.

    Args:
        name: Bus name.
        store: Where reviews, findings and actions are recorded.
        repos: Clones and worktrees.
        agent: Runs the agent sessions.
        github: Reads what's said on a PR, and where its branch is, for the agent.
        quick_model: Model for quick reviews and re-reviews (none: the agent's
            own); your messages in the PR's session always use the agent's own.
        permission_wait: Seconds an agent waits for a permission answer (and a
            review for an answer about the repo's review skill) before carrying
            on without it.
    """

    def __init__(
        self,
        name: str = REVIEW_WORKER,
        *,
        store: Store,
        repos: GitRepos,
        agent: ReviewAgent,
        github: GitHub,
        permission_wait: float = 300,
        max_reviews: int = 3,
        quick_model: str | None = None,
    ):
        super().__init__(name)
        self._store = store
        self._repos = repos
        self._agent = agent
        self._github = github
        self._permission_wait = permission_wait
        self._quick_model = quick_model
        self._runs: dict[PRRef, _Run] = {}  # what's running, by PR
        # What your last message set aside, by PR, for the agent to propose again as it was.
        self._set_aside: dict[PRRef, list[PendingAction]] = {}
        self._start_lock = asyncio.Lock()
        self._startup_task: asyncio.Task | None = None
        self._asks: dict[str, _Ask] = {}  # by request id
        # Stopped while the lead planned them: until when their start is refused.
        self._stop_ahead: dict[PRRef, float] = {}
        self._slots = Slots(max_reviews)
        # Per repo (lowercase): its review skill question, and until when reviews wait for it.
        self._skill_asks: dict[str, tuple[asyncio.Future[str | None], float]] = {}
        self._skill_locks: dict[str, asyncio.Lock] = {}
        self._said: dict[PRRef, list[Remark]] = {}  # what's said on each PR, as last polled
        self._seen: dict[PRRef, datetime] = {}  # when its agent last looked at what's said

    async def on_bus_message(self, message: BusMessage) -> None:
        await super().on_bus_message(message)
        if isinstance(message, SaidOnGitHub):
            await self._said_on_github(PRRef.parse(message.pr), message.said)
        elif isinstance(message, ActionResolved) and message.approved:
            self.create_task(self._pushed(message.action_id), f"{self}::pushed")

    async def on_activated(self, args: dict | None) -> None:
        await super().on_activated(args)
        self._startup_task = self.create_task(self._startup(), f"{self}::startup")

    async def stop(self) -> None:
        tasks = [t for t in [self._startup_task, *(run.task for run in self._runs.values())] if t]
        for task in tasks:
            await self.cancel_task(task, timeout=5)
        self._runs.clear()
        await super().stop()

    @property
    def running(self) -> set[PRRef]:
        return set(self._runs)

    async def _startup(self) -> None:
        await self._store.interrupt_runs()  # cut short by the last shutdown
        # A follow-up cut short (Purr quit mid-turn) leaves its PR "reviewing".
        settled = False
        for pr in await self._store.list_prs(state=PRState.REVIEWING):
            review = await self._store.latest_review(pr.ref)
            if review is None or review.status != ReviewStatus.RUNNING:
                await self._store.set_pr_state(pr.ref, await self._store.resting_state(pr.ref))
                settled = True
        # Done with no verdict, by the rule before: it needs one.
        for ref in await self._store.done_without_verdict():
            await self._store.set_pr_state(ref, await self._store.resting_state(ref))
            settled = True
        if settled:
            await self.send_bus_message(PRListUpdated(source=self.name))
        for review in await self._store.interrupted_reviews():
            pr = await self._store.get_pr(review.pr)
            if pr is None or pr.gh_state != GHState.OPEN:
                await self._store.fail_review(review.id, error="The PR is no longer open.")
                continue
            if pr.ref not in self._runs:
                logger.info(f"Resuming the review of {pr.ref}")
                self._launch(pr, review, kind="resume", prompt=RESUME_PROMPT)

    def _stopped_ahead(self, ref: PRRef) -> bool:
        """Whether you stopped the PR's run before it started (see :meth:`stop_agent`)."""
        return self._stop_ahead.pop(ref, 0) > time.monotonic()

    async def rereview(self, ref: PRRef, *, plan: ReviewPlan | None = None) -> bool:
        """Have a finished review look at the PR's new commits, in the same session.

        ``plan`` is what the lead planned for it (default: the review's last
        plan); only a deep one runs the repo's review skill again. Returns
        whether a re-review started.
        """
        async with self._start_lock:
            pr = await self._store.get_pr(ref)
            review = await self._store.latest_review(ref)
            if self._stopped_ahead(ref) or ref in self._runs or not rereviewable(pr, review):
                return False
            if plan:
                await self._store.set_review_plan(review.id, plan)
                review.plan = plan
            plan = review.plan or ReviewPlan()
            skill = review.skill if runs_skill(plan) else None
            prompt = rereview_prompt(review.head_sha, pr.head_sha, skill)
            if news := await self._news(pr):
                prompt = news_note(news) + prompt
            self._launch(pr, review, kind="rereview", prompt=prompt)
        await self._progress(ref, "Re-reviewing new commits")
        return True

    async def _pushed(self, action_id: str) -> None:
        """Purr pushed the agent's commits (you approved them): its review's findings were
        of the PR before them. If it found issues, the agent says which the commits resolve
        and submits those that still stand (see pushed_prompt), so the PR can be approved
        once none do, without a review all over again."""
        action = await self._store.get_pending_action(action_id)
        if not action or action.kind != ActionKind.PUSH or action.status != ActionStatus.EXECUTED:
            return
        ref, prompt = action.pr, pushed_prompt(action.payload["commit"])
        async with self._start_lock:
            pr, review = await self._store.get_pr(ref), await self._store.latest_review(ref)
            if pr is None or not await self._found_issues(review):
                return
            if run := self._runs.get(ref):  # at work already: it takes it up at its next step
                run.inbox.put_nowait(prompt)
                return
            self._launch(pr, review, kind="pushed", prompt=prompt)
        await self._progress(ref, "Checking what the push resolved")

    async def _found_issues(self, review: Review | None) -> bool:
        """Whether the review, finished in a session, found issues (not just nits)."""
        if review is None or review.status != ReviewStatus.FINISHED or not review.session_id:
            return False
        return Outcome.of(await self._store.findings(review.id)).found

    # -- Jobs ---------------------------------------------------------------------

    @handles(StartReview)
    async def handle_start_review(self, request: StartReview) -> ReviewOpened:
        review = await self.start_review(request.pr, plan=request.plan)
        return ReviewOpened(review_id=review.id)

    @handles(Rereview)
    async def handle_rereview(self, request: Rereview) -> Rereviewing:
        return Rereviewing(started=await self.rereview(request.pr, plan=request.plan))

    @handles(SendMessage)
    async def send_message(self, request: SendMessage) -> MessageSent:
        quoted = quote_note(request.quote) if request.quote else ""
        sent = await self.send_followup(request.pr, quoted + request.text)
        await self._store.add_prompt(request.pr, request.text)  # for the prompt's history
        return sent

    @handles(StopAgent)
    async def stop_agent(self, request: StopAgent) -> Done:
        """Stop the PR's agent, as Claude Code's esc does, and answer once it has.

        A turn in the PR's conversation (your question, a re-review) just ends: the
        review stands. A review gives way to the one before it, and what that one
        proposed is back; a PR's first review stays, cut short, and isn't started again
        by itself (r does). Stopped before it starts (the lead's still planning it), it
        doesn't.
        """
        run = self._runs.get(request.pr)
        if run is None:
            self._stop_ahead[request.pr] = time.monotonic() + STOP_AHEAD
            return Done()
        run.stopped = True
        # Once it's recorded, and so cut short in its turn (see _run): stopped before,
        # it'd never end, and the PR would stay under way till Purr restarts.
        await run.recorded.wait()
        run.task.cancel()
        await asyncio.wait({run.task}, timeout=10)
        return Done()

    @handles(AnswerPermission)
    async def answer_permission(self, request: AnswerPermission) -> PermissionAnswered:
        ask = self._asks.get(request.request_id)
        if ask is None or ask.answer.done():
            raise NotFound("Nothing is waiting for that")
        if ask.questions and request.allow and not request.answers:
            raise Invalid("The agent asks you something: answer it, or skip it")
        remember = request.remember if request.allow and ask.rule else None
        answers = request.answers if ask.questions and request.allow else None
        answer = PermissionAnswer(allowed=request.allow, remember=remember, answers=answers)
        ask.answer.set_result(answer)
        return PermissionAnswered(rule=ask.rule if remember else None)

    @handles(SetModel)
    async def set_model(self, request: SetModel) -> Done:
        await self._store.set_pr_model(request.pr, (request.model or "").strip() or None)
        return Done()

    @handles(ListRepoSkills)
    async def list_repo_skills(self, request: ListRepoSkills) -> RepoSkills:
        return RepoSkills(skills=repo_skills(await self._repo_plugin(_repo(request.repo))))

    @handles(ListReviewSkills)
    async def list_review_skills(self, request: ListReviewSkills) -> ReviewSkills:
        repo = _repo(request.repo)
        skills = review_skills(await self._repo_plugin(repo))
        return ReviewSkills(skills=skills, chosen=await self._store.review_skill(repo))

    @handles(ChooseReviewSkill)
    async def choose_review_skill(self, request: ChooseReviewSkill) -> Done:
        repo, skill = _repo(request.repo), request.skill
        if skill is not None:
            await self._store.set_review_skill(repo, skill, chosen_by="you")
            await self.send_bus_message(
                SkillChosen(source=self.name, repo=repo, skill=skill, chosen_by="you")
            )
        # Reviews waiting on the question go ahead (None: without a skill, for now).
        asked = self._skill_asks.get(repo.lower())
        if asked and not asked[0].done():
            asked[0].set_result(skill)
        return Done()

    # -- Starting -------------------------------------------------------------------

    async def start_review(self, ref: PRRef, *, plan: ReviewPlan | None = None) -> Review:
        """Start reviewing a PR in the background, following ``plan`` (default: a full review)."""
        plan = plan or ReviewPlan()
        async with self._start_lock:
            if self._stopped_ahead(ref):
                raise Invalid(f"You stopped {ref}'s review before it started")
            if ref in self._runs:
                raise Busy(f"{ref} is already being reviewed")
            pr = await self._store.get_pr(ref)
            if pr is None:
                raise NotFound(f"Purr doesn't know {ref}")
            # A new review supersedes whatever the last one proposed.
            superseded = await self._dismiss_pending(ref)
            review = await self._new_conversation(pr, plan)
            # The prompt depends on the repo's review skill, which may need asking.
            self._launch(pr, review, kind="review", superseded=superseded)
        await self.send_bus_message(
            ReviewStarted(source=self.name, pr=str(ref), plan=plan.to_dict())
        )
        await self.send_bus_message(PRListUpdated(source=self.name))
        return review

    async def _new_conversation(self, pr: PR, plan: ReviewPlan) -> Review:
        """A new review (a new conversation, in a new session) of the PR, under way."""
        review = await self._store.start_review(
            pr.ref,
            worktree_path=str(self._repos.worktree_path(pr.ref)),
            head_sha=pr.head_sha,
            plan=plan,
            session_id=str(uuid.uuid4()),
        )
        await self._store.set_pr_state(pr.ref, PRState.REVIEWING)
        return review

    async def send_followup(self, ref: PRRef, text: str) -> MessageSent:
        """Continue a PR's session with a message from the user.

        As in Claude Code: writing while the agent works goes to it straight
        away, for it to take up at its next step. Writing when it waits on you
        to decide something is deciding it: to a permission request, it's a no,
        and what to do instead; a proposal is set aside, and the agent proposes
        again if it still stands. A slash command (``/compact``) decides nothing,
        and waits until the agent's done.

        Returns what it did besides: answered a permission request, set proposals
        aside, or went to the agent at work.
        """
        if not text.strip():
            raise Invalid("Nothing to send")
        command = text.lstrip().startswith("/")  # /compact, a skill: not a reply
        async with self._start_lock:
            if run := self._runs.get(ref):
                return await self._write_while_working(run, text, command=command)
            return await self._write_new_turn(ref, text, command=command)

    async def _write_while_working(self, run: _Run, text: str, *, command: bool) -> MessageSent:
        """To the agent at work: a no to what it asks, with what to do instead, or a message
        it takes up at its next step. A command has to wait until it's done."""
        if command:
            raise Busy(f"The agent is still working on {run.ref}")
        if self._answer_instead(run.ref, text):
            return MessageSent(answered=True)
        run.inbox.put_nowait(text)
        if run.id:  # recorded
            entry = {"kind": "prompt", "text": text}
            await self._store.add_message(run.id, run.ref, entry, author="you")
        return MessageSent()

    async def _write_new_turn(self, ref: PRRef, text: str, *, command: bool) -> MessageSent:
        """A new turn in the PR's session, with what you wrote. Unless it's a command, it sets
        aside what the agent proposed, and tells it about replies to you on GitHub."""
        review = await self._store.latest_review(ref)
        pr = await self._store.get_pr(ref)
        if review is None or pr is None or not review.session_id:
            raise NotFound(f"{ref} hasn't been reviewed yet")
        sent = MessageSent()
        if not command:
            # You wrote instead of deciding what the agent proposed.
            self._set_aside[ref] = await self._dismiss_pending(ref)
            sent.set_aside = [action.description for action in self._set_aside[ref]]
            if sent.set_aside:
                text = set_aside_note(sent.set_aside) + text
            if dropped := await self._repos.take_dropped(ref):  # x on its push
                text = dropped_note(dropped) + text
            if news := await self._news(pr):
                text = news_note(news) + text
                sent.news = authors(news)
            if pr.replies:  # so it can help you answer them
                text = replies_note(pr.replies) + text
        self._launch(pr, review, kind="message", prompt=text)
        return sent

    async def _send_after(self, ref: PRRef, text: str) -> None:
        """What you wrote that the agent didn't get to read in its run, as a follow-up."""
        try:
            await self.send_followup(ref, text)
        except PurrError as e:
            logger.warning(f"Couldn't send what you wrote to {ref}'s agent: {e}")

    def _answer_instead(self, ref: PRRef, text: str) -> bool:
        """No to what the PR's agent asks to do, with what to do instead; whether it asked."""
        for ask in self._asks.values():
            if ask.pr == ref and not ask.answer.done():
                ask.answer.set_result(PermissionAnswer(allowed=False, instead=text))
                return True
        return False

    def _launch(
        self,
        pr: PR,
        review: Review,
        *,
        kind: str,
        prompt: str = "",
        superseded: list[PendingAction] = (),
    ):
        """Run the agent on ``pr`` in the background, following its review's plan.

        ``kind`` (review, resume, rereview, pushed or message) is what the run is
        recorded as, with every message in it (see Store.start_run), and how it runs (see
        _Run). All but a new review resume the review's session; a new review makes its
        own prompt.
        """
        plan = review.plan or ReviewPlan()
        run = _Run(
            pr=pr,
            review=review,
            kind=kind,
            plan=plan,
            prompt=prompt,
            resume=kind != "review",
            skill=review.skill if _uses_skill(kind, plan) else None,
            superseded=list(superseded),
        )
        run.task = self.create_task(self._run(run), f"{self}::review::{pr.ref}")
        self._runs[pr.ref] = run

    async def _take_slot(self, ref: PRRef, priority: Priority) -> None:
        """Wait for one of the ``max_reviews`` slots, in line by priority, then arrival."""
        turn = self._slots.join(ref, priority.rank)
        if turn.done():
            return
        try:
            await self._report_queue()
            await turn
        except asyncio.CancelledError:
            self._slots.leave(turn)
            raise
        await self._report_queue()

    async def _report_queue(self) -> None:
        for ahead, ref in enumerate(self._slots.waiting()):
            # Waiting for its turn: nothing's working on it yet.
            text = f"Queued, {ahead} ahead" if ahead else "Queued, next up"
            await self._progress(ref, text, waiting=True)

    # -- Running ----------------------------------------------------------------------

    async def _fetch_bases(self, run: _Run) -> None:
        """The PR's base, and the default branch with the repo's skills, fetched now: the
        review follows them as they are. If that fails, as they were fetched last."""
        try:
            await self._repos.fetch_bases(run.pr)
        except GitError as e:
            logger.warning(f"Couldn't fetch {run.ref}'s base: {e}")

    async def _repo_plugin(self, repo: str) -> Path | None:
        """The repo's skills and agents; a review goes ahead without them if they fail."""
        try:
            return await self._repos.plugin(repo)
        except Exception as e:
            logger.warning(f"Couldn't load {repo}'s skills and agents: {e}")
            return None

    async def _choose_skill(self, ref: PRRef, plugin: Path | None) -> str | None:
        """The repo skill a new review follows; None for Purr's own review.

        The repo's choice is kept. Until there is one: a skill clearly for
        reviewing PRs is chosen (and announced); otherwise, when some skills
        may be, you're asked, and the review waits a while for your answer.
        """
        skills = review_skills(plugin)
        names = {skill.name for skill in skills}
        async with self._skill_locks.setdefault(ref.repo.lower(), asyncio.Lock()):
            chosen = await self._store.review_skill(ref.repo)
            if chosen is not None:
                return chosen if chosen in names else None  # gone from the repo: Purr's own
            likely = [skill.name for skill in skills if skill.likely]
            if len(likely) == 1:
                await self._store.set_review_skill(ref.repo, likely[0], chosen_by="purr")
                await self.send_bus_message(
                    SkillChosen(source=self.name, repo=ref.repo, skill=likely[0], chosen_by="purr")
                )
                return likely[0]
            if not skills:
                return None
            answer = await self._ask_skill(ref, [asdict(skill) for skill in skills])
            return answer if answer in names else None

    async def _ask_skill(self, ref: PRRef, skills: list[dict]) -> str | None:
        """Ask which skill the repo's reviews follow (once per run), and wait a while."""
        key = ref.repo.lower()
        if key not in self._skill_asks:
            future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
            self._skill_asks[key] = (future, time.monotonic() + self._permission_wait)
            await self.send_bus_message(
                SkillQuestion(source=self.name, repo=ref.repo, skills=skills)
            )
        future, until = self._skill_asks[key]
        if future.done():
            return future.result()
        await self._progress(
            ref, "Waiting for you: should reviews here follow a repo skill?", waiting=True
        )
        try:
            return await asyncio.wait_for(asyncio.shield(future), until - time.monotonic())
        except TimeoutError:
            return None

    async def _run(self, run: _Run) -> None:
        """Run the agent on the PR in its turn, and record what came of it."""
        ref = run.ref
        slot = stopping = False
        result: AgentResult | None = None
        try:
            await self._record(run)
            await self._prepare(run)
            if run.queued:
                await self._take_slot(ref, run.plan.priority)
                slot = True
            result = await self._run_agent(run)
            if result.is_error:
                raise Failed(result.error or "The agent session failed")
            await self._finished(run, result)
        except asyncio.CancelledError:
            stopping = True  # either way, what you wrote that it didn't read isn't sent
            if not run.stopped:
                raise  # Purr is stopping; the review stays "running" and resumes next time
            asyncio.current_task().uncancel()  # you stopped it: it ends here, recorded
            await self._stopped_by_you(run)
        except Exception as e:
            logger.exception(f"Review of {ref} failed")
            await self._failed(run, e, result)
        finally:
            if slot:
                self._slots.release()
            self._end_run(run, stopping=stopping)

    async def _record(self, run: _Run) -> None:
        """The run in the store, with every message in it to come; you can stop it once
        it's there (see stop_agent)."""
        try:
            review = run.review
            run.id = await self._store.start_run(
                run.ref, kind=run.kind, review_id=review.id, session_id=review.session_id
            )
        finally:
            run.recorded.set()

    async def _prepare(self, run: _Run) -> None:
        """What a run needs before its turn: the repo's skills and, for a review, its prompt."""
        if run.followup:
            await self._store.set_pr_state(run.ref, PRState.REVIEWING)
            await self.send_bus_message(PRListUpdated(source=self.name))
        if run.kind in _COMPARED:
            await self._fetch_bases(run)
        run.plugin = await self._repo_plugin(run.ref.repo)
        if run.kind != "review":
            return
        uses = _uses_skill(run.kind, run.plan)
        run.skill = await self._choose_skill(run.ref, run.plugin) if uses else None
        await self._store.set_review_followed(run.review.id, run.skill)
        run.prompt = review_prompt(run.pr, _started_with(run))

    async def _run_agent(self, run: _Run) -> AgentResult:
        """Check out the PR and run the agent in its worktree."""
        ref, session_id = run.ref, run.review.session_id
        await self._store.run_started(run.id)
        await self._progress(ref, "Checking out the PR")
        worktree = await self._repos.checkout(ref, run.pr.head_sha)
        assert session_id
        exists = self._agent.session_exists  # reads files
        if run.resume and not await asyncio.to_thread(exists, session_id, worktree):
            # It never really started: begin again, under the same session ID.
            run.resume = False
            run.prompt = review_prompt(run.pr, _started_with(run))
        if run.kind in _COMPARED:
            run.prompt = await self._compared(run) + run.prompt
        run.prompt = await self._tools_known(run) + run.prompt
        await self._progress(ref, "Reviewing" if not run.followup else "Thinking")
        author = "you" if run.kind == "message" else "purr"
        await self._store.add_message(
            run.id, ref, {"kind": "prompt", "text": run.prompt}, author=author
        )
        return await self._agent.run(
            pr=run.pr,
            worktree=worktree,
            session_id=session_id,
            resume=run.resume,
            prompt=run.prompt,
            callbacks=self._callbacks(run),
            guidelines=await self._repos.guidelines(ref.repo),
            plugin=run.plugin,
            skill=run.skill,
            plan=run.plan,
            model=await self._model(ref, run.plan, run.kind),
            inbox=run.inbox,
        )

    async def _tools_known(self, run: _Run) -> str:
        """The agent knows Purr's tools as they are now, from here on. A new session gets
        them as they are; one that began with an older version, a note with them now (see
        tools_note), since Claude Code keeps showing it the old ones."""
        review = run.review
        if review.tools == TOOLS_VERSION:
            return ""
        await self._store.set_review_tools(review.id, TOOLS_VERSION)
        review.tools = TOOLS_VERSION
        return tools_note() if run.resume else ""

    async def _compared(self, run: _Run) -> str:
        """The note on the PR against its base as it is now, fetched first (see
        GitRepos.compare_with_base), for a review to start with; said in the PR's pane too.
        "" if git can't tell: the review goes on without it."""
        await self._progress(run.ref, f"Comparing with {run.pr.base or 'its base'}")
        others = await self._store.list_prs(repo=run.ref.repo, open_only=True)
        try:
            compared = await self._repos.compare_with_base(run.pr, others)
        except GitError as e:
            logger.warning(f"Couldn't compare {run.ref} with its base: {e}")
            return ""
        entry = {"kind": "base", "text": base_summary(compared)}
        await self.send_bus_message(
            SessionMessage(source=self.name, pr=str(run.ref), message=entry)
        )
        return base_note(compared)

    async def _finished(self, run: _Run, result: AgentResult) -> None:
        """Record a run that went well. A review, or a follow-up that submitted one, is
        finished; then the PR needs you, or a follow-up's rests (see Store.resting_state):
        done only if you'd given your verdict on it as it is."""
        await self._store.finish_run(run.id, result=result.metrics())
        if run.submitted or not run.followup:
            summary = run.submitted.get("summary") or result.text or "No summary."
            findings: list[Finding] = run.submitted.get("findings", [])
            await self._store.finish_review(
                run.review.id, summary=summary, findings=findings, head_sha=run.pr.head_sha
            )
            await self.send_bus_message(
                ReviewFinished(
                    source=self.name,
                    pr=str(run.ref),
                    summary=summary,
                    findings=[asdict(f) for f in findings],
                )
            )
        # A first review needs you, to read it and give your verdict; on your own PR, which
        # you can't give one, it needs you only if something waits on you.
        await self._settle(run.ref, None if run.followup or run.pr.authored else PRState.NEEDS_YOU)

    async def _failed(self, run: _Run, error: Exception, result: AgentResult | None) -> None:
        """Record a run that failed. A follow-up's failure is said in the PR's session, and
        the PR rests; a review fails, and the PR needs you."""
        entry = {"kind": "error", "text": str(error)}
        await self._store.add_message(run.id, run.ref, entry)
        await self._store.finish_run(
            run.id, error=str(error), result=result.metrics() if result else None
        )
        if run.followup:
            await self.send_bus_message(
                SessionMessage(source=self.name, pr=str(run.ref), message=entry)
            )
            await self._settle(run.ref)
            return
        await self._store.fail_review(run.review.id, error=str(error))
        await self.send_bus_message(
            ReviewFailed(source=self.name, pr=str(run.ref), error=str(error))
        )
        await self._settle(run.ref, PRState.NEEDS_YOU)

    async def _stopped_by_you(self, run: _Run) -> None:
        """Record a run you stopped (see :meth:`stop_agent`), and settle the PR: a follow-up's
        rests, a review's back to how it was before it."""
        entry = {"kind": "stopped"}
        await self._store.add_message(run.id, run.ref, entry, author="you")
        await self._store.finish_run(run.id, error=STOPPED)
        await self.send_bus_message(
            SessionMessage(source=self.name, pr=str(run.ref), message=entry)
        )
        dropped = False
        state = None  # a follow-up's: where it rests
        if not run.followup:
            dropped = await self._stop_review(run)
            # Resumed on starting Purr, it was "reviewing" before: as never reviewed.
            reviewing = run.pr.state == PRState.REVIEWING
            state = PRState.NOT_REVIEWED if reviewing else run.pr.state
        await self.send_bus_message(
            ReviewStopped(source=self.name, pr=str(run.ref), dropped=dropped)
        )
        await self._settle(run.ref, state)

    async def _stop_review(self, run: _Run) -> bool:
        """A review you stopped gives way to the one before it, with what that one proposed
        back; a first review stays, cut short. Returns whether it gave way."""
        if await self._store.review_before(run.review.id) is None:
            await self._store.fail_review(run.review.id, error=STOPPED)
            return False
        await self._store.drop_review(run.review.id)
        for action in run.superseded:
            back = await self._store.transition_action(
                action.id, expected=ActionStatus.DISMISSED, new=ActionStatus.PENDING
            )
            if back:
                await self.send_bus_message(
                    ActionPending(
                        source=self.name,
                        pr=str(run.ref),
                        action_id=action.id,
                        description=action.description,
                    )
                )
        return True

    def _end_run(self, run: _Run, *, stopping: bool) -> None:
        """Forget the PR's run. What you wrote that its agent didn't read goes in a new
        turn, unless Purr is stopping."""
        self._runs.pop(run.ref, None)
        unread = []
        while not run.inbox.empty():
            unread.append(run.inbox.get_nowait())
        if missed := [run.news[text] for text in unread if text in run.news]:
            self._seen[run.ref] = min(missed)  # it's still news: next turn, then
            unread = [text for text in unread if text not in run.news]
        if unread and not stopping:
            # Written as it finished, or to a CLI that can't take it mid-run.
            self.create_task(self._send_after(run.ref, "\n\n".join(unread)))

    async def _model(self, ref: PRRef, plan: ReviewPlan, kind: str) -> str | None:
        """The model for a run: yours for the PR (/model), else the cheaper one for quick
        work; you asking gets the full one. None: the agent's own."""
        pr = await self._store.get_pr(ref)
        if pr and pr.model:
            return pr.model
        if plan.depth == Depth.QUICK and kind != "message":
            return self._quick_model
        return None

    async def _settle(self, ref: PRRef, state: PRState | None = None) -> None:
        """Set the PR's state after a run (None: where it rests, see Store.resting_state):
        anything waiting on you means it needs you."""
        await self._progress(ref, "")  # nothing's happening any more
        if state is None:
            state = await self._store.resting_state(ref)
        elif await self._store.waits_on_you(ref):
            state = PRState.NEEDS_YOU
        await self._store.set_pr_state(ref, state)
        await self.send_bus_message(PRListUpdated(source=self.name))

    async def _progress(self, ref: PRRef, text: str, *, waiting: bool = False) -> None:
        await self.send_bus_message(
            ReviewProgress(source=self.name, pr=str(ref), text=text, waiting=waiting)
        )

    async def _dismiss_pending(self, ref: PRRef) -> list[PendingAction]:
        """Dismiss what the PR's agent proposed; returns what was."""
        dismissed = []
        for action in await self._store.pending_actions(ref):
            resolved = await self._store.transition_action(
                action.id, expected=ActionStatus.PENDING, new=ActionStatus.DISMISSED
            )
            if resolved:
                dismissed.append(action)
                await self.send_bus_message(
                    ActionResolved(
                        source=self.name, pr=str(ref), action_id=action.id, approved=False
                    )
                )
        return dismissed

    # -- What the agent reports while it runs -------------------------------------------

    def _callbacks(self, run: _Run) -> ReviewCallbacks:
        """How the agent reports back during ``run``."""
        return ReviewCallbacks(
            on_message=partial(self._on_message, run),
            on_submit=partial(self._on_submit, run),
            on_propose=partial(self._on_propose, run.ref),
            on_ask=partial(self._on_ask, run),
            on_threads=partial(self._on_threads, run.ref),
            on_propose_again=partial(self._on_propose_again, run.ref),
        )

    async def _on_message(self, run: _Run, entry: dict) -> None:
        """A transcript entry: recorded, shown in the PR's session, and said in its status."""
        if entry["kind"] == "task_progress":  # what a background task's up to: status
            await self._progress(run.ref, describe_background(entry))
            return
        # How many are out (status too), and what it's still writing (the whole of it
        # comes next) aren't kept.
        if entry["kind"] not in ("background", "partial"):
            await self._store.add_message(run.id, run.ref, entry)
        await self.send_bus_message(
            SessionMessage(source=self.name, pr=str(run.ref), message=entry)
        )
        if entry["kind"] == "tool_use":
            await self._progress(run.ref, describe_tool_use(entry["name"], entry["input"]))
        elif entry["kind"] == "task" and entry.get("event") == "started":
            await self._progress(run.ref, describe_background(entry))
        elif entry["kind"] == "thinking":
            await self._progress(run.ref, f"Thinking: {thought_headline(entry['text'])}")

    async def _on_submit(self, run: _Run, summary: str, findings: list[Finding]) -> None:
        run.submitted["summary"] = summary
        run.submitted["findings"] = findings

    async def _on_propose(
        self, ref: PRRef, kind: ActionKind, description: str, payload: dict
    ) -> str:
        """Keep what the agent proposes posting (or pushing), for you to approve; returns its
        action ID. Raises Refused if it can't be done."""
        pr = await self._store.get_pr(ref)
        if kind.verdict and pr and pr.authored:
            raise Refused(
                "It's the user's own PR: GitHub doesn't let them approve it or request "
                "changes. Propose a comment instead."
            )
        if kind == ActionKind.PUSH:
            description, payload = await self._push_proposal(ref, pr)
        elif kind == ActionKind.NEW_PR:
            description, payload = await self._new_pr_proposal(ref, pr, payload)
        await self._dismiss_pending(ref)  # a new recommendation replaces the old one
        action = await self._store.add_pending_action(
            ref, kind=kind, description=description, payload=payload
        )
        await self.send_bus_message(
            ActionPending(
                source=self.name, pr=str(ref), action_id=action.id, description=description
            )
        )
        return action.id

    async def _on_propose_again(self, ref: PRRef) -> str:
        """Propose again what your last message set aside, as it was: the agent stands by
        it, and needn't write it all out again. Returns what it is; raises Refused if
        nothing was set aside."""
        if not (actions := self._set_aside.pop(ref, [])):
            raise Refused("Nothing was set aside: propose it with propose_action.")
        action = actions[-1]  # one waits at a time: each proposal replaces the one before
        if action.kind in (ActionKind.PUSH, ActionKind.NEW_PR):
            raise Refused(
                "Purr checks a push or a new PR again each time: propose it with propose_action."
            )
        await self._on_propose(ref, action.kind, action.description, action.payload)
        return action.description

    async def _push_proposal(self, ref: PRRef, pr: PR | None) -> tuple[str, dict]:
        """What pushing the commits made in the PR's worktree would do: which, to which
        branch, on top of the head Purr knows. Raises Refused, saying why, if it can't be."""
        head = await self._pr_head(ref)
        if pr is None or head.sha != pr.head_sha:
            raise Refused(
                f"The PR has new commits on GitHub (its head is {head.sha[:7]}): Purr only "
                "pushes on top of the head it knows. Wait for Purr to see them, then commit "
                "on top of them."
            )
        try:
            unpushed = await self._repos.unpushed(ref, pr.head_sha, pr.base)
        except GitError as e:
            raise Refused(str(e)) from e
        if not (commits := unpushed.commits):
            raise Refused("There's nothing to push: commit your changes here first.")
        tip = commits[0][0]
        what = tip[:7] if len(commits) == 1 else f"{len(commits)} commits, up to {tip[:7]},"
        assert head.repo is not None
        where = f"{head.repo.partition('/')[0]}:{head.branch}"
        payload = {
            "commit": tip,
            "onto": pr.head_sha,
            "repo": head.repo,
            "branch": head.branch,
            "commits": [{"sha": sha, "subject": subject} for sha, subject in commits],
        }
        if not unpushed.replaces:
            return f"Push {what} to {where}", payload
        # Rewritten (a rebase, say): the push replaces the branch's commits.
        n = payload["replaces"] = unpushed.replaces
        replaced = f"{n} commit{'s' if n != 1 else ''}"
        return f"Force-push {what} to {where}, replacing its {replaced}", payload

    async def _new_pr_proposal(self, ref: PRRef, pr: PR | None, asked: dict) -> tuple[str, dict]:
        """What opening a new PR with the agent's commit would do: which commits, on which
        new branch, into which base (this PR's, unless it said). Raises Refused, saying
        why, if it can't be."""
        commit, branch, title = (str(asked.get(key) or "").strip() for key in _NEW_PR_NEEDS)
        if not (commit and branch and title):
            raise Refused("Say the PR's `commit`, a new `branch` name and its `title`.")
        if not (base := str(asked.get("base") or (pr.base if pr else "")).strip()):
            raise Refused("Say the branch it merges into (`base`).")
        try:
            commits = await self._repos.new_branch(ref.repo, commit, branch, base)
        except GitError as e:
            raise Refused(str(e)) from e
        payload = {
            "commit": commits[0][0],
            "branch": branch,
            "base": base,
            "title": title,
            "body": str(asked.get("body") or ""),
            "commits": [{"sha": sha, "subject": subject} for sha, subject in commits],
        }
        return f"Open a PR from {branch} into {base}: “{title}”", payload

    async def _pr_head(self, ref: PRRef) -> PRHead:
        """Where the PR's commits live, if you can push there. Raises Refused if not."""
        try:
            head = await self._github.pr_head(ref)
        except GitHubError as e:
            raise Refused(f"Couldn't read the PR's branch from GitHub: {e}") from e
        if head is None or head.repo is None:
            raise Refused("The PR's branch is gone (its fork was deleted?): nowhere to push.")
        if head.repo.lower() != ref.repo.lower() and not head.maintainer_can_modify:
            owner = head.repo.partition("/")[0].lower()
            if owner != (await self._github.viewer_login()).lower():
                raise Refused(
                    "The author doesn't allow edits by maintainers, so their branch can't be "
                    "pushed to. Suggest the change in a comment instead."
                )
        return head

    async def _on_ask(
        self, run: _Run, tool: str, tool_input: dict, reason: str, rules: list[str] = ()
    ) -> PermissionAnswer:
        """Ask you about a tool call the agent wants to make, and wait a while for the answer."""
        # The agent waits for the user, for a while; meanwhile the PR needs them.
        # Claude Code itself gives up after about ten minutes, and after that
        # the session refuses everything, so Purr answers first.
        description = describe_tool_use(tool, tool_input)
        request_id = uuid.uuid4().hex
        rule = ", ".join(rules)
        questions = questions_in(tool, tool_input)
        self._asks[request_id] = ask = _Ask(run.ref, rule=rule or None, questions=questions)
        await self._store.set_pr_state(run.ref, PRState.NEEDS_YOU)
        asked = {"tool": tool, "input": tool_input, "description": description, "reason": reason}
        await self._store.add_message(
            run.id, run.ref, {"kind": "permission_request", **asked}, author="agent"
        )
        await self.send_bus_message(
            PermissionRequest(
                source=self.name,
                pr=str(run.ref),
                request_id=request_id,
                tool=tool,
                description=description,
                reason=reason,
                rule=rule,
                questions=questions,
            )
        )
        await self.send_bus_message(PRListUpdated(source=self.name))
        answer = await self._wait_for_answer(request_id, ask)
        await self._answered(run, request_id, description, answer)
        return answer

    async def _wait_for_answer(self, request_id: str, ask: _Ask) -> PermissionAnswer:
        """Your answer to a permission request; no answer if it doesn't come in time."""
        try:
            return await asyncio.wait_for(asyncio.shield(ask.answer), self._permission_wait)
        except TimeoutError:
            return PermissionAnswer(allowed=None)
        finally:
            self._asks.pop(request_id, None)

    async def _answered(
        self, run: _Run, request_id: str, description: str, answer: PermissionAnswer
    ) -> None:
        """Back to work after a permission request: record and say how it was answered."""
        answered = answer.allowed is not None
        await self._store.set_pr_state(run.ref, PRState.REVIEWING)
        entry = {
            "kind": "permission_answer",
            "allowed": bool(answer.allowed),
            "answered": answered,
            "remember": answer.remember,
            **({"instead": answer.instead} if answer.instead else {}),
            **({"answers": answer.answers} if answer.answers else {}),
        }
        await self._store.add_message(run.id, run.ref, entry, author="you" if answered else "purr")
        await self.send_bus_message(
            PermissionResolved(
                source=self.name,
                pr=str(run.ref),
                request_id=request_id,
                allowed=bool(answer.allowed),
                answered=answered,
                description=description,
            )
        )
        await self.send_bus_message(PRListUpdated(source=self.name))

    async def _on_threads(self, ref: PRRef) -> dict:
        """What's said on the PR, for the agent (get_review_threads), from GitHub now:
        comments on it, reviews' text, and its review threads. From now on, only what's
        said after is news to it."""
        self._seen[ref] = datetime.now(UTC)
        try:
            details, threads = await asyncio.gather(
                self._github.pr_details([ref]), self._github.review_threads(ref)
            )
        except GitHubError as e:
            logger.warning(f"Couldn't read what's said on {ref}: {e}")
            return {"error": f"Couldn't read it from GitHub: {e}"}
        found = details.get(ref)
        comments = [_comment(comment) for comment in found.conversation] if found else []
        return {"comments": comments, "threads": threads}

    # -- What's said on GitHub, for the agents ------------------------------------------

    async def _said_on_github(self, ref: PRRef, said: list[Remark]) -> None:
        """What the last poll read on a PR. If its agent's at work, and has looked at
        what's said already, what's new goes to it, for it to take up at its next step."""
        self._said[ref] = said
        run = self._runs.get(ref)
        if run is None or run.stopped or ref not in self._seen:
            return
        before = self._seen[ref]
        if not (pr := await self._store.get_pr(ref)) or not (news := await self._news(pr)):
            return
        note = news_note(news)
        run.news[note] = before
        run.inbox.put_nowait(note)
        who = ", ".join(authors(news))
        entry = {"kind": "news", "text": who}
        await self.send_bus_message(SessionMessage(source=self.name, pr=str(ref), message=entry))

    async def _news(self, pr: PR) -> list[Remark]:
        """What was said on the PR on GitHub since its agent last looked (but replies to
        you, which have a note of their own). From now on, it has."""
        since = self._seen.get(pr.ref) or await self._last_turn(pr.ref)
        self._seen[pr.ref] = datetime.now(UTC)
        replies = {(reply.author, reply.at) for reply in pr.replies}
        said = self._said.get(pr.ref, [])
        return [r for r in said if _after(r.at, since) and (r.author, r.at) not in replies]

    async def _last_turn(self, ref: PRRef) -> datetime | None:
        """When the PR's agent last took a turn (after a restart, Purr doesn't know when
        it last looked at what's said)."""
        runs = await self._store.runs(ref)
        at = runs[-1].get("queued_at") if runs else None
        return datetime.fromisoformat(at) if at else None


def _comment(comment: PRComment) -> dict:
    """A comment on the PR, or a review's text, for the agent."""
    found = {"author": comment.author, "at": comment.at, "review": comment.state}
    return {**{k: v for k, v in found.items() if v}, "yours": comment.mine, "body": comment.body}


def _after(at: str, since: datetime | None) -> bool:
    """Whether ``at`` (ISO, as GitHub writes it) is after ``since`` (None: always)."""
    try:
        return since is None or datetime.fromisoformat(at) > since
    except ValueError:
        return False
