from dataclasses import replace

from rich.console import Console

from purr.messages import PermissionRequest
from purr.models import PR, ActionKind, DraftComment, PendingAction, PRRef, Reply
from purr.tui.entries import render_entry
from purr.tui.session import SessionState, needs_you_for, render_replies, replied


def rendered(entry) -> str:
    console = Console(width=100, record=True)
    console.print(render_entry(entry))
    return console.export_text()


def test_what_a_review_was_told_shows_in_the_pane():
    """Purr's notes to the agent show as a line each: the base as it is now, and news."""
    base = rendered({"kind": "base", "text": "Compared with main, fetched just now: …"})
    assert base.strip() == "◆ Compared with main, fetched just now: …"
    news = rendered({"kind": "news", "text": "alice"})
    assert news.strip() == "◆ New on GitHub, passed on to the agent: alice"


def test_a_proposal_shows_everything_that_would_be_posted():
    text = rendered(
        {
            "kind": "tool_use",
            "name": "mcp__purr__propose_action",
            "input": {
                "kind": "request_changes",
                "description": "Post 1 comment and request changes",
                "body": "One race to fix.",
                "comments": [{"path": "bus.py", "line": 42, "body": "Race here"}],
                "replies": [{"thread_id": "T1", "body": "Still there."}],
            },
        }
    )
    assert "Proposed: Post 1 comment and request changes" in text
    assert "Request changes" in text
    assert "One race to fix." in text
    assert "bus.py:42  Race here" in text
    assert "reply in thread  Still there." in text


def test_a_proposal_made_again_unchanged_is_a_line():
    """Proposed again as it was (after you asked something), it's a line: it's above in
    full. Changed, or a push (its commits are the worktree's then), it's in full again."""
    proposal = {
        "kind": "comment",
        "description": "Comment with 1 inline note",
        "body": "Looks good.",
        "comments": [{"path": "bus.py", "line": 42, "body": "Race here"}],
    }

    def shown(again: dict, before: dict | None = proposal) -> str:
        console = Console(width=100, record=True)
        entry = {"kind": "tool_use", "name": "mcp__purr__propose_action", "input": again}
        console.print(render_entry(entry, proposed=before))
        return console.export_text().strip()

    reworded = {**proposal, "description": "Still a comment with 1 note"}
    assert shown(reworded) == "● Proposed again, unchanged: Still a comment with 1 note"
    assert "bus.py:42  Race here" in shown(proposal, before=None)
    changed = {**proposal, "comments": [{"path": "bus.py", "line": 43, "body": "Race here"}]}
    assert "bus.py:43  Race here" in shown(changed)
    push = {"kind": "push", "description": "Push 1 commit"}
    assert shown(push, before=push).startswith("● Proposed: Push 1 commit")
    # What you set aside, proposed again with propose_again: the agent didn't write it out.
    console = Console(width=100, record=True)
    console.print(render_entry({"kind": "tool_use", "name": "mcp__purr__propose_again"}))
    assert console.export_text().strip() == "● Proposed again, unchanged"


def test_paths_in_tool_calls_are_relative_to_the_worktree():
    text = rendered(
        {
            "kind": "tool_use",
            "name": "Read",
            "input": {"file_path": "/data/worktrees/pipecat-ai/pipecat/12/src/bus.py"},
        }
    )
    assert "Read(src/bus.py)" in text


def test_reasoning_is_shown():
    assert "Check the lock file first." in rendered(
        {"kind": "thinking", "text": "Check the lock file first."}
    )


def test_replies_say_who_and_where():
    alice = Reply("alice", "Fixed it,\n  see the test.", "t1", where="bus.py:42")
    bob = Reply("bob", "Why?", "t2")
    assert replied([alice]) == "alice replied"
    assert replied([alice, bob, Reply("alice", "Ping", "t3")]) == "alice and bob replied (3)"
    text = render_replies([alice, bob]).plain
    assert text.splitlines() == [
        "alice and bob replied (2):",
        "  alice · bus.py:42: Fixed it, see the test.",
        "  bob: Why?",
        "[x] no reply needed   or answer: here (ask the agent) or on GitHub",
    ]


