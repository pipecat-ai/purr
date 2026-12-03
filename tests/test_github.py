"""The GitHub client's paging and error handling, against canned GraphQL responses."""

import asyncio

import pytest

from purr.github import (
    ASSIGNED_QUERY,
    COMMENTED_QUERY,
    OPEN_QUERY,
    REQUESTED_QUERY,
    REVIEWED_QUERY,
    UPDATED_QUERY,
    GitHub,
    GitHubError,
    PRStatus,
    Standing,
    replies_to,
    verdict_of,
)
from purr.models import (
    ActionKind,
    Check,
    CheckState,
    FileChange,
    GHState,
    MergeCheck,
    PRComment,
    PRDetails,
    PRRef,
    Reply,
    Verdict,
    WaitingRun,
)


def node(number: int, repo: str = "pipecat-ai/pipecat", **overrides) -> dict:
    return {
        "number": number,
        "title": f"PR {number}",
        "url": f"https://github.com/{repo}/pull/{number}",
        "state": "OPEN",
        "isDraft": False,
        "updatedAt": "2026-11-20T10:00:00Z",
        "headRefOid": "abc",
        "author": {"login": "someone"},
        "assignees": {"nodes": []},
        "repository": {"nameWithOwner": repo},
    } | overrides


def page(nodes: list[dict], total: int, cursor: str | None = None) -> dict:
    return {
        "issueCount": total,
        "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
        "nodes": nodes,
    }


class FakeGitHub(GitHub):
    """Answers searches from a table of {query: [pages]}, a message (the search errs) or
    an error (the request fails); records the calls."""

    def __init__(self, searches: dict[str, list[dict] | str | GitHubError]):
        super().__init__(gh="gh-not-used")
        self.searches = searches
        self.calls: list[dict] = []

    async def graphql(self, query, variables):
        if query.startswith("query { viewer"):
            return {"data": {"viewer": {"login": "me"}}}
        self.calls.append(variables)
        data, errors = {}, []
        for key, value in variables.items():
            if not key.startswith("q_"):
                continue
            alias = key[2:]
            pages = self.searches[value]
            if isinstance(pages, GitHubError):
                raise pages
            if isinstance(pages, str):  # an error message
                data[alias] = None
                errors.append({"path": [alias], "message": pages})
                continue
            cursor = variables.get(f"c_{alias}")
            data[alias] = pages[int(cursor) if cursor else 0]
        return {"data": data, "errors": errors} if errors else {"data": data}


def open_query(repo: str) -> str:
    return OPEN_QUERY.format(repo=repo)


async def test_snapshot_follows_pages():
    requests = {
        "nodes": [
            {"requestedReviewer": {"login": "teammate"}},
            {"requestedReviewer": {}},  # a team
            {"requestedReviewer": {"login": "Me"}},
        ]
    }
    github = FakeGitHub(
        {
            ASSIGNED_QUERY: [
                page([node(9, "other/repo"), node(1, "a/lib"), node(1, "a/app")], total=3)
            ],
            REQUESTED_QUERY: [page([node(8, "other/repo", reviewRequests=requests)], total=1)],
            COMMENTED_QUERY: [page([node(5, "else/where"), node(6, "else/where")], total=2)],
            REVIEWED_QUERY: [page([node(6, "else/where"), node(7, "else/where")], total=2)],
            open_query("pipecat-ai/pipecat"): [
                page([node(1), node(2)], total=3, cursor="1"),
                page([node(3)], total=3),
            ],
            open_query("pipecat-ai/whisker"): [page([], total=0)],
        }
    )
    snapshot = await github.snapshot(["pipecat-ai/pipecat", "pipecat-ai/whisker"])

    assert [pr.number for pr in snapshot.open["pipecat-ai/pipecat"]] == [1, 2, 3]
    assert snapshot.open["pipecat-ai/whisker"] == []
    # A #1 in each of two repos is two PRs, not one.
    assert snapshot.assigned is not None
    assert [pr.ref for pr in snapshot.assigned] == [
        PRRef("other/repo", 9), PRRef("a/lib", 1), PRRef("a/app", 1)
    ]  # fmt: skip
    [requested] = snapshot.requested
    assert requested.requested == ("teammate", "Me")  # teams aren't listed
    assert requested.to_pr("me").requested_from_me
    assert not snapshot.assigned[0].to_pr("me").requested_from_me
    # Commented on or reviewed: once each.
    assert sorted(pr.number for pr in snapshot.involved) == [5, 6, 7]
    # A request per page of each search: a second only for the repo with more.
    searched = [key for call in github.calls for key in call if key.startswith("q_")]
    assert len(searched) == len(github.calls)
    assert sorted(searched) == sorted(
        ["q_assigned", "q_requested", "q_commented", "q_reviewed", "q_r0", "q_r0", "q_r1"]
    )


