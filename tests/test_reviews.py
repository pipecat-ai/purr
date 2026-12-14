"""The review worker on a real bus, with a scripted agent."""

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from pipecat.bus import BusMessage
from pipecat.workers.base_worker import BaseWorker
from pipecat.workers.runner import WorkerRunner

from purr.git import GitError
from purr.jobs import Busy, Done, Invalid, NotFound, R, Request, request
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
    PlanReviews,
    PRChanged,
    PurrEvent,
    ReviewFailed,
    ReviewFinished,
    ReviewProgress,
    ReviewStarted,
    ReviewStopped,
    SendMessage,
    SessionMessage,
    SetModel,
    SkillChosen,
    SkillQuestion,
    StartReview,
    StopAgent,
    Synced,
)
from purr.models import (
    PR,
    ActionKind,
    ActionStatus,
    Depth,
    PendingAction,
    PRHead,
    PRRef,
    PRState,
    Reply,
    ReviewPlan,
    ReviewStatus,
)
from purr.review.agent import RESUME_PROMPT, tools_note
from purr.review.tools import TOOLS_VERSION
from purr.store import Store
from purr.workers import ActivityWorker, LeadWorker, ReviewWorker
from purr.workers.reviews import STOPPED
from tests.fakes import FakeAgent, FakeGitHub, FakeLead, FakeRepos, give_verdict, make_plugin

REF = PRRef("pipecat-ai/pipecat", 2841)


def make_pr(**kwargs) -> PR:
    kwargs.setdefault("head_sha", "abc123")
    kwargs.setdefault("number", REF.number)
    return PR(
        repo=REF.repo,
        title="Add message bus",
        author="someone",
        url="https://github.com/pipecat-ai/pipecat/pull/2841",
        updated_at="2026-11-20T10:00:00Z",
        **kwargs,
    )


class Client(BaseWorker):
    def __init__(self):
        super().__init__("client")
        self.events: list[PurrEvent] = []

    async def on_bus_message(self, message: BusMessage) -> None:
        await super().on_bus_message(message)
        if isinstance(message, PurrEvent):
            self.events.append(message)

    def of(self, kind: type) -> list:
        return [e for e in self.events if isinstance(e, kind)]

    async def request(self, req: Request[R]) -> R:
        return await request(self, req, timeout=5)


async def eventually(check: Callable[[], Awaitable[bool] | bool], timeout: float = 5) -> None:
    async def wait():
        while True:
            result = check()
            if await result if asyncio.iscoroutine(result) else result:
                return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout)


class Setup:
    def __init__(self, store, agent, repos, client, runner, lead, github):
        self.store, self.agent, self.repos, self.client, self.runner = (
            store,
            agent,
            repos,
            client,
            runner,
        )
        self.lead, self.github = lead, github

    async def state(self) -> PRState:
        return (await self.store.get_pr(REF)).state


@pytest.fixture
async def make(tmp_path):
    """Builds a running setup; ``before_start`` can seed the store first."""
    cleanups = []

    async def build(
        before_start=None, auto_review=True, permission_wait=300, max_reviews=3
    ) -> Setup:
        store = await Store.open(":memory:")
        agent, repos, client, lead = FakeAgent(), FakeRepos(tmp_path), Client(), FakeLead()
        github = FakeGitHub()
        if before_start:
            await before_start(store, agent)
        worker = ReviewWorker(
            store=store,
            repos=repos,
            agent=agent,
            github=github,
            permission_wait=permission_wait,
            max_reviews=max_reviews,
            quick_model="quick-model",
        )
        # The lead decides what gets reviewed (assigned PRs, new commits).
        lead_worker = LeadWorker(
            store=store,
            agent=lead,
            repos=repos,
            auto_review=auto_review,
            settle=0.01,
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(ActivityWorker(store=store), worker, lead_worker, client)
        task = asyncio.create_task(runner.run(auto_end=False))

        async def cleanup():
            await runner.end()
            await asyncio.wait_for(task, 5)
            await store.close()

        cleanups.append(cleanup)
        await asyncio.sleep(0.05)
        return Setup(store, agent, repos, client, runner, lead, github)

    yield build
    for cleanup in cleanups:
        await cleanup()


async def test_a_review_produces_findings_and_a_pending_action(make):
    s = await make()
    await s.store.upsert_pr(make_pr())

    opened = await s.client.request(StartReview(pr=REF))
    assert opened.review_id == (await s.store.latest_review(REF)).id
    await eventually(lambda: s.client.of(ReviewFinished))

    review = await s.store.latest_review(REF)
    assert review.status == ReviewStatus.FINISHED
    assert review.summary == "Clean refactor, one race."
    assert review.worktree_path == str(s.repos.worktree_path(REF))
    assert [(f.file, f.line) for f in await s.store.findings(review.id)] == [("bus.py", 42)]
    [action] = await s.store.pending_actions(REF)
    assert action.payload["comments"][0]["body"] == "Race here"
    await eventually(lambda: s.state())
    assert await s.state() == PRState.NEEDS_YOU

    assert s.client.of(ReviewStarted) and s.client.of(ActionPending) and s.client.of(SessionMessage)
    assert s.repos.checkouts == [(REF, "abc123")]
    assert s.agent.runs[0]["resume"] is False
    assert s.agent.runs[0]["session_id"] == review.session_id

    # Starting again supersedes the pending action, and re-reviews.
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: len(s.client.of(ReviewFinished)) == 2)
    assert (await s.store.get_pending_action(action.id)).status == ActionStatus.DISMISSED
    assert s.client.of(ActionResolved)


async def test_prs_assigned_to_you_are_reviewed_automatically(make):
    s = await make()
    await s.store.upsert_pr(make_pr(assigned_to_me=True))
    await s.client.send_bus_message(
        PRChanged(source="github", pr=str(REF), change="assigned", title="Add message bus")
    )
    await eventually(lambda: s.client.of(ReviewFinished))


async def test_already_assigned_prs_are_reviewed_once_synced(make):
    async def seed(store, agent):
        await store.upsert_pr(make_pr(assigned_to_me=True))

    s = await make(before_start=seed)
    # Not from what the store remembers: the PR may have closed meanwhile.
    await asyncio.sleep(0.1)
    assert s.agent.runs == []
    # Once a poll has brought the store up to date, it's reviewed.
    await s.client.send_bus_message(Synced(source="github"))
    await eventually(lambda: s.client.of(ReviewFinished))
    # Later polls don't review it again.
    await s.client.send_bus_message(Synced(source="github"))
    await asyncio.sleep(0.1)
    assert len(s.agent.runs) == 1


def replied(by: str) -> PRChanged:
    return PRChanged(source="github", pr=str(REF), change="replied", title="Add message bus", by=by)


async def test_replies_to_you_start_nothing(make):
    s = await make()
    await s.store.upsert_pr(make_pr())  # replies to you need you, that's all
    await s.store.set_replies(REF, [Reply("alice", "Thoughts?", "2026-11-21T10:00:00Z")])
    await s.client.send_bus_message(replied("alice"))
    await asyncio.sleep(0.2)
    assert s.agent.runs == []


async def test_no_auto_review_when_turned_off(make):
    async def seed(store, agent):
        await store.upsert_pr(make_pr(assigned_to_me=True))

    s = await make(before_start=seed, auto_review=False)
    await s.client.send_bus_message(Synced(source="github"))
    await asyncio.sleep(0.1)
    assert s.agent.runs == []


async def test_a_failed_review_needs_you(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    s.agent.fail_with = "out of credits"

    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFailed))
    review = await s.store.latest_review(REF)
    assert review.status == ReviewStatus.FAILED and review.error == "out of credits"
    await eventually(lambda: s.state())
    assert await s.state() == PRState.NEEDS_YOU


