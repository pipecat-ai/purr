from dataclasses import replace

from purr.github import PRStatus, RemotePR, Snapshot
from purr.models import PR, ActionKind, GHState, PRChange, PRRef, PRState, Reply, Verdict
from purr.sync import missing_reviewed, moved_reviewed, not_open, plan_sync

WATCHED = ["pipecat-ai/pipecat"]


def remote(number: int, repo: str = "pipecat-ai/pipecat", **kwargs) -> RemotePR:
    return RemotePR(
        repo=repo,
        number=number,
        title=kwargs.get("title", f"PR {number}"),
        author="someone",
        url=f"https://github.com/{repo}/pull/{number}",
        head_sha=kwargs.get("head_sha", "aaa"),
        updated_at="2026-11-20T10:00:00Z",
        assignees=kwargs.get("assignees", ()),
        requested=kwargs.get("requested", ()),
    )


def stored(number: int, repo: str = "pipecat-ai/pipecat", **kwargs) -> PR:
    return replace(remote(number, repo).to_pr("me"), **kwargs)


def changes(plan) -> list[tuple[int, PRChange]]:
    return [(c.pr.number, c.change) for c in plan.changes]


def test_new_pool_and_assigned_prs():
    snapshot = Snapshot(
        open={"pipecat-ai/pipecat": [remote(1)]},
        assigned=[remote(7, repo="other/repo")],
    )
    plan = plan_sync([], snapshot, watched=WATCHED)

    assert {(pr.number, pr.assigned_to_me) for pr in plan.upserts} == {(1, False), (7, True)}
    assert sorted(changes(plan)) == [(1, PRChange.POOLED), (7, PRChange.ASSIGNED)]


def test_your_own_prs_only_when_assigned_to_you():
    """One Purr opened for you, say. It's yours, so never in the pool."""
    mine = replace(remote(7, assignees=("me",)), author="Me")
    snapshot = Snapshot(open={"pipecat-ai/pipecat": []}, assigned=[mine], viewer="me")
    [pr] = plan_sync([], snapshot, watched=WATCHED).upserts
    assert pr.authored and pr.assigned_to_me and not pr.in_pool
    assert not remote(1).to_pr("me").authored


def test_a_pr_in_several_searches_is_all_they_say():
    # Assigned to you, and you commented on it: replies to you are read, as on any PR
    # you took part in (being assigned mustn't hide that).
    pr = remote(7, repo="other/repo")
    snapshot = Snapshot(open={}, assigned=[pr], requested=[pr], involved=[pr], viewer="me")
    [upserted] = plan_sync([], snapshot, watched=WATCHED).upserts
    assert upserted.assigned_to_me and upserted.involved and upserted.requested_from_me


def test_first_sync_does_not_report_the_whole_pool():
    snapshot = Snapshot(open={"pipecat-ai/pipecat": [remote(1), remote(2)]}, assigned=[])
    plan = plan_sync([], snapshot, watched=WATCHED, first_sync=WATCHED)

    assert len(plan.upserts) == 2
    assert plan.changes == []


def test_unchanged_prs_are_not_rewritten():
    snapshot = Snapshot(open={"pipecat-ai/pipecat": [remote(1), remote(2)]}, assigned=[])
    # What Purr keeps of its own (not from the searches) isn't news from GitHub.
    reviewed = stored(
        2,
        state=PRState.DONE,
        replies=(Reply("alice", "Done?", "2026-11-21T10:00:00Z"),),
        verdict=Verdict(ActionKind.APPROVE, "aaa"),
    )
    plan = plan_sync([stored(1), reviewed], snapshot, watched=WATCHED)
    assert plan.empty
    assert plan.changes == []


def test_assignment_changes():
    snapshot = Snapshot(open={"pipecat-ai/pipecat": [remote(2)]}, assigned=[remote(1)])
    current = [stored(1), stored(2, assigned_to_me=True, state=PRState.DONE)]
    plan = plan_sync(current, snapshot, watched=WATCHED)

    assert sorted(changes(plan)) == [(1, PRChange.ASSIGNED), (2, PRChange.UNASSIGNED)]


def test_new_commits_only_matter_once_reviewed():
    snapshot = Snapshot(
        open={"pipecat-ai/pipecat": [remote(1, head_sha="bbb"), remote(2, head_sha="bbb")]},
        assigned=[],
    )
    current = [stored(1), stored(2, state=PRState.NEEDS_YOU)]
    plan = plan_sync(current, snapshot, watched=WATCHED)

    assert {pr.number for pr in plan.upserts} == {1, 2}
    assert changes(plan) == [(2, PRChange.NEW_COMMITS)]


