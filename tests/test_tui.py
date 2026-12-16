"""Drive the TUI with Textual's pilot, on top of a real Purr process and a fake GitHub."""

import asyncio
import contextlib
import io
import subprocess
from collections.abc import Callable

from textual.widgets import Input, OptionList

from purr.app import Purr
from purr.config import Config
from purr.messages import DismissAction, WatchRepo
from purr.models import ActionKind, PRDetails, PRRef, PRState
from purr.store import Store
from purr.tui import PurrApp
from purr.tui.dialogs import AddRepoScreen, ConfirmScreen
from purr.tui.lists import HEADING
from purr.tui.prompt import HistorySearchScreen
from purr.tui.screens import MainScreen
from purr.tui.views import PurrView
from tests.fakes import (
    FakeAgent,
    FakeChatAgent,
    FakeGitHub,
    FakeLead,
    FakePicker,
    FakeRepos,
    FakeSuggester,
    FakeWriter,
    give_verdict,
    remote,
)


def make_app(tmp_path, cwd=None, **settings) -> tuple[PurrApp, FakeGitHub]:
    github = FakeGitHub()
    config = Config(data_dir=tmp_path / "data", poll_interval=3600, **settings)
    purr = Purr(
        config,
        github=github,
        agent=FakeAgent(),
        repos=FakeRepos(tmp_path / "data"),
        writer=FakeWriter(github),
        lead=FakeLead(),
        suggester=FakeSuggester(),
        picker=FakePicker(),
        chat=FakeChatAgent(),
        handle_sigint=False,
    )
    return PurrApp(purr, cwd=cwd, splash=0), github


async def until(pilot, condition: Callable[[], bool], timeout: float = 5) -> None:
    async def wait():
        while not condition():
            await pilot.pause(0.02)

    await asyncio.wait_for(wait(), timeout)


def home(app: PurrApp) -> bool:
    return isinstance(app.screen, MainScreen) and app.location is None


async def open_repo(pilot, app: PurrApp) -> None:
    """enter, once the repo list has the focus (it takes it once there's a repo): the repo
    highlighted opens, the first unless another was selected."""
    repos = app.main.repos.query_one(OptionList)
    await until(pilot, lambda: repos.has_focus and repos.highlighted is not None)
    await pilot.press("enter")


def in_repo(app: PurrApp, repo: str | None = None) -> bool:
    return (
        isinstance(app.screen, MainScreen)
        and app.location is not None
        and (repo is None or app.main.repo.repo == repo)
    )


def pr_ids(app: PurrApp) -> list[str]:
    options = app.main.repo.query_one("#prs", OptionList)
    ids = [options.get_option_at_index(i).id for i in range(options.option_count)]
    return [i for i in ids if i and not i.startswith(HEADING)]  # the PRs, not the groups


async def test_repos_navigation_and_live_updates(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus"), remote(2)]
    github.assigned = [remote(7, repo="daily-co/daily-x", title="Win CI fix")]

    async with app.run_test(size=(120, 40)) as pilot:
        # Home lists the repo with a PR assigned to you, even though it isn't watched.
        await until(pilot, lambda: app.repo_names == ["daily-co/daily-x"])
        assert home(app)

        # Adding: a repo GitHub doesn't know is rejected in the dialog...
        await pilot.press("plus")
        assert isinstance(app.screen, AddRepoScreen)
        await pilot.press(*"nobody/nothing", "enter")
        await pilot.pause(0.1)
        assert isinstance(app.screen, AddRepoScreen)
        # ...a real one is added, by URL too. Watched repos come first.
        app.screen.query_one(Input).value = "https://github.com/Pipecat-AI/pipecat"
        await pilot.press("enter")
        await until(pilot, lambda: home(app))
        await until(pilot, lambda: app.repo_names == ["pipecat-ai/pipecat", "daily-co/daily-x"])

        # enter opens pipecat (the first); its PRs arrive with the first poll.
        await open_repo(pilot, app)
        await until(pilot, lambda: in_repo(app))
        assert in_repo(app, "pipecat-ai/pipecat")
        await until(pilot, lambda: len(pr_ids(app)) == 2)

        # A PR found by a later poll shows up without doing anything.
        github.updates["pipecat-ai/pipecat"] = [remote(3, title="New one")]
        await app.purr.runner.get_worker("github").poll()
        await until(pilot, lambda: "pipecat-ai/pipecat#3" in pr_ids(app))

        # Between repos (ctrl+p finds one), back and forth with ctrl+o, and home.
        await app.open_repo("daily-co/daily-x")
        await until(pilot, lambda: in_repo(app, "daily-co/daily-x"))
        await pilot.press("ctrl+o")
        await until(pilot, lambda: in_repo(app, "pipecat-ai/pipecat"))
        await pilot.press("escape")
        await until(pilot, lambda: home(app))
        await pilot.press("ctrl+o")
        await until(pilot, lambda: in_repo(app))
        await pilot.press("0")
        await until(pilot, lambda: home(app))

        # Removing pipecat (the first row) after confirming.
        app.main.repos.select_repo("pipecat-ai/pipecat")
        await pilot.press("minus")
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("y")
        await until(pilot, lambda: app.repo_names == ["daily-co/daily-x"])


async def test_launching_in_a_checkout_offers_to_watch_it(tmp_path):
    checkout = tmp_path / "pipecat"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "remote",
            "add",
            "upstream",
            "https://github.com/pipecat-ai/pipecat.git",
        ],
        check=True,
    )
    app, github = make_app(tmp_path, cwd=checkout)
    github.open["pipecat-ai/pipecat"] = [remote(1)]

    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await until(pilot, lambda: in_repo(app))
        assert in_repo(app, "pipecat-ai/pipecat")
        await until(pilot, lambda: pr_ids(app) == ["pipecat-ai/pipecat#1"])

    # Next time, it opens straight away: behind the splash, so the repo list never shows
    # first.
    from purr.tui.splash import SplashScreen

    app, github = make_app(tmp_path, cwd=checkout)
    app._splash = 0.3
    seen = []
    async with app.run_test(size=(120, 40)) as pilot:
        assert isinstance(app.screen, SplashScreen)
        while not in_repo(app):
            seen.append((type(app.screen).__name__, app.location))
            await pilot.pause(0.01)
        assert in_repo(app, "pipecat-ai/pipecat")
        assert {screen for screen, _ in seen} == {"SplashScreen"}


async def test_purrs_version_shows_in_the_splash_and_the_top_bar(tmp_path):
    from rich.console import Console
    from textual.widgets import Static

    import purr
    from purr.tui.splash import SplashScreen

    app, github = make_app(tmp_path)
    app._splash = 0.5
    shown = f"v{purr.__version__}"
    async with app.run_test(size=(120, 40)) as pilot:
        assert isinstance(app.screen, SplashScreen)
        console = Console(width=120, record=True, file=io.StringIO())
        console.print(app.screen._drawn())
        assert shown in console.export_text()
        await until(pilot, lambda: home(app))
        assert str(app.main.query_one("#version", Static).render()) == shown


async def test_a_repo_with_no_prs_says_so(tmp_path):
    """An empty list would look broken: it says why it's empty."""
    app, github = make_app(tmp_path)
    github.repos.add("pipecat-ai/tail")
    async with app.run_test(size=(120, 40)) as pilot:
        await until(pilot, lambda: home(app))
        await app.bus.request(WatchRepo(repo="pipecat-ai/tail"))
        await until(pilot, lambda: "pipecat-ai/tail" in app.repo_names)
        await open_repo(pilot, app)
        first = lambda: option_texts(app)[0].strip()  # noqa: E731
        await until(pilot, lambda: first() == "No open PRs in pipecat-ai/tail.")

        # Before its first sync, none found yet isn't none.
        repo = app.main.repo
        repo.looking = True
        repo._list()
        await until(pilot, lambda: first() == "Looking for PRs in pipecat-ai/tail…")


def transcript(app: PurrApp) -> str:
    log = app.main.repo.session.query_one("#transcript")
    return "\n".join(strip.text for strip in log.lines)


def focused(app: PurrApp) -> str | None:
    return app.focused.id if app.focused else None


def option_texts_of(screen) -> list[str]:
    """What a screen's list says, a line per option (a table's cells, side by side)."""
    from rich.console import Console

    console = Console(width=200, color_system=None)
    items = screen.query(OptionList).first()  # the PR list, not the PR pane's suggestions
    lines = []
    for option in items.options:
        with console.capture() as capture:
            console.print(option.prompt)
        lines.append(capture.get())
    return lines


def footer(app: PurrApp) -> set[str]:
    """What the footer's keys say they do."""
    from purr.tui.keybar import KeyBar

    return {what for bar in app.screen.query(KeyBar) for _, what in bar.keys}


def key_help(app: PurrApp) -> set[str]:
    """What ? says the keys do, where you are."""
    from purr.tui.keyhelp import key_groups

    return {what for _, rows in key_groups(app) for _, what in rows}


def header(app: PurrApp, width: int = 200) -> str:
    """The PR's header, as drawn ``width`` columns wide."""
    from rich.console import Console

    console = Console(width=width, record=True, file=io.StringIO())
    console.print(app.main.repo.session.query_one("#pr-header").content)
    return console.export_text().rstrip()


def decision(app: PurrApp) -> str:
    box = app.main.repo.session.query_one("#pr-decision")
    return str(box.render()) if box.display else ""


def working(app: PurrApp) -> str:
    """The spinner's line in the PR pane, if it's showing."""
    line = app.main.repo.session.query_one("#working")
    return str(line.render()) if line.display else ""


async def decide(pilot, app: PurrApp, typed: str) -> None:
    """Type a decision in the PR's prompt (``/close main has it``) and send it; the focus
    goes back where it was."""
    from purr.tui.prompt import PromptArea

    was = app.focused
    app.main.repo.session.query_one(PromptArea).focus()
    await pilot.press(*typed, "enter")
    if was is not None:
        was.focus()
    await pilot.pause()


async def test_reviewing_from_the_keyboard(tmp_path):
    github = FakeGitHub()
    agent, writer = FakeAgent(), FakeWriter()
    config = Config(data_dir=tmp_path / "data", poll_interval=3600)
    purr = Purr(
        config,
        github=github,
        agent=agent,
        repos=FakeRepos(tmp_path / "data"),
        writer=writer,
        lead=FakeLead(),
        suggester=FakeSuggester(),
        picker=FakePicker(),
        handle_sigint=False,
    )
    app = PurrApp(purr, splash=0)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus"), remote(2)]

    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)

        # r reviews the selected PR and assigns you (it came from the pool). The list
        # stays, to start the next one; z zooms in to follow it.
        await pilot.press("r")
        assert app.main.repo.query_one("#left").display and focused(app) == "prs"
        await until(pilot, lambda: "Approve" in decision(app) or "request changes" in decision(app))
        assert agent.runs[0]["pr"].number in (1, 2)
        reviewed = agent.runs[0]["pr"]
        await until(pilot, lambda: writer.assigned == [reviewed])
        assert "Bash(gh pr diff)" in transcript(app)
        # a says what it'll do: here, and in ?. The footer leaves a, A, x and m to the
        # decision box, which says them.
        assert "[a] request changes" in decision(app)
        await until(pilot, lambda: "Request changes" in key_help(app))
        assert not footer(app) & {"Request changes", "Always allow", "Dismiss", "Merge"}
        # In the list, it needs you (⚠), and its note says what for.
        needs = "⚠", "Request changes?"
        rows = lambda: option_texts_of(app.main.repo)  # noqa: E731
        await until(pilot, lambda: any(all(n in t for n in needs) for t in rows()))
        # What it found, and how deep it went (the plan shows only while it's under way).
        await until(pilot, lambda: "review: found 1 issue" in header(app))
        assert "Full review: found 1 issue" in header(app) and "Planned" not in header(app)

        # a, pressed twice, posts the proposed review: the first press says what the
        # second does, and any other key takes it back, so a stray a does nothing.
        await pilot.press("a")
        await until(pilot, lambda: "a again: request changes · any other key" in decision(app))
        await pilot.press("e")
        await until(pilot, lambda: "a again" not in decision(app))
        await pilot.press("a")
        await until(pilot, lambda: "a again" in decision(app))
        assert writer.reviews == []
        # Then there's nothing for it to do: it's not shown.
        await pilot.press("a")
        await until(pilot, lambda: writer.reviews)
        assert writer.reviews[0]["event"] == "REQUEST_CHANGES"
        await until(pilot, lambda: not decision(app))
        await until(pilot, lambda: not key_help(app) & {"Request changes", "Accept"})

        # Next review (of the same PR: r asks first) asks for permission first; a allows
        # it, like approving.
        agent.ask = ("Bash", {"command": "uv run pytest"}, "not pre-approved")
        await pilot.press("r")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await until(pilot, lambda: "[a] allow" in decision(app))
        assert "uv run pytest" in decision(app)
        await until(pilot, lambda: "Allow once" in key_help(app))
        assert not footer(app) & {"Allow once", "Always allow"}
        await pilot.press("a", "a")
        await until(pilot, lambda: agent.answers == [True])
        agent.ask = None
        # Still in the list, where esc goes home rather than stopping the agent.
        assert app.main.repo.query_one("#left").display and focused(app) == "prs"
        assert "Home" in footer(app) and "Stop" not in footer(app)

        # shift+tab opens the PR's pane to read it; enter there (or right away on the list)
        # goes to its prompt, and a follow-up continues the session. esc goes back
        # a step at a time.
        await until(pilot, lambda: reviewed not in app.purr.runner.get_worker("reviews").running)
        session = app.main.repo.session
        await pilot.press("shift+tab")
        assert focused(app) == "transcript" and session.has_focus_within
        await pilot.press("enter")
        assert focused(app) == "prompt"
        # The agent's done: the empty prompt suggests what to ask next, and tab
        # (or →) takes it, as in Claude Code.
        prompt = session.query_one("#prompt")
        await until(pilot, lambda: prompt.suggested == "Is the race on shutdown real?")
        assert "Is the race on shutdown real?" in str(prompt.placeholder)
        await pilot.press("tab")
        assert prompt.text == "Is the race on shutdown real?" and focused(app) == "prompt"
        # Once: nothing more after the cursor (TextArea's own suggestion), nor from →.
        assert prompt.suggestion == ""
        await pilot.press("right")
        assert prompt.text == "Is the race on shutdown real?"
        await pilot.press("ctrl+u")
        assert prompt.text == ""
        await pilot.press(*"is it safe?", "enter")
        await until(pilot, lambda: agent.runs[-1]["prompt"].endswith("is it safe?"))
        assert "> is it safe?" in transcript(app)

        # The prompt keeps a history: up and down, like a shell...
        await until(pilot, lambda: reviewed not in app.purr.runner.get_worker("reviews").running)
        await pilot.press(*"tests?", "enter")
        await until(pilot, lambda: agent.runs[-1]["prompt"].endswith("tests?"))
        await pilot.press(*"draft")
        await pilot.press("up")
        assert prompt.text == "tests?"
        await pilot.press("up", "up")
        assert prompt.text == "is it safe?"
        await pilot.press("down", "down")
        assert prompt.text == "draft"
        # ...readline keys move around the line...
        await pilot.press("ctrl+a", "ctrl+f", "ctrl+f")
        assert prompt.cursor_location == (0, 2)
        await pilot.press("ctrl+e", "ctrl+b")
        assert prompt.cursor_location == (0, 4)
        # ...and ctrl+r searches everything asked, on any PR.
        while len(await app.purr.store.prompts()) < 2:  # recorded by the reviews worker
            await pilot.pause(0.02)
        await pilot.press("ctrl+u", "ctrl+r")
        await until(pilot, lambda: isinstance(app.screen, HistorySearchScreen))
        await pilot.press(*"safe", "enter")
        await until(pilot, lambda: isinstance(app.screen, MainScreen))
        assert prompt.text == "is it safe?" and focused(app) == "prompt"

        # Several lines: shift+enter, ctrl+j (in any terminal), or a backslash at the end,
        # starts a new one.
        await until(pilot, lambda: reviewed not in app.purr.runner.get_worker("reviews").running)
        lines = "first\nsecond\nthird\nfourth"
        await pilot.press(
            *("ctrl+u", *"first", "ctrl+j", *"second\\", "enter", *"third", "shift+enter"),
            *(*"fourth", "enter"),
        )
        await until(pilot, lambda: agent.runs[-1]["prompt"].endswith(lines))
        assert prompt.text == ""
        # ↑ on the first line goes back in history; on a later line, up a line.
        await pilot.press("up")
        assert prompt.text == lines

        # Page up and down scroll the transcript while typing.
        log = app.main.repo.session.query_one("#transcript")
        for i in range(60):
            log.write(f"line {i}")
        # A RichLog adds what's written, and scrolls to its end, after a refresh.
        await until(pilot, lambda: log.max_scroll_y > 0 and log.scroll_y == log.max_scroll_y)
        bottom = log.scroll_y
        await pilot.press("pageup")
        await until(pilot, lambda: log.scroll_y < bottom)
        assert focused(app) == "prompt"
        # Reading the pane, ctrl+v and alt+v (meta+v) page down and up, as in Emacs. The
        # footer changes with the focus, and the pane's height with it: its end is measured
        # once the pane's keys are laid out.
        log.focus()
        await until(pilot, lambda: "Thinking" in footer(app))
        await pilot.pause()
        log.scroll_end(animate=False)
        await until(pilot, lambda: log.scroll_y == log.max_scroll_y)
        bottom = log.scroll_y
        await pilot.press("alt+v")
        await until(pilot, lambda: log.scroll_y < bottom)
        await pilot.press("ctrl+v")
        await until(pilot, lambda: log.scroll_y == bottom)
        # The mouse wheel: a line at a time.
        from textual.events import MouseScrollDown, MouseScrollUp

        log.post_message(MouseScrollUp(log, 1, 1, 0, -1, 0, False, False, False))
        await until(pilot, lambda: log.scroll_y == bottom - 1)
        log.post_message(MouseScrollDown(log, 1, 1, 0, 1, 0, False, False, False))
        await until(pilot, lambda: log.scroll_y == bottom)
        prompt.focus()

        # The footer has the keys for where you are: typing, the prompt's...
        await until(pilot, lambda: {"Back", "Search history"} <= footer(app))
        assert not footer(app) & {"Home", "Review", "Request changes", "Ask"}

        # esc leaves the prompt for the PR's pane; esc again goes home, and what
        # you'd typed is there when you're back.
        await pilot.press("escape")
        assert in_repo(app) and focused(app) == "transcript"
        # ...reading the PR, the pane's...
        await until(
            pilot, lambda: {"Home", "Ask", "Review", "Thinking", "Claude Code"} <= footer(app)
        )
        # (the repo's keys, the list's too; not those that work everywhere: ? has them)
        assert {"Mark", "Search"} <= footer(app) and not footer(app) & {"Back", "Settings", "Quit"}
        await pilot.press("t")  # the pane's keys work from the list too, and back
        assert app.full_thinking
        await pilot.press("tab", "t", "shift+tab")
        assert not app.full_thinking and focused(app) == "transcript"
        # z zooms the PR's pane, and back: the focus stays where it was, here or the list.
        await pilot.press("z")
        assert not app.main.repo.query_one("#left").display
        await pilot.press("z")
        assert app.main.repo.query_one("#left").display and focused(app) == "transcript"
        await pilot.press("tab", "z")
        assert focused(app) == "transcript"
        await pilot.press("z")
        assert focused(app) == "prs"
        await pilot.press("shift+tab")
        await pilot.press("escape")
        await until(pilot, lambda: home(app))
        await pilot.press("enter")
        await until(pilot, lambda: in_repo(app))
        assert focused(app) == "prs" and prompt.text == lines
        # ...and in the list, the list's.
        await until(pilot, lambda: {"Home", "PR", "Chat", "Search", "Mark"} <= footer(app))
        assert {"Claude Code", "Thinking"} <= footer(app) and not footer(app) & {"Ask", "Quit"}

        # The / suggestions close first.
        await pilot.press("enter")
        assert focused(app) == "prompt"
        prompt.set_text("")
        await pilot.press("slash")
        await until(pilot, lambda: session.active())
        await pilot.press("escape")
        assert not session.active() and in_repo(app) and focused(app) == "prompt"
        await pilot.press("escape", "escape")
        await until(pilot, lambda: home(app))


