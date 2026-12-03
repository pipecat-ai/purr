"""Approving and dismissing pending actions."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from pipecat.workers.base_worker import BaseWorker
from pipecat.workers.runner import WorkerRunner

from purr.actions import ActionError, execute
from purr.git import GitError
from purr.jobs import Busy, Done, Failed, Invalid, NotFound, request
from purr.messages import (
    ApproveAction,
    ApprovePR,
    AssignMe,
    CheckMerge,
    ClosePR,
    DeleteGitHubComment,
    DismissAction,
    DropProposedComment,
    EditGitHubComment,
    EditPRComment,
    EditProposedComment,
    Merged,
    MergePR,
    PostComments,
    PostLineComment,
    PostPRComment,
    RemoveComment,
    ReplyToThread,
    SaveComment,
)
from purr.models import (
    PR,
    ActionKind,
    ActionStatus,
    Check,
    CheckState,
    GHState,
    MergeCheck,
    PendingAction,
    PRRef,
    PRState,
)
from purr.store import Store
from purr.workers import GitHubWorker
from tests.fakes import FakeGitHub, FakeRepos, FakeWriter

REF = PRRef("pipecat-ai/pipecat", 2841)
COMMENTS = [{"path": "bus.py", "line": 42, "body": "Race here"}]


def action(kind=ActionKind.REQUEST_CHANGES, **payload) -> PendingAction:
    return PendingAction(
        id="a1",
        pr=REF,
        kind=kind,
        description="Post 1 comment and request changes",
        created_at="2026-11-20T10:00:00+00:00",
        payload=payload,
    )


async def test_execute_posts_a_review_with_inline_comments():
    writer = FakeWriter()
    posted = await execute(writer, action(body="Two things.", comments=COMMENTS), head_sha="abc")
    [review] = writer.reviews
    assert review["event"] == "REQUEST_CHANGES" and review["commit_id"] == "abc"
    assert review["comments"] == [
        {"path": "bus.py", "line": 42, "side": "RIGHT", "body": "Race here"}
    ]
    assert posted.url.endswith("#review-1") and posted.warnings == []


async def test_replies_go_into_existing_threads():
    writer = FakeWriter()
    replies = [{"thread_id": "T1", "body": "Fixed now, thanks."}]
    await execute(writer, action(ActionKind.APPROVE, replies=replies), head_sha="abc")
    assert [r["event"] for r in writer.reviews] == ["APPROVE"]
    assert writer.replies == [("T1", "Fixed now, thanks.")]

    # Only replies: no empty review gets posted.
    writer = FakeWriter()
    posted = await execute(writer, action(ActionKind.COMMENT, replies=replies), head_sha="abc")
    assert writer.reviews == [] and writer.replies == [("T1", "Fixed now, thanks.")]
    assert posted.url == "https://github.com/reply/1"

    # A reply failing after the review is up is a warning, not an error.
    writer = FakeWriter()
    writer.fail_replies = True
    posted = await execute(writer, action(body="x", replies=replies), head_sha="abc")
    assert len(writer.reviews) == 1
    assert "didn't go through" in posted.warnings[0]


async def test_comments_github_cant_place_go_into_the_body():
    writer = FakeWriter()
    writer.fail_with = ["Unprocessable Entity: Line could not be resolved"]
    await execute(writer, action(body="Two things.", comments=COMMENTS), head_sha="abc")
    [review] = writer.reviews
    assert review["comments"] == []
    assert review["body"] == "Two things.\n\n- `bus.py:42`: Race here"


async def test_execute_details():
    writer = FakeWriter()
    await execute(writer, action(ActionKind.APPROVE), head_sha="abc")
    await execute(writer, action(ActionKind.COMMENT), head_sha="abc")
    assert [r["event"] for r in writer.reviews] == ["APPROVE", "COMMENT"]
    assert writer.reviews[0]["body"] == "LGTM"  # an approval with nothing else to say
    assert writer.reviews[1]["body"] == "Post 1 comment and request changes"
    with pytest.raises(ActionError, match="can't merge"):
        await execute(writer, action(ActionKind.MERGE), head_sha="abc")


async def test_a_close_says_why_first():
    writer = FakeWriter()
    posted = await execute(writer, action(ActionKind.CLOSE, body="Fixed in #6086."), head_sha="abc")
    assert [(r["event"], r["body"]) for r in writer.reviews] == [("COMMENT", "Fixed in #6086.")]
    assert writer.closed == [REF] and posted.url.endswith("#review-1")

    # With nothing to say, it only closes, and says where.
    posted = await execute(writer, action(ActionKind.CLOSE), head_sha="abc")
    assert len(writer.reviews) == 1 and writer.closed == [REF, REF]
    assert posted.url == "https://github.com/pipecat-ai/pipecat/pull/2841"


@pytest.fixture
async def setup():
    async with Store.connect(":memory:") as store:
        # Seed before the worker starts, so its first poll sees a reviewed PR to keep.
        await store.upsert_pr(
            PR(
                repo=REF.repo,
                number=REF.number,
                title="Add message bus",
                author="someone",
                url="u",
                head_sha="abc",
                updated_at="2026-11-20T10:00:00Z",
            )
        )
        await store.set_pr_state(REF, PRState.NEEDS_YOU)
        pending = await store.add_pending_action(
            REF,
            kind=ActionKind.REQUEST_CHANGES,
            description="Post 1 comment",
            payload={"comments": COMMENTS},
        )
        writer = FakeWriter()
        worker = GitHubWorker(store=store, github=FakeGitHub(), writer=writer, interval=3600)
        client = BaseWorker("client")
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker, client)
        task = asyncio.create_task(runner.run(auto_end=False))
        try:
            yield store, writer, client, pending
        finally:
            await runner.end()
            await asyncio.wait_for(task, 5)


async def test_approving_posts_once_and_the_pr_is_done(setup):
    store, writer, client, pending = setup
    posted = await request(client, ApproveAction(action_id=pending.id), timeout=5)
    assert posted.url.endswith("#review-1")
    assert (await store.get_pending_action(pending.id)).status == ActionStatus.EXECUTED
    assert (await store.get_pr(REF)).state == PRState.DONE

    with pytest.raises(NotFound, match="already decided"):
        await request(client, ApproveAction(action_id=pending.id), timeout=5)
    assert len(writer.reviews) == 1


def mine(line: int, body: str, *, side="RIGHT", head="abc", comment_id=None) -> SaveComment:
    return SaveComment(
        pr=REF, path="src/bus.py", line=line, side=side, body=body, head_sha=head,
        comment_id=comment_id,
    )  # fmt: skip


async def test_your_comments_go_with_the_review_you_approve(setup):
    store, writer, client, pending = setup
    await request(client, mine(10, "Why a lock here?"), timeout=5)
    await request(client, mine(7, "Keep this check", side="LEFT"), timeout=5)
    await request(client, mine(3, "Fixed since", head="old"), timeout=5)  # an earlier commit
    with pytest.raises(Invalid):
        await request(client, mine(4, "  "), timeout=5)
    first, second, older = await store.draft_comments(REF)
    await request(client, mine(10, "Why a lock?", comment_id=first.id), timeout=5)  # edited
    await request(client, RemoveComment(pr=REF, comment_id=second.id), timeout=5)
    await request(client, mine(7, "Keep this check", side="LEFT"), timeout=5)

    await request(client, ApproveAction(action_id=pending.id), timeout=5)
    review, earlier = writer.reviews
    assert review["commit_id"] == "abc" and review["comments"] == [
        {"path": "bus.py", "line": 42, "side": "RIGHT", "body": "Race here"},  # the agent's
        {"path": "src/bus.py", "line": 10, "side": "RIGHT", "body": "Why a lock?"},
        {"path": "src/bus.py", "line": 7, "side": "LEFT", "body": "Keep this check"},
    ]
    # Those on an earlier commit go on that commit, in a review of their own.
    assert earlier["commit_id"] == "old" and earlier["event"] == "COMMENT"
    assert [c["body"] for c in earlier["comments"]] == ["Fixed since"]
    assert await store.draft_comments(REF) == []


async def test_rewriting_the_agents_comment_and_replying_in_a_thread(setup):
    store, writer, client, pending = setup
    await request(client, EditProposedComment(pr=REF, index=0, body="A race, I think"), timeout=5)
    assert (await store.get_pending_action(pending.id)).payload["comments"][0]["body"] == (
        "A race, I think"
    )
    with pytest.raises(NotFound):
        await request(client, EditProposedComment(pr=REF, index=5, body="x"), timeout=5)
    await request(client, ApproveAction(action_id=pending.id), timeout=5)
    assert writer.reviews[0]["comments"][0]["body"] == "A race, I think"  # yours, posted

    # A reply in a thread on GitHub goes now.
    with pytest.raises(Invalid):
        await request(client, ReplyToThread(pr=REF, thread_id="T1", body=" "), timeout=5)
    await request(client, ReplyToThread(pr=REF, thread_id="T1", body="Fixed, thanks"), timeout=5)
    assert writer.replies == [("T1", "Fixed, thanks")]
    # A comment of yours there, changed.
    await request(client, EditGitHubComment(pr=REF, comment_id="C1", body="Fixed"), timeout=5)
    assert writer.edits == [("C1", "Fixed")]


async def test_comments_go_to_github_when_you_save_them(setup):
    store, writer, client, pending = setup
    # On lines: now, on their own, at the PR's head.
    on_one = PostLineComment(
        pr=REF, path="bus.py", line=4, side="RIGHT", body="Lock?", head_sha="abc"
    )
    on_several = PostLineComment(
        pr=REF, path="bus.py", line=9, side="RIGHT", body="All of this", head_sha="abc",
        start_line=6, start_side="RIGHT",
    )  # fmt: skip
    await request(client, on_one, timeout=5)
    await request(client, on_several, timeout=5)
    assert writer.line_comments == [
        (REF, {"path": "bus.py", "line": 4, "side": "RIGHT", "body": "Lock?"}, "abc"),
        (REF, {"path": "bus.py", "line": 9, "side": "RIGHT", "body": "All of this",
               "start_line": 6, "start_side": "RIGHT"}, "abc"),
    ]  # fmt: skip
    # On the PR itself: posted, changed; and yours of either kind, deleted.
    with pytest.raises(Invalid):
        await request(client, PostPRComment(pr=REF, body=" "), timeout=5)
    await request(client, PostPRComment(pr=REF, body="Thanks!"), timeout=5)
    await request(client, EditPRComment(pr=REF, comment_id="IC1", body="Thanks a lot!"), timeout=5)
    await request(client, DeleteGitHubComment(pr=REF, comment_id="IC1", on_line=False), timeout=5)
    await request(client, DeleteGitHubComment(pr=REF, comment_id="RC1", on_line=True), timeout=5)
    assert writer.pr_comments == [(REF, "Thanks!")]
    assert writer.pr_edits == [("IC1", "Thanks a lot!")]
    assert writer.deleted == [("IC1", False), ("RC1", True)]
    # GitHub saying no says why.
    writer.fail_with = ["locked"]
    with pytest.raises(Failed, match="locked"):
        await request(client, PostPRComment(pr=REF, body="Hi"), timeout=5)
    # One of the agent's proposed comments, left out of what approving posts.
    with pytest.raises(NotFound):
        await request(client, DropProposedComment(pr=REF, index=3), timeout=5)
    await request(client, DropProposedComment(pr=REF, index=0), timeout=5)
    assert (await store.get_pending_action(pending.id)).payload["comments"] == []


async def test_your_comments_on_their_own(setup):
    store, writer, client, pending = setup
    with pytest.raises(NotFound):
        await request(client, PostComments(pr=REF), timeout=5)
    await request(client, mine(10, "Why a lock here?"), timeout=5)
    writer.fail_with = ["Bad credentials"]
    with pytest.raises(Failed, match="Bad credentials"):
        await request(client, PostComments(pr=REF), timeout=5)
    assert len(await store.draft_comments(REF)) == 1  # kept, to try again

    posted = await request(client, PostComments(pr=REF), timeout=5)
    assert posted.url and writer.reviews[0]["event"] == "COMMENT"
    assert writer.reviews[0]["comments"][0]["body"] == "Why a lock here?"
    assert await store.draft_comments(REF) == []


async def test_a_failed_post_can_be_retried(setup):
    store, writer, client, pending = setup
    writer.fail_with = ["Bad credentials"]
    with pytest.raises(Failed, match="Bad credentials"):
        await request(client, ApproveAction(action_id=pending.id), timeout=5)
    assert (await store.get_pending_action(pending.id)).status == ActionStatus.PENDING
    assert (await store.get_pr(REF)).state == PRState.NEEDS_YOU

    assert (await request(client, ApproveAction(action_id=pending.id), timeout=5)).url


async def test_closing_the_pr(setup):
    store, writer, client, pending = setup
    await request(client, DismissAction(action_id=pending.id), timeout=5)
    await request(client, mine(10, "Why a lock here?"), timeout=5)
    close = await store.add_pending_action(
        REF, kind=ActionKind.CLOSE, description="Say #6086 fixed it, and close it",
        payload={"body": "Fixed in #6086."},
    )  # fmt: skip

    # The comment went up, with yours, but GitHub didn't close it: trying again only
    # closes it.
    writer.fail_close = ["Must have admin rights"]
    with pytest.raises(Failed, match="^Commented, but GitHub didn't close it: Must have"):
        await request(client, ApproveAction(action_id=close.id), timeout=5)
    assert [r["body"] for r in writer.reviews] == ["Fixed in #6086."]
    assert len(writer.reviews[0]["comments"]) == 1 and await store.draft_comments(REF) == []
    assert (await store.get_pending_action(close.id)).payload == {"commented": True}
    assert (await store.get_pr(REF)).gh_state == GHState.OPEN

    posted = await request(client, ApproveAction(action_id=close.id), timeout=5)
    assert posted.url == "https://github.com/pipecat-ai/pipecat/pull/2841"
    assert len(writer.reviews) == 1 and writer.closed == [REF]
    assert (await store.get_pending_action(close.id)).status == ActionStatus.EXECUTED
    assert (await store.get_pr(REF)).gh_state == GHState.CLOSED  # done, right away


async def test_closing_it_yourself(setup):
    """/close: you close the PR, reviewed or not, saying why if you like. What the agent
    proposed goes: closing it is your decision."""
    store, writer, client, pending = setup
    await store.start_run(REF, kind="message", review_id=None, session_id=None)
    with pytest.raises(Busy, match="stop it first"):  # the agent's at work on it
        await request(client, ClosePR(pr=REF), timeout=5)
    await store.interrupt_runs()

    posted = await request(client, ClosePR(pr=REF, body="Not needed: main has it."), timeout=5)
    assert posted.url.endswith("#review-1") and writer.closed == [REF]
    assert [(r["event"], r["body"]) for r in writer.reviews] == [
        ("COMMENT", "Not needed: main has it.")
    ]
    assert (await store.get_pending_action(pending.id)).status == ActionStatus.DISMISSED
    assert (await store.get_pr(REF)).gh_state == GHState.CLOSED
    with pytest.raises(Invalid, match="closed already"):
        await request(client, ClosePR(pr=REF), timeout=5)


async def test_closing_it_with_nothing_to_say_only_closes_it(setup):
    store, writer, client, pending = setup
    posted = await request(client, ClosePR(pr=REF), timeout=5)
    assert writer.reviews == [] and writer.closed == [REF]
    assert posted.url == "https://github.com/pipecat-ai/pipecat/pull/2841"


async def test_dismissing(setup):
    store, writer, client, pending = setup
    review = await store.start_review(REF)
    await store.finish_review(review.id, summary="Fine", findings=[])
    assert await request(client, DismissAction(action_id=pending.id), timeout=5) == Done()
    assert (await store.get_pending_action(pending.id)).status == ActionStatus.DISMISSED
    # Nothing's posted, and that's no verdict: it still needs you.
    assert (await store.get_pr(REF)).state == PRState.NEEDS_YOU
    assert writer.reviews == []


async def test_only_a_verdict_makes_the_pr_done(setup):
    store, writer, client, pending = setup
    review = await store.start_review(REF)
    await store.finish_review(review.id, summary="Fine", findings=[])
    await request(client, DismissAction(action_id=pending.id), timeout=5)

    # A comment isn't a verdict: the PR still needs you.
    comment = await store.add_pending_action(
        REF, kind=ActionKind.COMMENT, description="Post 1 comment", payload={"body": "Why?"}
    )
    await request(client, ApproveAction(action_id=comment.id), timeout=5)
    assert writer.reviews[-1]["event"] == "COMMENT"
    assert (await store.get_pr(REF)).state == PRState.NEEDS_YOU

    # Approving it is.
    approval = await store.add_pending_action(REF, kind=ActionKind.APPROVE, description="Approve")
    await request(client, ApproveAction(action_id=approval.id), timeout=5)
    assert (await store.get_pr(REF)).state == PRState.DONE

    # It was of the commit it was at: after new commits, it doesn't count.
    pr = await store.get_pr(REF)
    await store.upsert_pr(replace(pr, head_sha="def"))
    assert await store.resting_state(REF) == PRState.NEEDS_YOU


async def test_approving_it_yourself(setup):
    """/approve: you approve the PR, reviewed or not. What the agent proposed goes:
    approving it is your decision."""
    store, writer, client, pending = setup
    review = await store.start_review(REF)
    await store.finish_review(review.id, summary="Fine", findings=[])
    await store.start_run(REF, kind="message", review_id=None, session_id=None)
    with pytest.raises(Busy, match="stop it first"):  # the agent's at work on it
        await request(client, ApprovePR(pr=REF), timeout=5)
    await store.interrupt_runs()

    posted = await request(client, ApprovePR(pr=REF), timeout=5)
    assert posted.url.endswith("#review-1")
    assert writer.reviews[-1]["event"] == "APPROVE" and writer.reviews[-1]["body"] == "LGTM"
    assert writer.reviews[-1]["commit_id"] == "abc"
    assert (await store.get_pending_action(pending.id)).status == ActionStatus.DISMISSED
    assert await store.approved_head(REF) == "abc"  # /merge can merge it
    assert (await store.get_pr(REF)).state == PRState.DONE


async def test_approving_with_what_you_say(setup):
    store, writer, client, pending = setup
    await request(client, ApprovePR(pr=REF, body="Nice one, thanks!"), timeout=5)
    assert [(r["event"], r["body"]) for r in writer.reviews] == [("APPROVE", "Nice one, thanks!")]


async def test_you_cant_approve_your_own_pr(setup):
    store, writer, client, pending = setup
    await request(client, DismissAction(action_id=pending.id), timeout=5)
    await store.upsert_pr(replace(await store.get_pr(REF), authored=True))
    with pytest.raises(Invalid, match="your own PR"):
        await request(client, ApprovePR(pr=REF), timeout=5)
    assert writer.reviews == []


async def test_assigning_yourself(setup):
    store, writer, client, pending = setup
    assert await request(client, AssignMe(pr=REF), timeout=5) == Done()
    assert writer.assigned == [REF]
    assert (await store.get_pr(REF)).assigned_to_me is True


# Stands in for gh: answers what it's asked as GitHub would, or refuses.
FAKE_GH = """#!/bin/sh
case "$*" in
  *pulls/1/reviews*) cat >"$0.in"; echo '{"html_url": "https://github.com/a/b/pull/1#r1"}' ;;
  *pulls/2/reviews*) echo '{"message": "Unprocessable Entity", "errors": ["Line is wrong"]}'
    echo 'gh: Unprocessable Entity (HTTP 422)' >&2; exit 1 ;;
  *mergePullRequest*) printf '%s\n' "$@" >"$0.merge"
    echo '{"data": {"mergePullRequest": {"pullRequest": {"url": "u"}}}}' ;;
  *addPullRequestReviewThreadReply*)
    echo '{"data": {"addPullRequestReviewThreadReply": {"comment": {"url": "u1"}}}}' ;;
  *updateIssueComment*) echo '{"data": null, "errors": [{"message": "Not yours"}]}'
    echo 'gh: Not yours' >&2; exit 1 ;;
  *"pr edit 3"*) echo 'could not assign' >&2; exit 1 ;;
  *"PATCH repos/a/b/pulls/4 "*) cat >"$0.close"; echo '{"state": "closed"}' ;;