def test_a_reviewed_prs_new_head_is_the_one_it_has():
    """The searches lag behind a push (Purr's own, say): the head from before it is no news,
    nor is a head that moved since; the head the PR has is."""
    snapshot = Snapshot(
        open={
            "pipecat-ai/pipecat": [
                remote(1, head_sha="aaa"),  # from before Purr pushed bbb
                remote(2, head_sha="ccc"),  # the author pushed
                remote(3, head_sha="ccc"),  # the author pushed twice: ddd now
                remote(4, head_sha="ccc"),  # never reviewed: as the search has it
                remote(5, head_sha="ccc"),  # couldn't be looked up: as the search has it
            ]
        },
        assigned=[],
    )
    reviewed = {"state": PRState.NEEDS_YOU, "head_sha": "bbb"}
    current = [
        stored(1, **reviewed),
        stored(2, **reviewed),
        stored(3, **reviewed),
        stored(4, head_sha="bbb"),
        stored(5, **reviewed),
    ]
    refs = {n: PRRef("pipecat-ai/pipecat", n) for n in range(1, 6)}
    assert moved_reviewed(current, snapshot) == [refs[n] for n in (1, 2, 3, 5)]

    statuses = {
        refs[1]: PRStatus(GHState.OPEN, "bbb"),
        refs[2]: PRStatus(GHState.OPEN, "ccc"),
        refs[3]: PRStatus(GHState.OPEN, "ddd"),
    }
    plan = plan_sync(current, snapshot, watched=WATCHED, statuses=statuses)
    assert sorted((pr.number, pr.head_sha) for pr in plan.upserts) == [
        (2, "ccc"),
        (3, "ddd"),
        (4, "ccc"),
        (5, "ccc"),
    ]
    assert sorted(changes(plan)) == [
        (2, PRChange.NEW_COMMITS),
        (3, PRChange.NEW_COMMITS),
        (5, PRChange.NEW_COMMITS),
    ]


def test_prs_leaving_the_pool_are_dropped_unless_reviewed():
    snapshot = Snapshot(open={"pipecat-ai/pipecat": []}, assigned=[])
    current = [
        stored(1),
        stored(2, assigned_to_me=True),
        stored(3, state=PRState.NEEDS_YOU),
        stored(4, state=PRState.DONE, assigned_to_me=True),
        stored(5, state=PRState.DONE),
    ]
    assert missing_reviewed(current, snapshot, WATCHED) == [
        PRRef("pipecat-ai/pipecat", n) for n in (3, 4, 5)
    ]

    statuses = {
        PRRef("pipecat-ai/pipecat", 3): PRStatus(GHState.MERGED, "aaa"),
        PRRef("pipecat-ai/pipecat", 4): PRStatus(GHState.OPEN, "aaa"),
        # 5 couldn't be looked up
    }
    plan = plan_sync(current, snapshot, watched=WATCHED, statuses=statuses)

    assert sorted(ref.number for ref in plan.deletes) == [1, 2]
    assert plan.gh_states == {PRRef("pipecat-ai/pipecat", 3): GHState.MERGED}
    assert [(pr.number, pr.assigned_to_me) for pr in plan.upserts] == [(4, False)]
    assert sorted(changes(plan)) == [
        (1, PRChange.UNPOOLED),
        (2, PRChange.UNASSIGNED),
        (3, PRChange.MERGED),
        (4, PRChange.UNASSIGNED),
    ]


def test_a_pr_reviewed_for_you_that_no_longer_asks_for_you_is_let_go():
    """Unassigned, or your review request removed, while Purr's review of it waits on you:
    unless you took part on GitHub, it isn't yours now (the worker reads the PR to be sure).
    """
    waits = {"state": PRState.NEEDS_YOU}
    assigned = {"assigned_to_me": True, "assignees": ("me",)}
    current = [
        stored(1, **waits, **assigned),  # you unassigned yourself
        stored(2, **waits, requested_from_me=True),  # your review request removed
        stored(3, **waits, **assigned),  # unassigned, but you commented
        stored(4, state=PRState.REVIEWING, **assigned),  # unassigned, its agent at it
        stored(5, **waits, **assigned, requested_from_me=True),  # unassigned, still asked
        stored(6, **waits),  # never asked: you took it from Others reviewing
        stored(7, "other/repo", **waits, **assigned),  # gone from every search: kept
    ]
    taken = [remote(n, assignees=("alice",)) for n in range(1, 7)]
    snapshot = Snapshot(
        open={"pipecat-ai/pipecat": taken},
        assigned=[],
        requested=[taken[4]],
        involved=[taken[2]],
        viewer="me",
    )
    statuses = {PRRef("other/repo", 7): PRStatus(GHState.OPEN, "aaa")}
    plan = plan_sync(current, snapshot, watched=WATCHED, statuses=statuses)
    assert plan.let_go == [PRRef("pipecat-ai/pipecat", n) for n in (1, 2)]