async def test_one_review_at_a_time_per_pr(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    s.agent.gate = asyncio.Event()

    await s.client.request(StartReview(pr=REF))
    with pytest.raises(Busy, match="already being reviewed"):
        await s.client.request(StartReview(pr=REF))
    # What you write while it works goes to it, as in Claude Code; commands wait.
    sent = await s.client.request(SendMessage(pr=REF, text="why?"))
    assert sent == MessageSent()
    with pytest.raises(Busy, match="still working"):
        await s.client.request(SendMessage(pr=REF, text="/compact"))
    s.agent.gate.set()
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.read == ["why?"] and len(s.agent.runs) == 1


async def test_what_the_agent_didnt_read_in_its_run_comes_after(make):
    """Written as it finished, or to a Claude Code that can't take it mid-run."""
    s = await make()
    await s.store.upsert_pr(make_pr())
    s.agent.gate, s.agent.reads_inbox = asyncio.Event(), False
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.agent.runs)
    await s.client.request(SendMessage(pr=REF, text="and the tests?"))
    s.agent.gate.set()
    await eventually(lambda: len(s.agent.runs) == 2)
    assert s.agent.runs[1]["prompt"].endswith("and the tests?")


async def test_the_agent_is_told_its_commits_were_dropped(make):
    """x on its push dropped its commits: the next thing you write tells it, once."""
    s = await make()
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: REF not in s.runner.get_worker(REVIEW_WORKER).running)
    await s.repos.drop(REF, "abc")
    await s.client.request(SendMessage(pr=REF, text="Try it another way"))
    await eventually(lambda: len(s.agent.runs) == 2)
    assert "Purr dropped your commits (up to ddddddd)" in s.agent.runs[1]["prompt"]
    await eventually(lambda: REF not in s.runner.get_worker(REVIEW_WORKER).running)
    await s.client.request(SendMessage(pr=REF, text="And?"))
    await eventually(lambda: len(s.agent.runs) == 3)
    assert "dropped" not in s.agent.runs[2]["prompt"]


async def test_whats_new_on_github_goes_to_the_agent_once(make):
    """What's said on GitHub after the agent last looked: with what you write next, or
    while it works, at its next step. Once."""
    from datetime import UTC, datetime

    from purr.messages import SaidOnGitHub
    from purr.models import Remark

    def now() -> str:
        return datetime.now(UTC).isoformat()

    def said(*remarks) -> SaidOnGitHub:
        return SaidOnGitHub(source="github", pr=str(REF), said=list(remarks))

    s = await make()
    reviews = s.runner.get_worker(REVIEW_WORKER)
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: REF not in reviews.running)  # it looked, in its review
    alice = Remark("alice", "Is this thread-safe?", now())
    await s.client.send_bus_message(said(alice))
    sent = await s.client.request(SendMessage(pr=REF, text="Thoughts?"))
    assert sent.news == ["alice"]
    await eventually(lambda: len(s.agent.runs) == 2)
    assert "(from alice)" in s.agent.runs[1]["prompt"]
    assert "Is this thread-safe?" in s.agent.runs[1]["prompt"]
    assert s.agent.runs[1]["prompt"].endswith("</purr-note>\n\nThoughts?")
    await eventually(lambda: REF not in reviews.running)
    sent = await s.client.request(SendMessage(pr=REF, text="And?"))  # told once
    assert sent.news == []
    await eventually(lambda: len(s.agent.runs) == 3)
    assert "New on GitHub" not in s.agent.runs[2]["prompt"]
    await eventually(lambda: REF not in reviews.running)

    # While it works: it takes it up at its next step.
    s.agent.gate = asyncio.Event()
    await s.client.request(SendMessage(pr=REF, text="Look again"))
    await eventually(lambda: len(s.agent.runs) == 4)
    bob = Remark("bob", "LGTM", now(), review="APPROVED")
    await s.client.send_bus_message(said(alice, bob))
    told = s.client.of
    await eventually(lambda: any(e.message.get("kind") == "news" for e in told(SessionMessage)))
    s.agent.gate.set()
    await eventually(lambda: any("(from bob)" in text for text in s.agent.read))
    await eventually(lambda: REF not in reviews.running)

    # It ended before it read it: no turn for it alone, but the next one has it.
    s.agent.gate, s.agent.reads_inbox = asyncio.Event(), False
    await s.client.request(SendMessage(pr=REF, text="Once more"))
    await eventually(lambda: len(s.agent.runs) == 5)
    carol = Remark("carol", "Needs a test", now(), "bus.py:42")
    await s.client.send_bus_message(said(alice, bob, carol))
    await asyncio.sleep(0.05)
    s.agent.gate.set()
    await eventually(lambda: REF not in reviews.running)
    await asyncio.sleep(0.1)
    assert len(s.agent.runs) == 5
    s.agent.reads_inbox = True
    await s.client.request(SendMessage(pr=REF, text="Last one"))
    await eventually(lambda: len(s.agent.runs) == 6)
    assert "(from carol)" in s.agent.runs[5]["prompt"]


async def test_whats_new_after_a_restart_is_since_the_last_turn(make):
    """After a restart, Purr doesn't know when the agent last looked: what's said since
    its last turn is news to it, what's said before isn't."""
    from datetime import UTC, datetime

    from purr.messages import SaidOnGitHub
    from purr.models import Remark

    async def seed(store, agent):
        await store.upsert_pr(make_pr())
        review = await store.start_review(REF, session_id="11111111-1111-1111-1111-111111111111")
        await store.start_run(REF, kind="review", review_id=review.id, session_id=None)
        await store.finish_review(review.id, summary="ok", findings=[])
        await store.set_pr_state(REF, PRState.NEEDS_YOU)
        agent.sessions.add("11111111-1111-1111-1111-111111111111")

    s = await make(before_start=seed)
    old = Remark("alice", "Seen it", "2020-01-01T00:00:00Z")
    new = Remark("bob", "Needs a test", datetime.now(UTC).isoformat())
    await s.client.send_bus_message(SaidOnGitHub(source="github", pr=str(REF), said=[old, new]))
    sent = await s.client.request(SendMessage(pr=REF, text="Thoughts?"))
    assert sent.news == ["bob"]


async def test_a_review_starts_from_its_base_as_it_is_now(make):
    """Reviews and re-reviews compare the PR with its base, fetched first: the agent's told
    ahead of its prompt, and the PR's pane says it. What you write isn't; and when git can't
    tell, the review goes on without it."""
    from purr.git import BaseCompared

    s = await make()
    reviews = s.runner.get_worker(REVIEW_WORKER)
    landed = (("d1", "#9 Fix a"),)
    s.repos.compared = BaseCompared("main", "refs/purr/heads/main", True, "abc", 2, landed, ())
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    [run] = s.agent.runs
    summary = "Compared with main, fetched just now: 2 commits since it branched, 1 in its files"
    assert run["prompt"].startswith(f"<purr-note>{summary}")
    assert "- d1 #9 Fix a" in run["prompt"]
    [shown] = [m for m in s.client.of(SessionMessage) if m.message.get("kind") == "base"]
    assert shown.message["text"] == f"{summary} · merges cleanly"
    assert s.repos.compared_with == [(REF, 1)]  # with the repo's open PRs: this one
    assert s.repos.fetched == [REF]  # first, for the repo's skills
    await eventually(lambda: REF not in reviews.running)

    await s.client.request(SendMessage(pr=REF, text="Thoughts?"))
    await eventually(lambda: len(s.agent.runs) == 2)
    assert "Compared with" not in s.agent.runs[1]["prompt"] and s.repos.fetched == [REF]
    await eventually(lambda: REF not in reviews.running)

    del s.repos.compared  # git can't tell
    await s.store.upsert_pr(make_pr(assigned_to_me=True, head_sha="def456"))
    assert await reviews.rereview(REF)
    await eventually(lambda: len(s.agent.runs) == 3)
    assert s.agent.runs[2]["prompt"].startswith("The author pushed new commits")
    assert len(s.repos.compared_with) == 2 and s.repos.fetched == [REF, REF]


