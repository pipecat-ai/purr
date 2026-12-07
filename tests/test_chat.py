"""The repo chat (purr.chat): what its tools say, and its worker on a real bus."""

import asyncio
from dataclasses import replace
from datetime import date

import pytest
from pipecat.workers.runner import WorkerRunner

from purr.chat import (
    CHAT_NUMBER,
    LIST_SHOWN,
    PRFilter,
    chat_ref,
    details_text,
    file_matches,
    pr_lines,
)
from purr.messages import (
    AskRepo,
    ChatMessage,
    ChatProgress,
    ChatShowPRs,
    ClearChat,
    GetChat,
    StopChat,
)
from purr.models import PR, ActionKind, FileChange, GHState, PRDetails, PRRef, PRState, Verdict
from purr.store import Store
from purr.workers import ChatWorker
from purr.workers.chat import STOPPED
from tests.fakes import FakeChatAgent, FakeGitHub, FakeRepos
from tests.test_reviews import Client, eventually

REPO = "pipecat-ai/pipecat"


def pr(number: int, title: str = "", **kwargs) -> PR:
    kwargs.setdefault("created_at", "2026-11-02T10:00:00Z")
    return PR(
        REPO, number, title or f"PR {number}", "alice", "u", "abc", "2026-12-01T10:00:00Z", **kwargs
    )


# -- What the tools say -------------------------------------------------------------------


def test_list_prs_says_each_open_prs_group_newest_first():
    prs = [
        pr(1, "Daily reconnect", state=PRState.NEEDS_YOU, assigned_to_me=True),
        pr(2, "Up next", assignees=()),
        pr(3, "Approved", state=PRState.DONE, verdict=Verdict(ActionKind.APPROVE, "abc")),
        pr(4, "Asks you", requested_from_me=True, assignees=("bob",)),
        pr(5, "Merged", gh_state=GHState.MERGED),
        pr(6, "Mine", authored=True, state=PRState.DONE),
    ]
    said = pr_lines(prs, up_next={f"{REPO}#2"}, today=date(2026, 12, 7))
    lines = said.splitlines()
    assert lines[0] == "Today is 2026-12-07. 5 open PRs, newest first:"
    assert lines[1] == (
        "By group: NEEDS YOU 1, TO MERGE 1, REVIEW REQUESTED 1, UP NEXT 1, WAITING 1."
    )
    assert lines[2].startswith("#6 | WAITING | Mine | by alice | the user's own")
    assert lines[3] == (
        "#4 | REVIEW REQUESTED | Asks you | by alice | assigned to bob | asks for the "
        "user's review | opened 2026-11-02 | updated 2026-12-01"
    )
    assert lines[4].startswith("#3 | TO MERGE | Approved")
    assert lines[5].startswith("#2 | UP NEXT | Up next")
    assert lines[6].startswith("#1 | NEEDS YOU | Daily reconnect | by alice | assigned to the user")
    assert "#5" not in said  # merged: not open


def test_list_prs_narrows_it_down_and_says_how_many_it_left_out():
    """A big repo's every PR is too long for the agent to read (Claude Code puts it in a
    file, which the chat can't open): it filters, and lists LIST_SHOWN at most."""
    prs = [pr(n, f"Daily fix {n}" if n % 2 else f"Docs {n}") for n in range(1, 251)]
    prs += [replace(pr(300, "Daily reconnect"), author="OmChau-dev")]
    today = date(2026, 12, 7)
    said = pr_lines(prs, set(), today).splitlines()
    assert said[:2] == [
        "Today is 2026-12-07. 251 open PRs, newest first:",
        "By group: NOT REVIEWED 251.",
    ]
    assert len(said) == 2 + LIST_SHOWN + 1 and said[2].startswith("#300 ")
    assert said[-1] == "…and 151 older ones: narrow it down to see them."
    # By author (any case, part of the login), in a group, with a title matching.
    by = pr_lines(prs, set(), today, PRFilter(author="omchau")).splitlines()
    assert by[0].endswith("1 of 251 open PRs are by an author matching 'omchau', newest first:")
    assert len(by) == 3 and by[2].startswith("#300 | NOT REVIEWED | Daily reconnect | by OmChau")
    wanted = PRFilter(group="not reviewed", title="^daily")
    daily = pr_lines(prs, set(), today, wanted).splitlines()
    assert "126 of 251 open PRs are in NOT REVIEWED, with a title matching '^daily'" in daily[0]
    assert pr_lines(prs, set(), today, PRFilter(group="NEEDS YOU")).splitlines()[1:] == [
        "By group: none."
    ]
    assert pr_lines(prs, set(), today, PRFilter(title="(")).startswith("Not a regular expression")