async def test_alerts_and_the_switcher(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    github.assigned = [remote(7, repo="daily-co/daily-x", title="Win CI fix")]

    async with app.run_test(size=(140, 45)) as pilot:
        alert = app.main.query_one("#alert")
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: app.repo_names == ["pipecat-ai/pipecat", "daily-co/daily-x"])
        await open_repo(pilot, app)
        await until(pilot, lambda: in_repo(app, "pipecat-ai/pipecat"))

        # The assigned PR elsewhere gets reviewed; that shows up as an alert here.
        await until(pilot, lambda: "daily-x#7 review: found 1 issue" in str(alert.render()))
        await pilot.press("ctrl+n")
        await until(pilot, lambda: in_repo(app, "daily-co/daily-x"))
        await until(pilot, lambda: app.main.repo.selected_pr() is not None)
        assert app.main.repo.selected_pr().number == 7
        await until(pilot, lambda: not app.alerts)
        assert "🔔" not in str(alert.render())

        # Seen is remembered (the next run won't show it as news).
        async def seen_stored() -> bool:
            return await app.purr.store.unseen() == []

        while not await seen_stored():
            await pilot.pause(0.02)

        # ctrl+p finds a PR by its title and jumps to it.
        await pilot.press("ctrl+p")
        await pilot.press(*"message bus")
        await pilot.pause(0.3)
        await pilot.press("enter")
        await until(pilot, lambda: in_repo(app, "pipecat-ai/pipecat"))
        await until(pilot, lambda: getattr(app.main.repo.selected_pr(), "number", None) == 1)

        # No news elsewhere, but daily-x#7 still needs you: a short signal, and
        # 0 goes to the repo list, which says where.
        await until(pilot, lambda: "⚠ 1 needs you in other repos" in str(alert.render()))
        await pilot.press("0")
        await until(pilot, lambda: home(app))
        assert str(alert.render()) == ""

        # Into another repo: its PRs show, never the last one's, even for a moment.
        session = app.main.repo.session
        await until(pilot, lambda: session.pr is not None)
        await app.open_repo("daily-co/daily-x")
        assert [pr.number for pr in app.main.repo._prs.values()] == [7]
        assert session.pr is None or session.pr.number == 7
        await until(pilot, lambda: getattr(session.pr, "number", None) == 7)


async def test_news_survives_a_restart_and_shows_in_bold(tmp_path, monkeypatch):
    from purr.models import PRRef
    from purr.tui import repo as repo_view

    monkeypatch.setattr(repo_view, "SEEN_AFTER", 0.3)

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus"), remote(2, title="Docs")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
    # Something happens to #1 while Purr isn't running.
    store = await Store.open(tmp_path / "data" / "purr.db")
    await store.record_activity("review.finished", pr=PRRef("pipecat-ai/pipecat", 1))
    await store.close()

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus"), remote(2, title="Docs")]
    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: "pipecat-ai/pipecat#1" in app.alerts)
        assert "pipecat#1 review: nothing found" in str(app.main.query_one("#alert").render())
        # In the repo, #2 (the newest) is selected; #1 is new (bold, a ●) until you look.
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)

        def bold(title: str) -> bool:
            repo = app.main.repo
            pr = next(pr for pr in repo._prs.values() if pr.title == title)
            title = repo._prompt(pr).cells[2]
            return title.plain.startswith("● ") and str(title.spans[-1].style) == "bold yellow"

        assert bold("Message bus") and not bold("Docs")
        # Passing by isn't looking: it stays new.
        await pilot.press("n", "p")
        await pilot.pause(0.5)
        assert bold("Message bus")
        # A moment on it is (SEEN_AFTER).
        await pilot.press("n")
        await until(pilot, lambda: not bold("Message bus"))
        assert "pipecat-ai/pipecat#1" not in app.alerts
        # So is doing something with it, at once: tab to its pane, one of its keys.
        monkeypatch.setattr(repo_view, "SEEN_AFTER", 60)
        for keys in (["tab"], ["t"]):
            app.alerts["pipecat-ai/pipecat#2"] = "alice replied"
            app._alerts_changed()
            await until(pilot, lambda: bold("Docs"))
            await pilot.press("p")
            await pilot.pause(0.1)
            assert bold("Docs")
            await pilot.press(*keys)
            await until(pilot, lambda: not bold("Docs"))
            await pilot.press("shift+tab" if keys == ["tab"] else "t", "n")


def option_texts(app: PurrApp) -> list[str]:
    """The PR list as drawn, one line per option."""
    options = app.main.repo.query_one("#prs", OptionList)
    return [strip.text for strip in options.render_lines(options.region.reset_offset)]


async def test_looking_at_a_pr_before_reviewing_it(tmp_path):
    from purr.models import FileChange, PRDetails, PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [
        remote(1, title="Message bus", author="alice", created_at="2026-11-18T10:00:00Z"),
        remote(2, title="Taken", assignees=("bob",)),
        *[remote(n) for n in range(3, 20)],
    ]
    github.details[PRRef("pipecat-ai/pipecat", 1)] = PRDetails(
        body="Fixes a race in the bus.<!-- template stuff -->",
        base="main",
        head="fix-bus",
        additions=22,
        deletions=4,
        changed_files=1,
        files=(FileChange("src/bus.py", 22, 4),),
        checks="SUCCESS",
    )
    github.diffs[PRRef("pipecat-ai/pipecat", 1)] = (
        "diff --git a/src/bus.py b/src/bus.py\n--- a/src/bus.py\n+++ b/src/bus.py\n"
        "@@ -1 +1 @@\n-    pass\n+    self.lock = asyncio.Lock()\n"
    )

    async with app.run_test(size=(180, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 19)

        # Columns, and the PR someone else took in its own group, before the pool.
        assert pr_ids(app)[0] == "pipecat-ai/pipecat#2"
        headings = ["#", "TITLE", "ASSIGNED", "AUTHOR", "OPENED"]
        await until(
            pilot, lambda: option_texts(app)[:1] and option_texts(app)[0].split() == headings
        )
        lines = option_texts(app)
        assert "OTHERS REVIEWING (1)" in "\n".join(lines)
        row = next(line for line in lines if "Message bus" in line)
        assert "#1" in row and "alice" in row

        # The first PR (newest) is selected; go to #1 and its description shows.
        app.main.repo.select("pipecat-ai/pipecat#1", repo="pipecat-ai/pipecat")
        await until(pilot, lambda: "Fixes a race in the bus." in transcript(app))
        assert "template stuff" not in transcript(app)
        # Then where it changes things (the diff itself is d's).
        await until(pilot, lambda: "1 file changed: src/bus.py" in transcript(app))
        assert "self.lock" not in transcript(app)
        shown = header(app)
        assert "main ← fix-bus" in shown and "+22 −4 in 1 file" in shown
        assert "✓ checks pass" in shown
        assert "by alice" in shown and "r to review it and take it" in shown
        # Narrow, it wraps between its parts, never through one.
        assert any("✓ checks pass" in line for line in header(app, width=40).splitlines())
        # PRs below the cursor were fetched ahead, in one batch.
        await until(pilot, lambda: len(github.details_calls) >= 2)
        assert len(github.details_calls[-1]) > 1

        # r on someone else's PR asks first.
        app.main.repo.select("pipecat-ai/pipecat#2", repo="pipecat-ai/pipecat")
        await pilot.pause(0.05)
        await pilot.press("r")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("n")
        await until(pilot, lambda: isinstance(app.screen, MainScreen))
        assert app.purr.agent.runs == []


async def test_every_page_says_its_keys(tmp_path):
    from purr.tui.keyhelp import KeysScreen

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    github.diffs[__import__("purr.models").models.PRRef("pipecat-ai/pipecat", 1)] = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
    )

    async def keys(*where: str) -> str:
        """What ? lists, here: its sections and lines."""
        await until(pilot, lambda: "Keys" in footer(app))  # every page's footer says ?
        await pilot.press("question_mark")
        await until(pilot, lambda: isinstance(app.screen, KeysScreen))
        shown = str(app.screen._groups)
        await pilot.press("escape")
        await until(pilot, lambda: not isinstance(app.screen, KeysScreen))
        for section in where:
            assert section in shown, section
        return shown

    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        home_keys = await keys("Home", "Everywhere")
        assert "Watch repo" in home_keys and "1–9" not in home_keys  # they answer the agent
        assert "Find" in home_keys and "News" in home_keys

        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        list_keys = await keys("The PR list", "The repo", "Everywhere")
        assert "Mark" in list_keys and "Thinking" in list_keys  # hidden from its footer
        assert "^x o" in list_keys  # as in Emacs, with tab

        await pilot.press("shift+tab")
        pane_keys = await keys("The PR", "The repo", "Everywhere")
        assert "Page down" in pane_keys and "Ask" in pane_keys

        await pilot.press("d")
        await until(pilot, lambda: app.main.repo.diff_shown)
        diff_keys = await keys("The diff", "The repo", "Everywhere")
        assert "Select down" in diff_keys and "Ask" in diff_keys
        assert "Latest news" not in diff_keys  # ctrl+n moves in the diff


async def wheel(pilot, widget, *, down: bool = True, times: int = 5) -> None:
    """The mouse wheel over a widget, as the terminal sends it."""
    from textual import events

    x, y = widget.region.x + 5, widget.region.y + 5
    kind = events.MouseScrollDown if down else events.MouseScrollUp
    for _ in range(times):
        event = kind(None, x, y, 0, 0, 0, False, False, False, screen_x=x, screen_y=y)
        pilot.app.post_message(event)
        await pilot.pause(0.03)


async def test_the_mouse_scrolls_the_list_and_the_diff(tmp_path):
    from purr.models import PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(n) for n in range(1, 80)]
    lines = "".join(f" line {i}\n" for i in range(200))
    for n in range(1, 80):
        github.diffs[PRRef("pipecat-ai/pipecat", n)] = (
            f"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,200 +1,200 @@\n{lines}"
        )
    async with app.run_test(size=(140, 40)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 79)
        repo = app.main.repo

        # The wheel scrolls the list, and it stays there when the list is drawn again.
        prs = repo.query_one("#prs")
        await wheel(pilot, prs)
        scrolled = prs.scroll_offset.y
        assert scrolled > 0
        app.data_version += 1
        await repo.reload()
        await pilot.pause()
        assert prs.scroll_offset.y == scrolled

        # The diff: the wheel scrolls it, and the cursor comes along.
        await pilot.press("d")  # its files open
        view = repo.diff.view
        await until(pilot, lambda: len(view._rows) > 100)
        await wheel(pilot, view, times=10)
        top = view.scroll_offset.y
        assert top > 0
        await until(pilot, lambda: view.cursor >= top)  # it follows, a moment later
        # A click puts the cursor on a line; shift+click selects up to another.
        await pilot.click("#diff", offset=(20, 3))
        clicked = view.cursor
        assert clicked == top + 3 and view.anchor is None
        await pilot.click("#diff", offset=(20, 6), shift=True)
        assert view.anchor == clicked and view.cursor == top + 6
        assert len(view.selected()) == 4
        # What it shows stays put when what's said on it changes (no jump to the cursor).
        await repo.diff.reload()
        assert view.scroll_offset.y == top


async def test_o_opens_the_pr_on_github(tmp_path, opened):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    async with app.run_test(size=(140, 30)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await until(pilot, lambda: {"Open", "GitHub"} <= footer(app))
        await pilot.press("o")  # at home, the repo's page
        assert opened == ["https://github.com/pipecat-ai/pipecat"] and home(app)
        await pilot.press("enter")
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("o")  # in the list, the PR's
        await pilot.press("shift+tab", "o")  # and in its pane, where the focus stays
        assert opened[1:] == ["https://github.com/pipecat-ai/pipecat/pull/7"] * 2
        assert focused(app) == "transcript" and "GitHub" in footer(app)


async def test_the_list_stops_at_its_ends_and_shows_its_headings(tmp_path):
    app, github = make_app(tmp_path)
    taken = [remote(n, assignees=("bob",)) for n in range(100, 140)]
    github.open["pipecat-ai/pipecat"] = [*taken, *[remote(n) for n in range(1, 41)]]
    async with app.run_test(size=(140, 30)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 80)
        prs = app.main.repo.query_one("#prs")
        lines = prs._index_to_line
        first = prs.highlighted

        # No wrapping round: down at the bottom, and up at the top, stay put.
        await pilot.press("end", "down")
        assert prs.highlighted == len(prs.options) - 1 and prs.scroll_offset.y > 0
        # Up to the pool's first PR: its heading comes into view with it.
        heading = prs.get_option_index(f"{HEADING}{PRState.NOT_REVIEWED}")
        while prs.highlighted != heading + 1:
            await pilot.press("up")
        assert lines[heading] >= prs.scroll_offset.y
        # And at the very top, the first group's heading and the columns.
        await pilot.press("home", "up")
        assert prs.highlighted == first - 1 and prs.scroll_offset.y == 0  # its heading


async def test_folding_a_group(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1), remote(2), remote(3, assignees=("bob",))]
    async with app.run_test(size=(140, 30)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        repo = app.main.repo
        prs = repo.query_one("#prs")
        heading = f"{HEADING}{PRState.NOT_REVIEWED}"

        def on(option_id: str) -> bool:
            return prs.highlighted_option.id == option_id

        # The cursor starts on the first PR; down, and it's on the next group's heading.
        await until(pilot, lambda: on("pipecat-ai/pipecat#3"))
        await pilot.press("down")
        assert on(heading)
        await until(pilot, lambda: "Fold/open" in footer(app) and "PR" not in footer(app))
        # tab folds it, the cursor staying on it; tab again opens it.
        await pilot.press("tab")
        assert pr_ids(app) == ["pipecat-ai/pipecat#3"] and on(heading)
        await pilot.press("tab")
        assert len(pr_ids(app)) == 3 and on(heading)
        # shift+tab still switches to the PR's pane, and tab back; ctrl+x o, as in Emacs,
        # does as shift+tab.
        await pilot.press("shift+tab")
        assert repo.session.has_focus_within
        await pilot.press("tab")
        assert on(heading)
        await pilot.press("ctrl+x", "o")
        assert repo.session.has_focus_within and len(pr_ids(app)) == 3
        await pilot.press("ctrl+x", "o")
        assert on(heading)
        # enter folds or opens it too.
        await pilot.press("enter")
        assert pr_ids(app) == ["pipecat-ai/pipecat#3"]
        # On a PR, tab goes to the PR's pane; n and p go from PR to PR, over headings.
        await pilot.press("up")
        assert on("pipecat-ai/pipecat#3")
        await until(pilot, lambda: "Fold/open" not in footer(app) and "PR" in footer(app))
        await pilot.press("tab")
        assert repo.session.has_focus_within
        # From the PR's pane's prompt too: o isn't typed, and ctrl+x doesn't cut.
        repo.session.query_one("#prompt").focus()
        await pilot.press(*"hi", "ctrl+x", "o")
        assert on("pipecat-ai/pipecat#3") and repo.session.query_one("#prompt").text == "hi"
        # With text selected, ctrl+x cuts it.
        repo.session.query_one("#prompt").focus()
        await pilot.press("shift+left", "ctrl+x")
        assert repo.session.query_one("#prompt").text == "h"
        await pilot.press("o")
        assert repo.session.query_one("#prompt").text == "ho"
        assert repo.session.has_focus_within
        await pilot.press("tab", "n")
        assert on("pipecat-ai/pipecat#3")  # nothing after it: #1 and #2 are folded
        # Going to a PR in a folded group (an alert, ctrl+p) opens it.
        repo.select("pipecat-ai/pipecat#1", repo="pipecat-ai/pipecat")
        await until(pilot, lambda: on("pipecat-ai/pipecat#1"))
        assert len(pr_ids(app)) == 3
        await pilot.press("p")
        assert on("pipecat-ai/pipecat#2")
        # Searching shows every match, folded or not.
        await pilot.press("p", "p", "shift+tab", "slash", "2")
        await until(pilot, lambda: pr_ids(app) == ["pipecat-ai/pipecat#2"])


async def test_a_click_on_a_pr_stays_in_the_list(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1), remote(2)]
    async with app.run_test(size=(140, 30)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)
        repo = app.main.repo
        prs = repo.query_one("#prs")

        async def click(option_id: str) -> None:
            line = prs._index_to_line[prs.get_option_index(option_id)]
            await pilot.click("#prs", offset=(10, line - prs.scroll_offset.y))

        # A click on a PR puts the cursor on it, and you stay in the list.
        await click("pipecat-ai/pipecat#1")
        assert prs.highlighted_option.id == "pipecat-ai/pipecat#1"
        assert prs.has_focus and not repo.session.query_one("#prompt").has_focus
        # enter is what goes to its prompt.
        await pilot.press("enter")
        assert repo.session.query_one("#prompt").has_focus
        # A click on a heading folds it, as enter does.
        await click(f"{HEADING}{PRState.NOT_REVIEWED}")
        assert pr_ids(app) == []


def chat_said(app: PurrApp) -> str:
    log = app.main.repo.chat.query_one("#chat-transcript")
    return "\n".join(strip.text for strip in log.lines)


async def test_the_repo_chat_finds_prs_and_the_list_shows_them(tmp_path):
    app, github = make_app(tmp_path)
    titles = ["Fix Daily reconnect", "Docs", "Daily dial-out", "Deepgram STT"]
    github.open["pipecat-ai/pipecat"] = [remote(n, title=t) for n, t in enumerate(titles, 1)]
    chat = app.purr._chat
    chat.calls = [("show_prs", {"numbers": [1, 3]})]
    chat.answer = "Two PRs change the Daily transport."
    async with app.run_test(size=(140, 40)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 4)
        repo = app.main.repo
        # The chat's box is the same size, empty or not, whatever the footer's lines.
        box = repo.chat.outer_size.height
        assert box == 16 and repo.chat.query_one("#chat-transcript").display
        # g: to the chat's prompt, from the list (or the PR's pane).
        await pilot.press("g")
        assert focused(app) == "chat-prompt"
        await pilot.press(*"which PRs are about daily?", "enter")
        # What you asked shows at once; the answer, and the list has what it found.
        await until(pilot, lambda: "> which PRs are about daily?" in chat_said(app))
        await until(pilot, lambda: pr_ids(app) == ["pipecat-ai/pipecat#3", "pipecat-ai/pipecat#1"])
        await until(pilot, lambda: "Two PRs change the Daily transport." in chat_said(app))
        assert "2 found by the chat" in str(repo.query_one("#prs-pane").border_title)
        assert chat.runs[0]["prompt"] == "which PRs are about daily?"
        assert repo.chat.outer_size.height == box
        # esc goes back to the list; there, esc shows every PR again, and then goes home.
        await until(pilot, lambda: not repo.chat.working)
        await pilot.press("escape")
        assert focused(app) == "prs"
        await until(pilot, lambda: "Show all" in key_help(app))
        await pilot.press("escape")
        assert len(pr_ids(app)) == 4 and repo.query_one("#prs-pane").border_title == "PRs"
        # Asked to act on them, it marks them too: r reviews them all.
        chat.calls = [("show_prs", {"numbers": [1, 3], "mark": True})]
        await pilot.press("g", *"review them", "enter")
        await until(pilot, lambda: len(pr_ids(app)) == 2)
        assert repo._marked == {"pipecat-ai/pipecat#1", "pipecat-ai/pipecat#3"}
        assert chat.runs[1]["resume"]  # the same conversation
        # /clear starts over: the conversation goes.
        await until(pilot, lambda: not repo.chat.working)
        await pilot.press("slash", *"clear", "enter")
        await until(pilot, lambda: chat_said(app) == "")
        assert repo.chat.outer_size.height == box