esac
"""


async def test_writing_to_github_through_gh(tmp_path):
    """What GhWriter makes of gh's answers: a URL, or why GitHub refused."""
    import json

    from purr.actions import GhWriter

    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    writer = GhWriter(gh=str(gh))
    review = {"event": "APPROVE", "body": "LGTM", "comments": [], "commit_id": "abc"}
    assert await writer.submit_review(PRRef("a/b", 1), **review) == (
        "https://github.com/a/b/pull/1#r1"
    )
    assert json.loads((tmp_path / "gh.in").read_text()) == review
    with pytest.raises(ActionError, match="^Unprocessable Entity Line is wrong$"):
        await writer.submit_review(PRRef("a/b", 2), **review)

    # A merge says which email it goes out with (REST can't): none, and GitHub picks.
    def merged() -> list[str]:
        return [a for a in (tmp_path / "gh.merge").read_text().split("\n") if "=" in a]

    merge = {"node_id": "PR_2", "method": "squash", "sha": "abc"}
    await writer.merge(PRRef("a/b", 2), **merge, email="me@work.example")
    assert merged()[1:] == ["id=PR_2", "method=SQUASH", "sha=abc", "email=me@work.example"]
    await writer.merge(PRRef("a/b", 2), **merge)
    assert merged()[1:] == ["id=PR_2", "method=SQUASH", "sha=abc"]
    assert await writer.reply_to_thread("T1", "Done") == "u1"
    with pytest.raises(ActionError, match="^gh: Not yours$"):
        await writer.edit_pr_comment("IC1", "Better")
    await writer.assign_self(PRRef("a/b", 2))
    with pytest.raises(ActionError, match="^could not assign$"):
        await writer.assign_self(PRRef("a/b", 3))
    await writer.close(PRRef("a/b", 4))
    assert json.loads((tmp_path / "gh.close").read_text()) == {"state": "closed"}
    # No gh to run: an error like GitHub's refusals, so what you approved waits for
    # another go instead of getting stuck.
    missing = GhWriter(gh=str(tmp_path / "no-gh"))
    with pytest.raises(ActionError, match="Couldn't run the GitHub CLI"):
        await missing.post_pr_comment(PRRef("a/b", 1), "Hi")