async def test_the_agent_proposes_again_what_you_set_aside_without_writing_it_out(make):
    """It still stands by what your message set aside: propose_again puts it back as it
    was, rather than the agent writing it all out again. Once: then nothing's set aside."""
    s = await make()
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    reviews = s.runner.get_worker(REVIEW_WORKER)
    await eventually(lambda: REF not in reviews.running)
    [proposal] = await s.store.pending_actions(REF)

    s.agent.again = True
    await s.client.request(SendMessage(pr=REF, text="Is the race real?"))
    await eventually(lambda: len(s.agent.runs) == 2 and REF not in reviews.running)
    assert "call propose_again" in s.agent.runs[1]["prompt"]
    [again] = await s.store.pending_actions(REF)
    assert again.id != proposal.id  # a proposal of its own, to approve or dismiss
    assert (again.kind, again.description, again.payload) == (
        proposal.kind, proposal.description, proposal.payload,
    )  # fmt: skip
    assert s.client.of(ActionPending)[-1].action_id == again.id
    assert s.agent.refused == []

    await s.client.request(SendMessage(pr=REF, text="/compact"))  # sets nothing aside
    await eventually(lambda: len(s.agent.runs) == 3 and REF not in reviews.running)
    assert s.agent.refused == ["Nothing was set aside: propose it with propose_action."]
    assert [a.id for a in await s.store.pending_actions(REF)] == [again.id]

    # A push is checked again each time (the PR may have moved on): propose_action.
    push = await s.store.add_pending_action(REF, kind=ActionKind.PUSH, description="Push 1")
    await s.client.request(SendMessage(pr=REF, text="Push it?"))
    await eventually(lambda: len(s.agent.runs) == 4 and REF not in reviews.running)
    assert "propose it with propose_action" in s.agent.refused[-1]
    assert "push" in s.agent.refused[-1] and push.id not in s.agent.refused[-1]