async def test_zooming_rewraps_the_pr(tmp_path, monkeypatch):
    # Textual's console, which RichLog measures what it writes against, is as wide as
    # the terminal: headless, COLUMNS (80 unless said).
    monkeypatch.setenv("COLUMNS", "160")
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1)]
    github.details[PRRef("pipecat-ai/pipecat", 1)] = PRDetails(body="word " * 200)
    async with app.run_test(size=(160, 40)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        log = app.main.repo.session.query_one("#transcript")

        def widest() -> int:
            return max((line.cell_length for line in log.lines), default=0)

        await until(pilot, lambda: "word word" in transcript(app))
        narrow = widest()
        assert narrow <= log.size.width
        # Zoomed, the description fills the width; and back, it fits the pane again.
        await pilot.press("shift+tab", "z")
        await until(pilot, lambda: widest() > narrow + 40)
        await pilot.press("z")
        await until(pilot, lambda: widest() <= log.size.width)
        assert focused(app) == "transcript"


async def test_the_theme_setting(tmp_path, monkeypatch):
    from purr.tui import theme

    monkeypatch.setattr(theme, "_palette", theme.palette())  # back as it was, after
    app, _ = make_app(tmp_path)
    assert app.theme == "solarized-dark" and theme.palette().code == "solarized-dark"
    nord, github = make_app(tmp_path / "nord", theme="nord")
    # The theme, and Purr's own colors from it: its primary color for numbers, ...
    assert nord.theme == "nord" and nord.current_theme.name == "nord"
    colors = theme.palette()
    assert colors.number.lower() == "#88c0d0" and colors.code == "nord"
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    async with nord.run_test(size=(120, 30)) as pilot:
        await nord.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in nord.repo_names)
        await open_repo(pilot, nord)
        await until(pilot, lambda: nord.main.repo.selected_pr() is not None)
        row = nord.main.repo._prompt(nord.main.repo.selected_pr())
        number = row.cells[1]
        assert colors.number.lower() in str(number.style).lower()


async def test_esc_unmarks_marked_prs_first(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1), remote(2)]
    async with app.run_test(size=(140, 30)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)
        repo = app.main.repo
        await pilot.press("space", "space")
        assert len(repo._marked) == 2
        await until(pilot, lambda: "Unmark" in footer(app))
        # esc (or ctrl+g) lets go of the marks, before going home.
        await pilot.press("escape")
        assert not repo._marked and in_repo(app)
        await until(pilot, lambda: "Home" in footer(app) and "Unmark" not in footer(app))
        await pilot.press("space", "ctrl+g")
        assert not repo._marked and in_repo(app)
        await pilot.press("escape")
        await until(pilot, lambda: home(app))


async def test_moving_around_and_searching(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [
        remote(1, title="Message bus"),
        remote(2, title="Zoom STT fix"),
        remote(3, title="Bus shutdown race"),
    ]
    async with app.run_test(size=(160, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await pilot.press("enter")
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        repo = app.main.repo

        def shown() -> int | None:
            return repo.session.pr.number if repo.session.pr else None

        # n and p move through the list, newest first...
        await until(pilot, lambda: shown() == 3)
        await pilot.press("n")
        await until(pilot, lambda: shown() == 2)
        # ...and from the PR's pane too, which keeps the focus.
        await pilot.press("shift+tab")
        assert focused(app) == "transcript"
        await pilot.press("n")
        await until(pilot, lambda: shown() == 1)
        await pilot.press("p", "p")
        await until(pilot, lambda: shown() == 3)
        assert focused(app) == "transcript"

        # tab (or shift+tab) switches between the list and the PR's pane, from a prompt
        # too. g goes to the repo chat, and tab from there to the PR's pane.
        await pilot.press("tab")
        assert focused(app) == "prs"
        await pilot.press("tab")
        assert focused(app) == "transcript"
        await pilot.press("enter")
        assert focused(app) == "prompt"
        await pilot.press("shift+tab")
        assert focused(app) == "prs"
        await pilot.press("g")
        assert focused(app) == "chat-prompt"
        await pilot.press("tab")
        assert focused(app) == "transcript" and shown() == 3

        # / searches the list (title, author, number).
        bus = ["pipecat-ai/pipecat#3", "pipecat-ai/pipecat#1"]
        await pilot.press("slash")
        assert focused(app) == "search"
        await pilot.press(*"bus")
        await until(pilot, lambda: pr_ids(app) == bus)
        await pilot.press("enter")
        assert focused(app) == "prs"
        await pilot.press("n")
        await until(pilot, lambda: shown() == 1)

        # esc in the search box goes back to the list, keeping the search, which is still
        # there after going home and back...
        await pilot.press("slash", "escape")
        assert in_repo(app) and focused(app) == "prs" and pr_ids(app) == bus
        await pilot.press("0")
        await until(pilot, lambda: home(app))
        await pilot.press("enter")
        await until(pilot, lambda: in_repo(app))
        assert pr_ids(app) == bus and repo.query_one("#search").value == "bus"
        assert repo.query_one("#search").display and focused(app) == "prs"
        # ...until esc clears it: every PR again, the cursor on the one it was on. esc
        # again goes home.
        await until(pilot, lambda: "Clear search" in footer(app))
        await pilot.press("escape")
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        assert in_repo(app) and not repo.query_one("#search").display and shown() == 1
        await until(pilot, lambda: "Home" in footer(app))
        await pilot.press("escape")
        await until(pilot, lambda: home(app))
        await pilot.press("enter")
        await until(pilot, lambda: in_repo(app))

        # Deleting it clears it too.
        await pilot.press("slash", *"bus")
        await until(pilot, lambda: pr_ids(app) == bus)
        await pilot.press("ctrl+u")
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        await pilot.press("enter")
        assert focused(app) == "prs" and not repo.query_one("#search").display
        await pilot.press("slash", *"nothing like it")
        await until(pilot, lambda: pr_ids(app) == [])
        assert "No PRs match" in "\n".join(option_texts(app))
        await pilot.press("ctrl+u", "enter")
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        await pilot.press("escape")
        await until(pilot, lambda: home(app))


async def test_choosing_the_review_skill(tmp_path):
    from purr.tui.dialogs import ReviewSkillScreen, SettingsScreen
    from tests.fakes import make_plugin

    app, github = make_app(tmp_path)
    agent = app.purr.agent
    app.purr._repos.repo_plugin = make_plugin(
        tmp_path / "plugin",
        {"prose-review": "Check the prose", "security-review": "Look for security problems"},
    )
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]

    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)

        # Neither skill is clearly for reviewing PRs: the review asks, and waits.
        await pilot.press("r")
        await until(pilot, lambda: isinstance(app.screen, ReviewSkillScreen))
        assert not agent.runs
        await pilot.press("down", "enter")
        await until(pilot, lambda: agent.runs)
        assert agent.runs[0]["skill"] == "pipecat:security-review"
        assert await app.purr.store.review_skill("pipecat-ai/pipecat") == "pipecat:security-review"

        # i, then s, changes it: back to Purr's own review.
        await until(pilot, lambda: isinstance(app.screen, MainScreen))
        await pilot.press("i")
        assert isinstance(app.screen, SettingsScreen)
        await pilot.press("s")
        await until(pilot, lambda: isinstance(app.screen, ReviewSkillScreen))
        items = app.screen.query_one(OptionList)
        assert items.highlighted == 1  # what reviews follow now
        await pilot.press("down", "enter")
        await until(pilot, lambda: isinstance(app.screen, SettingsScreen))
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, MainScreen))
        for _ in range(100):
            if await app.purr.store.review_skill("pipecat-ai/pipecat") == "":
                break
            await pilot.pause(0.02)
        assert await app.purr.store.review_skill("pipecat-ai/pipecat") == ""


async def test_always_allowing_from_the_keyboard(tmp_path):
    from purr.tui.dialogs import AlwaysScreen

    app, github = make_app(tmp_path)
    agent = app.purr.agent
    agent.ask = ("Bash", {"command": "uv run pytest -x"}, "", ["Bash(uv run pytest:*)"])
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]

    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("r")
        await until(pilot, lambda: "[A] always" in decision(app))

        # A shows Claude Code's suggested rule; r keeps it for this repo.
        await pilot.press("A")
        await until(pilot, lambda: isinstance(app.screen, AlwaysScreen))
        assert "Bash(uv run pytest:*)" in str(app.screen.query("Label")[1].render())
        await pilot.press("r")
        await until(pilot, lambda: agent.answers == [True])
        assert agent.remembered == ["repo"]


BASE = {
    "question": "Rebase on main?",
    "header": "Base",
    "options": [{"label": "Yes"}, {"label": "No"}],
}
CHECKS = {
    "question": "Which checks?",
    "options": [{"label": "Unit"}, {"label": "Lint"}, {"label": "Types"}],
    "multiSelect": True,
}


async def asked_questions(pilot, app: PurrApp) -> None:
    """The PR's review starts, and its agent asks BASE, then CHECKS."""
    await until(pilot, lambda: home(app))
    await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
    await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
    await open_repo(pilot, app)
    await until(pilot, lambda: len(pr_ids(app)) == 1)
    await pilot.press("r")
    await until(pilot, lambda: "Rebase on main?" in decision(app))


async def test_answering_the_agents_questions(tmp_path):
    """One at a time, in the prompt: a number picks that option (several, where it takes
    several). The answers go to the agent once they're all in."""
    app, github = make_app(tmp_path)
    agent = app.purr.agent
    agent.ask = ("AskUserQuestion", {"questions": [BASE, CHECKS]}, "")
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]

    async with app.run_test(size=(140, 45)) as pilot:
        await asked_questions(pilot, app)
        assert "(1 of 2)" in decision(app) and "[a]" not in decision(app)
        assert "⚠ The agent asks you something" in header(app)
        await pilot.press("a", "a")  # nothing to allow: it's for you to answer
        await pilot.pause()
        assert agent.answers == []

        await decide(pilot, app, "1")
        await until(pilot, lambda: "Which checks?" in decision(app))
        assert "(2 of 2)" in decision(app) and agent.answers == []  # not all in yet
        await decide(pilot, app, "1 3")
        await until(pilot, lambda: agent.given)
        assert agent.given == [{"Rebase on main?": "Yes", "Which checks?": "Unit, Types"}]
        await until(pilot, lambda: "Which checks?" not in decision(app))


async def test_answering_the_agents_questions_by_their_numbers(tmp_path):
    """An option's number chooses it (highlighted), and again answers with it; where it
    takes several, each number ticks one (or unticks it), and a a answers with those
    ticked. Any other key takes a choice back."""
    app, github = make_app(tmp_path)
    agent = app.purr.agent
    agent.ask = ("AskUserQuestion", {"questions": [BASE, CHECKS]}, "")
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]

    async with app.run_test(size=(140, 45)) as pilot:
        await asked_questions(pilot, app)
        assert "[1–2] answer" in decision(app)
        await pilot.press("2", "1")  # 2 chooses No, then 1 Yes instead
        assert "❯ 1. Yes" in decision(app) and "❯ 2" not in decision(app)
        assert "1 again: answer “Yes”" in decision(app)
        await pilot.press("9")  # no option 9, and it takes the 1 back
        assert "again" not in decision(app) and "❯" not in decision(app)
        assert "Which checks?" not in decision(app)
        await pilot.press("1", "1")
        await until(pilot, lambda: "Which checks?" in decision(app))
        assert "[1–3] tick   [a] answer" in decision(app)

        await pilot.press("1", "3", "2", "2")  # 2 ticked, then not
        box = decision(app)
        assert "✓ 1. Unit" in box and "✓ 3. Types" in box and "✓ 2" not in box
        await pilot.press("a")
        assert "a again: answer “Unit, Types”" in decision(app) and agent.given == []
        await pilot.press("a")
        await until(pilot, lambda: agent.given)
        assert agent.given == [{"Rebase on main?": "Yes", "Which checks?": "Unit, Types"}]


async def test_skipping_the_agents_questions(tmp_path):
    app, github = make_app(tmp_path)
    agent = app.purr.agent
    agent.ask = ("AskUserQuestion", {"questions": [BASE]}, "")
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]

    async with app.run_test(size=(140, 45)) as pilot:
        await asked_questions(pilot, app)
        await pilot.press("x", "x")
        await until(pilot, lambda: agent.answers)
        assert (agent.answers, agent.given) == ([False], [None])


async def test_a_shell_in_the_worktree_and_claude_code(tmp_path, monkeypatch):
    monkeypatch.setattr("purr.tui.pr_keys.claude_cli", lambda: "claude")  # not this machine's
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    ran: list[tuple] = []

    async def run_outside(command, cwd=None, env=None, *, banner=""):
        ran.append((command, cwd, env or {}, banner))
        return 0

    app.run_outside = run_outside
    worktree = str(tmp_path / "data/worktrees/pipecat-ai/pipecat/1")

    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)

        # ! works before any review: the worktree is made for it.
        await pilot.press("exclamation_mark")
        await until(pilot, lambda: ran)
        command, cwd, env, banner = ran[-1]
        assert cwd == worktree and env["PURR_PR"] == "pipecat-ai/pipecat#1"
        assert "Exit the shell to go back to Purr." in banner

        # D: the whole diff in your pager, from gh.
        await pilot.press("D")
        await until(pilot, lambda: len(ran) == 2)
        command, cwd, env, banner = ran[-1]
        assert command == ["gh", "pr", "diff", "1", "--repo", "pipecat-ai/pipecat"]
        assert "LESS" in env  # not gh's FRX, which hands a short diff straight back

        # After a review, the header says where its worktree is; c opens its session there.
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))
        await until(pilot, lambda: header(app).endswith(f"\nWorktree {worktree}"))  # no key hints
        await pilot.press("c")
        await until(pilot, lambda: len(ran) == 3)
        command, cwd, env, banner = ran[-1]
        assert command[:2] == ["claude", "--resume"] and cwd == worktree
        assert "/exit goes back to Purr." in banner

        # No Claude Code to run, or it doesn't start: a dialog says so.
        from purr.tui.dialogs import NoticeScreen

        monkeypatch.setattr("purr.tui.pr_keys.claude_cli", lambda: None)
        await pilot.press("c")
        await until(pilot, lambda: isinstance(app.screen, NoticeScreen))
        await pilot.press("escape")
        monkeypatch.setattr("purr.tui.pr_keys.claude_cli", lambda: "claude")

        async def not_found(command, cwd, env=None, *, banner=""):
            return None  # it couldn't be started

        app.run_outside = not_found
        await pilot.press("c")
        await until(pilot, lambda: isinstance(app.screen, NoticeScreen))


async def test_purr_doesnt_paint_while_another_program_has_the_terminal(tmp_path, monkeypatch):
    """Suspended, Textual queues what it would write to the terminal without writing it,
    and a full queue blocked Purr for good: quitting the pager never brought it back."""
    app, _ = make_app(tmp_path)
    started = asyncio.create_subprocess_exec
    painting: list[bool] = []

    class Program:
        async def wait(self) -> int:
            painting.append(not app._batch_count)
            return 0

    async def start(*command, **kwargs):
        if command[0] != "the-pager":
            return await started(*command, **kwargs)
        return Program()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    async with app.run_test():
        app.suspend = contextlib.nullcontext  # type: ignore[method-assign]  # headless can't
        assert await app.run_outside(["the-pager"]) == 0
        assert painting == [False]
        assert not app._batch_count  # painting again


async def test_slash_commands(tmp_path):
    from purr.models import PRRef
    from purr.tui.prompt import PromptArea

    app, github = make_app(tmp_path)
    agent = app.purr.agent
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    ran: list[tuple] = []

    async def run_outside(command, cwd=None, env=None, *, banner=""):
        ran.append((command, cwd))
        return 0

    app.run_outside = run_outside

    def suggested() -> list[str]:
        box = app.main.repo.session.query_one("#suggestions", OptionList)
        if not box.display:
            return []
        return [str(box.get_option_at_index(i).prompt) for i in range(box.option_count)]

    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))
        prompt = app.main.repo.session.query_one(PromptArea)
        prompt.focus()

        # / shows what you can type, your decisions first; tab fills in the highlighted
        # one, enter runs it.
        await pilot.press("slash", "c", "o")
        await until(pilot, lambda: len(suggested()) == 4)
        assert suggested()[0].startswith("/comment") and suggested()[1].startswith("/cost")
        await pilot.press("down", "down", "tab")
        assert prompt.text == "/compact "
        prompt.clear()
        await pilot.press("slash", "c", "o", "s", "enter")  # fills it in...
        assert prompt.text == "/cost "
        await pilot.press("enter")  # ...and runs it
        await until(pilot, lambda: "1 runs" in transcript(app))
        assert len(agent.runs) == 1  # Purr's own: the agent never saw it

        await pilot.press(*"/model opus", "enter")
        await until(pilot, lambda: "uses opus" in transcript(app))
        assert (await app.purr.store.get_pr(PRRef("pipecat-ai/pipecat", 1))).model == "opus"

        await pilot.press(*"/help", "enter")
        await until(pilot, lambda: "Purr's commands" in transcript(app))
        await pilot.press(*"/shell", "enter")
        await until(pilot, lambda: ran)

        # Anything else goes to the agent as typed.
        await pilot.press(*"/compact", "enter")
        await until(pilot, lambda: len(agent.runs) == 2)
        assert agent.runs[1]["prompt"] == "/compact"
        assert agent.runs[1]["model"] == "opus"

        # /review quick starts over, quick.
        await until(pilot, lambda: "[a] request changes" in decision(app))
        await pilot.press(*"/review quick", "enter")
        await until(pilot, lambda: len(agent.runs) == 3)
        assert agent.runs[2]["plan"].depth == "quick" and agent.runs[2]["resume"] is False


async def test_quitting_asks_first(tmp_path):
    app, _ = make_app(tmp_path)
    quits = []

    async def quit_() -> None:
        quits.append(True)

    app.action_quit = quit_
    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))
        for key in ("q", "ctrl+q", "ctrl+c"):  # ctrl+q asks too; ctrl+c never quits
            await pilot.press(key)
            if key != "ctrl+c":
                await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
                await pilot.press("n")
            await until(pilot, lambda: home(app))
        assert quits == []
        await pilot.press("q")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await until(pilot, lambda: quits == [True])


async def test_home_says_what_watching_means(tmp_path):
    from textual.widgets import Static

    app, github = make_app(tmp_path)
    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))
        hint = app.main.repos.query_one("#empty", Static)
        # Nothing at all: the message alone, in the middle.
        await pilot.pause(0.2)
        assert hint.display and hint.has_class("alone")
        assert "No repos yet" in str(hint.render())

        # A PR assigned to you, in a repo you don't watch: listed under NOT WATCHED.
        github.assigned = [remote(7, repo="daily-co/daily-x", assignees=("me",))]
        github.open["pipecat-ai/pipecat"] = [remote(1)]
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await app.purr.runner.get_worker("github").poll()
        await until(pilot, lambda: app.repo_names == ["pipecat-ai/pipecat", "daily-co/daily-x"])
        await until(pilot, lambda: not hint.display)
        repo_list = app.main.repos.query_one(OptionList)
        prompts = [repo_list.get_option_at_index(i).prompt for i in range(repo_list.option_count)]
        rows = [str(getattr(prompt, "title", prompt)) for prompt in prompts]  # a heading's
        headings = [row for row in rows if "WATCHED (" in row]
        assert headings[0].startswith("● WATCHED (1)")
        assert headings[1].startswith("○ NOT WATCHED (1)")
        assert "only the PRs that concern you" in headings[1]
        app.main.repos.select_repo("daily-co/daily-x")

        # + on it: ready to watch.
        await pilot.press("plus")
        await until(pilot, lambda: isinstance(app.screen, AddRepoScreen))
        assert app.screen.query_one(Input).value == "daily-co/daily-x"