def test_the_proposal_shows_what_would_be_posted():
    import io

    from rich.console import Console

    from purr.tui.entries import render_proposal

    def shown(proposal: dict) -> list[str]:
        console = Console(width=100, record=True, file=io.StringIO())
        console.print(render_proposal(proposal))
        return [line.strip() for line in console.export_text().splitlines()]

    lines = shown({
        "kind": "comment", "description": "Comment", "body": "Looks good.",
        "replies": [{"thread_id": "T1", "body": "Done."}],
    })  # fmt: skip
    assert lines[-2:] == ["Looks good.", "↳ reply in thread  Done."]
    assert shown({"kind": "approve", "description": "Approve"})[-1] == "LGTM"
    closing = {"kind": "close", "description": "Close it", "body": "Fixed in #6086."}
    assert shown(closing)[-2:] == ["Close the PR", "Fixed in #6086."]


READY = MergeCheck(
    head_sha="abc",
    base="main",
    method="squash",
    mergeable="MERGEABLE",
    merge_state="CLEAN",
    checks=(Check("Unit Tests", CheckState.PASSED),),
    assignees=("me",),
)


@pytest.fixture
async def approved():
    """A PR at abc with an approval waiting to be posted, and GitHub saying it's ready."""
    async with Store.connect(":memory:") as store:
        await store.upsert_pr(
            PR(REF.repo, REF.number, "Add message bus", "someone", "u", "abc", "t")
        )
        await store.set_pr_state(REF, PRState.NEEDS_YOU)
        approval = await store.add_pending_action(REF, kind=ActionKind.APPROVE, description="LGTM")
        github = FakeGitHub()
        writer = FakeWriter(github)  # what it posts is on GitHub
        github.merge_checks[REF] = READY
        repos = FakeRepos(Path())
        repos.emails = {REF.repo: "me@work.example"}  # yours to git there
        worker = GitHubWorker(store=store, github=github, writer=writer, repos=repos, interval=3600)
        client = BaseWorker("client")
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker, client)
        task = asyncio.create_task(runner.run(auto_end=False))
        try:
            yield store, github, writer, client, approval
        finally:
            await runner.end()
            await asyncio.wait_for(task, 5)