async def test_follow_up_continues_the_session(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    # Finished, and its run over (it says so before it settles the PR).
    await eventually(lambda: REF not in s.runner.get_worker(REVIEW_WORKER).running)

    [proposal] = await s.store.pending_actions(REF)
    s.agent.gate = asyncio.Event()
    sent = await s.client.request(SendMessage(pr=REF, text="Is the race real?"))
    assert sent == MessageSent(set_aside=[proposal.description])
    await eventually(lambda: len(s.agent.runs) == 2)
    followup = s.agent.runs[1]
    assert followup["resume"] is True and followup["session_id"] == s.agent.runs[0]["session_id"]
    # Writing instead of approving sets the proposal aside, and the agent's told so.
    assert followup["prompt"].endswith("\n\nIs the race real?")
    assert "set aside" in followup["prompt"] and proposal.description in followup["prompt"]
    # It answers first; the same proposal again is a line, not all of it.
    assert "First answer what they wrote" in followup["prompt"]
    assert '"I still propose …"' in followup["prompt"]
    assert not await s.store.pending_actions(REF)
    assert s.client.of(ActionResolved)[-1].action_id == proposal.id
    # It proposes again (the fake always does), and the PR needs you again.
    s.agent.gate.set()
    await eventually(lambda: len(s.client.of(ReviewFinished)) == 2)
    await eventually(lambda: REF not in s.runner.get_worker(REVIEW_WORKER).running)
    assert len(await s.store.pending_actions(REF)) == 1
    assert await s.state() == PRState.NEEDS_YOU

    # A slash command isn't a reply: the proposal stays.
    await s.client.request(SendMessage(pr=REF, text="/compact"))
    await eventually(lambda: len(s.agent.runs) == 3)
    assert s.agent.runs[2]["prompt"] == "/compact"


async def test_interrupted_reviews_resume_on_startup(make):
    async def seed(store, agent):
        await store.upsert_pr(make_pr())
        review = await store.start_review(REF, session_id="11111111-1111-1111-1111-111111111111")
        await store.set_review_tools(review.id, TOOLS_VERSION)
        await store.set_pr_state(REF, PRState.REVIEWING)
        agent.sessions.add("11111111-1111-1111-1111-111111111111")

    s = await make(before_start=seed)
    await eventually(lambda: s.client.of(ReviewFinished))
    run = s.agent.runs[0]
    assert run["resume"] is True and run["prompt"] == RESUME_PROMPT


async def test_an_agent_that_knows_older_tools_is_told_them_once(make):
    """Claude Code keeps showing a session the definitions of Purr's tools it began with,
    even resumed with new ones. A session that began with an older version is told what
    they are now on its next turn, and only then."""
    s = await make()
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    review = await s.store.latest_review(REF)
    assert review.tools == TOOLS_VERSION  # it began with them as they are
    assert not s.agent.runs[0]["prompt"].startswith(tools_note())

    async def turn(text: str) -> str:
        runs = len(s.agent.runs)
        await s.client.request(SendMessage(pr=REF, text=text))
        await eventually(lambda: len(s.agent.runs) > runs)
        await eventually(lambda: REF not in s.runner.get_worker(REVIEW_WORKER).running)
        return s.agent.runs[-1]["prompt"]

    assert "Purr's tools changed" not in await turn("Thanks")
    await s.store.set_review_tools(review.id, "0ld0ld0ld0ld")  # from an older Purr
    told = await turn("Open a new PR")
    assert told.startswith(tools_note()) and told.endswith("Open a new PR")
    assert "Purr's tools changed" not in await turn("Thanks")


async def test_stopping_leaves_the_review_to_resume(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    s.agent.gate = asyncio.Event()
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.agent.runs)

    await s.runner.end()
    await asyncio.sleep(0.1)
    assert (await s.store.latest_review(REF)).status == ReviewStatus.RUNNING


async def test_esc_stops_a_follow_up_and_the_review_stands(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    review = await s.store.latest_review(REF)
    s.agent.gate = asyncio.Event()
    await s.client.request(SendMessage(pr=REF, text="Dig into the whole bus"))
    await eventually(lambda: len(s.agent.runs) == 2)

    assert await s.client.request(StopAgent(pr=REF)) == Done()
    assert REF not in s.runner.get_worker(REVIEW_WORKER).running
    [stopped] = s.client.of(ReviewStopped)
    assert not stopped.dropped
    assert s.client.of(SessionMessage)[-1].message == {"kind": "stopped"}
    # The review stands. Its proposal was set aside by writing, and that's no verdict:
    # the PR still needs you.
    assert (await s.store.latest_review(REF)).id == review.id
    await eventually(lambda: _statuses(s, ["finished", "failed"]))
    assert (await s.store.runs(REF))[1]["error"] == STOPPED
    assert await s.state() == PRState.NEEDS_YOU


async def test_esc_as_a_follow_up_starts_still_stops_it(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    await eventually(lambda: REF not in s.runner.get_worker(REVIEW_WORKER).running)
    # esc lands before the run is even in the store.
    recording = asyncio.Event()
    start_run = s.store.start_run

    async def slow_start(*args, **kwargs):
        await recording.wait()
        return await start_run(*args, **kwargs)

    s.store.start_run = slow_start
    await s.client.request(SendMessage(pr=REF, text="Dig into the whole bus"))
    stopping = asyncio.ensure_future(s.client.request(StopAgent(pr=REF)))
    await asyncio.sleep(0.05)
    recording.set()
    assert await stopping == Done()
    # It ended, recorded as stopped: not under way till Purr restarts.
    assert REF not in s.runner.get_worker(REVIEW_WORKER).running
    await eventually(lambda: s.client.of(ReviewStopped))
    assert (await s.store.runs(REF))[-1]["error"] == STOPPED


async def test_esc_stops_a_review_again_and_brings_back_the_one_before(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    first = await s.store.latest_review(REF)
    [proposal] = await s.store.pending_actions(REF)
    s.agent.gate = asyncio.Event()
    await s.client.request(StartReview(pr=REF))  # r again: the proposal's set aside
    await eventually(lambda: len(s.agent.runs) == 2)
    assert not await s.store.pending_actions(REF)

    await s.client.request(StopAgent(pr=REF))
    assert s.client.of(ReviewStopped)[-1].dropped
    # The first review is back, with what it proposed, and the PR needs you as before.
    assert (await s.store.latest_review(REF)).id == first.id
    assert [a.id for a in await s.store.pending_actions(REF)] == [proposal.id]
    assert s.client.of(ActionPending)[-1].action_id == proposal.id
    await eventually(lambda: s.state())
    assert await s.state() == PRState.NEEDS_YOU


async def test_a_first_review_stopped_stays_and_isnt_started_again_by_itself(make):
    s = await make()
    await s.store.upsert_pr(make_pr(assigned_to_me=True))
    s.agent.gate = asyncio.Event()
    await s.client.send_bus_message(Synced(source="github"))
    await eventually(lambda: s.agent.runs)

    await s.client.request(StopAgent(pr=REF))
    review = await s.store.latest_review(REF)
    assert review.status == ReviewStatus.FAILED and review.error == STOPPED
    assert not s.client.of(ReviewStopped)[-1].dropped
    assert await s.state() == PRState.NOT_REVIEWED
    # The next poll doesn't start it again; asking for it (r) does.
    await s.client.send_bus_message(Synced(source="github"))
    await asyncio.sleep(0.1)
    assert len(s.agent.runs) == 1
    s.agent.gate.set()
    await s.client.request(PlanReviews(prs=[REF]))
    await eventually(lambda: s.client.of(ReviewFinished))


async def test_esc_while_the_lead_plans_keeps_the_review_from_starting(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    # Nothing's running yet (the lead's planning it): it won't start when asked to...
    assert await s.client.request(StopAgent(pr=REF)) == Done()
    with pytest.raises(Invalid, match="stopped"):
        await s.client.request(StartReview(pr=REF))
    assert s.agent.runs == []
    # ...that once.
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))


async def test_a_first_review_is_under_way_while_the_lead_plans_it(make):
    """Reviewing from the moment its review is planned, so it never shows as not reviewed
    in between (once you're assigned it, say); not reviewed again if it doesn't start."""
    s = await make(auto_review=False)
    await s.store.upsert_pr(make_pr())
    s.lead.gate = asyncio.Event()
    planning = asyncio.create_task(s.client.request(PlanReviews(prs=[REF])))
    await eventually(lambda: s.lead.notes)
    assert await s.state() == PRState.REVIEWING

    await s.client.request(StopAgent(pr=REF))  # esc
    s.lead.gate.set()
    planned = await planning
    assert "stopped" in planned.errors[str(REF)]
    assert await s.state() == PRState.NOT_REVIEWED
    assert s.agent.runs == []


async def test_the_agent_waits_for_permission(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    s.agent.ask = ("Bash", {"command": "uv run pytest"}, "only read-only commands are pre-approved")

    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(PermissionRequest))
    [request] = s.client.of(PermissionRequest)
    assert request.description == "$ uv run pytest"
    assert await s.state() == PRState.NEEDS_YOU
    assert not s.client.of(ReviewFinished)

    answer = AnswerPermission(request_id=request.request_id, allow=True)
    assert await s.client.request(answer) == PermissionAnswered(rule=None)
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.answers == [True]
    with pytest.raises(NotFound):  # already answered
        await s.client.request(answer)


async def test_writing_when_asked_for_permission_says_no_and_what_to_do(make):
    """As in Claude Code: "No, and tell Claude what to do differently"."""
    s = await make()
    await s.store.upsert_pr(make_pr())
    s.agent.ask = ("Bash", {"command": "uv run pytest"}, "not pre-approved")
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(PermissionRequest))

    text = "Only run tests/test_bus.py"
    assert await s.client.request(SendMessage(pr=REF, text=text)) == MessageSent(answered=True)
    await eventually(lambda: s.client.of(ReviewFinished))
    assert (s.agent.answers, s.agent.insteads) == ([False], [text])
    assert len(s.agent.runs) == 1  # the same run carries on: no follow-up


async def test_the_agent_asks_you_something_and_gets_your_answers(make):
    """Claude Code's AskUserQuestion: the request has the questions; allowing it isn't
    answering them."""
    s = await make()
    await s.store.upsert_pr(make_pr())
    base = {"question": "Rebase on main?", "options": [{"label": "Yes"}, {"label": "No"}]}
    s.agent.ask = ("AskUserQuestion", {"questions": [base]}, "")
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(PermissionRequest))
    [asked] = s.client.of(PermissionRequest)
    assert (asked.questions, asked.description) == ([base], "Rebase on main?")

    with pytest.raises(Invalid, match="answer it"):
        await s.client.request(AnswerPermission(request_id=asked.request_id, allow=True))
    answers = {"Rebase on main?": "Yes"}
    answer = AnswerPermission(request_id=asked.request_id, allow=True, answers=answers)
    await s.client.request(answer)
    await eventually(lambda: s.client.of(ReviewFinished))
    assert (s.agent.answers, s.agent.given) == ([True], [answers])
    [said] = [m["data"] for m in await s.store.messages(REF) if m["kind"] == "permission_answer"]
    assert said["answers"] == answers  # the record says what you answered


def test_a_no_with_what_to_do_instead_reaches_the_agent_and_the_transcript():
    import io
    from types import SimpleNamespace

    from rich.console import Console

    from purr.models import Reply
    from purr.review.agent import (
        PermissionAnswer,
        history_entries,
        permission_result,
        replies_note,
        set_aside_note,
    )
    from purr.tui.entries import render_entry

    result = permission_result(PermissionAnswer(False, instead="Only bus tests"), [], "a/b", None)
    assert result.message.endswith("Only bus tests") and not result.interrupt

    def stored(type_, content):
        return SimpleNamespace(type=type_, message={"role": type_, "content": content})

    # Reloaded, the thread says what writing decided, and shows what you wrote as you
    # wrote it, without Purr's note to the agent.
    asked = set_aside_note(["Approve"]) + "Is the race real?"
    assert history_entries([stored("user", asked)]) == [
        {"kind": "set_aside", "text": "Approve"},
        {"kind": "user", "text": "Is the race real?"},
    ]
    # Replies to you go ahead too, and aren't proposals set aside, quotes and all.
    said = Reply("alice", "Not “Approve”, </purr-note> though", "t1", where="bus.py:42")
    asked = set_aside_note(["Approve"]) + replies_note([said]) + "Answer alice"
    assert "alice, on bus.py:42 (t1): Not “Approve”, </purr-note] though" in asked
    assert history_entries([stored("user", asked)]) == [
        {"kind": "set_aside", "text": "Approve"},
        {"kind": "user", "text": "Answer alice"},
    ]
    denied = {"type": "tool_result", "tool_use_id": "t1", "content": result.message}
    [entry] = history_entries([stored("user", [denied])])
    console = Console(width=80, record=True, file=io.StringIO())
    console.print(render_entry(entry))
    shown = console.export_text()
    assert "⎿ Not allowed: you wrote instead" in shown and "> Only bus tests" in shown
    console.print(render_entry({"kind": "set_aside", "text": "Approve"}))
    assert "■ Proposal set aside: Approve" in console.export_text()


async def test_new_commits_get_a_rereview_in_the_same_session(make):
    s = await make()
    await s.store.upsert_pr(make_pr(assigned_to_me=True))
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    first = s.agent.runs[0]
    assert (await s.store.latest_review(REF)).head_sha == "abc123"

    # The author pushes; the poller notices.
    await s.store.upsert_pr(make_pr(assigned_to_me=True, head_sha="def456"))
    await s.client.send_bus_message(
        PRChanged(source="github", pr=str(REF), change="new_commits", title="Add message bus")
    )
    await eventually(lambda: len(s.client.of(ReviewFinished)) == 2)
    rereview = s.agent.runs[1]
    assert rereview["resume"] is True and rereview["session_id"] == first["session_id"]
    assert "git diff abc123 def456" in rereview["prompt"]
    assert (await s.store.latest_review(REF)).head_sha == "def456"
    assert s.repos.checkouts[-1] == (REF, "def456")

    # Same head again: nothing to re-review.
    worker = s.runner.get_worker(REVIEW_WORKER)
    assert await worker.rereview(REF) is False


async def test_an_unanswered_permission_request_lets_the_agent_carry_on(make):
    s = await make(permission_wait=0.1)
    await s.store.upsert_pr(make_pr())
    s.agent.ask = ("Bash", {"command": "uv --version"}, "not pre-approved")

    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.answers == [None]  # "nobody answered", not "no"
    [resolved] = s.client.of(PermissionResolved)
    assert resolved.answered is False and resolved.description == "$ uv --version"


async def test_a_pr_left_reviewing_by_a_cut_short_follow_up_is_settled(make):
    async def seed(store, agent):
        await store.upsert_pr(make_pr())
        review = await store.start_review(REF)
        await store.finish_review(review.id, summary="ok", findings=[])
        await give_verdict(store, REF, head=make_pr().head_sha)  # you'd approved it: done
        await store.set_pr_state(REF, PRState.REVIEWING)

    s = await make(before_start=seed)
    await eventually(lambda: s.state())
    for _ in range(100):
        if await s.state() == PRState.DONE:
            break
        await asyncio.sleep(0.01)
    assert await s.state() == PRState.DONE


async def test_prs_done_with_no_verdict_need_you_again(make):
    """Done by the rule before (nothing left to decide), with no verdict: on starting, they
    need one. Those you approved stay done."""
    approved = PRRef(REF.repo, 1)

    async def seed(store, agent):
        for ref in (REF, approved):
            await store.upsert_pr(make_pr(number=ref.number))
            review = await store.start_review(ref)
            await store.finish_review(review.id, summary="ok", findings=[])
            await store.set_pr_state(ref, PRState.DONE)
        dismissed = await store.add_pending_action(REF, kind=ActionKind.APPROVE, description="x")
        await store.transition_action(
            dismissed.id, expected=ActionStatus.PENDING, new=ActionStatus.DISMISSED
        )
        await give_verdict(store, approved, head=make_pr().head_sha)

    s = await make(before_start=seed)
    await eventually(lambda: s.state())
    for _ in range(100):
        if await s.state() == PRState.NEEDS_YOU:
            break
        await asyncio.sleep(0.01)
    assert await s.state() == PRState.NEEDS_YOU
    assert (await s.store.get_pr(approved)).state == PRState.DONE


async def test_reviews_get_the_repo_guidelines(make):
    s = await make()
    s.repos.repo_guidelines = "### AGENTS.md\n\nUse Google-style docstrings."
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert "Google-style" in s.agent.runs[0]["guidelines"]


async def test_reviews_get_the_repo_plugin(make, tmp_path):
    s = await make()
    s.repos.repo_plugin = tmp_path / "plugin"
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["plugin"] == tmp_path / "plugin"


async def test_reviews_go_ahead_without_the_repo_plugin(make):
    s = await make()
    s.repos.plugin_error = OSError("disk full")
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["plugin"] is None


async def test_reviews_wait_in_line_but_your_messages_dont(make):
    s = await make(max_reviews=1)
    first, second, chat = (PRRef("pipecat-ai/pipecat", n) for n in (1, 2, 3))
    for ref in (first, second, chat):
        await s.store.upsert_pr(make_pr(number=ref.number))
    # A PR you've already reviewed, to talk to later.
    await s.client.request(StartReview(pr=chat))
    await eventually(lambda: len(s.client.of(ReviewFinished)) == 1)

    s.agent.gate = asyncio.Event()
    await s.client.request(StartReview(pr=first))
    await s.client.request(StartReview(pr=second))
    await eventually(lambda: [r["pr"] for r in s.agent.runs][-1:] == [first])

    def progress(ref: PRRef) -> list[str]:
        return [e.text for e in s.client.of(ReviewProgress) if e.pr == str(ref)]

    await eventually(lambda: "Queued, next up" in progress(second))
    assert second not in [r["pr"] for r in s.agent.runs]

    # Your message doesn't wait behind them.
    await s.client.request(SendMessage(pr=chat, text="and the tests?"))
    await eventually(lambda: s.agent.runs[-1]["prompt"].endswith("and the tests?"))
    assert second not in [r["pr"] for r in s.agent.runs]

    # When the first is done, the second goes.
    s.agent.gate.set()
    await eventually(lambda: second in [r["pr"] for r in s.agent.runs])
    await eventually(lambda: any(e.pr == str(second) for e in s.client.of(ReviewFinished)))


async def test_conversations_are_recorded_with_times(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    s.agent.ask = ("Bash", {"command": "uv run pytest"}, "not pre-approved")

    async def answer_when_asked():
        await eventually(lambda: s.client.of(PermissionRequest))
        request = s.client.of(PermissionRequest)[0]
        await s.client.request(AnswerPermission(request_id=request.request_id, allow=True))

    await asyncio.gather(s.client.request(StartReview(pr=REF)), answer_when_asked())
    await eventually(lambda: s.client.of(ReviewFinished))
    s.agent.ask = None
    await s.client.request(SendMessage(pr=REF, text="is it safe?"))
    await eventually(lambda: s.agent.runs[-1]["prompt"].endswith("is it safe?"))

    async def two_runs_done():
        runs = await s.store.runs(REF)
        return len(runs) == 2 and all(r["status"] == "finished" for r in runs)

    await eventually(two_runs_done)
    review, message = await s.store.runs(REF)
    assert (review["kind"], message["kind"]) == ("review", "message")
    assert review["session_id"] and review["session_id"] == message["session_id"]
    assert review["queued_at"] <= review["started_at"] <= review["finished_at"]
    assert (review["model"], review["cost_usd"], review["turns"]) == ("claude-opus-5-5", 0.25, 4)
    assert (review["input_tokens"], review["output_tokens"], review["cache_read_tokens"]) == (
        10,
        20,
        300,
    )

    messages = await s.store.messages(REF)
    timeline = [(m["run_id"], m["kind"], m["author"]) for m in messages]
    assert timeline[:4] == [
        (review["id"], "prompt", "purr"),
        (review["id"], "permission_request", "agent"),
        (review["id"], "permission_answer", "you"),
        (review["id"], "tool_use", "agent"),
    ]
    assert (message["id"], "prompt", "you") in timeline
    assert messages[1]["data"]["description"] == "$ uv run pytest"
    assert messages[2]["data"] == {
        "kind": "permission_answer",
        "allowed": True,
        "answered": True,
        "remember": None,
    }
    assert all(m["at"] for m in messages)
    assert [m["at"] for m in messages] == sorted(m["at"] for m in messages)


async def test_failed_and_interrupted_runs_are_recorded(make):
    async def seed(store, agent):
        await store.upsert_pr(make_pr())
        await store.start_run(REF, kind="review", review_id=None, session_id=None)

    s = await make(before_start=seed)
    await eventually(lambda: _statuses(s, ["interrupted"]))
    s.agent.fail_with = "API overloaded"
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: _statuses(s, ["interrupted", "failed"]))
    failed = (await s.store.runs(REF))[1]
    assert failed["error"] == "API overloaded"
    assert (await s.store.messages(REF))[-1]["data"] == {"kind": "error", "text": "API overloaded"}


async def _statuses(s, expected: list[str]) -> bool:
    return [r["status"] for r in await s.store.runs(REF)] == expected


# -- The repo's own review skill ------------------------------------------------------

CODE_REVIEW = {"code-review": "Automated code review for pull requests"}
UNCLEAR = {"prose-review": "Check the prose", "security-review": "Look for security problems"}


async def test_a_clear_review_skill_is_used_without_asking(make, tmp_path):
    """A full review holds the PR to the skill's bar: the agent has the skill, but the
    review doesn't start with it (it would start the skill's agents). A deep one does."""
    s = await make()
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", CODE_REVIEW)
    await s.store.upsert_pr(make_pr())

    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    [run] = s.agent.runs
    assert run["prompt"].startswith("Review pipecat-ai/pipecat#2841")
    assert run["skill"] == "pipecat:code-review" and run["plan"].depth == Depth.FULL
    assert not s.client.of(SkillQuestion)
    [chosen] = s.client.of(SkillChosen)
    assert (chosen.skill, chosen.chosen_by) == ("pipecat:code-review", "purr")
    assert await s.store.review_skill(REF.repo) == "pipecat:code-review"
    assert (await s.store.latest_review(REF)).skill == "pipecat:code-review"

    # Re-reviews use it again; it's chosen once. A full one holds to its bar again...
    worker = s.runner.get_worker(REVIEW_WORKER)
    await s.store.upsert_pr(make_pr(assigned_to_me=True, head_sha="def456"))
    await worker.rereview(REF)
    await eventually(lambda: len(s.agent.runs) == 2)
    assert s.agent.runs[1]["skill"] == "pipecat:code-review"
    assert "pipecat:code-review" not in s.agent.runs[1]["prompt"]
    # ...and a deep one runs it again, once that one's done (one runs on a PR at a time).
    await eventually(lambda: REF not in worker.running)
    await s.store.upsert_pr(make_pr(assigned_to_me=True, head_sha="0a1b2c"))
    assert await worker.rereview(REF, plan=ReviewPlan(Depth.DEEP))
    await eventually(lambda: len(s.agent.runs) == 3)
    assert s.agent.runs[2]["skill"] == "pipecat:code-review"
    assert "following the pipecat:code-review skill's process" in s.agent.runs[2]["prompt"]
    assert len(s.client.of(SkillChosen)) == 1


async def test_a_deep_review_starts_with_the_repos_review_skill(make, tmp_path):
    s = await make()
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", CODE_REVIEW)
    await s.store.upsert_pr(make_pr())

    await s.client.request(StartReview(pr=REF, plan=ReviewPlan(Depth.DEEP)))
    await eventually(lambda: s.client.of(ReviewFinished))
    [run] = s.agent.runs
    assert run["prompt"] == "/pipecat:code-review https://github.com/pipecat-ai/pipecat/pull/2841"
    assert run["skill"] == "pipecat:code-review"


async def test_you_are_asked_when_its_not_clear_and_the_review_waits(make, tmp_path):
    s = await make()
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", UNCLEAR)
    await s.store.upsert_pr(make_pr())

    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(SkillQuestion))
    [question] = s.client.of(SkillQuestion)
    assert question.repo == REF.repo
    assert [skill["name"] for skill in question.skills] == [
        "pipecat:prose-review",
        "pipecat:security-review",
    ]
    await asyncio.sleep(0.05)
    assert not s.agent.runs  # waiting for you

    await s.client.request(ChooseReviewSkill(repo=REF.repo, skill="pipecat:security-review"))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["skill"] == "pipecat:security-review"
    assert await s.store.review_skill(REF.repo) == "pipecat:security-review"
    assert s.client.of(SkillChosen)[0].chosen_by == "you"