async def test_the_pr_pane_never_keeps_another_prs_transcript(tmp_path):
    from purr.models import PRDetails

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus"), remote(2, title="Docs")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)
        session = app.main.repo.session
        # The list shows the PR it's on first: showing others by hand comes after.
        await until(pilot, lambda: session.pr is not None and session._drawn is not None)
        one, two = (await app.purr.store.list_prs(repo="pipecat-ai/pipecat"))[::-1]
        app.details.put(one, PRDetails(body="All about the message bus"))
        app.details.put(two, PRDetails(body="All about the docs"))
        await session.show(one)
        assert "All about the message bus" in transcript(app)

        # A show cut short after switching PRs, before drawing: the next one draws.
        session.pr = two
        await session.show(two)
        assert "All about the docs" in transcript(app)
        assert "message bus" not in transcript(app)

        # enter on a PR in the list: straight to its prompt.
        app.main.repo.focus_main()
        await pilot.press("enter")
        assert focused(app) == "prompt"


async def test_each_step_in_the_transcript_stands_apart(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        session = app.main.repo.session
        await until(pilot, lambda: session.pr is not None and session._drawn is not None)
        ref = str(session.pr.ref)
        for entry in [
            {"kind": "user", "text": "is the race real?"},
            {"kind": "thinking", "text": "Look at shutdown first."},
            {"kind": "tool_use", "name": "Read", "input": {"file_path": "src/bus.py"}},
            {"kind": "tool_result", "tool_use_id": "t", "is_error": False, "text": "class Bus:"},
            {"kind": "text", "text": "Yes: stop() doesn't wait."},
        ]:
            session.append(ref, entry)
        await pilot.pause(0.1)
        lines = [line.rstrip() for line in transcript(app).splitlines()]
        start = next(i for i, line in enumerate(lines) if line.startswith("> is the race real?"))
        steps = lines[start:]
        assert steps[1] == ""  # a blank line between steps...
        assert "Look at shutdown first." in steps[2] and steps[3] == ""
        assert "Read(src/bus.py)" in steps[4]
        assert "⎿ class Bus:" in steps[5]  # ...but a tool's result stays with its call
        assert steps[6] == "" and "Yes: stop() doesn't wait." in steps[7]


async def test_a_proposal_made_again_unchanged_shows_once_in_full(tmp_path):
    """You asked something instead of approving; the agent answered and proposed the
    same again: a line, not all of it again. Also when the transcript's drawn again."""
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        session = app.main.repo.session
        await until(pilot, lambda: session.pr is not None and session._drawn is not None)
        proposal = {
            "kind": "comment",
            "description": "Comment with 1 inline note",
            "comments": [{"path": "bus.py", "line": 42, "body": "Race here"}],
        }
        propose = {"kind": "tool_use", "name": "mcp__purr__propose_action"}
        for entry in [
            {**propose, "input": proposal},
            {"kind": "set_aside", "text": "Comment with 1 inline note"},
            {"kind": "user", "text": "is the race real?"},
            {"kind": "text", "text": "Yes: stop() doesn't wait. I still propose the comment."},
            {**propose, "input": {**proposal, "description": "The same comment"}},
        ]:
            session.append(str(session.pr.ref), entry)
        await pilot.pause(0.1)
        for _ in range(2):
            shown = transcript(app)
            assert shown.count("bus.py:42  Race here") == 1
            assert "Yes: stop() doesn't wait." in shown
            assert "Proposed again, unchanged: The same comment" in shown
            session.redraw()
            await pilot.pause(0.1)


async def test_a_review_at_work_keeps_moving(tmp_path):
    """While the agent works, its PR's mark spins and the PR pane counts the time;
    both stop when it's waiting on you, and when it's done."""
    import re

    from purr.tui.working import FRAMES, VERBS, elapsed_text, render_working

    assert [elapsed_text(s) for s in (0, 50, 62, 3725)] == ["0s", "50s", "1m 2s", "1h 2m"]
    line = render_working(since=100.0, now=162.5, frame=3).plain
    assert line.startswith(FRAMES[3]) and line.endswith("… (1m 2s · esc to stop)")
    line = render_working(since=100.0, now=162.5, frame=3, background=2).plain
    assert line.endswith("… (1m 2s · 2 in the background · esc to stop)")
    assert any(verb in line for verb in VERBS)
    # Doing what you asked for: what it is, and no stopping it.
    line = render_working(since=100.0, now=102.5, frame=3, background=2, doing="Pushing").plain
    assert line == f"{FRAMES[3]} Pushing… (2s)"

    app, github = make_app(tmp_path)
    agent = app.purr.agent
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        working = app.main.repo.session.query_one("#working")

        def mark() -> str:  # the PR's row, as drawn: its first character ("" until drawn)
            rows = [t for t in option_texts(app) if "#1 " in t]
            return rows[0].strip()[0] if rows else ""

        agent.gate = asyncio.Event()
        await pilot.press("r")
        await until(pilot, lambda: working.display)
        assert app.main.repo.query_one("#left").display  # the list stays
        assert re.search(r"… \(\d+s · esc to stop\)$", str(working.render()))
        await until(pilot, lambda: mark() in FRAMES)
        first = mark()
        await until(pilot, lambda: mark() != first)  # it moves

        # Tasks out in the background say so.
        from purr.messages import SessionMessage
        from purr.tui.bridge import BusEvent

        ref = str(app.main.repo.session.pr.ref)
        for running in (2, 1):
            message = {"kind": "background", "running": running}
            app.post_message(BusEvent(SessionMessage(source="reviews", pr=ref, message=message)))
        background = "s · 1 in the background · esc to stop)"
        await until(pilot, lambda: str(working.render()).endswith(background))

        # Waiting on you: still.
        agent.ask = ("Bash", {"command": "uv run pytest"}, "not pre-approved")
        agent.gate.set()
        await until(pilot, lambda: "[a] allow" in decision(app))
        assert not working.display and mark() not in FRAMES

        # Done: still.
        await pilot.press("a", "a")
        await until(pilot, lambda: "review: found 1 issue" in header(app))
        await until(pilot, lambda: not working.display and mark() not in FRAMES)


async def test_esc_stops_the_agent_from_its_pane_and_r_asks_before_starting_over(tmp_path):
    app, github = make_app(tmp_path)
    agent = app.purr.agent
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        working = app.main.repo.session.query_one("#working")
        await pilot.press("r")
        await until(pilot, lambda: "review: found 1 issue" in header(app))
        prs = app.main.repo.query_one("#prs-pane")
        assert prs.display and focused(app) == "prs"  # r doesn't zoom in on it

        # r on a reviewed PR asks first: n leaves it be.
        agent.gate = asyncio.Event()
        await pilot.press("r")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("n")
        await pilot.pause(0.1)
        assert len(agent.runs) == 1 and "Stop" not in footer(app)

        # y starts over. esc doesn't stop it from the list (esc there goes home)...
        await pilot.press("r")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await until(pilot, lambda: working.display)
        assert prs.display and focused(app) == "prs"
        await until(pilot, lambda: "Home" in footer(app) and "Stop" not in footer(app))
        # ...in the PR's pane, it stops it, and the first review is back, with what it
        # proposed.
        await pilot.press("shift+tab")
        await until(pilot, lambda: "Stop" in footer(app))
        assert "esc to stop" in str(working.render())
        await pilot.press("escape")
        await until(pilot, lambda: not working.display and "Stop" not in footer(app))
        await until(pilot, lambda: "review: found 1 issue · 1 pending action" in header(app))
        assert in_repo(app) and len(agent.runs) == 2

        # In the prompt, esc leaves it, the agent still at work (it's not there you stop
        # it): then, in the pane, esc stops it.
        await pilot.press("enter", "w", "h", "y", "enter")
        await until(pilot, lambda: working.display and len(agent.runs) == 3)
        assert "Stop" not in footer(app)
        await pilot.press("escape")
        await until(pilot, lambda: focused(app) == "transcript")
        await pilot.pause(0.1)
        assert working.display and "■ Stopped" not in transcript(app)
        assert "Stop" in footer(app)
        await pilot.press("escape")
        await until(pilot, lambda: "■ Stopped" in transcript(app))
        assert not working.display and focused(app) == "transcript"


async def test_r_moves_the_pr_to_reviewing_at_once(tmp_path):
    """While the lead plans its review, a PR from the pool is reviewing already: never in
    "not reviewed" first, where being assigned it would put it. You're assigned once its
    review starts."""
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    lead, writer = app.purr._lead, app.purr._writer
    async with app.run_test(size=(140, 30)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)

        def listed(heading: str) -> bool:
            return any(heading in row for row in option_texts_of(app.main.repo))

        assert listed("NOT REVIEWED (1)")
        lead.gate = asyncio.Event()
        await pilot.press("r")
        await until(pilot, lambda: lead.notes)
        await until(pilot, lambda: listed("REVIEWING (1)"))
        assert not listed("NOT REVIEWED") and writer.assigned == []

        lead.gate.set()
        await until(pilot, lambda: writer.assigned == [PRRef("pipecat-ai/pipecat", 1)])
        await until(pilot, lambda: "review: found 1 issue" in header(app))
        assert not listed("NOT REVIEWED")


async def test_up_next_in_the_list_the_pr_and_at_home(tmp_path):
    from purr.models import FileChange, PRRef

    app, github = make_app(tmp_path, up_next=2)
    github.open["pipecat-ai/pipecat"] = [
        remote(1, title="Big one"),
        remote(2, title="Tiny fix"),
        remote(3, title="Docs typo"),
    ]
    app.purr._repos.stats = {
        PRRef("pipecat-ai/pipecat", 1): [FileChange("src/big.py", 900, 0)],
        PRRef("pipecat-ai/pipecat", 2): [FileChange("src/x.py", 2, 1)],
        PRRef("pipecat-ai/pipecat", 3): [FileChange("docs/a.md", 1, 1)],
    }
    app.purr._picker.choose = [2]  # the lead picks one: the other place is filled

    def listed() -> str:
        return "\n".join(option_texts(app))

    def in_order(*parts: str) -> bool:
        text = listed()
        return all(part in text for part in parts) and sorted(parts, key=text.index) == [*parts]

    async with app.run_test(size=(160, 30)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        # Its count of PRs up next: repo, needs you, to merge, reviewing, up next.
        await until(pilot, lambda: option_texts_of(app.main.repos)[-1].split()[4] == "2")

        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        await until(
            pilot,
            lambda: in_order(
                "UP NEXT (2)", "Tiny fix  Why #2", "Docs typo  Small (2 lines)", "Big one"
            ),
        )
        app.main.repo.select("pipecat-ai/pipecat#2", repo="pipecat-ai/pipecat")
        await until(pilot, lambda: "➜ Up next: Why #2" in header(app))

        # s: not for you (only up next says so). The cursor goes on to the next PR, and
        # up next is full again.
        await until(pilot, lambda: "Skip" in footer(app))
        await pilot.press("s")
        await until(pilot, lambda: in_order("UP NEXT (2)", "Docs typo", "Big one  900 lines"))
        assert app.main.repo.selected_pr().number == 3
        skipped = await app.purr.store.skipped("pipecat-ai/pipecat")
        assert [pr.number for pr in skipped] == [2]


async def test_a_poll_that_changes_little_redraws_only_what_changed(tmp_path):
    from purr.models import PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(i, title=f"Change {i}") for i in (1, 2, 3)]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        repo = app.main.repo
        options = repo.query_one("#prs", OptionList)
        await pilot.press("down")
        cursor, before = options.highlighted, list(options.options)

        def kept() -> list[bool]:  # each row: the same one as before, not built again
            return [new is old for new, old in zip(options.options, before, strict=True)]

        # Nothing changed: the same rows, the cursor where it was.
        await repo.reload()
        assert all(kept()) and options.highlighted == cursor
        # Something happened on #2 (bold, like unread mail, and a ● first): only its row
        # is drawn again.
        prompt = lambda i: options.get_option(str(PRRef("pipecat-ai/pipecat", i))).prompt  # noqa: E731
        was = prompt(2)
        app.alerts[str(PRRef("pipecat-ai/pipecat", 2))] = "alice replied"
        await repo.reload()
        assert all(kept()) and prompt(2) is not was
        title = prompt(2).cells[2]
        assert title.plain.startswith("● Change 2") and str(title.spans[-1].style) == "bold yellow"
        # A new PR: the list is built again.
        await app.purr.store.upsert_pr(remote(4, title="Change 4").to_pr("me"))
        await repo.reload()
        assert len(pr_ids(app)) == 4
        assert not any(new is old for new, old in zip(options.options, before, strict=False))


async def test_the_prs_pane_catches_up_with_a_cursor_moving_fast(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(i, title=f"Change {i}") for i in range(1, 9)]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 8)
        repo = app.main.repo
        shown: list[int] = []
        show = repo.session.show

        async def counted(pr):
            shown.append(pr.number)
            await show(pr)

        repo.session.show = counted
        here = lambda: repo.session.pr and repo.session.pr.ref == repo.selected_pr().ref  # noqa: E731
        # One key, after a pause: the pane shows the PR at once.
        await pilot.pause(0.2)
        shown.clear()  # the first PR, shown as the list came
        await pilot.press("down")
        assert shown == [repo.selected_pr().number]
        # Keys in a row (a key held down): it shows fewer PRs than the cursor passes, and
        # ends where it stops.
        for _ in range(5):
            repo.query_one("#prs", OptionList).action_cursor_down()
            await asyncio.sleep(0.01)
        await until(pilot, here)
        assert len(shown) < 6 and shown[-1] == repo.selected_pr().number


async def test_a_pane_update_that_wakes_after_quitting_does_nothing(tmp_path):
    import time

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1), remote(2)]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)
        repo = app.main.repo
        pr = repo.selected_pr()
    # Purr has quit, its panes gone. A pane update waiting its turn (the cursor moved
    # fast) wakes now: it leaves them be.
    repo._pane_shown_at = time.monotonic()
    await repo._show_in_pane(pr)


async def test_the_latest_done_prs_come_before_the_pool(tmp_path):
    from purr.models import PRRef, PRState

    names = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india"]
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [
        remote(i, title=f"Change {name}") for i, name in enumerate(names, start=1)
    ]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 9)
        for number in range(1, 8):  # #7 finished last
            await app.purr.store.set_pr_state(PRRef("pipecat-ai/pipecat", number), PRState.DONE)
            await asyncio.sleep(0.005)
        repo = app.main.repo
        await repo.reload()

        def numbers() -> list[int]:
            return [int(i.rsplit("#", 1)[1]) for i in pr_ids(app)]

        await until(pilot, lambda: numbers() == [7, 6, 5, 4, 3, 9, 8])
        text = "\n".join(option_texts(app))
        assert text.index("DONE (7)") < text.index("NOT REVIEWED (2)")
        assert "the latest 5; / finds the others" in text

        # Searching finds the others, and the one you picked stays when you clear it...
        await pilot.press("slash", *"alpha", "enter")
        await until(pilot, lambda: numbers() == [1])
        await pilot.press("slash", "ctrl+u", "enter")
        await until(pilot, lambda: numbers() == [7, 6, 5, 4, 3, 1, 9, 8])
        # ...as does one you go to (an alert, ctrl+p).
        await app.goto_pr(PRRef("pipecat-ai/pipecat", 2))
        await until(pilot, lambda: numbers() == [7, 6, 5, 4, 3, 2, 9, 8])


async def test_waiting_on_its_author_then_done_once_merged(tmp_path):
    from purr.models import Finding, GHState, PRRef, PRState, Severity, Verdict

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [
        remote(1, title="Change alpha"),
        remote(2, title="Change bravo"),
        remote(3, title="Change charlie"),
    ]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        store, repo = app.purr.store, app.main.repo
        one, two, three = (PRRef("pipecat-ai/pipecat", n) for n in (1, 2, 3))
        # You requested changes on #1 as it is: it's the author's turn, not done.
        await store.set_pr_state(one, PRState.DONE)
        await store.set_verdict(one, Verdict(ActionKind.REQUEST_CHANGES, "abc"))
        # #2 you approved, then it merged (its review had found an issue); #3 merged with
        # a proposal still waiting on you.
        review = await store.start_review(two)
        issue = Finding(severity=Severity.ISSUE, text="Race on shutdown")
        await store.finish_review(review.id, summary="One issue", findings=[issue])
        await store.set_pr_state(two, PRState.DONE)
        await store.set_verdict(two, Verdict(ActionKind.APPROVE, "abc"))
        await store.set_pr_state(three, PRState.NEEDS_YOU)
        await store.add_pending_action(three, kind=ActionKind.APPROVE, description="LGTM")
        await store.apply_sync(gh_states={two: GHState.MERGED, three: GHState.MERGED})
        await repo.reload()

        text = lambda: "\n".join(option_texts(app))  # noqa: E731
        await until(pilot, lambda: "WAITING (1)" in text() and "DONE (2)" in text())
        assert text().index("Change alpha") < text().index("DONE (2)")
        assert "NEEDS YOU" not in text()  # merged: what waited on you is moot
        assert any("↩" in row and "Change alpha" in row for row in option_texts(app))
        assert mark_of(app, 2) == "✓"  # done: what its review found is behind it

        # On a merged PR, there's nothing to decide, and nothing to review.
        app.main.repo.select(str(three), repo="pipecat-ai/pipecat")
        await repo.reload()
        await until(pilot, lambda: repo.session.pr is not None and repo.session.pr.ref == three)
        await repo.session.refresh_status()
        assert decision(app) == "" and repo.a_does() == ""
        await pilot.press("r")
        await pilot.pause(0.2)
        assert app.purr.agent.runs == []
        assert (await store.get_pr(three)).state == PRState.NEEDS_YOU


async def test_the_reply_grows_in_place_as_its_written(tmp_path):
    """What the agent's still writing shows at the end of the conversation, longer each
    time, then the whole of it in its place: once, as Claude Code shows it."""
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        session = app.main.repo.session
        await until(pilot, lambda: session.pr is not None and session._drawn is not None)
        log = session.query_one("#transcript")
        ref = str(session.pr.ref)

        def said(text: str) -> int:
            return sum(text in line.text for line in log.lines)

        before = len(log.lines)
        for text in ["Yes: stop()", "Yes: stop() doesn't wait", "Yes: stop() doesn't wait."]:
            session.append(ref, {"kind": "partial", "of": "text", "text": text})
            await pilot.pause()
        assert said("Yes: stop() doesn't wait.") == 1 and said("Yes: stop()") == 1
        session.redraw()  # the pane drawn again (wider, say): it's still there
        assert said("Yes: stop() doesn't wait.") == 1
        session.append(ref, {"kind": "text", "text": "Yes: stop() doesn't wait for it."})
        await pilot.pause()
        assert said("Yes: stop()") == 1 and said("doesn't wait for it.") == 1
        assert len(log.lines) == before + 2  # a blank line, then the reply
        assert session.state().partial is None
        assert [e["kind"] for e in session.state().entries] == ["text"]