async def test_merging_is_your_final_decision(approved):
    store, github, writer, client, approval = approved
    readiness = await request(client, CheckMerge(pr=REF), timeout=5)
    assert readiness.blockers == ["You haven't approved it"]
    with pytest.raises(Busy, match="haven't approved"):
        await request(client, MergePR(pr=REF, seen=[]), timeout=5)
    await request(client, ApproveAction(action_id=approval.id), timeout=5)
    assert await store.approved_head(REF) == "abc"

    # The docs build failed, and alice (assigned too) hasn't approved: your call.
    github.merge_checks[REF] = replace(
        READY,
        checks=(Check("docs/readthedocs", CheckState.FAILED),),
        assignees=("me", "alice"),
    )
    readiness = await request(client, CheckMerge(pr=REF), timeout=5)
    assert readiness.blockers == []
    assert readiness.concerns == ["docs/readthedocs failed", "alice hasn't approved"]
    assert readiness.email == "me@work.example"

    # Something new came up after you looked: nothing's merged, you look again.
    github.merge_checks[REF] = replace(
        github.merge_checks[REF], checks=(Check("Unit Tests", CheckState.FAILED),)
    )
    merged = await request(client, MergePR(pr=REF, seen=readiness.concerns), timeout=5)
    assert not merged.merged and merged.readiness.concerns[0] == "Unit Tests failed"
    assert writer.merges == []

    # You decide past what you saw: merged, your way, at the commit you approved, with
    # your email to git in the repo.
    seen = merged.readiness.concerns
    merged = await request(client, MergePR(pr=REF, seen=seen), timeout=5)
    assert merged == Merged(merged=True, method="squash")
    assert writer.merges == [(REF, "squash", "abc", "me@work.example")]
    assert (await store.get_pr(REF)).gh_state == GHState.MERGED
    with pytest.raises(NotFound, match="isn't open"):
        await request(client, CheckMerge(pr=REF), timeout=5)