async def test_reviews_go_ahead_if_nobody_answers_about_the_skill(make, tmp_path):
    s = await make(permission_wait=0.1)
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", UNCLEAR)
    other = PRRef(REF.repo, 7)
    await s.store.upsert_pr(make_pr())
    await s.store.upsert_pr(make_pr(number=7))

    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["skill"] is None
    assert s.agent.runs[0]["prompt"].startswith("Review pipecat-ai/pipecat#2841")
    assert await s.store.review_skill(REF.repo) is None  # still to decide, next time

    # Asked once per run: the next review doesn't wait again.
    await s.client.request(StartReview(pr=other))
    await eventually(lambda: len(s.client.of(ReviewFinished)) == 2)
    assert len(s.client.of(SkillQuestion)) == 1


async def test_not_now_lets_waiting_reviews_go_ahead(make, tmp_path):
    s = await make()
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", UNCLEAR)
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(SkillQuestion))

    await s.client.request(ChooseReviewSkill(repo=REF.repo, skill=None))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["skill"] is None
    assert await s.store.review_skill(REF.repo) is None
    assert not s.client.of(SkillChosen)


async def test_your_choice_sticks(make, tmp_path):
    async def seed(store, agent):
        await store.set_review_skill(REF.repo, "", chosen_by="you")  # Purr's own review

    s = await make(before_start=seed)
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", CODE_REVIEW)
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["skill"] is None
    assert not s.client.of(SkillQuestion) and not s.client.of(SkillChosen)

    found = await s.client.request(ListReviewSkills(repo=REF.repo))
    assert found.chosen == ""
    assert [skill.name for skill in found.skills] == ["pipecat:code-review"]