async def test_searches_run_at_once():
    """Each search is a request of its own, all of them in flight together: batched into
    one request, they took as long as all of them, and past 10 s GitHub gave up (a 502)."""

    class Counting(FakeGitHub):
        in_flight = most = 0

        async def graphql(self, query, variables):
            self.in_flight += 1
            self.most = max(self.most, self.in_flight)
            await asyncio.sleep(0)
            try:
                return await super().graphql(query, variables)
            finally:
                self.in_flight -= 1

    github = Counting(
        {
            ASSIGNED_QUERY: [page([], total=0)],
            REQUESTED_QUERY: [page([], total=0)],
            COMMENTED_QUERY: [page([], total=0)],
            REVIEWED_QUERY: [page([], total=0)],
            open_query("a/one"): [page([], total=0)],
            open_query("a/two"): [page([], total=0)],
        }
    )
    await github.viewer_login()
    await github.snapshot(["a/one", "a/two"])
    assert github.most == 6


async def test_a_failed_request_drops_only_its_search():
    github = FakeGitHub(
        {
            ASSIGNED_QUERY: [page([node(9, "other/repo")], total=1)],
            REQUESTED_QUERY: [page([], total=0)],
            COMMENTED_QUERY: [page([], total=0)],
            REVIEWED_QUERY: [page([], total=0)],
            open_query("a/big"): GitHubError("gh: HTTP 502"),
            open_query("a/small"): [page([node(1, "a/small")], total=1)],
        }
    )
    snapshot = await github.snapshot(["a/big", "a/small"])
    assert list(snapshot.open) == ["a/small"]
    assert [pr.number for pr in snapshot.assigned or []] == [9]


async def test_every_search_failing_fails_the_snapshot():
    down = GitHubError("gh: HTTP 502")
    searches = (ASSIGNED_QUERY, REQUESTED_QUERY, COMMENTED_QUERY, REVIEWED_QUERY)
    github = FakeGitHub(dict.fromkeys(searches, down))
    with pytest.raises(GitHubError, match="502"):
        await github.snapshot()


async def test_snapshot_drops_failed_and_incomplete_searches():
    github = FakeGitHub(
        {
            ASSIGNED_QUERY: "rate limited",
            REQUESTED_QUERY: [page([], total=0)],
            COMMENTED_QUERY: [page([], total=0)],
            REVIEWED_QUERY: "rate limited",
            open_query("pipecat-ai/pipecat"): [page([node(1)], total=2)],  # one missing
        }
    )
    snapshot = await github.snapshot(["pipecat-ai/pipecat"])
    assert snapshot.assigned is None
    assert snapshot.requested == []
    assert snapshot.involved is None  # half of it isn't all of it
    assert snapshot.open == {}