async def test_approving_without_a_review(approved):
    """A PR you read yourself, not reviewed here: approving it needs no review. The merge
    box offers it (a) when your approval is what's missing, and nothing's proposed to
    decide first; approved, it's done, to merge."""
    store, github, writer, client, approval = approved
    assert not (await request(client, CheckMerge(pr=REF), timeout=5)).approve  # proposed
    await request(client, DismissAction(action_id=approval.id), timeout=5)
    assert (await store.get_pr(REF)).state == PRState.NOT_REVIEWED
    readiness = await request(client, CheckMerge(pr=REF), timeout=5)
    assert readiness.blockers == ["You haven't approved it"] and readiness.approve
    await request(client, ApprovePR(pr=REF), timeout=5)
    assert writer.reviews[-1]["event"] == "APPROVE" and writer.reviews[-1]["commit_id"] == "abc"
    assert (await store.get_pr(REF)).state == PRState.DONE
    readiness = await request(client, CheckMerge(pr=REF), timeout=5)
    assert readiness.blockers == [] and not readiness.approve
    # GitHub has commits Purr hasn't seen: an approval would be of what you haven't read.
    github.merge_checks[REF] = replace(READY, head_sha="def")
    assert not (await request(client, CheckMerge(pr=REF), timeout=5)).approve