def test_prs_asking_for_your_review_have_their_own_group():
    from dataclasses import replace

    from purr.groups import OTHERS, REQUESTED, group
    from purr.models import PR, PRState

    pr = PR("a/b", 1, "Fix", "someone", "u", "abc", "t", requested_from_me=True)
    assert group(pr) == REQUESTED
    assert group(replace(pr, assignees=("alice",))) == REQUESTED  # asked of you all the same
    assert group(replace(pr, requested_from_me=False, assignees=("alice",))) == OTHERS
    assert group(replace(pr, assigned_to_me=True, assignees=("me",))) == PRState.NOT_REVIEWED
    assert group(replace(pr, state=PRState.DONE)) == PRState.DONE


def test_a_says_what_it_does():
    state = SessionState()
    assert state.a_does() == ""  # nothing for it to do
    state.verdict_due = True  # nothing proposed: it waits for your verdict alone
    assert state.a_does() == "Approve PR"
    state.issues = True  # but its review found issues: approving it goes against that
    assert state.a_does() == "" and not state.approves
    state.issues = False
    state.mine = [DraftComment(1, "bus.py", 3, "RIGHT", "Why?", "abc")]
    assert state.a_does() == "Post comments"
    said = {
        ActionKind.COMMENT: "Post comment",
        ActionKind.APPROVE: "Approve PR",
        ActionKind.REQUEST_CHANGES: "Request changes",
        ActionKind.PUSH: "Push",
        ActionKind.CLOSE: "Close PR",
    }
    for kind, label in said.items():
        state.actions = [PendingAction("1", PRRef("a/b", 1), kind, "", "")]
        assert state.a_does() == label
    state.progress = "Thinking"  # the agent's at it: what it says may change the proposal
    assert state.a_does() == ""
    state.ask = PermissionRequest(
        source="reviews", pr="a/b#1", request_id="r", tool="Bash", description="", reason=""
    )
    assert state.a_does() == "Allow once"  # the agent's question comes first


def test_a_and_x_run_the_commands_you_could_type():
    """a and x are the keys for what you'd type (PRKeys.decide): which, the box says."""
    state = SessionState(verdict_due=True)
    assert state.a_offers() == ("approve", "Approve PR")
    assert state.x_offers(replies=False) == ("", "")  # nothing to dismiss
    assert state.x_offers(replies=True) == ("dismiss", "No reply needed")
    for kind, command in {
        ActionKind.COMMENT: "comment",
        ActionKind.APPROVE: "approve",
        ActionKind.REQUEST_CHANGES: "request-changes",
        ActionKind.CLOSE: "close",
        ActionKind.NEW_PR: "open-pr",
        ActionKind.PUSH: "push",
    }.items():
        state.actions = [PendingAction("1", PRRef("a/b", 1), kind, "", "")]
        assert state.a_offers()[0] == command
    assert state.x_offers(replies=False) == ("dismiss", "Drop the agent's commits")
    state.ask = PermissionRequest(
        source="reviews", pr="a/b#1", request_id="r", tool="Bash", description="", reason=""
    )
    assert state.a_offers() == ("allow", "Allow once")
    assert state.x_offers(replies=False) == ("deny", "Deny")