async def test_pr_statuses_and_repo_name():
    class Statuses(GitHub):
        async def graphql(self, query, variables):
            if "nameWithOwner" in query:
                found = variables["name"] == "pipecat"
                return {
                    "data": {
                        "repository": {"nameWithOwner": "pipecat-ai/pipecat"} if found else None
                    }
                }
            return {
                "data": {
                    "t0": {"pullRequest": {"state": "MERGED", "headRefOid": "abc"}},
                    "t1": None,
                }
            }

    github = Statuses()
    statuses = await github.pr_statuses([PRRef("a/b", 1), PRRef("a/b", 2)])
    assert statuses == {PRRef("a/b", 1): PRStatus(GHState.MERGED, "abc")}
    assert await github.repo_name("Pipecat-AI/pipecat") == "pipecat-ai/pipecat"
    assert await github.repo_name("pipecat-ai/nope") is None


async def test_missing_gh_is_a_github_error():
    with pytest.raises(GitHubError, match="GitHub CLI not found"):
        await GitHub(gh="definitely-not-gh-purr").graphql("query { viewer { login } }", {})


async def test_snapshot_incremental_and_pages():
    since = "2026-11-20T10:00:00Z"
    github = FakeGitHub(
        {
            ASSIGNED_QUERY: [page([], total=0)],
            REQUESTED_QUERY: [page([], total=0)],
            COMMENTED_QUERY: [page([], total=0)],
            REVIEWED_QUERY: [page([], total=0)],
            open_query("a/full"): [
                page([node(1, "a/full")], total=2, cursor="1"),
                page([node(2, "a/full")], total=2),
            ],
            UPDATED_QUERY.format(repo="a/inc", since=since): [
                page(
                    [
                        node(5, "a/inc"),
                        node(6, "a/inc", state="MERGED"),
                        node(7, "a/inc", assignees={"nodes": [{"login": "teammate"}]}),
                        node(8, "a/inc", isDraft=True),
                        node(9, "a/inc", author={"login": "ME"}),
                    ],
                    total=5,
                )
            ],
        }
    )
    pages = []

    async def on_page(repo, prs):
        pages.append((repo, [pr.number for pr in prs]))

    snapshot = await github.snapshot(["a/full"], {"a/inc": since}, on_page=on_page)

    assert pages == [("a/full", [1]), ("a/full", [2])]
    assert snapshot.viewer == "me"
    assert list(snapshot.open) == ["a/full"]
    updates = snapshot.updates["a/inc"]
    assert [pr.number for pr in updates if pr.listed(snapshot.viewer)] == [5, 7]
    assert [pr.number for pr in updates if pr.listed(snapshot.viewer) and not pr.assignees] == [5]