async def test_selecting_text_in_the_pr_pane_copies_it(tmp_path, monkeypatch):
    """Drag over the PR's description or conversation: it's selected, and copied, as
    terminals do. ctrl+c copies too, and never quits."""
    import purr.tui.app

    monkeypatch.setattr(purr.tui.app, "copy_command", lambda: None)  # never your clipboard
    monkeypatch.delenv("VTE_VERSION", raising=False)
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        session = app.main.repo.session
        await until(pilot, lambda: session.pr is not None and session._drawn is not None)
        session.append(str(session.pr.ref), {"kind": "text", "text": "Yes: stop() doesn't wait."})
        await pilot.pause(0.1)
        log = session.query_one("#transcript")
        [index] = [i for i, line in enumerate(log.lines) if "stop() doesn't" in line.text]
        x, y = log.lines[index].text.index("stop()"), index - log.scroll_offset.y
        await pilot.mouse_down(log, offset=(x, y))
        await pilot.hover(log, offset=(x + 5, y))  # over the ")": it's included
        await pilot.mouse_up(log, offset=(x + 5, y))
        await pilot.pause()
        assert app.screen.get_selected_text() == "stop()"
        assert app.clipboard == "stop()"

        app.copy_to_clipboard("")  # what ctrl+c copies, now
        await pilot.press("ctrl+c")
        assert app.is_running and app.clipboard == "stop()"

        app.screen.clear_selection()
        await pilot.press("ctrl+c")  # nothing to copy: still nothing quits
        await pilot.pause()
        assert app.is_running


async def test_the_colors_are_solarized(tmp_path):
    app, _ = make_app(tmp_path)
    async with app.run_test(size=(140, 45)):
        assert app.theme == "solarized-dark"
        # Purr's named colors ("green" in a transcript line) are Solarized's too.
        assert app.ansi_theme.ansi_colors[2] == (0x85, 0x99, 0x00)


async def test_the_highlighted_prs_number_shows(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1), remote(2)]
    async with app.run_test(size=(140, 30)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)
        prs = app.main.repo.query_one("#prs")
        await until(pilot, lambda: prs.has_focus)
        await until(pilot, lambda: prs.highlighted in prs._index_to_line)  # once it's drawn
        line = prs._index_to_line[prs.highlighted] - prs.scroll_offset.y
        number = next(s for s in prs.render_line(line) if s.text.startswith("#"))
        # The number's in the theme's primary, the cursor's color: on it, its text color.
        assert number.style.bgcolor.triplet == (0x26, 0x8B, 0xD2)
        assert number.style.color.triplet != number.style.bgcolor.triplet
        assert number.style.bold


async def test_the_agents_reasoning_is_a_line_per_thought(tmp_path):
    """In full it's ten times what the agent says: a line each, unless you press t."""
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        session = app.main.repo.session
        await until(pilot, lambda: session.pr is not None and session._drawn is not None)
        thought = "Checking the lock file. The bump looks deliberate: the changelog says so."
        session.append(str(session.pr.ref), {"kind": "thinking", "text": thought})
        await pilot.pause(0.1)
        assert "Checking the lock file…" in transcript(app)
        assert "looks deliberate" not in transcript(app)
        await pilot.press("t")
        await until(pilot, lambda: "looks deliberate" in transcript(app))
        await pilot.press("t")
        await until(pilot, lambda: "looks deliberate" not in transcript(app))


async def test_writing_instead_of_approving_says_so_in_the_thread(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))
        assert "or write to change it" in decision(app)
        await until(pilot, lambda: not app.purr.runner.get_worker("reviews").running)
        await pilot.press("enter", *"is the race real?", "enter")
        await until(pilot, lambda: "> is the race real?" in transcript(app))
        lines = transcript(app).splitlines()
        [aside] = [i for i, line in enumerate(lines) if "■ Proposal set aside:" in line]
        assert "Post 1 comment and request changes" in lines[aside]
        assert lines[aside + 2].startswith("> is the race real?")  # then what you wrote


async def test_the_decision_box_shows_only_when_its_needed(tmp_path):
    from purr.models import MergeCheck, PRRef

    app, github = make_app(tmp_path)
    agent = app.purr.agent
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))
        await until(pilot, lambda: not app.purr.runner.get_worker("reviews").running)

        # Writing hides it (a and x type there); an empty prompt, or leaving it, brings it
        # back, since a and x work again; so does typing a command, which answers it.
        await pilot.press("enter")
        assert focused(app) == "prompt" and "[a] request changes" in decision(app)
        await pilot.press("w")
        assert decision(app) == ""
        await pilot.press("backspace")
        assert "[a] request changes" in decision(app)
        await pilot.press("w", "escape")
        assert focused(app) == "transcript" and "[a] request changes" in decision(app)
        await pilot.press("enter")
        assert decision(app) == ""
        await pilot.press("backspace", "slash")
        assert "[a] request changes" in decision(app)
        await pilot.press("backspace", "escape", "x", "x")  # dismissed: your verdict's next
        await until(pilot, lambda: "No verdict yet" in decision(app))

        # While the agent works on what you wrote, it waits, and so does a: what the agent
        # says may change it. Once it's done, what waits on you is back. Where the PR
        # stood for merging (m) goes for good: you moved on from it.
        github.merge_checks[PRRef("pipecat-ai/pipecat", 1)] = MergeCheck(
            head_sha="abc", base="main", method="merge", mergeable="CONFLICTING"
        )
        await pilot.press("m")
        await until(pilot, lambda: "Can't merge #1 yet:" in decision(app))
        agent.gate = asyncio.Event()
        await pilot.press("enter", *"is the race real?", "enter")
        await until(pilot, lambda: len(agent.runs) == 2)
        assert decision(app) == "" and app.main.repo.a_does() == ""
        assert app.main.repo.session.state().merge is None
        agent.gate.set()
        await until(pilot, lambda: "[a] request changes" in decision(app))

        # The agent's question stays as you type: what you write is the answer to it.
        agent.ask = ("Bash", {"command": "uv run pytest"}, "not pre-approved")
        agent.gate = None
        await pilot.press(*"run the tests", "enter")
        await until(pilot, lambda: "[a] allow" in decision(app))
        await pilot.press(*"use uv run pytest -x")
        assert "[a] allow" in decision(app)
        await pilot.press("enter")
        await until(pilot, lambda: agent.insteads == ["use uv run pytest -x"])


async def test_a_rebases_a_pr_with_conflicts(tmp_path):
    """m finds conflicts with its base: a asks the agent to rebase it, in the PR's
    conversation, as if you'd written it there, and the merge box goes."""
    from purr.models import MergeCheck, PRRef
    from purr.review.agent import rebase_request

    app, github = make_app(tmp_path)
    agent = app.purr.agent
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))
        await until(pilot, lambda: not app.purr.runner.get_worker("reviews").running)
        github.merge_checks[PRRef("pipecat-ai/pipecat", 1)] = MergeCheck(
            head_sha="abc", base="main", method="merge", mergeable="CONFLICTING", pushable=True
        )
        await pilot.press("m")
        await until(pilot, lambda: "Can't merge #1 yet:" in decision(app))
        assert "[a] rebase it" in decision(app) and app.main.repo.a_does() == "Rebase"
        await pilot.press("a", "a")
        await until(pilot, lambda: len(agent.runs) == 2)
        assert agent.runs[1]["prompt"].endswith(rebase_request("main"))
        await until(pilot, lambda: "> Rebase the PR on main: it has conflicts" in transcript(app))
        assert app.main.repo.session.state().merge is None
        await until(pilot, lambda: "[a] request changes" in decision(app))  # proposed again


async def test_approving_and_merging_without_a_review(tmp_path):
    """A simple PR: a approves it, no review needed, and m merges. Or m first: the merge
    box says you haven't approved it, and a does."""
    from purr.models import MergeCheck, PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [
        remote(7, title="Fix a typo", head_sha="abc"),
        remote(8, title="Bump a pin", head_sha="def"),
    ]
    typo, pin = PRRef("pipecat-ai/pipecat", 7), PRRef("pipecat-ai/pipecat", 8)
    for ref, head in ((typo, "abc"), (pin, "def")):
        github.merge_checks[ref] = MergeCheck(
            head_sha=head, base="main", method="squash", mergeable="MERGEABLE", merge_state="CLEAN"
        )
    writer = app.purr._writer
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)
        repo = app.main.repo
        repo.select(str(typo), repo=typo.repo)
        await until(pilot, lambda: repo.session.pr is not None and repo.session.pr.ref == typo)
        await until(pilot, lambda: "Not reviewed, and no verdict yet." in decision(app))
        assert "[a] approve PR" in decision(app)
        # a goes by the PR under the list's cursor, the box by the pane's: each catches up
        # on its own, so wait for both (checked at once, it failed once in CI).
        await until(pilot, lambda: getattr(repo.selected_pr(), "ref", None) == typo)
        await until(pilot, lambda: repo.a_does() == "Approve PR")
        await pilot.press("a", "a")
        await until(pilot, lambda: "You approved it." in decision(app))
        assert writer.reviews[-1]["event"] == "APPROVE" and writer.reviews[-1]["commit_id"] == "abc"
        rows = lambda: option_texts_of(repo)  # noqa: E731
        await until(pilot, lambda: any("TO MERGE (1)" in row for row in rows()))
        await pilot.press("m")
        await until(pilot, lambda: "Squash and merge #7 into main?" in decision(app))
        await pilot.press("m")
        await until(pilot, lambda: writer.merges == [(typo, "squash", "abc", "")])

        repo.select(str(pin), repo=pin.repo)
        await until(pilot, lambda: repo.session.pr is not None and repo.session.pr.ref == pin)
        await pilot.press("m")
        await until(pilot, lambda: "Can't merge #8 yet:" in decision(app))
        assert "✗ You haven't approved it" in decision(app) and "[a] approve it" in decision(app)
        await pilot.press("a", "a")
        await until(pilot, lambda: "Squash and merge #8 into main?" in decision(app))
        await pilot.press("m")
        await until(pilot, lambda: (pin, "squash", "def", "") in writer.merges)
        assert app.purr.agent.runs == []  # no review, no tokens


async def test_asking_about_a_pr_never_reviewed_starts_its_review(tmp_path):
    """Asking about a PR nobody reviewed here starts its review, as r does, and you're
    assigned. The agent reads what you asked as it reviews."""
    from purr.models import PRRef
    from purr.tui.prompt import PromptArea

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    agent, writer = app.purr.agent, app.purr._writer
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: "Not reviewed, and no verdict yet." in decision(app))
        agent.gate = asyncio.Event()  # the review holds, to read it as it reviews
        prompt = app.main.repo.session.query_one(PromptArea)
        prompt.focus()
        await pilot.press(*"why a lock?", "enter")
        await until(pilot, lambda: "> why a lock?" in transcript(app))
        assert prompt.text == "" and [run["resume"] for run in agent.runs] == [False]
        await until(pilot, lambda: writer.assigned == [PRRef("pipecat-ai/pipecat", 1)])

        agent.gate.set()
        await until(pilot, lambda: "[a] request changes" in decision(app))
        assert agent.read == ["why a lock?"] and len(agent.runs) == 1
        assert "> why a lock?" in transcript(app)


async def test_a_pressed_once_is_taken_back_after_a_few_seconds(tmp_path, monkeypatch):
    monkeypatch.setattr("purr.tui.pr_keys.ARM_SECONDS", 0.2)
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    writer = app.purr._writer
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))
        await pilot.press("x")
        await until(pilot, lambda: "x again: dismiss · any other key cancels" in decision(app))
        await until(pilot, lambda: "x again" not in decision(app))  # taken back
        await pilot.press("x")  # a first press again, not the second
        await until(pilot, lambda: "x again" in decision(app))
        assert "[a] request changes" in decision(app) and writer.reviews == []


async def test_close_closes_a_pr_with_no_review(tmp_path):
    """Its diff says it isn't worth a review: /close closes it, saying why if you like,
    and the cursor moves on."""
    from purr.models import PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Not needed")]
    writer = app.purr._writer
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: "[a] approve PR   /close [why]" in decision(app))
        await decide(pilot, app, "/close main has it")
        await until(pilot, lambda: writer.closed == [PRRef("pipecat-ai/pipecat", 7)])
        assert [(r["event"], r["body"]) for r in writer.reviews] == [("COMMENT", "main has it")]
        await until(pilot, lambda: any("DONE (1)" in row for row in option_texts_of(app.main.repo)))
        assert app.purr.agent.runs == []  # no review, no tokens


async def test_requests_for_your_review_and_replies_to_you(tmp_path):
    from purr.models import PRRef, PRState, Reply

    app, github = make_app(tmp_path)
    asks = remote(1, title="Asks you", requested=("me",))
    github.open["pipecat-ai/pipecat"] = [
        asks,
        remote(2, title="In the pool"),
        remote(3, title="Answered you"),
    ]
    github.requested = [asks]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 3)
        store = app.purr.store
        answered = PRRef("pipecat-ai/pipecat", 3)
        review = await store.start_review(answered)  # changes asked, then answered
        await store.finish_review(review.id, summary="Fine", findings=[])
        await give_verdict(store, answered, ActionKind.REQUEST_CHANGES)
        await store.set_pr_state(answered, PRState.NEEDS_YOU)  # as a poll leaves it
        await store.set_replies(
            answered,
            [Reply("alice", "Fixed,\nsee the test.", "2026-11-21T10:00:00Z", "", "bus.py:42")],
        )
        await app.main.repo.reload()

        # Asked of you: apart from the pool, and saying so.
        text = "\n".join(option_texts(app))
        assert text.index("NEEDS YOU (1)") < text.index("REVIEW REQUESTED (1)")
        assert text.index("REVIEW REQUESTED (1)") < text.index("Asks you")
        assert text.index("Asks you") < text.index("NOT REVIEWED (1)")
        await app.goto_pr(PRRef("pipecat-ai/pipecat", 1))
        await until(pilot, lambda: "asks for your review" in header(app))

        # Answered: what they said, until x says it needs no reply.
        await app.goto_pr(answered)
        await until(pilot, lambda: "alice replied" in decision(app))
        assert "alice · bus.py:42: Fixed, see the test." in decision(app)
        await pilot.press("x", "x")

        async def settled() -> bool:
            pr = await store.get_pr(answered)
            return pr.state == PRState.DONE and not pr.replies

        await until_async(settled)
        await until(pilot, lambda: decision(app) == "")


async def until_async(check, timeout: float = 5) -> None:
    async def wait():
        while not await check():
            await asyncio.sleep(0.02)

    await asyncio.wait_for(wait(), timeout)


async def test_merging_with_m_after_approving(tmp_path):
    from purr.messages import ApproveAction
    from purr.models import ActionKind, Check, CheckState, MergeCheck, PRRef, PRState

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.merge_checks[ref] = MergeCheck(
        head_sha="abc",
        base="main",
        method="squash",
        mergeable="MERGEABLE",
        merge_state="CLEAN",
        checks=(
            Check("Unit Tests", CheckState.PASSED),
            Check("docs/readthedocs", CheckState.FAILED),
        ),
        assignees=("me", "alice"),
    )
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        store = app.purr.store
        await store.set_pr_state(ref, PRState.NEEDS_YOU)
        approval = await store.add_pending_action(ref, kind=ActionKind.APPROVE, description="LGTM")
        await app.bus.request(ApproveAction(action_id=approval.id))
        await app.main.repo.session.refresh_status()
        await until(pilot, lambda: "You approved it." in decision(app))
        # In the list, it's to merge: in Done, it'd be missed.
        rows = lambda: option_texts_of(app.main.repo)  # noqa: E731
        await until(pilot, lambda: any("TO MERGE (1)" in row for row in rows()))
        assert any("⇡" in row and "Fix the bus" in row for row in rows())
        assert not any("approved" in row for row in rows())  # the group says so
        assert not any("DONE" in row for row in rows())

        # m: where it stands. The docs build failed and alice hasn't approved: your call.
        # GitHub takes a moment: meanwhile, it says what it's doing.
        github.merge_gate = asyncio.Event()
        await pilot.press("m")
        await until(pilot, lambda: "Looking at its checks and reviews…" in working(app))
        assert not decision(app)
        github.merge_gate.set()
        await until(pilot, lambda: "Squash and merge #7 into main?" in decision(app))
        assert not working(app)
        shown = decision(app)
        assert "✓ 1 check passed" in shown
        assert "⚠ docs/readthedocs failed" in shown and "⚠ alice hasn't approved" in shown
        assert "[m] merge anyway" in shown

        # m again: merging (it looks again first), then merged, at the commit you approved.
        github.merge_gate = asyncio.Event()
        await pilot.press("m")
        await until(pilot, lambda: "Merging…" in working(app))
        await pilot.press("m")  # it's under way: m again does nothing
        github.merge_gate.set()
        await until(pilot, lambda: app.purr._writer.merges == [(ref, "squash", "abc", "")])
        await until(pilot, lambda: not working(app))
        assert len(app.purr._writer.merges) == 1


async def test_once_merged_the_cursor_goes_to_whats_next(tmp_path):
    """Merged, a PR's done with: the cursor goes on to the next to merge, else to the next
    that needs you, and says so; requesting changes too. Unless you moved on meanwhile."""
    from purr.models import ActionKind, MergeCheck, PRRef, PRState, Verdict

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(i, head_sha="abc") for i in (6, 7, 8, 9)]
    pr = {i: PRRef("pipecat-ai/pipecat", i) for i in (6, 7, 8, 9)}
    for i in (7, 8):
        github.merge_checks[pr[i]] = MergeCheck(
            head_sha="abc", base="main", method="merge", mergeable="MERGEABLE",
            merge_state="CLEAN",
        )  # fmt: skip
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 4)
        store, repo = app.purr.store, app.main.repo
        for i in (7, 8):  # you approved them: to merge
            await store.set_pr_state(pr[i], PRState.DONE)
            await store.set_verdict(pr[i], Verdict(ActionKind.APPROVE, "abc"))
        for i in (6, 9):  # the agent proposes requesting changes: they need you
            await store.set_pr_state(pr[i], PRState.NEEDS_YOU)
            await store.add_pending_action(
                pr[i], kind=ActionKind.REQUEST_CHANGES, description="Fix the race"
            )
        await repo.reload()

        def on(number: int) -> bool:
            here = repo.selected_pr()
            return here is not None and here.number == number

        def said(text: str) -> bool:
            return any(text in n.message for n in app._notifications)

        async def merge(number: int) -> None:
            await go_to(app, pilot, number)
            await pilot.press("m")
            await until(pilot, lambda: f"Merge #{number}" in decision(app))
            await pilot.press("m")
            await until(pilot, lambda: said(f"Merged #{number} into"))

        # Merged: the next to merge.
        await merge(8)  # listed newest first: #8 is the first to merge
        await until(pilot, lambda: on(7))
        assert said("· next: #7, to merge")
        # Moved on meanwhile (merging takes seconds): the cursor stays where you put it.
        await go_to(app, pilot, 7)
        await pilot.press("m")
        await until(pilot, lambda: "Merge #7" in decision(app))
        github.merge_gate = asyncio.Event()
        await pilot.press("m")
        await until(pilot, lambda: "Merging…" in working(app))
        await go_to(app, pilot, 9)
        github.merge_gate.set()
        await until(pilot, lambda: said("Merged #7 into"))
        await pilot.pause(0.1)
        assert on(9) and not said("next: #9")
        # Requesting changes (a, as proposed): its part's done, on to the next.
        await until(pilot, lambda: "[a] request changes" in decision(app))
        await pilot.press("a", "a")
        await until(pilot, lambda: on(6))
        assert said("next: #6, needs you")