def test_your_verdict_with_no_review_and_a_pressed_once():
    """Not reviewed: approve it (a) or close it (/close, saying why). a pressed once says
    what pressing it again does."""
    from purr.models import PRState
    from purr.tui.session import _decision

    pr = PR("a/b", 1, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    state = SessionState(verdict_due=True)
    assert _decision(pr, state).plain.splitlines()[1].startswith("[a] approve PR   /close [why]")
    state.armed = "a again: approve PR"
    assert _decision(pr, state).plain.splitlines()[-1] == (
        "a again: approve PR · any other key cancels"
    )
    # Its review found issues: approving it would go against that, so a doesn't.
    reviewed = replace(pr, state=PRState.NEEDS_YOU)
    state = SessionState(verdict_due=True, issues=True)
    assert _decision(reviewed, state).plain.splitlines()[1].startswith("/close [why]   or ask")
    assert state.a_offers() == ("", "")


def test_a_proposed_close_says_a_closes_it():
    from purr.tui.session import _decision

    pr = PR("a/b", 1, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    close = PendingAction("1", pr.ref, ActionKind.CLOSE, "Say #6086 fixed it, and close it", "")
    state = SessionState(actions=[close])
    assert _decision(pr, state).plain.splitlines() == [
        "Say #6086 fixed it, and close it?",
        "[a] close PR   [x] dismiss   or write to change it",
    ]
    # Its comment went up, but not the close: a only closes it now.
    state.actions = [replace(close, payload={"commented": True})]
    assert "its comment's up already, so a only closes it" in _decision(pr, state).plain


def test_a_proposed_new_pr_lists_its_commits():
    from purr.tui.session import _decision

    pr = PR("a/b", 1, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    payload = {"commits": [{"sha": "e0b9581aaa", "subject": "Set up observers"}]}
    new = PendingAction(
        "1", pr.ref, ActionKind.NEW_PR, "Open a PR from fix/obs into main: “Set up observers”",
        "", payload,
    )  # fmt: skip
    assert _decision(pr, SessionState(actions=[new])).plain.splitlines() == [
        "Open a PR from fix/obs into main: “Set up observers”?",
        "  e0b9581 Set up observers",
        "[a] open PR   [x] dismiss   pushes the branch, then opens the PR as you, assigned to you",
    ]
    assert SessionState(actions=[new]).a_does() == "Open PR"


def test_what_a_pr_needs_you_for():
    pr = PR("a/b", 1, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    ask = PermissionRequest(
        source="reviews", pr="a/b#1", request_id="r", tool="Bash",
        description="$ uv run pytest", reason="",
    )  # fmt: skip

    def needs(ask=None, proposal=None, drafted=False, failed=False, replies=()) -> str:
        on = PR("a/b", 1, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z", replies=replies)
        return needs_you_for(on, ask, proposal, drafted=drafted, failed=failed)

    alice = (Reply("alice", "Why?", "2026-11-21T10:00:00Z"),)
    # The most pressing first, as the decision box asks.
    assert needs(ask, ActionKind.APPROVE, replies=alice) == "Asks: $ uv run pytest"
    assert needs(None, ActionKind.APPROVE, replies=alice) == "Approve PR?"
    assert needs(None, ActionKind.REQUEST_CHANGES) == "Request changes?"
    assert needs(drafted=True, replies=alice) == "Post your comments?"
    assert needs(replies=alice, failed=True) == "alice replied"
    assert needs(failed=True) == "Review failed"
    assert needs() == "No verdict yet"
    assert pr.replies == ()


def test_the_merge_box_lists_checks_while_ci_runs():
    from datetime import UTC, datetime

    from purr.merging import concerns
    from purr.messages import MergeReadiness
    from purr.models import Check, CheckState, MergeCheck
    from purr.tui.merge_box import render_merge

    pr = PR("a/b", 7, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    checks = (
        *(Check(f"Job {i}", CheckState.PASSED) for i in range(12)),
        Check("Docs", CheckState.FAILED),
        Check("Tests", CheckState.RUNNING, started="2026-11-25T10:00:00Z"),
    )
    check = MergeCheck(
        head_sha="abc", base="main", method="merge", checks=checks, assignees=("me", "alice")
    )
    readiness = MergeReadiness(
        check=check, blockers=[], concerns=concerns(check, "me"), email="me@work.example"
    )
    shown = str(render_merge(pr, readiness, now=datetime(2026, 11, 25, 10, 2, 5, tzinfo=UTC)))
    assert shown.startswith("Merge #7 into main as me@work.example?")
    # Too many to list: those that failed or still run, and how many more passed.
    assert "✗ Docs" in shown and "Tests  2m 5s" in shown and "✓ 12 more passed" in shown
    assert "Job 3" not in shown
    # Listed, they aren't concerns again; the rest are.
    assert "Docs failed" not in shown and "still running" not in shown
    assert "⚠ alice hasn't approved" in shown


def test_the_merge_box_offers_the_agents_rebase_for_conflicts():
    """Conflicts: a has the agent rebase it, not m check again (nothing changed). If its
    branch doesn't take your pushes, its author has to: m checks again after."""
    from purr.messages import MergeReadiness
    from purr.models import MergeCheck
    from purr.tui.merge_box import can_rebase, render_merge

    pr = PR("a/b", 7, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    check = MergeCheck(
        head_sha="abc", base="main", method="merge", mergeable="CONFLICTING", pushable=True
    )
    blocked = ["It has conflicts with main"]
    rebase = MergeReadiness(check=check, blockers=blocked, concerns=[], rebase=True)
    shown = str(render_merge(pr, rebase))
    assert "✗ It has conflicts with main" in shown and "[a] rebase it   [x] close" in shown
    assert "check again" not in shown and can_rebase(rebase)
    check = MergeCheck(head_sha="abc", base="main", method="merge", mergeable="CONFLICTING")
    theirs = MergeReadiness(check=check, blockers=blocked, concerns=[])
    shown = str(render_merge(pr, theirs))
    assert "Its branch doesn't take your pushes: ask its author to rebase it" in shown
    assert "[m] check again   [x] close" in shown and "[a]" not in shown
    assert not can_rebase(theirs)


def test_the_merge_box_offers_your_approval_when_its_missing():
    from purr.messages import MergeReadiness
    from purr.models import MergeCheck
    from purr.tui.merge_box import can_approve, render_merge

    pr = PR("a/b", 7, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    check = MergeCheck(head_sha="abc", base="main", method="merge", mergeable="MERGEABLE")
    missing = ["You haven't approved it"]
    readiness = MergeReadiness(check=check, blockers=missing, concerns=[], approve=True)
    shown = str(render_merge(pr, readiness))
    assert "✗ You haven't approved it" in shown and "[a] approve it   [x] close" in shown
    assert "check again" not in shown and can_approve(readiness)
    # A rebase comes first: approving would be of what's about to change.
    assert not can_approve(MergeReadiness(**{**vars(readiness), "rebase": True}))


def test_the_merge_box_waits_while_github_works_out_if_it_can_be_merged():
    from dataclasses import replace

    from purr.merging import WORKING_OUT, concerns
    from purr.messages import MergeReadiness
    from purr.models import Check, CheckState, MergeCheck
    from purr.tui.merge_box import render_merge, settling

    pr = PR("a/b", 7, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    check = MergeCheck(
        head_sha="abc",
        base="main",
        method="merge",
        mergeable="UNKNOWN",
        checks=(Check("Build", CheckState.PASSED),),
    )
    readiness = MergeReadiness(check=check, blockers=[], concerns=concerns(check, "me"))
    assert WORKING_OUT in readiness.concerns  # merging past it is your call
    assert settling(readiness)
    shown = str(render_merge(pr, readiness))
    # A spinner instead of a concern, below the checks, listed one by one meanwhile.
    assert "GitHub is working out whether it can be merged" in shown and "⚠" not in shown
    assert shown.index("✓ Build") < shown.index("working out")
    # Something blocks it: there's nothing to wait for.
    assert not settling(replace(readiness, blockers=["It's a draft"]))
    known = replace(check, mergeable="MERGEABLE", merge_state="CLEAN")
    assert not settling(MergeReadiness(check=known, blockers=[], concerns=[]))


def test_open_prs_you_gave_a_verdict_on_wait_to_merge_or_on_their_author():
    from dataclasses import replace

    from purr.groups import TO_MERGE, WAITING, group
    from purr.models import PR, GHState, PRState, Verdict

    pr = PR("a/b", 1, "Fix", "someone", "u", "abc", "t", state=PRState.DONE)
    approved = replace(pr, verdict=Verdict(ActionKind.APPROVE, "abc"))
    changes = replace(pr, verdict=Verdict(ActionKind.REQUEST_CHANGES, "abc"))
    assert group(approved) == TO_MERGE  # merging's next: in Done, it'd be missed
    assert group(changes) == WAITING  # the author's turn: it isn't done
    assert group(pr) == PRState.DONE  # done without a verdict (a comment)
    assert group(replace(approved, verdict=Verdict(ActionKind.APPROVE, "old"))) == PRState.DONE
    # Merged or closed, it's done, whatever waited on you.
    assert group(replace(approved, gh_state=GHState.MERGED)) == PRState.DONE
    assert group(replace(changes, gh_state=GHState.CLOSED)) == PRState.DONE
    needs_you = replace(pr, state=PRState.NEEDS_YOU, gh_state=GHState.MERGED)
    assert group(needs_you) == PRState.DONE


def test_your_own_prs_wait_for_a_review_then_to_merge():
    """No verdict of yours: done, it waits on its reviewers till one approves it as it is."""
    from dataclasses import replace

    from purr.groups import TO_MERGE, WAITING, group, waiting_on
    from purr.models import PR, PRState, Verdict
    from purr.tui.session import _verdict_due

    pr = PR("a/b", 1, "Fix", "me", "u", "abc", "t", state=PRState.DONE, authored=True)
    assert group(pr) == WAITING and waiting_on(pr) == "on review"
    assert group(replace(pr, verdict=Verdict(ActionKind.APPROVE, "abc"))) == TO_MERGE
    assert group(replace(pr, verdict=Verdict(ActionKind.APPROVE, "old"))) == WAITING
    changes = Verdict(ActionKind.REQUEST_CHANGES, "abc")
    theirs = replace(pr, author="x", authored=False, verdict=changes)
    assert group(theirs) == WAITING and waiting_on(theirs) == "on author"
    # A reviewer requested changes: your turn. And never a verdict for a to give.
    yours = replace(pr, state=PRState.NEEDS_YOU, verdict=changes)
    assert needs_you_for(yours, None, None, drafted=False, failed=False) == "Changes requested"
    assert not _verdict_due(yours, None, [])
    assert not _verdict_due(replace(pr, state=PRState.NOT_REVIEWED), None, [])


def test_review_requests_come_before_up_next():
    from purr.groups import GROUPS, REQUESTED, UP_NEXT

    # Someone asked you (a teammate, mostly, whose PRs come first): before Purr's picks.
    keys = [key for key, *_ in GROUPS]
    assert keys.index(REQUESTED) < keys.index(UP_NEXT)


def test_back_in_needs_you_with_new_commits_says_so():
    from dataclasses import replace

    from purr.models import PR, PRState, Verdict
    from purr.tui.session import needs_you_for

    pr = PR("a/b", 1, "Fix", "someone", "u", "f00", "t", state=PRState.NEEDS_YOU)
    note = lambda pr: needs_you_for(pr, None, None, drafted=False, failed=False)  # noqa: E731
    assert note(pr) == "No verdict yet"
    changes = Verdict(ActionKind.REQUEST_CHANGES, "abc")
    assert note(replace(pr, verdict=changes)) == "New commits since your verdict"


def test_the_agent_asks_you_something():
    """Its questions, one at a time, each with its options numbered: you press the
    number (once chooses it, highlighted; twice answers), or tick several and press a, or
    write your own answer. x skips them."""
    from purr.tui.session import _decision

    pr = PR("a/b", 1, "Fix", "x", "u", "abc", "2026-11-20T10:00:00Z")
    base = {
        "question": "Rebase on main?",
        "header": "Base",
        "options": [{"label": "Yes", "description": "Force pushes the branch"}, {"label": "No"}],
    }
    checks = {
        "question": "Which checks?",
        "options": [{"label": "Unit"}, {"label": "Lint"}, {"label": "Types"}],
        "multiSelect": True,
    }
    ask = PermissionRequest(
        source="reviews", pr="a/b#1", request_id="r", tool="AskUserQuestion",
        description="Rebase on main?", questions=[base, checks],
    )  # fmt: skip
    state = SessionState(ask=ask)
    assert state.a_offers() == ("", "") and state.x_offers(replies=False) == ("deny", "Skip")
    assert _decision(pr, state).plain.splitlines() == [
        "The agent asks (1 of 2) · Base",
        "Rebase on main?",
        "  1. Yes",  # what it means is in the transcript, above
        "  2. No",
        "[1–2] answer   [x] skip   or write your own answer",
    ]
    state.armed, state.pressed = "2 again: answer “No”", "2"  # 2 pressed once
    box = _decision(pr, state)
    assert box.plain.splitlines()[2:4] == ["  1. Yes", "❯ 2. No"]
    chosen = next(s for s in box.spans if box.plain[s.start : s.end].strip() == "❯ 2. No")
    assert "reverse" in str(chosen.style)
    state.armed, state.pressed = "", ""
    state.answers = {"Rebase on main?": "Yes"}  # the next one
    assert state.a_offers() == ("", "")  # nothing ticked
    state.ticked = {1, 3}
    assert _decision(pr, state).plain.splitlines() == [
        "The agent asks (2 of 2)",
        "Which checks?",
        " ✓ 1. Unit",
        "   2. Lint",
        " ✓ 3. Types",
        "[1–3] tick   [a] answer   [x] skip   or write your own answer",
    ]
    assert state.a_offers() == ("answer", "Answer “Unit, Types”")
    # In the list, what it waits on you for.
    assert needs_you_for(pr, ask, None, drafted=False, failed=False) == "Asks: Rebase on main?"