def test_find_prs_by_file_says_what_matches():
    files = [
        (pr(1, "Daily reconnect"), frozenset({"src/pipecat/transports/daily/transport.py"})),
        (pr(2, "Docs"), frozenset({"README.md"})),
        (pr(3), frozenset()),  # not in the clone yet
        (pr(4, "Many"), frozenset(f"src/pipecat/transports/daily/{n}.py" for n in range(7))),
    ]
    said = file_matches(files, "transports/DAILY")
    assert said.splitlines() == [
        "2 of 4 open PRs change files matching 'transports/DAILY' (1 PRs' files aren't known yet):",
        "#1 Daily reconnect: src/pipecat/transports/daily/transport.py",
        "#4 Many: src/pipecat/transports/daily/0.py, src/pipecat/transports/daily/1.py, "
        "src/pipecat/transports/daily/2.py, src/pipecat/transports/daily/3.py, "
        "src/pipecat/transports/daily/4.py (+2 more)",
    ]
    assert file_matches(files, "nothing").startswith("0 of 4 open PRs change files")
    assert file_matches(files, "(").startswith("Not a regular expression")


def test_pr_details_says_what_github_does():
    details = PRDetails(
        body="Reconnects after a network drop.",
        base="main",
        additions=40,
        deletions=2,
        changed_files=1,
        files=(FileChange("src/daily.py", 40, 2),),
        labels=("bug",),
        checks="SUCCESS",
    )
    assert details_text(pr(1, "Daily reconnect"), details).splitlines() == [
        "#1 Daily reconnect (by alice)",
        "Base: main; +40 -2 in 1 files; CI: SUCCESS",
        "Labels: bug",
        "Files: src/daily.py",
        "Reconnects after a network drop.",
    ]
    long = details_text(pr(1), replace(details, body="x" * 3000))
    assert long.endswith("x…") and len(long.splitlines()[-1]) == 2001
    assert details_text(pr(1), None).endswith("Couldn't read it from GitHub.")


# -- The worker ---------------------------------------------------------------------------


class Setup:
    def __init__(self, store, agent, repos, github, client):
        self.store, self.agent, self.repos, self.github, self.client = (
            store,
            agent,
            repos,
            github,
            client,
        )

    def shown(self, kind: str) -> list[dict]:
        return [e.message for e in self.client.of(ChatMessage) if e.message["kind"] == kind]

    async def ask(self, text: str) -> None:
        await self.client.request(AskRepo(repo=REPO, text=text))


@pytest.fixture
async def make(tmp_path):
    cleanups = []

    async def build() -> Setup:
        store = await Store.open(":memory:")
        agent, repos, github, client = FakeChatAgent(), FakeRepos(tmp_path), FakeGitHub(), Client()
        for number, title in ((1, "Daily reconnect"), (2, "Docs"), (3, "Deepgram STT")):
            await store.upsert_pr(pr(number, title))
        worker = ChatWorker(
            store=store, agent=agent, repos=repos, github=github, root=tmp_path / "chats"
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker, client)
        task = asyncio.create_task(runner.run(auto_end=False))

        async def cleanup():
            await runner.end()
            await asyncio.wait_for(task, 5)
            await store.close()

        cleanups.append(cleanup)
        await asyncio.sleep(0.05)
        return Setup(store, agent, repos, github, client)

    yield build
    for cleanup in cleanups:
        await cleanup()