async def test_a_merge_it_cant_do_says_so_and_x_closes_it(tmp_path):
    from purr.messages import ActionPending, ApproveAction
    from purr.models import ActionKind, MergeCheck, PRRef, PRState

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    # GitHub has a commit Purr hasn't seen yet.
    github.merge_checks[ref] = MergeCheck(
        head_sha="def", base="main", method="merge", mergeable="MERGEABLE", merge_state="CLEAN"
    )
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        store = app.purr.store
        await store.set_pr_state(ref, PRState.NEEDS_YOU)
        approval = await store.add_pending_action(ref, kind=ActionKind.APPROVE, description="LGTM")
        await app.bus.request(ApproveAction(action_id=approval.id))
        await app.main.repo.session.refresh_status()
        await until(pilot, lambda: "You approved it." in decision(app))

        polls = len(github.calls)
        await pilot.press("m")
        await until(pilot, lambda: "Can't merge #7 yet:" in decision(app))
        assert "new commits since you approved it" in decision(app)
        assert "[m] check again   [x] close" in decision(app)
        await until(pilot, lambda: len(github.calls) > polls)  # Purr looks for them now

        # m again, and nothing changed: it says so.
        await pilot.press("m")

        def still() -> bool:
            return any("Still can't merge" in n.message for n in app._notifications)

        await until(pilot, still)
        # x: the box goes.
        await pilot.press("x", "x")
        await until(pilot, lambda: "Can't merge" not in decision(app))
        assert "You approved it." in decision(app)

        # It goes too once it's moot: the agent proposes something (a push of the fix), or
        # the PR has new commits. m asks again.
        session = app.main.repo.session
        await pilot.press("m")
        await until(pilot, lambda: "Can't merge #7 yet:" in decision(app))
        push = await store.add_pending_action(ref, kind=ActionKind.PUSH, description="Push it")
        event = ActionPending(source="test", pr=str(ref), action_id=push.id, description="")
        await app.bus.send_bus_message(event)
        await until(pilot, lambda: "Push it?" in decision(app))
        assert session.state().merge is None
        await pilot.press("x", "x")
        await until(pilot, lambda: "Push it?" not in decision(app))
        await pilot.press("m")
        await until(pilot, lambda: "Can't merge #7 yet:" in decision(app))
        await store.pushed(ref, "def")
        await session.refresh_status()
        assert "Can't merge" not in decision(app) and session.state().merge is None


async def test_esc_zooms_out_first_and_closes_the_diff(tmp_path):
    from purr.models import PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.diffs[ref] = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        repo = app.main.repo

        # The PR's pane, zoomed from the list: esc comes back to the list, then goes home.
        await pilot.press("z")
        assert repo.zoomed
        await until(pilot, lambda: "Zoom out" in footer(app))  # drawn a moment later
        await pilot.press("escape")
        assert not repo.zoomed and focused(app) == "prs" and in_repo(app)
        # The diff opens beside the PR's pane: esc closes it, back to the list.
        await pilot.press("d")
        await until(pilot, lambda: repo.diff_shown)
        assert not repo.zoomed and repo.session.display
        await pilot.press("escape")
        assert not repo.diff_shown and not repo.zoomed and repo.session.display
        assert focused(app) == "prs"
        # From the PR's pane, back to it.
        await pilot.press("shift+tab")
        assert focused(app) == "transcript"
        await pilot.press("d")
        await until(pilot, lambda: repo.diff_shown and focused(app) == "diff")
        await pilot.press("escape")
        assert not repo.diff_shown and not repo.zoomed and focused(app) == "transcript"
        await pilot.press("tab")
        # z does nothing in the diff (it's as wide as it needs); from the PR's pane, it
        # zooms that, and back. d closes the diff, back to the list.
        await pilot.press("d")
        await until(pilot, lambda: repo.diff_shown)
        await pilot.press("z")
        assert not repo.zoomed and repo.session.display and repo.diff.display
        await pilot.press("shift+tab", "z")
        assert repo.zoomed and not repo.diff.display
        await pilot.press("z", "tab")
        assert not repo.zoomed and repo.diff.display and focused(app) == "diff"
        await pilot.press("d")
        assert not repo.diff_shown and repo.session.display and focused(app) == "prs"
        await pilot.press("escape")
        await until(pilot, lambda: home(app))


async def test_the_diff_takes_what_it_needs_beside_the_prs_pane(tmp_path):
    from purr.models import PRRef
    from purr.tui.filelist import FileList

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    ref = PRRef("pipecat-ai/pipecat", 7)
    lines = "".join(f"+line {i}\n" for i in range(40))
    github.diffs[ref] = "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -0,0 +1,40 @@\n{lines}"
        for p in ("src/a.py", "src/b.py", "tests/c.py")
    )
    async with app.run_test(size=(200, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        await pilot.press("d")
        diff = app.main.repo.diff
        view, files = diff.view, diff.query_one(FileList)
        await until(pilot, lambda: files.option_count == 5 and files.display)

        # A tree: each folder once, its files under it.
        def shown() -> list[str]:
            options = [files.get_option_at_index(i) for i in range(files.option_count)]
            return [getattr(o.prompt, "name", None) or o.prompt.plain for o in options]

        assert shown() == ["▾ src/", "a.py", "b.py", "▾ tests/", "c.py"]

        # The list and the code as wide as they need (short lines: CODE_LEAST), the PR's
        # pane beside them the rest.
        repo = app.main.repo
        # (Room for a scrollbar, before there's one: the code doesn't move when it comes.)
        assert view.wanted() == view.column() == 82
        outer = diff.outer_size.width
        assert outer == files.outer_size.width + 82 + 2 + 2  # its border, a scrollbar
        assert repo.session.display and repo.session.outer_size.width == repo.size.width - outer

        # A click on a file: opened, its line at the top, the cursor on it.
        await until(pilot, lambda: files.region.height > 0)  # laid out, to click on
        # A click on a folder shuts it, and again opens it; the diff stays as it was.
        await pilot.click("#diff-files", offset=(2, 0))
        assert shown() == ["▸ src/", "▾ tests/", "c.py"] and view.cursor == 0
        await pilot.click("#diff-files", offset=(2, 0))
        assert shown() == ["▾ src/", "a.py", "b.py", "▾ tests/", "c.py"]
        await pilot.click("#diff-files", offset=(4, 4))
        c = next(i for i, row in enumerate(view._rows) if "tests/c.py" in row.text.plain)
        assert view.cursor == c and 3 in view.opened and focused(app) == "diff"
        await until(pilot, lambda: view.scroll_y == c)
        assert files.highlighted == 4
        # The list follows the cursor, as n and p move it.
        await pilot.press("p")
        await until(pilot, lambda: files.highlighted == 2)
        b = view.cursor
        await pilot.click("#diff-files", offset=(2, 0))  # in a shut folder: the folder
        assert files.highlighted == 0 and view.cursor == b
        await pilot.click("#diff-files", offset=(2, 0))
        assert files.highlighted == 2

        # Narrower: the PR's pane keeps 60 columns. The list goes first, then the code
        # narrows.
        await pilot.resize_terminal(150, 45)
        await until(pilot, lambda: not files.display)
        assert view.column() == 82 and repo.session.outer_size.width >= 60
        await pilot.resize_terminal(130, 45)
        await until(pilot, lambda: view.column() < 82)
        assert repo.session.outer_size.width == 60


async def test_n_and_p_go_from_change_to_change(tmp_path):
    from purr.models import PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.diffs[ref] = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -10,2 +10,2 @@ def f():\n x\n-y\n+Y\n"
        "@@ -40,2 +40,2 @@ def g():\n u\n-v\n+V\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        await pilot.press("d")
        view = app.main.repo.diff.view
        await until(pilot, lambda: len(view._rows) > 5)  # its files open
        # The mouse stays a pointer over it: Textual makes it a spinner while loading.
        await pilot.hover(view)
        assert not app.main.repo.diff.loading and app.screen._pointer_shape == "default"

        def here() -> str:
            return view.current().text.plain.strip()

        # Files, and each hunk of an opened one (its header, on the ▴ row, not the ▾ one
        # above it); back the same way.
        stops = []
        for _ in range(5):
            await pilot.press("n")
            stops.append(here())
        expected = ["▾ a.py", "▲▼      9 lines", "▲       20 of 28 lines", "▾ b.py", "@@ -1 +1 @@"]
        assert len(stops) == len(expected)
        assert all(stop.startswith(start) for stop, start in zip(stops, expected, strict=True))
        assert {"Changes", "Open/close", "Conversation"} <= footer(app)
        await pilot.press("p", "p")
        assert here().startswith("▲       20 of 28 lines")
        # A shut file's hunks aren't stops.
        await pilot.press("p", "p", "space", "n")
        assert here().startswith("▾ b.py")


async def test_space_shows_the_lines_around_the_changes(tmp_path):
    from purr.models import PRRef
    from purr.tui.diffview import CommentScreen

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.diffs[ref] = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -201,2 +201,2 @@ def f():\n"
        " x\n-y\n+Y\n"
    )
    before = "".join(f"line_{n} = {n}\n" for n in range(1, 201))
    github.files = {("pipecat-ai/pipecat", "a.py"): before + "x\nY\nlast = 1\n"}
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        await pilot.press("d")
        view = app.main.repo.diff.view
        await until(pilot, lambda: any(row.gap for row in view._rows))

        def texts() -> list[str]:
            return [row.text.plain for row in view._rows]

        # space on the hunk's header: the 20 lines above it, read from the PR's version,
        # as on GitHub; the header goes up with what's left, staying on screen.
        while not (view.current() and view.current().gap):
            await pilot.press("down")
        assert "▲       20 of 200 lines (space)" in view.current().text.plain
        on_screen = view.cursor - round(view.scroll_offset.y)
        await pilot.press("space")
        await until(pilot, lambda: any("line_200 = 200" in text for text in texts()))
        assert "▲       20 of 180 lines (space)  @@" in view.current().text.plain
        assert view.cursor - round(view.scroll_offset.y) == on_screen
        assert "line_181 = 181" in view._rows[view.cursor + 1].text.plain
        assert "line_200 = 200" in view._rows[view.cursor + 20].text.plain

        # They're asked about, not commented on: GitHub takes comments on the diff's lines.
        await pilot.press("down", "c")
        await pilot.pause(0.1)
        assert not isinstance(app.screen, CommentScreen)
        await pilot.press("enter")
        prompt = app.main.repo.session.query_one("#prompt")
        await until(pilot, lambda: prompt.text == "About a.py:181: ")

        # 20 more each time; the last 20 in one row; then all, the header a line again,
        # the cursor on the first line that came in.
        await pilot.press("tab")
        await until(pilot, lambda: view.has_focus)
        await pilot.press("up", *["space"] * 8)
        assert "▲▼      20 lines (space)  @@" in view.current().text.plain
        await pilot.press("space")
        assert "line_1 = 1" in view.current().text.plain
        assert not any(row.gap and row.line for row in view._rows)

        # After the last hunk, the rest of the file (the file's read: 1 line).
        assert texts()[-1].endswith("▲▼      1 line (space)")
        await pilot.press("end", "space")
        assert "last = 1" in texts()[-1] and "last = 1" in view.current().text.plain


async def test_d_opens_the_diff_at_once_while_its_on_its_way(tmp_path):
    """d doesn't wait for the diff (a rebase fetches the base first, a big one takes a
    while): the pane opens at once, a line moving in it till the diff's in."""
    from purr.models import PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.diffs[ref] = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"
    arrived = asyncio.Event()
    fetch = github.pr_diff

    async def slow_diff(pr):
        await arrived.wait()
        return await fetch(pr)

    github.pr_diff = slow_diff
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        repo = app.main.repo
        line = repo.diff.query_one("#diff-working")

        def waiting() -> str:
            return str(line.render()) if line.display else ""

        def shown() -> list[str]:
            return [row.text.plain for row in repo.diff.view._rows]

        await pilot.press("d")
        await until(pilot, lambda: repo.diff_shown and "Getting the diff…" in waiting())
        assert focused(app) == "diff" and repo.diff.border_title == "Diff #7"
        await until(pilot, lambda: "Close" in footer(app) and "Comment" not in footer(app))
        # Closed before it's in: it stays closed when it comes.
        await pilot.press("d")
        await until(pilot, lambda: not repo.diff_shown)
        assert not waiting()
        arrived.set()
        await until(pilot, lambda: app.details.diff(app.main.repo.selected_pr()) is not None)
        await pilot.pause(0.1)
        assert not repo.diff_shown
        # Opened again, it's there: no line.
        await pilot.press("d")
        await until(pilot, lambda: any("+b" in text for text in shown()))
        assert not waiting()
        await until(pilot, lambda: "Comment" in footer(app))


async def test_e_opens_every_file_then_shows_them_whole_then_closes_them(tmp_path):
    from purr.models import PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.diffs[ref] = "".join(
        f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"
        f"@@ -3 +3 @@ def f():\n-old_{name}\n+new_{name}\n"
        for name in ("a.py", "b.py", "gone.py")
    )
    github.files = {
        ("pipecat-ai/pipecat", name): f"first_{name}\nsecond_{name}\nnew_{name}\nend_{name}\n"
        for name in ("a.py", "b.py")
    }  # gone.py can't be read
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        await pilot.press("d")
        view = app.main.repo.diff.view
        await until(pilot, lambda: any(row.gap for row in view._rows))

        def shown(text: str) -> bool:
            return any(text in row.text.plain for row in view._rows)

        # The diff starts with its files open, but the conversation: e opens it too.
        assert shown("new_a.py")
        await until(pilot, lambda: "Open all" in footer(app))
        await pilot.press("e")
        await until(pilot, lambda: "Whole files" in footer(app))
        assert not shown("first_a.py")
        # Whole: the lines around the changes, from the files as they are in the PR. One
        # that can't be read stays as it was.
        await pilot.press("e")
        await until(pilot, lambda: shown("first_a.py") and shown("end_b.py"))
        assert shown("second_b.py") and not shown("first_gone.py")
        await until(pilot, lambda: "Close all" in footer(app))
        # Closed: every file a line, and opened again, the diff, not the whole files.
        await pilot.press("e")
        await until(pilot, lambda: "Open all" in footer(app))
        assert not shown("new_a.py")
        await pilot.press("e")
        await until(pilot, lambda: shown("new_a.py") and "Whole files" in footer(app))
        assert not shown("first_a.py")


async def test_the_diff_its_files_and_your_comments_on_lines(tmp_path):
    from purr.models import PRDetails, PRRef
    from purr.tui.dialogs import ConfirmScreen
    from purr.tui.diffview import CommentScreen, DiffView

    app, github = make_app(tmp_path)
    agent = app.purr.agent
    github.open["pipecat-ai/pipecat"] = [
        remote(7, title="Fix the bus", head_sha="abc", assignees=("me",))
    ]
    github.assigned = list(github.open["pipecat-ai/pipecat"])  # reviewed: you can ask
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.details[ref] = PRDetails(body="Fixes the bus.", additions=2, deletions=2)
    context = "".join(f" line {i}\n" for i in range(2, 80))
    github.diffs[ref] = (
        "diff --git a/src/bus.py b/src/bus.py\n--- a/src/bus.py\n+++ b/src/bus.py\n"
        f"@@ -1,79 +1,79 @@\n-    pass\n+    self.lock = asyncio.Lock()\n{context}"
        "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n"
        "@@ -1 +1 @@\n-old\n+new\n"
    )
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])

        await until(pilot, lambda: "Fixes the bus." in transcript(app))
        assert "self.lock" not in transcript(app)  # the PR's pane doesn't show the diff
        await until(pilot, lambda: "[a] request changes" in decision(app))  # reviewed
        await app.bus.request(DismissAction(action_id=(await pending(app, ref))[0].id))

        # d: the diff, in the list's place, to read line by line, the PR's pane beside
        # it. Its files start open.
        github.threads = [
            {"id": "T1", "path": "README.md", "line": 1, "side": "RIGHT", "resolved": False,
             "comments": [{"author": "carol", "body": "Say why"}]},
            {"id": "T2", "path": "README.md", "line": 1, "side": "LEFT", "resolved": False,
             "comments": [{"author": "me", "by_user": True, "id": "C9", "body": "Old, gone"}]},
        ]  # fmt: skip
        repo = app.main.repo
        await pilot.press("d")
        await until(pilot, lambda: repo.diff_shown and focused(app) == "diff")
        assert not repo.query_one("#left").display and repo.session.display
        view = repo.query_one(DiffView)
        # The PR's review threads on GitHub come in a box under their line (their file
        # opens); space shuts one to a line, and opens it again.
        await until(pilot, lambda: rows(view, "│ Say why"))
        # Last, the rest of the file; above it, a box: one step, highlighted whole.
        await pilot.press("end")
        assert view.current().gap and not view.current().line
        await pilot.press("up")
        assert view.current().said.thread == "T1" and view.current().text.plain.endswith("╮")
        await pilot.press("space")
        await until(pilot, lambda: rows(view, "▸ carol ─ Say why"))
        await pilot.press("space")
        await until(pilot, lambda: rows(view, "│ Say why"))
        # enter on it: your reply, posted to the thread on GitHub when you save it.
        await pilot.press("enter")
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        await pilot.press(*"Will do", "enter")
        await until(pilot, lambda: app.purr._writer.replies)
        assert app.purr._writer.replies[0][0] == "T1"
        assert app.purr._writer.replies[0][1].startswith("Will do")
        # enter on a comment of yours on GitHub: the editor, with its words, to change them.
        await pilot.press("up", "up", "enter")  # +new, -old's box (yours)
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        assert app.screen.query_one("#comment-body").text == "Old, gone"
        await pilot.press("ctrl+u", *"Gone, right?", "enter")
        await until(pilot, lambda: getattr(app.purr._writer, "edits", None))
        assert app.purr._writer.edits[0][0] == "C9"
        assert app.purr._writer.edits[0][1].startswith("Gone, right?")
        await pilot.press("end")
        await pilot.press("home", "down", "space", "down", "space", "home")  # both files shut
        # (first, what's said on the PR itself: the conversation, nothing yet)
        await until(pilot, lambda: len(view._rows) == 3 and view.cursor == 0)
        assert "Conversation" in view.current().text.plain
        await pilot.press("down", "space")  # space (or a click) opens the file, and shuts it
        await until(pilot, lambda: len(view._rows) > 3)
        await pilot.press("down", "space")
        await until(pilot, lambda: len(view._rows) == 3 and view.cursor == 1)
        await pilot.press("space")
        await until(pilot, lambda: len(view._rows) > 3)
        await pilot.press("ctrl+v")  # a page down, and back up, as in Emacs
        assert view.cursor == view.size.height
        await pilot.press("alt+v")
        assert view.cursor == 1
        await pilot.press("down", "ctrl+n", "ctrl+n", "ctrl+p", "down")  # ctrl+n/p as ↓/↑
        assert view.current().line.target() == (1, "RIGHT")  # @@, -    pass, +    self.lock
        assert focused(app) == "diff"  # not the switcher, nor news

        # Select (shift+↑/↓, or ctrl+space and moving) and enter: ask the agent about
        # those lines, in the PR's conversation, next to them.
        await pilot.press("up", "shift+down", "shift+down")  # -    pass .. line 2
        assert [line.text for line in view.selected()] == [
            "-    pass", "+    self.lock = asyncio.Lock()", " line 2"
        ]  # fmt: skip
        # A bar before what's selected (the cursor's row too), the background faint.
        top = round(view.scroll_offset.y)
        barred = [
            y + top
            for y in range(view.size.height)
            if view.render_line(y).text.lstrip().startswith("▌")
        ]
        assert barred == list(range(view.cursor - 2, view.cursor + 1))
        await pilot.press("escape")  # esc lets the selection go first
        assert view.anchor is None and repo.diff_shown
        await pilot.press("up", "up", "ctrl+@", "down", "down")  # a mark, as in Emacs
        await pilot.press("enter")
        prompt = repo.session.query_one("#prompt")
        await until(pilot, lambda: focused(app) == "prompt")
        assert prompt.text == "About bus.py:1–2: "
        await pilot.press(*"why the lock?", "enter")
        await until(pilot, lambda: agent.runs[-1]["prompt"].endswith("why the lock?"))
        sent = agent.runs[-1]["prompt"]
        assert "src/bus.py, lines 1–2, in the base's line 1 to the PR's line 2" in sent
        assert "+    self.lock = asyncio.Lock()" in sent and "> About bus.py:1–2: why" in (
            transcript(app)
        )
        assert "purr-note" not in transcript(app)
        await until(pilot, lambda: not repo.session.state().working)
        await pilot.press("shift+tab")  # from the PR's pane back to the diff, and back
        assert focused(app) == "diff"
        await pilot.press("tab")  # tab too, both ways
        assert focused(app) == "transcript"
        await pilot.press("tab")
        assert focused(app) == "diff"
        await pilot.press("home", "down", "down", "down", "down")

        # c: a comment on that line, posted on GitHub when you save it (on its own, at the
        # PR's head): then it's there, in a box under the line, yours.
        writer = app.purr._writer
        await pilot.press("c")
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        await pilot.press(*"Why a lock?", "enter")
        await until(pilot, lambda: writer.line_comments)
        _, posted, commit = writer.line_comments[0]
        assert (posted["path"], posted["line"], posted["side"]) == ("src/bus.py", 1, "RIGHT")
        assert posted["body"] == "Why a lock?" and commit == "abc"
        await until(pilot, lambda: rows(view, "│ Why a lock? "))
        await pilot.press("down", "enter")  # enter on your box: the editor, to change it there
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        body = app.screen.query_one("#comment-body")
        assert body.text == "Why a lock?"  # its words, to change
        # The ask box's keys, as in Emacs: ctrl+a/e, ctrl+b/f, alt+b/f, ctrl+k/u.
        await pilot.press("ctrl+a", "alt+f", "alt+f", "alt+f")
        assert body.cursor_location == (0, 10)
        await pilot.press("ctrl+b", "ctrl+k")
        assert body.text == "Why a loc"
        await pilot.press("ctrl+e", "ctrl+u", *"Why a lock here?", "enter")
        await until(pilot, lambda: rows(view, "│ Why a lock here?"))
        # One on the deleted line goes on the base's side; x deletes it, on GitHub, once
        # you've said so.
        await pilot.press("up", "up", "c")
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        await pilot.press(*"Gone?", "enter")
        await until(pilot, lambda: rows(view, "│ Gone?"))
        assert [(c["line"], c["side"]) for _, c, _ in writer.line_comments] == [
            (1, "RIGHT"), (1, "LEFT")
        ]  # fmt: skip
        await pilot.press("down", "x")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await until(pilot, lambda: not rows(view, "Gone?"))
        assert writer.deleted == [("LC2", True)]

        # A comment on several lines (a selection) goes on all of them.
        await until(pilot, lambda: view.current().line is not None)
        assert view.current().line.target() == (1, "RIGHT")  # where the deleted one was
        await pilot.press("shift+down", "c")  # over the comment under it, to line 2
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        await pilot.press(*"Both?", "enter")
        await until(pilot, lambda: len(writer.line_comments) == 3)
        both = writer.line_comments[-1][1]
        assert (both["start_line"], both["line"]) == (1, 2)
        await until(pilot, lambda: rows(view, "│ Both?"))

        # The conversation, at the top: c there writes on the PR itself, posted when you
        # save it; enter on yours changes it there, and x deletes it (once you've said so).
        await pilot.press("home", "c")
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        await pilot.press(*"Thanks for this!", "enter")
        await until(pilot, lambda: writer.pr_comments)
        assert writer.pr_comments[0][1].startswith("Thanks for this!")
        await until(pilot, lambda: rows(view, "│ Thanks for this!"))
        # (the PR's pane shows it too, under the description)
        await until(pilot, lambda: "Conversation (1)" in transcript(app))
        await pilot.press("down", "enter")
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        assert app.screen.query_one("#comment-body").text == "Thanks for this!"
        await pilot.press("ctrl+u", *"Thanks!", "enter")
        await until(pilot, lambda: rows(view, "│ Thanks! "))
        assert writer.pr_edits[0][0] == "IC1"
        await pilot.press("x")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await until(pilot, lambda: not rows(view, "Thanks!"))
        assert writer.deleted[-1] == ("IC1", False)

        # d (or esc) closes it: the list again. Nothing of yours waits to be posted: it
        # went as you saved it.
        await pilot.press("d")
        assert not repo.diff_shown and focused(app) == "prs"
        assert "your" not in decision(app)
        assert await app.purr.store.draft_comments(ref) == []