async def test_conflicts_offer_the_agents_rebase(approved):
    """Conflicts with its base: a has the agent rebase it, if its branch takes your pushes
    and there's a conversation with the agent to ask in."""
    store, github, writer, client, approval = approved
    conflicting = replace(READY, mergeable="CONFLICTING", merge_state="DIRTY", pushable=True)
    github.merge_checks[REF] = conflicting
    readiness = await request(client, CheckMerge(pr=REF), timeout=5)
    assert "It has conflicts with main" in readiness.blockers
    assert not readiness.rebase  # never reviewed here: nobody to ask
    await store.start_review(REF, session_id="s1")
    assert (await request(client, CheckMerge(pr=REF), timeout=5)).rebase
    github.merge_checks[REF] = replace(conflicting, pushable=False)
    assert not (await request(client, CheckMerge(pr=REF), timeout=5)).rebase
    github.merge_checks[REF] = replace(READY, pushable=True)  # no conflicts: nothing to fix
    assert not (await request(client, CheckMerge(pr=REF), timeout=5)).rebase


async def test_commits_since_you_approved_stop_a_merge(approved):
    store, github, writer, client, approval = approved
    await request(client, ApproveAction(action_id=approval.id), timeout=5)
    github.merge_checks[REF] = replace(READY, head_sha="def")
    with pytest.raises(Busy, match="new commits since you approved"):
        await request(client, MergePR(pr=REF, seen=[]), timeout=5)
    assert writer.merges == []


async def test_a_merge_github_refuses_says_why(approved):
    store, github, writer, client, approval = approved
    await request(client, ApproveAction(action_id=approval.id), timeout=5)
    writer.fail_with = ['Required status check "Build" is failing.']
    with pytest.raises(Failed, match="Required status check"):
        await request(client, MergePR(pr=REF, seen=[]), timeout=5)
    assert (await store.get_pr(REF)).gh_state == GHState.OPEN