async def test_asking_runs_the_repos_chat_and_keeps_its_session(make, tmp_path):
    s = await make()
    await s.ask("Which PRs are about Daily?")
    await eventually(lambda: s.shown("text"))
    assert s.shown("text") == [{"kind": "text", "text": "Found them."}]
    await eventually(lambda: [e.working for e in s.client.of(ChatProgress)] == [True, False])
    [first] = s.agent.runs
    assert first["prompt"] == "Which PRs are about Daily?" and not first["resume"]
    assert first["cwd"] == tmp_path / "chats" / REPO and first["cwd"].is_dir()
    # Kept as a PR's conversation is, under number 0: the run, and what you asked.
    [run] = await s.store.runs(chat_ref(REPO))
    assert (run["kind"], run["status"], run["cost_usd"]) == ("chat", "finished", 0.01)
    assert await s.store.prompts(chat_ref(REPO)) == [
        (PRRef(REPO, CHAT_NUMBER), "Which PRs are about Daily?")
    ]
    # The next message goes on in the same conversation.
    await s.ask("And Deepgram?")
    await eventually(lambda: len(s.shown("text")) == 2)
    second = s.agent.runs[1]
    assert second["session_id"] == first["session_id"] and second["resume"]
    history = await s.client.request(GetChat(repo=REPO))
    assert [e["kind"] for e in history.entries] == ["user", "text", "user", "text"]
    assert not history.working
    # /clear: a new conversation next time.
    await s.client.request(ClearChat(repo=REPO))
    assert (await s.client.request(GetChat(repo=REPO))).entries == []
    await s.ask("Hi")
    await eventually(lambda: len(s.agent.runs) == 3)
    assert s.agent.runs[2]["session_id"] != first["session_id"]
    assert not s.agent.runs[2]["resume"]


async def test_writing_while_it_works_goes_to_the_run(make):
    s = await make()
    s.agent.gate = asyncio.Event()
    await s.ask("Which PRs are about Daily?")
    await eventually(lambda: s.agent.runs)
    assert (await s.client.request(GetChat(repo=REPO))).working
    await s.ask("Only the open ones")
    s.agent.gate.set()
    await eventually(lambda: [e.working for e in s.client.of(ChatProgress)] == [True, False])
    assert s.agent.read == ["Only the open ones"] and len(s.agent.runs) == 1


async def test_stopping_and_failing_say_so(make):
    s = await make()
    s.agent.gate = asyncio.Event()
    await s.ask("Which PRs are about Daily?")
    await eventually(lambda: s.agent.runs)
    await s.client.request(StopChat(repo=REPO))
    assert s.shown("stopped") == [{"kind": "stopped"}]
    [run] = await s.store.runs(chat_ref(REPO))
    assert (run["status"], run["error"]) == ("failed", STOPPED)
    s.agent.gate, s.agent.fail_with = None, "no network"
    await s.ask("Again?")
    await eventually(lambda: s.shown("error"))
    assert s.shown("error") == [{"kind": "error", "text": "no network"}]
    await eventually(lambda: [e.working for e in s.client.of(ChatProgress)][-1] is False)


async def test_its_tools_read_the_repos_prs_and_show_them(make):
    s = await make()
    s.repos.stats = {PRRef(REPO, 1): [FileChange("src/pipecat/transports/daily/t.py", 3, 1)]}
    s.github.details[PRRef(REPO, 1)] = PRDetails(body="Reconnects.", base="main")
    s.agent.calls = [
        ("list_prs", {"author": "ALICE", "title": "daily"}),
        ("find_prs_by_file", {"pattern": "daily"}),
        ("pr_details", {"numbers": [1, 99]}),
        ("show_prs", {"numbers": [1, 99], "mark": True}),
        ("show_prs", {"numbers": []}),
    ]
    await s.ask("Which PRs are about Daily?")
    await eventually(lambda: len(s.agent.said) == 5)
    listed, found, details, shown, all_again = s.agent.said
    assert "1 of 3 open PRs are by an author matching 'ALICE'" in listed
    assert "#1 | NOT REVIEWED | Daily reconnect" in listed
    assert found.splitlines()[1] == "#1 Daily reconnect: src/pipecat/transports/daily/t.py"
    assert details.startswith("#1 Daily reconnect (by alice)") and "Reconnects." in details
    assert shown == "The list shows 1 PRs, marked. Not open, left out: #99."
    assert all_again == "The list shows every PR again."
    events = [(e.numbers, e.mark) for e in s.client.of(ChatShowPRs)]
    assert events == [([1], True), ([], False)]