async def test_the_prs_pane_fills_the_width_the_diff_leaves(tmp_path):
    # Beside the diff, the PR's pane is as wide as the diff leaves it (wider than beside
    # the list, here), and back; what's in it stays readable (its text 80 columns wide).
    from purr.tui.transcript import Transcript

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.details[ref] = PRDetails(body="Fixes the bus. " * 20)
    github.diffs[ref] = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n"
    async with app.run_test(size=(240, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: "Fixes the bus." in transcript(app))
        repo, log = app.main.repo, app.main.repo.session.query_one(Transcript)

        def widest() -> int:
            return max(line.cell_length for line in log.lines)

        beside_the_list = log.scrollable_content_region.width
        assert 78 < widest() <= beside_the_list
        await pilot.press("d")
        await until(pilot, lambda: log.scrollable_content_region.width > beside_the_list)
        assert widest() > 78
        await pilot.press("escape")  # closed: the list and the PR's pane
        await until(pilot, lambda: log.scrollable_content_region.width == beside_the_list)
        assert not repo.diff_shown and 78 < widest() <= beside_the_list


async def test_a_reload_the_store_answers_after_quitting_draws_nothing(tmp_path):
    # A redraw waits on the store (a reload, on news). If Purr quits meanwhile, its lists
    # are gone when the answer comes: it leaves them be.
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1)]
    answer = asyncio.Event()

    async def held(*args, **kwargs):  # the store's answer, held till Purr's quit
        await answer.wait()
        return []

    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        store = app.purr.store
        store.up_next = held  # the repo's list waits on its last answer
        store.repo_summaries = held  # home's on its only one
        reloads = [asyncio.create_task(view.reload()) for view in app.main.query(PurrView)]
        await pilot.pause(0.1)
        assert not any(reload.done() for reload in reloads)
    answer.set()
    await asyncio.gather(*reloads)  # no error: nothing drawn


async def test_a_diff_fetched_again_after_quitting_shows_nowhere(tmp_path):
    # The agent's turn ended with the PR's diff open, so it's fetched again. If Purr quits
    # meanwhile, the diff's pane is gone when it comes: it leaves it be.
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7)]
    ref = PRRef("pipecat-ai/pipecat", 7)
    github.diffs[ref] = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n"
    answer = asyncio.Event()

    async def held(pr):  # the diff, held till Purr's quit
        await answer.wait()

    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        repo = app.main.repo
        await pilot.press("d")
        await until(pilot, lambda: repo.diff_shown and repo.diff.border_title == "Diff #7")
        repo._fetch_diff = held
        refetch = asyncio.create_task(repo._refetch_diff(repo.diff.pr))
        await pilot.pause(0.1)
        assert not refetch.done()
    answer.set()
    await refetch  # no error: nothing shown


async def test_the_diff_follows_what_the_agent_commits(tmp_path):
    from purr.git import Local
    from purr.messages import SendMessage
    from purr.tui.diffview import CommentScreen, DiffView

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    header = "diff --git a/bus.py b/bus.py\n--- a/bus.py\n+++ b/bus.py\n@@ -1 +1 @@\n-old\n"
    github.diffs[ref] = f"{header}+new\n"
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))
        await until(pilot, lambda: not app.purr.runner.get_worker("reviews").running)
        repo = app.main.repo
        await pilot.press("d")
        await until(pilot, lambda: repo.diff_shown)
        view = repo.query_one(DiffView)

        def lines() -> list[str]:
            return [line.text for file in view.files for line in file.lines]

        assert repo.diff.border_title == "Diff #7" and "+new" in lines()

        # The agent commits a fix: once its turn's done, the diff has it, and says so. The
        # line it changed is marked, and u shows only what it changed.
        repos = app.purr._repos
        repos.locals = {ref: Local("f00d", 1)}
        other = "diff --git a/other.py b/other.py\n--- a/other.py\n+++ b/other.py\n@@ -1 +1 @@\n"
        repos.local_diffs = {ref: f"{header}+newer\n{other}-a\n+b\n"}
        repos.moves = {ref: "diff --git a/bus.py b/bus.py\n@@ -1 +1 @@\n-new\n+newer\n"}
        await app.bus.request(SendMessage(pr=ref, text="Fix it"))
        await until(pilot, lambda: "+newer" in lines())
        assert repo.diff.border_title == "Diff #7 · with 1 commit not pushed yet"
        assert repo.diff_shown and focused(app) == "diff"
        assert [line.text for file in view.files for line in file.lines if line.unpushed] == [
            "+newer"
        ]
        await pilot.press("u")
        await until(pilot, lambda: "only what's not pushed" in str(repo.diff.border_title))
        assert [file.path for file in view.files] == ["", "bus.py"] and "+b" not in lines()
        await pilot.press("u")
        await until(pilot, lambda: "+b" in lines())
        assert repo.diff.border_title == "Diff #7 · with 1 commit not pushed yet"

        # GitHub takes comments only on lines it has: not the agent's, till they're pushed;
        # the PR's own, yes.
        def to_line(text: str) -> None:
            view._go(next(i for i, r in enumerate(view._rows) if r.line and r.line.text == text))

        to_line("+newer")
        await pilot.press("c")
        await until(pilot, lambda: any("not pushed yet" in n.message for n in app._notifications))
        view.toggle(next(i for i, file in enumerate(view.files) if file.path == "other.py"))
        to_line("+b")
        await pilot.press("c")
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        await pilot.press("escape")

        # Pushed (or dropped): the PR as on GitHub again.
        repos.locals = {}
        await app.bus.request(SendMessage(pr=ref, text="Never mind"))
        await until(pilot, lambda: "+new" in lines())
        assert repo.diff.border_title == "Diff #7"


async def test_answering_on_the_pr_and_dropping_the_agents_comments(tmp_path):
    from purr.models import ActionKind, PRComment, PRDetails, PRRef
    from purr.tui.diffview import CommentScreen, DiffView

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    alice = PRComment("IC5", "comment", "alice", "Can you look?", "2026-11-20T10:00:00Z")
    bob = PRComment("R5", "review", "bob", "Ship it", "2026-11-20T11:00:00Z", state="APPROVED")
    github.details[ref] = PRDetails(body="Fixes the bus.", conversation=(alice, bob))
    github.diffs[ref] = (
        "diff --git a/bus.py b/bus.py\n--- a/bus.py\n+++ b/bus.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        store = app.purr.store
        comments = [{"path": "bus.py", "line": 1, "body": "Nit: name it"}]
        await store.add_pending_action(
            ref, kind=ActionKind.COMMENT, description="Comment", payload={"comments": comments}
        )
        await open_repo(pilot, app)
        await until(pilot, lambda: app.main.repo.selected_pr() is not None)
        # The PR's pane: what's said on it, under the description.
        await until(pilot, lambda: "Conversation (2)" in transcript(app))
        assert "Can you look?" in transcript(app) and "approved" in transcript(app)

        # The diff: the conversation at the top, open, a box for each.
        await pilot.press("d")
        view = app.main.repo.query_one(DiffView)
        await until(pilot, lambda: rows(view, "│ Ship it"))
        assert rows(view, "bob · ") and "approved" in rows(view, "bob · ")[0].text.plain
        # enter on someone's: your comment on the PR, to them, posted when you save it.
        await pilot.press("home", "down", "enter")
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        assert app.screen.query_one("#comment-body").text == "@alice "
        await pilot.press(*"looking now", "enter")
        writer = app.purr._writer
        await until(pilot, lambda: writer.pr_comments)
        assert writer.pr_comments[0][1].startswith("@alice looking now")
        # r on a comment: a reply, starting with its words quoted (r is Review elsewhere).
        await until(pilot, lambda: "Reply" in footer(app))
        await pilot.press("r")
        await until(pilot, lambda: isinstance(app.screen, CommentScreen))
        assert app.screen.query_one("#comment-body").text == "> Can you look?\n\n"
        await pilot.press(*"Yes", "enter")
        await until(pilot, lambda: len(writer.pr_comments) == 2)
        assert writer.pr_comments[1][1].startswith("> Can you look?\n\nYes")
        await pilot.press("home")
        await until(pilot, lambda: "Review" in footer(app) and "Reply" not in footer(app))
        # x on someone's does nothing; on the agent's proposed comment, it's left out.
        await pilot.press("home", "down", "x")
        assert not writer.deleted
        await until(pilot, lambda: rows(view, "│ Nit: name it"))
        agents = [i for i, row in enumerate(view._rows) if row.said and row.said.source == "agent"]
        view._move_to(agents[0])
        await pilot.press("x")
        await until(pilot, lambda: not rows(view, "Nit: name it"))
        assert (await store.pending_actions(ref))[0].payload["comments"] == []


async def pending(app, ref):
    return await app.purr.store.pending_actions(ref)


def rows(view, text: str) -> list:
    return [row for row in view._rows if text in row.text.plain]


async def test_the_merge_box_follows_checks_still_running(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from purr.messages import ApproveAction
    from purr.models import ActionKind, Check, CheckState, MergeCheck, PRRef

    monkeypatch.setattr("purr.tui.pr_keys.MERGE_RECHECK", 0.05)
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    build = Check(
        "Build", CheckState.PASSED, started="2026-11-25T10:00:00Z", finished="2026-11-25T10:00:18Z"
    )
    started = (datetime.now(UTC) - timedelta(seconds=72)).isoformat()
    running = MergeCheck(
        head_sha="abc",
        base="main",
        method="squash",
        mergeable="MERGEABLE",
        merge_state="CLEAN",
        checks=(build, Check("Unit Tests", CheckState.RUNNING, required=True, started=started)),
        assignees=("me",),
    )
    github.merge_checks[ref] = running
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        approval = await app.purr.store.add_pending_action(
            ref, kind=ActionKind.APPROVE, description="LGTM"
        )
        await app.bus.request(ApproveAction(action_id=approval.id))
        await app.main.repo.session.refresh_status()
        await until(pilot, lambda: "You approved it." in decision(app))

        # While CI runs, each check, as GitHub's page lists them: how long each took, and
        # a spinner on the one still running, turning, with how long it's been at it.
        def spinner() -> str:
            line = next((line for line in decision(app).splitlines() if "Unit Tests" in line), "")
            return line.strip()[:1]

        await pilot.press("m")
        await until(pilot, lambda: spinner() != "")
        shown = decision(app)
        assert "✓ Build  18s" in shown and "Unit Tests (required)  1m 1" in shown
        assert "still running" not in shown and "[m] merge anyway" in shown
        first = spinner()
        await until(pilot, lambda: spinner() not in ("", first))
        # It finishes: the box says so, without pressing anything.
        passed = (build, replace(running.checks[1], state=CheckState.PASSED))
        github.merge_checks[ref] = replace(running, checks=passed)
        await until(pilot, lambda: "✓ 2 checks passed" in decision(app))
        assert "Unit Tests" not in decision(app) and "merge anyway" not in decision(app)


async def test_the_merge_box_waits_for_github_to_work_out_if_it_can_be_merged(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    from purr.messages import ApproveAction
    from purr.models import ActionKind, Check, CheckState, MergeCheck, PRRef

    monkeypatch.setattr("purr.tui.pr_keys.MERGEABLE_RECHECK", 0.05)
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    unknown = MergeCheck(
        head_sha="abc",
        base="main",
        method="merge",
        mergeable="UNKNOWN",
        merge_state="UNKNOWN",
        checks=(Check("Build", CheckState.PASSED),),
        assignees=("me",),
    )
    github.merge_checks[ref] = unknown
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        approval = await app.purr.store.add_pending_action(
            ref, kind=ActionKind.APPROVE, description="LGTM"
        )
        await app.bus.request(ApproveAction(action_id=approval.id))
        await app.main.repo.session.refresh_status()
        await until(pilot, lambda: "You approved it." in decision(app))

        # GitHub hasn't worked it out yet: a spinner says so, below the checks, as on its page.
        def spinner() -> str:
            line = next((line for line in decision(app).splitlines() if "working out" in line), "")
            return line.strip()[:1]

        await pilot.press("m")
        await until(pilot, lambda: spinner() != "")
        shown = decision(app)
        assert "✓ Build" in shown and "⚠" not in shown and "[m] merge anyway" in shown
        first = spinner()
        await until(pilot, lambda: spinner() not in ("", first))
        # It has: the box says so, without pressing anything.
        github.merge_checks[ref] = replace(unknown, mergeable="MERGEABLE", merge_state="CLEAN")
        await until(pilot, lambda: "✓ 1 check passed" in decision(app))
        assert "working out" not in decision(app) and "[m] merge   " in decision(app)


async def test_the_merge_box_runs_ci_that_waits_for_approval(tmp_path, monkeypatch):
    from dataclasses import replace

    from purr.messages import ApproveAction
    from purr.models import ActionKind, Check, CheckState, MergeCheck, PRRef, WaitingRun

    monkeypatch.setattr("purr.tui.pr_keys.MERGE_RECHECK", 0.05)
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    # A first-time contributor's PR, from a fork: only readthedocs ran.
    github.merge_checks[ref] = MergeCheck(
        head_sha="abc",
        base="main",
        method="merge",
        mergeable="MERGEABLE",
        merge_state="CLEAN",
        checks=(Check("docs/readthedocs", CheckState.PASSED),),
        assignees=("me",),
        waiting=(WaitingRun(11, "tests"), WaitingRun(12, "build")),
    )
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        approval = await app.purr.store.add_pending_action(
            ref, kind=ActionKind.APPROVE, description="LGTM"
        )
        await app.bus.request(ApproveAction(action_id=approval.id))
        await app.main.repo.session.refresh_status()
        await until(pilot, lambda: "You approved it." in decision(app))

        # One check passed, but CI hasn't run: the box says so, and a runs it.
        await pilot.press("m")
        await until(pilot, lambda: "CI hasn't run" in decision(app))
        shown = decision(app)
        assert "⚠ CI hasn't run: 2 workflows wait for approval (tests, build)" in shown
        assert "[a] approve and run CI   [m] merge anyway" in shown
        assert app.main.repo.a_does() == "Run CI"
        await pilot.press("a", "a")
        writer = app.purr._writer
        await until(pilot, lambda: len(writer.approved_runs) == 2)
        assert sorted(run for _, run in writer.approved_runs) == [11, 12]
        # They run: the box follows them, as any check running, and a has nothing to run.
        await until(pilot, lambda: "CI hasn't run" not in decision(app))
        shown = decision(app)
        assert "tests\n" in shown and "build\n" in shown and "[a]" not in shown
        assert app.main.repo.a_does() == ""
        check = github.merge_checks[ref]
        done = tuple(replace(run, state=CheckState.PASSED) for run in check.checks)
        github.merge_checks[ref] = replace(check, checks=done)
        await until(pilot, lambda: "✓ 3 checks passed" in decision(app))


async def _waiting_on_ci(app: PurrApp, github: FakeGitHub, pilot) -> PRRef:
    """#7 and #8 listed, #7 approved and shown, its unit tests still running on GitHub."""
    from purr.messages import ApproveAction
    from purr.models import Check, CheckState, MergeCheck

    ref = PRRef("pipecat-ai/pipecat", 7)
    github.open["pipecat-ai/pipecat"] = [remote(7, head_sha="abc"), remote(8, head_sha="def")]
    github.merge_checks[ref] = MergeCheck(
        head_sha="abc",
        base="main",
        method="merge",
        mergeable="MERGEABLE",
        merge_state="CLEAN",
        checks=(Check("Unit Tests", CheckState.RUNNING),),
        assignees=("me",),
    )
    await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
    await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
    await open_repo(pilot, app)
    await until(pilot, lambda: len(pr_ids(app)) == 2)
    store = app.purr.store
    approval = await store.add_pending_action(ref, kind=ActionKind.APPROVE, description="LGTM")
    await app.bus.request(ApproveAction(action_id=approval.id))
    await go_to(app, pilot, 7)
    await app.main.repo.session.refresh_status()
    return ref


async def go_to(app: PurrApp, pilot, number: int) -> None:
    """Select pipecat's PR #number, and wait till its pane shows it: drawn, its decision
    box with it (the pane starts on it a moment before)."""
    repo = app.main.repo
    repo.select(f"pipecat-ai/pipecat#{number}", repo="pipecat-ai/pipecat")
    drawn = lambda: repo.session._drawn  # noqa: E731
    await until(pilot, lambda: drawn() is not None and drawn().number == number)


def mark_of(app: PurrApp, number: int) -> str:
    """A PR's row, as drawn: its first character ("" until drawn)."""
    rows = [text for text in option_texts(app) if f"#{number} " in text]
    return rows[0].strip()[0] if rows else ""


def merge_follow_ups(app: PurrApp) -> int:
    """How many merge boxes are followed on GitHub (PRKeys._follow_merge)."""
    return sum(worker.group == "merge-follow" and not worker.is_finished for worker in app.workers)


async def test_quitting_while_the_merge_box_waits_on_github(tmp_path, monkeypatch):
    # The follow-up is cancelled as Purr quits: its mark isn't drawn again on a screen
    # that's gone.
    from purr.tui.working import FRAMES

    monkeypatch.setattr("purr.tui.pr_keys.MERGE_RECHECK", 0.05)
    app, github = make_app(tmp_path)
    async with app.run_test(size=(140, 45)) as pilot:
        await _waiting_on_ci(app, github, pilot)
        await pilot.press("m")
        await until(pilot, lambda: mark_of(app, 7) in FRAMES)
        github.merge_gate = asyncio.Event()  # GitHub's being asked as Purr quits
        calls = len(github.merge_calls)
        await until(pilot, lambda: len(github.merge_calls) > calls)


async def test_the_merge_box_keeps_up_with_github_once_you_move_on(tmp_path, monkeypatch):
    """Moving on from a PR whose merge box waits on GitHub leaves it going: GitHub's still
    asked, the PR's mark in the list spins, and coming back shows the box as it is."""
    from dataclasses import replace

    from purr.models import Check, CheckState
    from purr.tui.working import FRAMES

    monkeypatch.setattr("purr.tui.pr_keys.MERGE_RECHECK", 0.05)
    app, github = make_app(tmp_path)
    async with app.run_test(size=(140, 45)) as pilot:
        ref = await _waiting_on_ci(app, github, pilot)

        def spinner() -> str:  # the box's spinner on the running check
            line = next((line for line in decision(app).splitlines() if "Unit Tests" in line), "")
            return line.strip()[:1]

        await pilot.press("m")
        await until(pilot, lambda: spinner() != "")
        await until(pilot, lambda: mark_of(app, 7) in FRAMES)

        # Another PR: #7's box isn't there, but GitHub's still asked, and its mark spins.
        await go_to(app, pilot, 8)
        assert "Unit Tests" not in decision(app)
        calls = len(github.merge_calls)
        await until(pilot, lambda: len(github.merge_calls) > calls + 1)
        assert mark_of(app, 7) in FRAMES and mark_of(app, 8) not in FRAMES
        # Home, and back: the same.
        await app.go_home()
        calls = len(github.merge_calls)
        await until(pilot, lambda: len(github.merge_calls) > calls + 1)
        await open_repo(pilot, app)
        await until(pilot, lambda: in_repo(app) and mark_of(app, 7) in FRAMES)

        # GitHub's slow to answer now. Back on #7, the box is there at once, as it was, its
        # spinner turning; the follow-up going is the one m started.
        github.merge_gate = asyncio.Event()
        calls = len(github.merge_calls)
        await until(pilot, lambda: len(github.merge_calls) > calls)
        await go_to(app, pilot, 7)
        await until(pilot, lambda: spinner() != "")
        first = spinner()
        await until(pilot, lambda: spinner() not in ("", first))
        assert merge_follow_ups(app) == 1

        # CI's done while you're on #8: #7's mark stops spinning, and nothing else changes.
        await go_to(app, pilot, 8)
        await pilot.pause(0.3)  # #8's details are in

        def on_screen() -> tuple:
            rows = [text for text in option_texts(app) if "#7 " not in text]
            return header(app), decision(app), rows

        before = on_screen()
        passed = (Check("Unit Tests", CheckState.PASSED),)
        github.merge_checks[ref] = replace(github.merge_checks[ref], checks=passed)
        github.merge_gate.set()
        await until(pilot, lambda: mark_of(app, 7) not in ("", *FRAMES))
        assert on_screen() == before
        # GitHub's asked no more, and the box says so when you're back.
        assert merge_follow_ups(app) == 0
        calls = len(github.merge_calls)
        await pilot.pause(0.2)
        assert len(github.merge_calls) == calls
        await go_to(app, pilot, 7)
        await until(pilot, lambda: "✓ 1 check passed" in decision(app))


async def test_a_pr_has_one_merge_follow_up_at_most(tmp_path, monkeypatch):
    """x, then m again, while the follow-up waits to ask GitHub again: the one going follows
    what m found, rather than another starting; nor does coming back start one."""
    from dataclasses import replace

    from purr.models import Check, CheckState

    monkeypatch.setattr("purr.tui.pr_keys.MERGE_RECHECK", 2.0)
    app, github = make_app(tmp_path)
    async with app.run_test(size=(140, 45)) as pilot:
        ref = await _waiting_on_ci(app, github, pilot)
        await pilot.press("m")
        await until(pilot, lambda: "Unit Tests" in decision(app))
        assert merge_follow_ups(app) == 1
        await pilot.press("x", "x")
        await until(pilot, lambda: "Unit Tests" not in decision(app))
        await pilot.press("m")
        await until(pilot, lambda: "Unit Tests" in decision(app))
        assert merge_follow_ups(app) == 1
        await go_to(app, pilot, 8)
        await go_to(app, pilot, 7)
        assert merge_follow_ups(app) == 1

        # It follows the box m found to the end.
        monkeypatch.setattr("purr.tui.pr_keys.MERGE_RECHECK", 0.05)
        passed = (Check("Unit Tests", CheckState.PASSED),)
        github.merge_checks[ref] = replace(github.merge_checks[ref], checks=passed)
        await until(pilot, lambda: "✓ 1 check passed" in decision(app))
        await until(pilot, lambda: merge_follow_ups(app) == 0)


async def test_what_you_send_stays_with_its_pr_when_you_move_on(tmp_path):
    from purr.messages import MessageSent, SendMessage
    from purr.models import PRRef

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7), remote(8)]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        # #7 was reviewed: there's a conversation to write in.
        await app.purr.store.start_review(PRRef("pipecat-ai/pipecat", 7), session_id="s7")
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 2)
        repo = app.main.repo
        repo.select("pipecat-ai/pipecat#7", repo="pipecat-ai/pipecat")
        await until(pilot, lambda: repo.session.pr is not None and repo.session.pr.number == 7)
        # The agent takes a moment to say it got it (its worker's busy starting another).
        sent, got_it = asyncio.Event(), asyncio.Event()
        request = app.bus.request

        async def slow(job, *args, **kwargs):
            if isinstance(job, SendMessage):
                sent.set()
                await got_it.wait()
                return MessageSent()
            return await request(job, *args, **kwargs)

        app.bus.request = slow
        await pilot.press("enter", *"why?")
        # Not waited for: the pilot waits for the pane, which waits for the agent.
        pressed = asyncio.ensure_future(pilot.press("enter"))
        await asyncio.wait_for(sent.wait(), 5)
        # Meanwhile you go on to the next PR: it's #7 that's thinking, not #8.
        repo.select("pipecat-ai/pipecat#8", repo="pipecat-ai/pipecat")

        async def on_8() -> bool:  # not until(): the pilot would wait for the pane
            return repo.session.pr is not None and repo.session.pr.number == 8

        await until_async(on_8)
        got_it.set()
        await pressed
        await until(pilot, lambda: app.sessions["pipecat-ai/pipecat#7"].progress == "Thinking")
        assert not app.sessions["pipecat-ai/pipecat#8"].progress