async def test_approving_a_push(tmp_path):
    async with Store.connect(":memory:") as store:
        await store.upsert_pr(
            PR(repo=REF.repo, number=REF.number, title="Fix units", author="eric7h", url="u",
               head_sha="abc", updated_at="2026-11-20T10:00:00Z")
        )  # fmt: skip
        review = await store.start_review(REF)
        await store.finish_review(review.id, summary="Fine", findings=[])
        await store.set_pr_state(REF, PRState.NEEDS_YOU)
        payload = {
            "commit": "e0b9581",
            "onto": "abc",
            "repo": "eric7h/pipecat",
            "branch": "fix/units",
            "commits": [{"sha": "e0b9581", "subject": "Fix"}],
        }
        push = await store.add_pending_action(
            REF, kind=ActionKind.PUSH, description="Push e0b9581 to eric7h:fix/units",
            payload=payload,
        )  # fmt: skip
        repos, writer = FakeRepos(tmp_path), FakeWriter()
        worker = GitHubWorker(
            store=store, github=FakeGitHub(), writer=writer, repos=repos, interval=3600
        )
        client = BaseWorker("client")
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker, client)
        task = asyncio.create_task(runner.run(auto_end=False))
        try:
            # Refused (someone pushed since): back to pending, to try again or dismiss.
            repos.push_error = GitError("stale info")
            with pytest.raises(Failed, match="Couldn't push: stale info"):
                await request(client, ApproveAction(action_id=push.id), timeout=5)
            assert (await store.get_pending_action(push.id)).status == ActionStatus.PENDING

            repos.push_error = None
            posted = await request(client, ApproveAction(action_id=push.id), timeout=5)
            assert repos.pushed == [(REF, "e0b9581", "eric7h/pipecat", "fix/units", "abc")]
            assert posted.url.endswith("/pull/2841/commits/e0b9581")
            assert writer.reviews == []  # nothing posted
            assert (await store.get_pending_action(push.id)).status == ActionStatus.EXECUTED
            # A push is no verdict: it still needs you.
            pr = await store.get_pr(REF)
            assert pr.state == PRState.NEEDS_YOU
            # What you pushed is its head right away, and its review has seen it: no new
            # commits to re-review when the next poll finds them.
            assert pr.head_sha == "e0b9581"
            assert (await store.latest_review(REF)).head_sha == "e0b9581"
            # So approving next approves what you pushed.
            await request(client, ApprovePR(pr=REF), timeout=5)
            assert writer.reviews[-1]["commit_id"] == "e0b9581"
            assert (await store.get_pr(REF)).state == PRState.DONE
        finally:
            await runner.end()
            await asyncio.wait_for(task, 5)


async def test_opening_a_new_pr(tmp_path):
    """The agent's commit, on a new branch in the repo, as a PR of yours, assigned to you:
    listed as yours right away, and still while the searches don't list it yet."""
    from purr.github import RemotePR

    async with Store.connect(":memory:") as store:
        await store.upsert_pr(
            PR(repo=REF.repo, number=REF.number, title="Fix units", author="eric7h", url="u",
               head_sha="abc", updated_at="2026-11-20T10:00:00Z", base="main")
        )  # fmt: skip
        review = await store.start_review(REF)
        await store.finish_review(review.id, summary="Taken over", findings=[])
        await store.set_pr_state(REF, PRState.NEEDS_YOU)
        payload = {
            "commit": "e0b9581", "branch": "fix/units-again", "base": "main",
            "title": "Fix units", "body": "Takes over #2841.",
            "commits": [{"sha": "e0b9581", "subject": "Fix units"}],
        }  # fmt: skip
        new = await store.add_pending_action(
            REF, kind=ActionKind.NEW_PR, description="Open a PR", payload=payload
        )
        repos, writer, github = FakeRepos(tmp_path), FakeWriter(), FakeGitHub()
        worker = GitHubWorker(store=store, github=github, writer=writer, repos=repos, interval=3600)
        client = BaseWorker("client")
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker, client)
        task = asyncio.create_task(runner.run(auto_end=False))
        try:
            # The branch went up, but GitHub didn't open the PR: trying again doesn't
            # push it again.
            writer.fail_open = ["Validation Failed"]
            with pytest.raises(Failed, match="Couldn't open the PR: Validation Failed"):
                await request(client, ApproveAction(action_id=new.id), timeout=5)
            assert (await store.get_pending_action(new.id)).status == ActionStatus.PENDING

            posted = await request(client, ApproveAction(action_id=new.id), timeout=5)
            assert repos.branches == [(REF.repo, "e0b9581", "fix/units-again")]
            assert writer.opened == [{
                "repo": REF.repo, "head": "fix/units-again", "base": "main",
                "title": "Fix units", "body": "Takes over #2841.",
            }]  # fmt: skip
            opened = PRRef(REF.repo, 7000)
            assert posted.opened == str(opened) and posted.url.endswith("/pull/7000")
            assert writer.assigned == [opened] and repos.heads == [(opened, "e0b9581")]
            mine = await store.get_pr(opened)
            assert mine.authored and mine.assigned_to_me and mine.head_sha == "e0b9581"
            assert (await store.get_pr(REF)).state == PRState.NEEDS_YOU  # still yours to decide

            # The searches don't list it yet: it isn't gone.
            await worker.poll()
            assert await store.get_pr(opened) is not None
            # Once they have, it's like any other: unassigned from you, it goes.
            listed = RemotePR(REF.repo, 7000, "Fix units", "me", "u", "e0b9581", "t",
                              assignees=("me",))  # fmt: skip
            github.assigned = [listed]
            await worker.poll()
            assert (await store.get_pr(opened)).assigned_to_me
            github.assigned = []
            await worker.poll()
            assert await store.get_pr(opened) is None
        finally:
            await runner.end()
            await asyncio.wait_for(task, 5)