def test_a_merged_pr_a_search_still_lists_stays_merged():
    """GitHub's search lags: right after you merge a PR, it can still list it as open (and
    assigned to you). Only the PR's status says it's open again."""
    ref = PRRef("pipecat-ai/pipecat", 7)
    snapshot = Snapshot(open={"pipecat-ai/pipecat": [remote(7)]}, assigned=[remote(7)])
    assert not_open([], snapshot) == [ref]  # the store has it merged: not among its open

    for status in (PRStatus(GHState.MERGED, "aaa"), None):  # merged, or couldn't tell
        plan = plan_sync([], snapshot, watched=WATCHED, statuses={ref: status} if status else {},
                         closed={ref})  # fmt: skip
        assert plan.upserts == [] and plan.changes == []

    # Reopened: open again, quietly, at the head it has.
    reopened = {ref: PRStatus(GHState.OPEN, "bbb")}
    plan = plan_sync([], snapshot, watched=WATCHED, statuses=reopened, closed={ref})
    assert [(pr.ref, pr.gh_state, pr.head_sha) for pr in plan.upserts] == [
        (ref, GHState.OPEN, "bbb")
    ]
    assert plan.changes == []


def test_nothing_is_concluded_from_failed_searches():
    current = [stored(1), stored(2, repo="other/repo", assigned_to_me=True)]

    # The repo's pool search failed: its PRs stay.
    plan = plan_sync(current, Snapshot(open={}, assigned=[]), watched=WATCHED)
    assert [ref.number for ref in plan.deletes] == [2]

    # The assigned search failed: nothing can be concluded about anything.
    snapshot = Snapshot(open={"pipecat-ai/pipecat": []}, assigned=None)
    assert plan_sync(current, snapshot, watched=WATCHED).deletes == []
    assert missing_reviewed(current, snapshot, WATCHED) == []


def test_incremental_updates():
    snapshot = Snapshot(
        open={},
        assigned=[],
        updates={
            "pipecat-ai/pipecat": [
                remote(1, title="Renamed"),  # still in the pool
                replace(remote(2), assignees=("teammate",)),  # taken by someone
                remote(3),  # new
                replace(remote(4), state=GHState.CLOSED),  # reviewed, closed
            ]
        },
        viewer="me",
    )
    current = [stored(1), stored(2), stored(4, state=PRState.DONE), stored(5)]

    assert missing_reviewed(current, snapshot, WATCHED) == [PRRef("pipecat-ai/pipecat", 4)]
    statuses = {PRRef("pipecat-ai/pipecat", 4): PRStatus(GHState.CLOSED, "aaa")}
    plan = plan_sync(current, snapshot, watched=WATCHED, statuses=statuses)

    # 5 wasn't updated, so it's left alone. 2 stays listed, with who took it.
    assert sorted(pr.number for pr in plan.upserts) == [1, 2, 3]
    assert plan.deletes == []
    assert next(pr for pr in plan.upserts if pr.number == 2).assignees == ("teammate",)
    assert sorted(changes(plan)) == [
        (2, PRChange.UNPOOLED),
        (3, PRChange.POOLED),
        (4, PRChange.CLOSED),
    ]


def test_your_own_pr_merged_goes_on_the_next_poll():
    """A repo's searches leave your own PRs out, so an incremental poll's can't say one's
    gone: the searches across repos do. Merged, it's looked up and goes at once."""
    snapshot = Snapshot(open={}, assigned=[], updates={"pipecat-ai/pipecat": []}, viewer="me")
    mine = stored(9, state=PRState.DONE, authored=True, assigned_to_me=True)
    current = [mine, stored(5, state=PRState.DONE)]  # 5: someone else's, not updated

    ref = PRRef("pipecat-ai/pipecat", 9)
    assert missing_reviewed(current, snapshot, WATCHED) == [ref]
    statuses = {ref: PRStatus(GHState.MERGED, "aaa")}
    plan = plan_sync(current, snapshot, watched=WATCHED, statuses=statuses)
    assert plan.gh_states == {ref: GHState.MERGED}
    assert changes(plan) == [(9, PRChange.MERGED)]