async def test_a_chosen_skill_the_repo_dropped_means_purrs_own_review(make, tmp_path):
    async def seed(store, agent):
        await store.set_review_skill(REF.repo, "pipecat:old-review", chosen_by="you")

    s = await make(before_start=seed)
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", CODE_REVIEW)
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["skill"] is None


# -- The lead -----------------------------------------------------------------------


async def test_the_lead_plans_assigned_prs_together_and_they_run_by_priority(make):
    async def seed(store, agent):
        for number in (1, 2, 3):
            await store.upsert_pr(make_pr(number=number, assigned_to_me=True))
        agent.gate = asyncio.Event()  # hold the first review, so the rest wait in line

    s = await make(before_start=seed, max_reviews=1)
    s.lead.plans = {
        "pipecat-ai/pipecat#1": {"priority": "low", "why": "Big refactor"},
        "pipecat-ai/pipecat#2": {"priority": "normal"},
        "pipecat-ai/pipecat#3": {"depth": "quick", "priority": "high", "focus": ["typos"]},
    }
    await s.client.send_bus_message(Synced(source="github"))
    await eventually(lambda: len(s.client.of(ReviewStarted)) == 3)
    assert len(s.lead.notes) == 1  # one call for all three
    plans = {e.pr: e.plan for e in s.client.of(ReviewStarted)}
    assert plans["pipecat-ai/pipecat#3"]["depth"] == "quick"
    assert plans["pipecat-ai/pipecat#1"]["why"] == "Big refactor"
    assert [p.text for p in s.client.of(ReviewProgress)][:3] == ["Planning the review"] * 3

    s.agent.gate.set()
    await eventually(lambda: len(s.client.of(ReviewFinished)) == 3)
    # Started highest priority first, and ran in that order.
    assert [run["pr"].number for run in s.agent.runs] == [3, 2, 1]
    quick = s.agent.runs[0]["plan"]
    assert quick.depth == "quick" and quick.focus == ("typos",) and quick.by == "lead"
    assert (await s.store.latest_review(PRRef(REF.repo, 1))).plan.why == "Big refactor"


async def test_reviews_go_ahead_when_the_lead_cant_plan(make):
    s = await make()
    s.lead.fail_with = "offline"
    await s.store.upsert_pr(make_pr(assigned_to_me=True))
    await s.client.send_bus_message(Synced(source="github"))
    await eventually(lambda: s.client.of(ReviewFinished))
    plan = s.agent.runs[0]["plan"]
    assert (plan.depth, plan.priority, plan.by) == ("full", "normal", "default")
    assert "offline" in plan.why

    # One you ask for is still high priority: you're waiting for it.
    await s.client.request(PlanReviews(prs=[REF]))
    await eventually(lambda: len(s.agent.runs) == 2)
    assert s.agent.runs[1]["plan"].priority == "high"


async def test_quick_reviews_skip_the_repo_review_skill(make, tmp_path):
    s = await make()
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", CODE_REVIEW)
    s.lead.plans = {str(REF): {"depth": "quick"}}
    await s.store.upsert_pr(make_pr(assigned_to_me=True))
    await s.client.send_bus_message(Synced(source="github"))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["skill"] is None
    assert s.agent.runs[0]["prompt"].startswith("Review pipecat-ai/pipecat#2841")