async def test_replies_and_requests_are_news_as_they_happen(tmp_path):
    from purr.messages import PRChanged

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1), remote(2)]
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        for number, change, by in ((1, "replied", "alice"), (2, "requested", "")):
            event = PRChanged(
                source="github", pr=f"pipecat-ai/pipecat#{number}", change=change, title="", by=by
            )
            await app.bus.send_bus_message(event)
        await until(
            pilot,
            lambda: (
                app.alerts
                == {
                    "pipecat-ai/pipecat#1": "alice replied",
                    "pipecat-ai/pipecat#2": "asks for your review",
                }
            ),
        )


async def test_choosing_a_theme(tmp_path, monkeypatch):
    from purr.config import SETTINGS_FILE, read_settings
    from purr.tui import theme
    from purr.tui.dialogs import SettingsScreen, ThemeScreen
    from purr.tui.editor import EditorArea, EditorScreen

    monkeypatch.setattr(theme, "_palette", theme.palette())  # back as it was, after
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1)]
    settings = app.purr.config.config_dir / SETTINGS_FILE
    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))  # the keys wait while Purr starts
        # i, then t: the themes, each shown as you move to it (Purr's own colors too);
        # esc goes back to the one you had.
        await pilot.press("i", "t")
        await until(pilot, lambda: isinstance(app.screen, ThemeScreen))
        await pilot.press("down")
        await until(pilot, lambda: app.theme == "solarized-light")
        assert theme.palette().code == "solarized-light"
        await pilot.press("escape")
        await until(pilot, lambda: app.theme == "solarized-dark")
        await until(pilot, lambda: isinstance(app.screen, SettingsScreen))  # back to the menu
        assert theme.palette().code == "solarized-dark" and not settings.exists()
        # enter keeps it, in settings.toml.
        await pilot.press("t", "down", "enter")
        await until(pilot, lambda: settings.exists())
        assert app.theme == "solarized-light" == read_settings(settings)["theme"]

        # Saving settings.toml (i, then o) with another theme in it: that one, at once.
        await until(pilot, lambda: isinstance(app.screen, SettingsScreen))
        assert "solarized-light" in "\n".join(option_texts_of(app.screen))  # as it is now
        await pilot.press("o")
        await until(pilot, lambda: isinstance(app.screen, EditorScreen))
        area = app.screen.query_one(EditorArea)
        area.text = area.text.replace('theme = "solarized-light"', 'theme = "nord"')
        await pilot.press("ctrl+s")
        await until(pilot, lambda: app.theme == "nord")
        assert theme.palette().code == "nord"
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, SettingsScreen))
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, MainScreen))

        # /theme <name> in a PR's prompt: that one, kept.
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: app.main.repo.session.pr is not None)
        await pilot.press("enter", *"/theme dracula", "enter")
        await until(pilot, lambda: app.theme == "dracula")
        assert read_settings(settings)["theme"] == "dracula"


async def test_editing_settings_in_purr(tmp_path):
    from purr.config import SETTINGS_FILE, read_settings
    from purr.tui.dialogs import ConfirmScreen, SettingsScreen
    from purr.tui.editor import EditorArea, EditorScreen

    app, github = make_app(tmp_path)
    path = app.purr.config.config_dir / SETTINGS_FILE
    async with app.run_test(size=(140, 45)) as pilot:
        await until(pilot, lambda: home(app))  # the keys wait while Purr starts
        # i, then o: settings.toml in Purr's editor, every setting there, commented out.
        await pilot.press("i")
        assert isinstance(app.screen, SettingsScreen)
        await pilot.press("o")
        await until(pilot, lambda: isinstance(app.screen, EditorScreen))
        editor = app.screen
        area = editor.query_one(EditorArea)
        status = editor.query_one("#editor-status")
        assert "# max_reviews = 3" in area.text and path.exists()

        def says() -> str:
            return str(status.render())

        # A typo isn't saved: it says why, at once, and the file's as it was.
        before = path.read_text()
        area.text = "away_aftr = 600\n" + area.text
        await pilot.press("ctrl+s")
        assert "Not saved" in says() and "unknown setting 'away_aftr'" in says()
        assert path.read_text() == before
        # Fixed, it is (Emacs's keys: ctrl+a, ctrl+k kill the line, as in the prompt).
        area.move_cursor((0, 4))
        await pilot.press("ctrl+a", "ctrl+k", *"max_reviews = 2")
        await pilot.press("ctrl+s")
        assert "Saved" in says() and read_settings(path)["max_reviews"] == 2

        # esc closes; with changes not saved, it asks first.
        area.insert("# more\n")
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("n")
        await until(pilot, lambda: app.screen is editor)
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
        await pilot.press("y")
        await until(pilot, lambda: isinstance(app.screen, SettingsScreen))  # where it was
        assert "# more" not in path.read_text()
        await pilot.press("escape")
        await until(pilot, lambda: isinstance(app.screen, MainScreen))


async def test_a_shows_the_push_under_way_at_once(tmp_path):
    """A push takes a few seconds: from the key press, the PR pane says it's pushing, in
    the decision box's place, and its mark in the list spins. a does nothing meanwhile."""
    from purr.tui.working import FRAMES

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    repos = app.purr._repos
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        store = app.purr.store
        await store.set_pr_state(ref, PRState.NEEDS_YOU)
        payload = {"commit": "f00", "repo": "eric7h/pipecat", "branch": "fix", "onto": "abc",
                   "commits": [{"sha": "f00", "subject": "Fix the nit"}]}  # fmt: skip
        await store.add_pending_action(
            ref, kind=ActionKind.PUSH, description="Push f00 to eric7h:fix", payload=payload
        )
        await app.main.repo.session.refresh_status()
        await until(pilot, lambda: "[a] push" in decision(app))

        def mark() -> str:  # the PR's row, as drawn: its first character
            rows = [t for t in option_texts(app) if "#7 " in t]
            return rows[0].strip()[0] if rows else ""

        repos.push_gate = asyncio.Event()
        await pilot.press("a", "a")
        await until(pilot, lambda: "Pushing…" in working(app))
        assert "esc to stop" not in working(app)
        assert not decision(app) and "Push" not in key_help(app)
        await until(pilot, lambda: mark() in FRAMES)
        await pilot.press("a", "a")  # it's under way: a again does nothing

        repos.push_gate.set()
        # Done: it says so (the moment its own refresh is), and the spinners stop.
        await until(pilot, lambda: any("Pushed" in n.message for n in app._notifications))
        await until(pilot, lambda: not working(app) and mark() not in FRAMES)
        assert len(repos.pushed) == 1
        assert not any(n.severity == "error" for n in app._notifications)

        # Another push, dropped: x drops the agent's commits.
        await store.add_pending_action(
            ref, kind=ActionKind.PUSH, description="Push f01 to eric7h:fix", payload=payload
        )
        await app.main.repo.session.refresh_status()
        await until(pilot, lambda: "[x] drop" in decision(app))
        await pilot.press("x", "x")
        await until(pilot, lambda: any("Dropped" in n.message for n in app._notifications))
        assert repos.dropped == [(ref, "abc")]


async def test_a_opens_the_new_pr_the_agent_proposes(tmp_path):
    """Then it writes to the agent for you: the PR it came from may not be needed now."""
    from purr.review.agent import opened_request

    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(7, title="Fix the bus", head_sha="abc")]
    ref = PRRef("pipecat-ai/pipecat", 7)
    writer, agent = app.purr._writer, app.purr._agent
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: pr_ids(app) == [str(ref)])
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))
        store = app.purr.store
        [proposed] = await store.pending_actions(ref)
        await app.bus.request(DismissAction(action_id=proposed.id))
        payload = {"commit": "f00", "branch": "fix/bus", "base": "main", "title": "Fix the bus",
                   "body": "", "commits": [{"sha": "f00", "subject": "Fix the bus"}]}  # fmt: skip
        await store.add_pending_action(
            ref, kind=ActionKind.NEW_PR, description="Open a PR from fix/bus", payload=payload
        )
        await app.main.repo.session.refresh_status()
        await until(pilot, lambda: "[a] open PR" in decision(app))

        await pilot.press("a", "a")
        await until(pilot, lambda: any("Opened" in n.message for n in app._notifications))
        assert [new["head"] for new in writer.opened] == ["fix/bus"]
        # To #7's agent; #7000, assigned to you, gets a review of its own.
        asked = opened_request(7000)
        on_7 = lambda: [r["prompt"] for r in agent.runs if r["pr"].number == 7]  # noqa: E731
        await until(pilot, lambda: any(prompt.endswith(asked) for prompt in on_7()))


async def test_a_approves_a_pr_waiting_for_your_verdict_alone(tmp_path):
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    app.purr.agent.findings[PRRef("pipecat-ai/pipecat", 1)] = []  # it found nothing
    writer = app.purr._writer  # the FakeWriter make_app gave it
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("r")
        await until(pilot, lambda: "[a] request changes" in decision(app))

        # x dismisses what's proposed: no verdict yet, so it still needs you, and a
        # approves it, as the footer and the decision box say.
        await pilot.press("x", "x")
        await until(pilot, lambda: "No verdict yet" in decision(app))
        assert "[a] approve PR" in decision(app)
        await until(pilot, lambda: "Approve PR" in key_help(app))
        await pilot.press("a", "a")
        await until(pilot, lambda: writer.reviews)
        assert writer.reviews[-1]["event"] == "APPROVE"
        store = app.purr.store
        ref = PRRef("pipecat-ai/pipecat", 1)
        await until_async(lambda: _state_is(store, ref, PRState.DONE))
        await until(pilot, lambda: "You approved it." in decision(app))  # m merges it
        assert "Approve PR" not in key_help(app)


async def test_a_doesnt_approve_a_pr_its_review_found_issues_in(tmp_path):
    """The review found an issue (main has the fix already, say) and proposed a comment.
    Posted, the PR still has no verdict, but approving it would go against what the agent
    said: a doesn't, and the box says what to do instead. /approve, typed, does: it's your
    call, and it takes a comment."""
    app, github = make_app(tmp_path)
    github.open["pipecat-ai/pipecat"] = [remote(1, title="Message bus")]
    app.purr.agent.proposes = (ActionKind.COMMENT, "Say main has it", {"body": "Main has it."})
    writer = app.purr._writer
    async with app.run_test(size=(140, 45)) as pilot:
        await app.bus.request(WatchRepo(repo="pipecat-ai/pipecat"))
        await until(pilot, lambda: "pipecat-ai/pipecat" in app.repo_names)
        await open_repo(pilot, app)
        await until(pilot, lambda: len(pr_ids(app)) == 1)
        await pilot.press("r")
        await until(pilot, lambda: "[a] post comment" in decision(app))
        await pilot.press("a", "a")
        await until(pilot, lambda: "No verdict yet, and the review found issues" in decision(app))
        assert "[a]" not in decision(app) and "/close [why]   or ask" in decision(app)
        assert app.main.repo.a_does() == "" and "Approve PR" not in key_help(app)
        await pilot.press("a", "a")
        await pilot.pause(0.2)
        assert [review["event"] for review in writer.reviews] == ["COMMENT"]
        await decide(pilot, app, "/approve Fine by me after all")
        await until(pilot, lambda: len(writer.reviews) == 2)
        assert (writer.reviews[1]["event"], writer.reviews[1]["body"]) == (
            "APPROVE",
            "Fine by me after all",
        )


async def _state_is(store, ref, state) -> bool:
    return (await store.get_pr(ref)).state == state