async def test_review_threads():
    class Threads(GitHub):
        async def graphql(self, query, variables):
            if query.startswith("query { viewer"):
                return {"data": {"viewer": {"login": "Me"}}}
            comment = {"id": "C1", "author": {"login": "me"}, "body": "Race?", "createdAt": "t"}
            thread = {
                "id": "T1",
                "isResolved": False,
                "isOutdated": False,
                "path": "bus.py",
                "line": 42,
                "comments": {"nodes": [comment]},
            }
            assert variables == {"o0": "a", "n0": "b", "k0": 1}
            return {"data": {"t0": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}

    [thread] = await Threads().review_threads(PRRef("a/b", 1))
    assert thread["id"] == "T1" and thread["path"] == "bus.py" and not thread["resolved"]
    assert thread["comments"] == [
        {"id": "C1", "author": "me", "by_user": True, "body": "Race?", "at": "t"}
    ]


async def test_pr_details():
    class Details(GitHub):
        async def graphql(self, query, variables):
            assert variables == {"o0": "a", "n0": "b", "k0": 1, "o1": "a", "n1": "b", "k1": 2}
            pr = {
                "body": "Fixes the bus.",
                "baseRefName": "main",
                "headRefName": "fix-bus",
                "additions": 22,
                "deletions": 4,
                "changedFiles": 1,
                "reviewDecision": None,
                "labels": {"nodes": [{"name": "bug"}]},
                "files": {"nodes": [{"path": "bus.py", "additions": 22, "deletions": 4}]},
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]},
                # What's said on the PR: comments, and reviews' text (empty ones left out).
                "comments": {"nodes": [
                    {"id": "IC2", "author": {"login": "me"}, "body": "Done",
                     "createdAt": "2026-11-20T12:00:00Z", "viewerDidAuthor": True},
                    {"id": "IC1", "author": {"login": "bob"}, "body": "Any news?",
                     "createdAt": "2026-11-20T10:00:00Z", "viewerDidAuthor": False},
                ]},
                "reviews": {"nodes": [
                    {"id": "R1", "author": {"login": "alice"}, "body": "Looks good",
                     "submittedAt": "2026-11-20T11:00:00Z", "state": "APPROVED"},
                    {"id": "R2", "author": {"login": "carol"}, "body": "",
                     "submittedAt": "2026-11-20T11:30:00Z", "state": "COMMENTED"},
                ]},
            }  # fmt: skip
            return {"data": {"t0": {"pullRequest": pr}, "t1": {"pullRequest": None}}}

    details = await Details().pr_details([PRRef("a/b", 1), PRRef("a/b", 2)])
    assert details == {
        PRRef("a/b", 1): PRDetails(
            body="Fixes the bus.",
            base="main",
            head="fix-bus",
            additions=22,
            deletions=4,
            changed_files=1,
            files=(FileChange("bus.py", 22, 4),),
            labels=("bug",),
            checks="FAILURE",
            conversation=(  # oldest first
                PRComment("IC1", "comment", "bob", "Any news?", "2026-11-20T10:00:00Z"),
                PRComment(
                    "R1", "review", "alice", "Looks good", "2026-11-20T11:00:00Z", state="APPROVED"
                ),
                PRComment("IC2", "comment", "me", "Done", "2026-11-20T12:00:00Z", mine=True),
            ),  # fmt: skip
        )
    }


def test_the_header_says_when_ci_waits_for_approval():
    from purr.github import _ci

    def head(state, *suites):
        return {"statusCheckRollup": {"state": state}, "checkSuites": {"nodes": list(suites)}}

    waiting = {"conclusion": "ACTION_REQUIRED", "workflowRun": {"databaseId": 1}}
    queued = {"status": "QUEUED", "checkRuns": {"totalCount": 0}}
    starting = {**queued, "workflowRun": {"databaseId": 2}}
    elsewhere = {**queued, "workflowRun": None}
    # readthedocs passed, but the workflows haven't run: CI isn't passing.
    assert _ci(head("SUCCESS", waiting)) == "ACTION_REQUIRED"
    assert _ci(head("SUCCESS", starting)) == "PENDING"  # no job of it yet, but it runs
    assert _ci(head(None, starting)) == "PENDING"
    assert _ci(head("FAILURE", starting)) == "FAILURE"  # a failure says more
    assert _ci(head("SUCCESS", elsewhere)) == "SUCCESS"  # another app's, queued forever


async def test_pr_diff(tmp_path):
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/sh\nif [ "$2" = "repos/a/b/pulls/2" ]; then echo "diff --git a/x b/x"; exit 0; fi\n'
        'echo "gh: Sorry, the diff exceeded the maximum number of files (300)" >&2; exit 1\n'
    )
    gh.chmod(0o755)
    github = GitHub(gh=str(gh))
    assert await github.pr_diff(PRRef("a/b", 2)) == "diff --git a/x b/x\n"
    with pytest.raises(GitHubError, match="^Sorry, the diff exceeded"):
        await github.pr_diff(PRRef("a/b", 3))


def said(login: str, at: str, body: str = "", bot: bool = False) -> dict:
    author = {"login": login, "__typename": "Bot" if bot else "User"}
    return {"author": author, "createdAt": at, "body": body or f"{login} at {at}", "url": f"u{at}"}


def conversation(comments=(), reviews=(), threads=()) -> dict:
    return {
        "comments": {"nodes": list(comments)},
        "reviews": {"nodes": list(reviews)},
        "reviewThreads": {
            "nodes": [
                {"path": path, "line": line, "comments": {"nodes": list(nodes)}}
                for path, line, nodes in threads
            ]
        },
    }