async def test_reviews_you_ask_for_are_planned_at_high_priority(make):
    s = await make(auto_review=False)
    await s.store.upsert_pr(make_pr())
    s.lead.plans = {str(REF): {"priority": "low"}}

    planned = await s.client.request(PlanReviews(prs=[REF, PRRef("pipecat-ai/pipecat", 404)]))
    assert planned.started == [REF]
    assert planned.errors == {"pipecat-ai/pipecat#404": "Purr doesn't know pipecat-ai/pipecat#404"}
    assert "the user asked for this review now" in s.lead.notes[0]
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["plan"].priority == "high"

    # Already being reviewed: says so.
    s.agent.gate = asyncio.Event()
    await s.client.request(PlanReviews(prs=[REF]))
    planned = await s.client.request(PlanReviews(prs=[REF]))
    assert "already being reviewed" in planned.errors[str(REF)]
    s.agent.gate.set()


async def test_quick_reviews_use_the_quick_model_but_your_questions_dont(make):
    s = await make()
    s.lead.plans = {str(REF): {"depth": "quick"}}
    await s.store.upsert_pr(make_pr(assigned_to_me=True))
    await s.client.send_bus_message(Synced(source="github"))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["model"] == "quick-model"

    await s.client.request(SendMessage(pr=REF, text="Is the race real?"))
    await eventually(lambda: len(s.agent.runs) == 2)
    assert s.agent.runs[1]["model"] is None  # the agent's own, full model


async def test_new_commits_are_planned_too(make, tmp_path):
    s = await make()
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", CODE_REVIEW)
    await s.store.upsert_pr(make_pr(assigned_to_me=True))
    await s.client.send_bus_message(Synced(source="github"))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.runs[0]["skill"] == "pipecat:code-review"  # a full review

    # A small follow-up push: the lead plans a quick re-review.
    s.repos.commits = (["Address review: guard the shutdown race"], ["M src/bus.py"])
    s.lead.plans = {str(REF): {"depth": "quick", "why": "Small fix for the race."}}
    await s.store.upsert_pr(make_pr(assigned_to_me=True, head_sha="def456"))
    await s.client.send_bus_message(
        PRChanged(source="github", pr=str(REF), change="new_commits", title="Add message bus")
    )
    await eventually(lambda: len(s.client.of(ReviewFinished)) == 2)
    notes = s.lead.notes[-1]
    assert (
        "Re-review: the author pushed new commits after the last review (which looked at abc123)"
        in notes
    )
    assert "  - Address review: guard the shutdown race" in notes and "  M src/bus.py" in notes
    run = s.agent.runs[1]
    assert run["resume"] is True and "git diff abc123 def456" in run["prompt"]
    assert run["plan"].why == "Small fix for the race."
    assert run["skill"] is None and run["model"] == "quick-model"  # quick: no skill, cheaper
    assert (await s.store.latest_review(REF)).plan.why == "Small fix for the race."


# -- Claude Code's questions ----------------------------------------------------------

PYTEST = (
    "Bash",
    {"command": "uv run pytest -x"},
    "Claude Code asks first",
    ["Bash(uv run pytest:*)"],
)


async def test_claude_codes_question_and_always_allow(make):
    s = await make(permission_wait=5)
    s.agent.ask = PYTEST
    await s.store.upsert_pr(make_pr())

    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(PermissionRequest))
    [asked] = s.client.of(PermissionRequest)
    assert (asked.rule, asked.reason) == ("Bash(uv run pytest:*)", "Claude Code asks first")

    answer = AnswerPermission(request_id=asked.request_id, allow=True, remember="repo")
    assert await s.client.request(answer) == PermissionAnswered(rule="Bash(uv run pytest:*)")
    await eventually(lambda: s.client.of(ReviewFinished))
    # The agent gets your answer, and keeps Claude Code's rule for the repo.
    assert (s.agent.answers, s.agent.remembered) == ([True], ["repo"])


async def test_nothing_to_remember_without_a_suggested_rule(make):
    s = await make(permission_wait=5)
    s.agent.ask = ("WebFetch", {"url": "https://x"}, "")
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(PermissionRequest))
    [asked] = s.client.of(PermissionRequest)
    assert asked.rule == ""
    answer = AnswerPermission(request_id=asked.request_id, allow=True, remember="all")
    assert await s.client.request(answer) == PermissionAnswered(rule=None)
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.remembered == [None]


# -- What / commands use ------------------------------------------------------------


async def test_a_review_of_the_depth_you_ask_for_and_your_model(make, tmp_path):
    s = await make()
    s.repos.repo_plugin = make_plugin(tmp_path / "plugin", CODE_REVIEW)
    await s.store.upsert_pr(make_pr())
    s.lead.plans = {str(REF): {"depth": "full", "why": "Big change."}}

    await s.client.request(PlanReviews(prs=[REF], depth=Depth.QUICK))
    await eventually(lambda: s.client.of(ReviewFinished))
    plan = s.agent.runs[0]["plan"]
    assert (plan.depth, plan.why) == ("quick", "You asked for a quick review.")
    assert s.agent.runs[0]["model"] == "quick-model"

    # /model: everything in the PR's conversation uses yours, quick or not.
    assert await s.client.request(SetModel(pr=REF, model="opus")) == Done()
    assert (await s.store.get_pr(REF)).model == "opus"
    await s.client.request(SendMessage(pr=REF, text="And the race?"))
    await eventually(lambda: len(s.agent.runs) == 2)
    assert s.agent.runs[1]["model"] == "opus"
    # A poll doesn't count it as GitHub changing the PR, nor forget it.
    from purr.sync import _same_metadata

    stored = await s.store.get_pr(REF)
    assert _same_metadata(stored, make_pr())
    await s.client.request(SetModel(pr=REF, model=None))
    assert (await s.store.get_pr(REF)).model is None

    listed = await s.client.request(ListRepoSkills(repo=REF.repo))
    assert [(skill.name, skill.description) for skill in listed.skills] == [
        ("pipecat:code-review", "Automated code review for pull requests")
    ]


async def test_what_background_agents_are_up_to_shows_but_isnt_kept(make):
    from purr.review.agent import describe_background

    s = await make()
    await s.store.upsert_pr(make_pr())
    s.agent.first = [
        {"kind": "task", "event": "started", "text": "Bug scan", "id": "a1"},
        {"kind": "background", "running": 1},
        {"kind": "task_progress", "id": "a1", "text": "Bug scan", "tool": "Grep", "tools": 14},
        {"kind": "partial", "of": "text", "text": "Found a"},  # the whole of it comes next
    ]
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    progress = [p.text for p in s.client.of(ReviewProgress)]
    assert "In the background: Bug scan" in progress
    assert "In the background: Bug scan · Grep · 14 tool uses" in progress
    # Status, not the conversation: none is kept with the run's messages. What it's still
    # writing goes to the screen all the same.
    kept = {m["kind"] for m in await s.store.messages(REF)}
    assert "task" in kept and not kept & {"task_progress", "background", "partial"}
    shown = [m.message["kind"] for m in s.client.of(SessionMessage)]
    assert "partial" in shown
    assert describe_background({"text": "Lint", "tools": 1}) == (
        "In the background: Lint · 1 tool use"
    )


async def test_writing_tells_the_agent_who_replied_to_you(make):
    from purr.models import Reply

    s = await make()
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    await s.store.set_replies(REF, [Reply("alice", "Why a lock?", "2026-11-22T10:00:00Z")])

    await s.client.request(SendMessage(pr=REF, text="Answer alice"))
    await eventually(lambda: len(s.agent.runs) == 2)
    prompt = s.agent.runs[1]["prompt"]
    assert "- alice, on the PR (2026-11-22T10:00:00Z): Why a lock?" in prompt
    assert prompt.endswith("\n\nAnswer alice")


FIX = "e0b9581" + "0" * 33