def test_prs_others_are_on_stay_listed():
    taken = remote(2, assignees=("alice",))
    snapshot = Snapshot(open={"pipecat-ai/pipecat": [remote(1), taken]}, assigned=[], viewer="me")

    # Someone else's PR shows up quietly; a pool PR is news.
    plan = plan_sync([], snapshot, watched=WATCHED)
    assert sorted(pr.number for pr in plan.upserts) == [1, 2]
    assert changes(plan) == [(1, PRChange.POOLED)]
    assert [pr.others_on_it for pr in sorted(plan.upserts, key=lambda pr: pr.number)] == [
        False,
        True,
    ]


def test_pool_comings_and_goings():
    snapshot = Snapshot(
        open={
            "pipecat-ai/pipecat": [
                remote(1, assignees=("alice",)),  # taken by alice
                remote(2),  # alice let it go
                remote(3, assignees=("Me",)),  # assigned to you
            ]
        },
        assigned=[remote(3, assignees=("Me",))],
        viewer="me",
    )
    current = [stored(1), stored(2, assignees=("alice",)), stored(3)]
    plan = plan_sync(current, snapshot, watched=WATCHED)

    assert sorted(changes(plan)) == [
        (1, PRChange.UNPOOLED),
        (2, PRChange.POOLED),
        (3, PRChange.ASSIGNED),
    ]


def test_closed_prs_someone_else_had_go_quietly():
    snapshot = Snapshot(open={"pipecat-ai/pipecat": []}, assigned=[], viewer="me")
    plan = plan_sync([stored(1, assignees=("alice",))], snapshot, watched=WATCHED)
    assert [ref.number for ref in plan.deletes] == [1]
    assert plan.changes == []


def test_review_requests_are_listed_and_news_but_start_nothing():
    asked = remote(5, repo="other/repo", requested=("me",))
    pool = remote(1, requested=("Me", "teammate"))
    snapshot = Snapshot(
        open={"pipecat-ai/pipecat": [pool]}, assigned=[], requested=[asked, pool], viewer="me"
    )
    plan = plan_sync([], snapshot, watched=WATCHED)
    assert {(pr.number, pr.requested_from_me, pr.assigned_to_me) for pr in plan.upserts} == {
        (1, True, False),
        (5, True, False),
    }
    assert sorted(changes(plan)) == [(1, PRChange.REQUESTED), (5, PRChange.REQUESTED)]

    # Asked on a PR already listed: news once.
    snapshot = Snapshot(
        open={"pipecat-ai/pipecat": [pool]}, assigned=[], requested=[pool], viewer="me"
    )
    assert changes(plan_sync([stored(1)], snapshot, watched=WATCHED)) == [(1, PRChange.REQUESTED)]
    already = [stored(1, requested_from_me=True)]
    assert plan_sync(already, snapshot, watched=WATCHED).changes == []


def test_review_requests_from_other_repos_come_and_go():
    current = [stored(5, repo="other/repo", requested_from_me=True)]
    # The requests search failed: nothing to conclude.
    snapshot = Snapshot(open={"pipecat-ai/pipecat": []}, assigned=[], requested=None)
    assert plan_sync(current, snapshot, watched=WATCHED).deletes == []
    # It's no longer asked for (you reviewed it on GitHub, say), and Purr never did.
    snapshot = Snapshot(open={"pipecat-ai/pipecat": []}, assigned=[], requested=[])
    plan = plan_sync(current, snapshot, watched=WATCHED)
    assert plan.deletes == [PRRef("other/repo", 5)]


def test_prs_you_took_part_in_are_tracked_quietly_and_stay_so():
    elsewhere = remote(8, repo="other/repo")
    pool = remote(1)
    snapshot = Snapshot(
        open={"pipecat-ai/pipecat": [pool]}, assigned=[], involved=[elsewhere, pool], viewer="me"
    )
    plan = plan_sync([stored(1)], snapshot, watched=WATCHED)
    assert {(pr.number, pr.involved) for pr in plan.upserts} == {(1, True), (8, True)}
    assert plan.changes == []  # not news; and other repos have no pool to join

    # Once you've taken part, you have, whatever a search says next.
    current = [stored(1, involved=True), stored(8, repo="other/repo", involved=True)]
    snapshot = Snapshot(open={"pipecat-ai/pipecat": [pool]}, assigned=[], involved=[elsewhere])
    assert plan_sync(current, snapshot, watched=WATCHED).empty
    # Nothing is concluded from a failed search; a closed PR drops out (never reviewed).
    snapshot = Snapshot(open={"pipecat-ai/pipecat": [pool]}, assigned=[], involved=None)
    assert plan_sync(current, snapshot, watched=WATCHED).deletes == []
    snapshot = Snapshot(open={"pipecat-ai/pipecat": [pool]}, assigned=[], involved=[])
    assert plan_sync(current, snapshot, watched=WATCHED).deletes == [PRRef("other/repo", 8)]