def review(login: str, at: str, state: str = "COMMENTED", body: str = "") -> dict:
    return {"author": {"login": login}, "submittedAt": at, "state": state, "body": body}


def test_everything_said_on_a_pr():
    """For the agent: by anyone, bots too, oldest first; a review only if it says something."""
    from purr.github import said_on
    from purr.models import Remark

    pr = conversation(
        comments=[said("alice", "t3"), said("Me", "t1"), said("codecov", "t6", bot=True)],
        reviews=[review("bob", "t2", "APPROVED", "Ship it"), review("bob", "t4")],
        threads=[("bus.py", 42, [said("carol", "t5", "Race")])],
    )
    assert said_on("me", pr) == [
        Remark("Me", "Me at t1", "t1", yours=True),
        Remark("bob", "Ship it", "t2", review="APPROVED"),
        Remark("alice", "alice at t3", "t3"),
        Remark("carol", "Race", "t5", "bus.py:42"),
        Remark("codecov", "codecov at t6", "t6"),
    ]


def test_replies_to_you_since_your_last_word():
    pr = conversation(
        comments=[
            said("alice", "t1"),  # before you said anything
            said("Me", "t2"),
            said("alice", "t3"),
            said("codecov", "t4", bot=True),
        ],
        threads=[
            ("bus.py", 42, [said("me", "t2"), said("alice", "t5", "Fixed\n  it.")]),
            ("other.py", 7, [said("bob", "t1"), said("bob", "t6")]),  # not yours
        ],
    )
    assert replies_to("me", pr) == [
        Reply("alice", "alice at t3", "t3", "ut3"),
        Reply("alice", "Fixed\n  it.", "t5", "ut5", "bus.py:42"),
    ]


def test_nothing_is_a_reply_until_you_say_something():
    pr = conversation(comments=[said("alice", "t1")], threads=[("a.py", 1, [said("bob", "t2")])])
    assert replies_to("me", pr) == []


def test_saying_something_on_the_pr_answers_everything_before():
    threads = [("bus.py", 42, [said("me", "t1"), said("alice", "t2")])]
    # A review that says something (or decides) answers the threads too.
    approved = conversation(threads=threads, reviews=[review("me", "t3", "APPROVED")])
    assert replies_to("me", approved) == []
    commented = conversation(threads=threads, comments=[said("me", "t3")])
    assert replies_to("me", commented) == []
    # Only replying in another thread doesn't (GitHub makes that a review too).
    elsewhere = conversation(
        threads=[*threads, ("other.py", 1, [said("bob", "t0"), said("me", "t3")])],
        reviews=[review("me", "t3")],
    )
    assert [reply.at for reply in replies_to("me", elsewhere)] == ["t2"]


def test_your_own_prs_are_listed_only_when_assigned_to_you():
    """You work on your own PRs elsewhere (in Claude Code, say): Purr's searches leave them
    out, but for those assigned to you (one Purr opened for you, say). The requests for your
    review needn't: GitHub doesn't ask you to review yours."""
    from purr.github import _ANY_REPO_SEARCHES

    searches = [*_ANY_REPO_SEARCHES.values(), OPEN_QUERY, UPDATED_QUERY]
    assert [q for q in searches if "-author:@me" not in q] == [ASSIGNED_QUERY, REQUESTED_QUERY]


def test_on_your_own_pr_everything_is_said_to_you():
    """Opening it was your first word: what others say after it is said to you, in every
    review thread and in reviews that say something. Bots still don't count."""
    pr = conversation(
        comments=[said("alice", "t2"), said("codecov", "t3", bot=True)],
        reviews=[review("bob", "t4", "CHANGES_REQUESTED", "Needs a test"), review("bob", "t5")],
        threads=[("bus.py", 42, [said("carol", "t6", "Race")])],
    )
    mine = {**pr, "author": {"login": "Me"}, "createdAt": "t1"}
    assert [(reply.author, reply.at) for reply in replies_to("me", mine)] == [
        ("alice", "t2"), ("bob", "t4"), ("carol", "t6"),
    ]  # fmt: skip
    assert replies_to("me", {**mine, "comments": {"nodes": [said("me", "t7")]}}) == []
    assert replies_to("me", pr) == []  # someone else's: you haven't said anything