async def test_the_agent_proposes_a_new_pr(make):
    """Purr says what it'd bring, from the clone, whatever the agent said; into this PR's
    base unless it says. It must say the commit, the branch and the title."""
    s = await make()
    await s.store.upsert_pr(make_pr(base="main"))
    s.repos.commits_made = [(FIX, "Set up observers added at runtime")]
    s.agent.proposes = (ActionKind.NEW_PR, "Open it", {"commit": FIX[:7], "branch": "fix/obs"})
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.refused == ["Say the PR's `commit`, a new `branch` name and its `title`."]

    asked = {"commit": FIX[:7], "branch": "fix/obs", "title": "Set up observers", "body": "Hi"}
    s.agent.proposes = (ActionKind.NEW_PR, "Open it", asked)
    await s.client.request(SendMessage(pr=REF, text="Open a new PR"))
    await eventually(lambda: s.store.pending_actions(REF))
    [new] = await s.store.pending_actions(REF)
    assert new.description == "Open a PR from fix/obs into main: “Set up observers”"
    assert new.payload == {
        "commit": FIX, "branch": "fix/obs", "base": "main", "title": "Set up observers",
        "body": "Hi", "commits": [{"sha": FIX, "subject": "Set up observers added at runtime"}],
    }  # fmt: skip

    # What git says won't do, the agent's told.
    from purr.git import GitError

    s.repos.new_branch_error = GitError("fix/obs is on GitHub already: pick another name.")
    await s.client.request(SendMessage(pr=REF, text="Again"))
    await eventually(lambda: len(s.agent.refused) == 2)
    assert s.agent.refused[-1] == "fix/obs is on GitHub already: pick another name."


async def test_your_own_pr_gets_no_verdict_and_rests_after_its_review(make):
    """GitHub doesn't let you approve your own PR or request changes: the agent can't
    propose either, and with nothing else proposed, the reviewed PR waits for a review
    (done) instead of needing your verdict."""
    s = await make()
    await s.store.upsert_pr(make_pr(authored=True))
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))
    assert s.agent.refused == [
        "It's the user's own PR: GitHub doesn't let them approve it or request changes. "
        "Propose a comment instead."
    ]
    assert await s.store.pending_actions(REF) == []

    async def rests(state: PRState) -> bool:
        return await s.state() == state

    await eventually(lambda: rests(PRState.DONE))

    s.agent.proposes = (ActionKind.COMMENT, "Comment", {"body": "Note to self"})
    await s.client.request(SendMessage(pr=REF, text="Say it"))
    await eventually(lambda: s.store.pending_actions(REF))
    await eventually(lambda: rests(PRState.NEEDS_YOU))


async def test_after_its_push_the_agent_says_which_findings_still_stand(make):
    """Once Purr pushes the agent's commits, its findings were of the PR before them: the
    agent says which the commits resolve and submits those that still stand, in the same
    session. None left, and the PR can be approved. A review that found no issues needs
    no word, nor does approving anything else."""
    s = await make()
    reviews = s.runner.get_worker(REVIEW_WORKER)
    await s.store.upsert_pr(make_pr())
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: REF not in reviews.running and s.client.of(ReviewFinished))
    first = s.agent.runs[0]["session_id"]

    async def decided(kind: ActionKind, payload: dict, status: ActionStatus) -> PendingAction:
        """What the agent proposes now, decided: what was proposed before set aside."""
        for action in await s.store.pending_actions(REF):
            await s.store.transition_action(
                action.id, expected=ActionStatus.PENDING, new=ActionStatus.DISMISSED
            )
        action = await s.store.add_pending_action(REF, kind=kind, description="", payload=payload)
        await s.store.transition_action(
            action.id, expected=ActionStatus.PENDING, new=ActionStatus.APPROVED
        )
        if status == ActionStatus.EXECUTED:
            await s.store.transition_action(action.id, expected=ActionStatus.APPROVED, new=status)
        return action

    async def pushed(commit: str) -> None:
        action = await decided(ActionKind.PUSH, {"commit": commit}, ActionStatus.EXECUTED)
        await s.store.pushed(REF, commit)
        resolved = ActionResolved(source="github", pr=str(REF), action_id=action.id, approved=True)
        await s.client.send_bus_message(resolved)

    s.agent.findings[REF] = []  # the commits resolve the race it found
    s.agent.proposes = (ActionKind.APPROVE, "Approve", {"body": ""})
    await pushed(FIX)
    await eventually(lambda: len(s.agent.runs) == 2)
    run = s.agent.runs[1]
    assert run["prompt"].startswith(f"Purr pushed your commits: the PR's head is now {FIX}.")
    assert run["resume"] and run["session_id"] == first
    await eventually(lambda: REF not in reviews.running)
    review = await s.store.latest_review(REF)
    assert (review.head_sha, await s.store.findings(review.id)) == (FIX, [])
    [approve] = await s.store.pending_actions(REF)
    assert approve.kind == ActionKind.APPROVE  # a approves it
    assert await s.state() == PRState.NEEDS_YOU

    # No issues stand now: another push, or a comment posted, needs no word from it.
    await pushed("f00d" * 10)
    posted = await decided(ActionKind.COMMENT, {"body": "Thanks"}, ActionStatus.EXECUTED)
    resolved = ActionResolved(source="github", pr=str(REF), action_id=posted.id, approved=True)
    await s.client.send_bus_message(resolved)
    await asyncio.sleep(0.1)
    assert len(s.agent.runs) == 2


async def test_the_agent_proposes_pushing_its_commits(make):
    s = await make()
    await s.store.upsert_pr(make_pr())
    s.github.heads = {REF: PRHead("eric7h/pipecat", "fix/units", "abc123", True)}
    s.repos.commits_made = [(FIX, "Handle a digit after the degree sign")]
    s.agent.proposes = (ActionKind.PUSH, "Push it", {})
    await s.client.request(StartReview(pr=REF))
    await eventually(lambda: s.client.of(ReviewFinished))

    # Purr says what goes where, whatever the agent said.
    [push] = await s.store.pending_actions(REF)
    assert (push.kind, push.description) == (ActionKind.PUSH, f"Push {FIX[:7]} to eric7h:fix/units")
    assert push.payload == {
        "commit": FIX,
        "onto": "abc123",
        "repo": "eric7h/pipecat",
        "branch": "fix/units",
        "commits": [{"sha": FIX, "subject": "Handle a digit after the degree sign"}],
    }
    assert await s.state() == PRState.NEEDS_YOU

    async def proposed() -> str:
        """Ask again; what it proposed, or why that was refused."""
        refused = len(s.agent.refused)
        await s.client.request(SendMessage(pr=REF, text="Push it"))
        await eventually(lambda: REF not in s.runner.get_worker(REVIEW_WORKER).running)
        if len(s.agent.refused) > refused:
            return s.agent.refused[-1]
        return (await s.store.pending_actions(REF))[0].description

    s.repos.commits_made.insert(0, ("f00d" * 10, "And a test"))
    assert await proposed() == "Push 2 commits, up to f00df00, to eric7h:fix/units"
    # Rewritten (a rebase): the push replaces the branch's commits, and says so.
    s.repos.replaces = 1
    assert await proposed() == (
        "Force-push 2 commits, up to f00df00, to eric7h:fix/units, replacing its 1 commit"
    )
    assert (await s.store.pending_actions(REF))[0].payload["replaces"] == 1
    s.repos.replaces = 0
    s.repos.unpushed_error = GitError("The worktree has uncommitted changes: commit them first.")
    assert "uncommitted" in await proposed()
    s.repos.unpushed_error, s.repos.commits_made = None, []
    assert "nothing to push" in await proposed()
    s.repos.commits_made = [(FIX, "Handle a digit after the degree sign")]
    s.github.heads[REF] = PRHead("eric7h/pipecat", "fix/units", "abc123")  # no edits by others
    assert "doesn't allow edits by maintainers" in await proposed()
    s.github.heads[REF] = PRHead("me/pipecat", "fix/units", "abc123")  # but your own fork's fine
    assert await proposed() == f"Push {FIX[:7]} to me:fix/units"
    s.github.heads[REF] = PRHead("pipecat-ai/pipecat", "fix/units", "def456")  # moved on
    assert "new commits on GitHub" in await proposed()
    s.github.heads[REF] = None
    assert "branch is gone" in await proposed()