async def test_after_pushing_a_rebase_you_approve_it_again(tmp_path):
    """You'd approved it, then pushed the agent's rebase (it had conflicts): your approval
    was of the head before, so it needs you again, and approving is next, then merging."""
    from purr.models import Verdict

    async with Store.connect(":memory:") as store:
        await store.upsert_pr(
            PR(repo=REF.repo, number=REF.number, title="Fix units", author="eric7h", url="u",
               head_sha="abc", updated_at="2026-11-20T10:00:00Z")
        )  # fmt: skip
        review = await store.start_review(REF)
        await store.finish_review(review.id, summary="Fine", findings=[])
        await store.set_verdict(REF, Verdict(ActionKind.APPROVE, "abc"))
        await store.set_pr_state(REF, PRState.NEEDS_YOU)  # the push it proposes waits on you
        payload = {"commit": "e0b9581", "onto": "abc", "repo": REF.repo, "branch": "fix/units"}
        push = await store.add_pending_action(
            REF, kind=ActionKind.PUSH, description="Force-push e0b9581", payload=payload
        )
        writer = FakeWriter()
        worker = GitHubWorker(
            store=store, github=FakeGitHub(), writer=writer, repos=FakeRepos(tmp_path),
            interval=3600,
        )  # fmt: skip
        client = BaseWorker("client")
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker, client)
        task = asyncio.create_task(runner.run(auto_end=False))
        try:
            await request(client, ApproveAction(action_id=push.id), timeout=5)
            assert (await store.get_pr(REF)).state == PRState.NEEDS_YOU
            # Your approval isn't of what's there now (GitHub may keep it, of abc, or
            # dismiss it, as this one does).
            assert await store.approved_head(REF) != "e0b9581"
            await request(client, ApprovePR(pr=REF), timeout=5)
            assert writer.reviews[-1]["commit_id"] == "e0b9581"
            assert await store.approved_head(REF) == "e0b9581"
            assert (await store.get_pr(REF)).state == PRState.DONE  # to merge
        finally:
            await runner.end()
            await asyncio.wait_for(task, 5)


async def test_dismissing_a_push_drops_its_commits(tmp_path):
    """x on a push: the agent's commits are dropped, the worktree back on the PR's head.
    Dismissing a review doesn't touch the worktree."""
    async with Store.connect(":memory:") as store:
        await store.upsert_pr(
            PR(repo=REF.repo, number=REF.number, title="Fix units", author="eric7h", url="u",
               head_sha="abc", updated_at="2026-11-20T10:00:00Z")
        )  # fmt: skip
        review = await store.start_review(REF)
        await store.finish_review(review.id, summary="Fine", findings=[])
        await store.set_pr_state(REF, PRState.NEEDS_YOU)
        payload = {"commit": "e0b9581", "onto": "abc", "repo": "eric7h/pipecat", "branch": "b"}
        push = await store.add_pending_action(
            REF, kind=ActionKind.PUSH, description="Push e0b9581", payload=payload
        )
        repos = FakeRepos(tmp_path)
        worker = GitHubWorker(store=store, github=FakeGitHub(), repos=repos, interval=3600)
        client = BaseWorker("client")
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker, client)
        task = asyncio.create_task(runner.run(auto_end=False))
        try:
            await request(client, DismissAction(action_id=push.id), timeout=5)
            assert repos.dropped == [(REF, "abc")]
            assert (await store.get_pending_action(push.id)).status == ActionStatus.DISMISSED

            # git refuses: dismissed all the same, and it says why.
            again = await store.add_pending_action(
                REF, kind=ActionKind.PUSH, description="Push e0b9581", payload=payload
            )
            repos.drop_error = GitError("locked")
            with pytest.raises(Failed, match="Couldn't drop the agent's commits: locked"):
                await request(client, DismissAction(action_id=again.id), timeout=5)
            assert (await store.get_pending_action(again.id)).status == ActionStatus.DISMISSED

            verdict = await store.add_pending_action(REF, kind=ActionKind.APPROVE, description="OK")
            await request(client, DismissAction(action_id=verdict.id), timeout=5)
            assert repos.dropped == [(REF, "abc")]
        finally:
            await runner.end()
            await asyncio.wait_for(task, 5)