def test_a_thread_youre_not_in_isnt_said_to_you():
    thread = [said("carol", "t3", "Race here")]
    assert replies_to("me", conversation(threads=[("bus.py", 42, thread)])) == []


def test_your_latest_verdict():
    def reviewed(*reviews: tuple[str, str]) -> dict:
        nodes = [{"state": state, "commit": {"oid": oid}} for state, oid in reviews]
        return {"yourVerdict": {"nodes": nodes}}

    assert verdict_of("me", reviewed(("APPROVED", "abc"))) == Verdict(ActionKind.APPROVE, "abc")
    changes = Verdict(ActionKind.REQUEST_CHANGES, "def")
    assert verdict_of("me", reviewed(("APPROVED", "abc"), ("CHANGES_REQUESTED", "def"))) == changes
    assert verdict_of("me", reviewed(("DISMISSED", "abc"))) is None  # dismissed: none stands
    assert verdict_of("me", reviewed()) is None
    assert verdict_of("me", {}) is None


def test_your_own_prs_verdict_is_its_reviewers():
    """You can't give your own PR a verdict: its reviewers' counts. A request for changes
    stands till its reviewer approves; else the latest approval."""

    def mine(*reviews: tuple[str, str, str]) -> dict:
        nodes = [{"state": s, "submittedAt": at, "commit": {"oid": oid}} for s, at, oid in reviews]
        return {"author": {"login": "Me"}, "reviewersVerdicts": {"nodes": nodes}}

    approved = ("APPROVED", "t2", "def")
    assert verdict_of("me", mine(approved)) == Verdict(ActionKind.APPROVE, "def")
    changes = ("CHANGES_REQUESTED", "t1", "abc")
    assert verdict_of("me", mine(approved, changes)) == Verdict(ActionKind.REQUEST_CHANGES, "abc")
    assert verdict_of("me", mine()) is None


async def test_where_you_stand_on_prs():
    class Conversations(GitHub):
        async def graphql(self, query, variables):
            if query.startswith("query { viewer"):
                return {"data": {"viewer": {"login": "me"}}}
            assert 'reviews(last: 1, author: "me", states: [APPROVED' in query
            verdict = {"nodes": [{"state": "APPROVED", "commit": {"oid": "abc"}}]}
            return {"data": {"t0": {"pullRequest": {"yourVerdict": verdict}}}}

    ref = PRRef("a/b", 1)
    assert await Conversations(gh="gh-not-used").standing([ref]) == {
        ref: Standing([], Verdict(ActionKind.APPROVE, "abc"))
    }


async def test_what_you_know_of_a_repo():
    from purr.models import PastPR

    class History(GitHub):
        async def graphql(self, query, variables):
            assert variables["q_wrote"].endswith("author:@me sort:updated-desc repo:a/b")
            files = {"nodes": [{"path": "src/x.py"}, {"path": "README.md"}]}
            return {
                "data": {
                    "wrote": {"nodes": [{"author": {"login": "me"}, "files": files}]},
                    "reviewed": {"nodes": [{"author": {"login": "bob"}, "files": {"nodes": []}}]},
                }
            }

    assert await History(gh="gh-not-used").history("a/b") == [
        PastPR("me", ("src/x.py", "README.md"), yours=True),
        PastPR("bob", (), yours=False),
    ]


async def test_merge_check():
    class Merging(GitHub):
        async def graphql(self, query, variables):
            if query.startswith("query { viewer"):
                return {"data": {"viewer": {"login": "me"}}}
            assert "isRequired(pullRequestNumber: 7)" in query
            contexts = [
                {
                    "name": "Unit Tests",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "startedAt": "2026-11-25T10:00:00Z",
                    "completedAt": "2026-11-25T10:01:30Z",
                },
                {
                    "name": "Lint",
                    "status": "IN_PROGRESS",
                    "conclusion": None,
                    "startedAt": "2026-11-25T10:00:05Z",
                },
                {
                    "name": "Build",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "isRequired": True,
                },
                {"context": "docs/readthedocs", "state": "ERROR", "createdAt": "x"},
                {"context": "deploy", "state": "PENDING", "createdAt": "2026-11-25T10:00:09Z"},
            ]

            # The head's workflows: one waits for approval, one's starting (no check run
            # yet), one ran (its check runs are in the rollup); another app's suite, queued
            # forever, isn't one.
            def suite(status, conclusion, runs, run_id=None, name=""):
                run = {"databaseId": run_id, "workflow": {"name": name}} if run_id else None
                return {
                    "status": status,
                    "conclusion": conclusion,
                    "checkRuns": {"totalCount": runs},
                    "workflowRun": run,
                }

            suites = [
                suite("COMPLETED", "ACTION_REQUIRED", 0, 11, "tests"),
                suite("QUEUED", None, 0, 12, "coverage"),
                suite("COMPLETED", "SUCCESS", 2, 13, "build"),
                suite("QUEUED", None, 0),
            ]
            pr = {
                "id": "PR_kwDO7",
                "headRefOid": "abc",
                "baseRefName": "main",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "UNSTABLE",
                "isCrossRepository": True,
                "maintainerCanModify": True,
                "headRepository": {"nameWithOwner": "eric7h/b"},
                "baseRepository": {"viewerDefaultMergeMethod": "SQUASH"},
                "assignees": {"nodes": [{"login": "me"}, {"login": "alice"}]},
                "latestOpinionatedReviews": {
                    "nodes": [{"author": {"login": "me"}, "state": "APPROVED"}]
                },
                "commits": {
                    "nodes": [
                        {
                            "commit": {
                                "statusCheckRollup": {"contexts": {"nodes": contexts}},
                                "checkSuites": {"nodes": suites},
                            }
                        }
                    ]
                },
            }
            return {"data": {"t0": {"pullRequest": pr}}}

    check = await Merging().merge_check(PRRef("a/b", 7))
    assert check == MergeCheck(
        head_sha="abc",
        base="main",
        method="squash",
        mergeable="MERGEABLE",
        merge_state="UNSTABLE",
        pushable=True,  # a fork, whose author lets maintainers push to it
        checks=(
            # When each started and finished, to say how long it took (or has, so far).
            Check(
                "Unit Tests",
                CheckState.PASSED,
                started="2026-11-25T10:00:00Z",
                finished="2026-11-25T10:01:30Z",
            ),
            Check("Lint", CheckState.RUNNING, started="2026-11-25T10:00:05Z"),
            Check("Build", CheckState.FAILED, required=True),
            Check("docs/readthedocs", CheckState.FAILED),  # a status: when it said so last
            Check("deploy", CheckState.RUNNING, started="2026-11-25T10:00:09Z"),
            Check("coverage", CheckState.RUNNING),  # starting: GitHub has no job of it yet
        ),
        assignees=("me", "alice"),
        reviews=(("me", "APPROVED"),),
        waiting=(WaitingRun(11, "tests"),),
        node_id="PR_kwDO7",  # what merges it
    )


def test_whether_a_prs_branch_takes_your_pushes():
    """A rebase can go to a branch in the repo, or a fork whose author allows it."""
    from purr.github import _pushable

    fork = {"nameWithOwner": "eric7h/pipecat"}
    assert _pushable({"isCrossRepository": False, "headRepository": {"nameWithOwner": "a/b"}})
    assert _pushable(
        {"isCrossRepository": True, "maintainerCanModify": True, "headRepository": fork}
    )
    assert not _pushable({"isCrossRepository": True, "headRepository": fork})
    assert not _pushable({"isCrossRepository": True, "headRepository": None})  # fork's gone
