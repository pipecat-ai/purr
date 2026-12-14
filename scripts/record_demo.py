"""Record the README's demo GIF: Purr, scripted, on made-up PRs.

Nothing real is involved: GitHub, the review agent and the writer are fakes (the
tests' fakes, and a scripted agent here), and Purr's config and data go in a
temporary directory. Each step is a screenshot (Textual's SVG), rendered to PNG
with headless Chrome and put together with ImageMagick.

    uv run python scripts/record_demo.py [purr.gif] [version]

The version is the one the GIF shows: the release it's for (0.14.0). Without one,
this build's, without its dev part (0.6.1.dev14: 0.6.1).

Needs ``google-chrome`` (or ``chromium``) and ``magick`` on your PATH.
"""

import asyncio
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOME = Path(tempfile.mkdtemp(prefix="purr-demo-"))
os.environ["HOME"] = str(HOME)  # paths show as ~/..., as on your machine
os.environ["PURR_CONFIG_DIR"] = str(HOME / ".config" / "purr")  # never your own
os.environ["PURR_DATA_DIR"] = str(HOME / ".local" / "share" / "purr")
sys.path.insert(0, str(ROOT))

import purr  # noqa: E402

# The version the GIF shows (see above), set before the modules that show it are imported.
purr.__version__ = (
    sys.argv[2] if len(sys.argv) > 2 else re.sub(r"\.dev\d+.*$", "", purr.__version__)
)

from loguru import logger  # noqa: E402
from rich.console import Console  # noqa: E402
from textual.widgets import OptionList  # noqa: E402

from purr.app import Purr  # noqa: E402
from purr.config import Config  # noqa: E402
from purr.messages import WatchRepo  # noqa: E402
from purr.models import FileChange, Finding, PRDetails, PRRef, Severity  # noqa: E402
from purr.review.agent import AgentResult  # noqa: E402
from purr.tui import PurrApp  # noqa: E402
from purr.tui.diffview import CommentScreen, DiffView  # noqa: E402
from purr.tui.filelist import FileList  # noqa: E402
from tests.fakes import (  # noqa: E402
    FakeGitHub,
    FakeLead,
    FakeRepos,
    FakeSuggester,
    FakeWriter,
    remote,
)

# The terminal: columns (the diff's file tree beside its code and the conversation; 220 at
# least), rows (16:9).
SIZE = (224, 63)
WIDTH = 2240  # the GIF's, in pixels, at most: 10 a column
REPO = "pipecat-ai/pipecat"
NOW = datetime.now(UTC)


def ago(**delta: float) -> str:
    return (NOW - timedelta(**delta)).isoformat().replace("+00:00", "Z")


# -- The PRs ------------------------------------------------------------------------

FIX = 7012  # the one the demo is about: reviewed, needs you
PRS = [
    remote(FIX, title="Cancel pending function calls on interruption", author="alice",
           created_at=ago(days=2), assignees=("me",), base="main"),
    remote(7008, title="Add Deepgram Flux STT service", author="bob", created_at=ago(hours=5),
           assignees=("me",)),
    remote(7015, title="Fix websocket reconnect backoff", author="carol",
           created_at=ago(hours=3), requested=("me",)),
    remote(6999, title="RTVI: client-ready handshake timeout", author="dave",
           created_at=ago(days=4), assignees=("erin",)),
    remote(7004, title="Update Gemini Live model list", author="frank", created_at=ago(days=1)),
    remote(7002, title="Add Sarvam TTS voices", author="grace", created_at=ago(days=1, hours=3)),
    remote(6996, title="Example: phone bot with Twilio", author="heidi", created_at=ago(days=5)),
    remote(6991, title="Bump aiohttp to 3.13", author="ivan", created_at=ago(days=6)),
    remote(6987, title="Fix the Daily transport's docstrings", author="judy",
           created_at=ago(days=7)),
    remote(6983, title="Rework the frame serializers", author="ken", created_at=ago(days=8)),
]  # fmt: skip

# How big each PR in the pool is (from Purr's clone, which the demo doesn't have).
SIZES = {
    7004: [FileChange("src/pipecat/services/google/gemini_live/llm.py", 12, 4)],
    7002: [FileChange("src/pipecat/services/sarvam/tts.py", 38, 2)],
    6996: [FileChange("examples/phone-bot-twilio/bot.py", 420, 0)],
    6991: [FileChange("pyproject.toml", 1, 1), FileChange("uv.lock", 40, 40)],
    6987: [FileChange("src/pipecat/transports/daily/transport.py", 2, 2)],
    6983: [FileChange("src/pipecat/serializers/base_serializer.py", 610, 450)],
}

# What the lead says about what's up next, best first.
UP_NEXT = {
    7004: "Small update to Gemini Live's models; you've reviewed 4 of frank's PRs.",
    6987: "Docs only, 4 lines in the Daily transport: quick to check.",
    7002: "New Sarvam voices, 40 lines in code you've worked on.",
}

# What the pane of the first PR up next says.
OTHER_DETAILS = {
    7004: PRDetails(
        body="Adds the latest Gemini Live models to the list, and drops the retired ones.",
        base="main", head="gemini-live-models", additions=12, deletions=4, changed_files=1,
        files=tuple(SIZES[7004]), checks="SUCCESS",
    ),
}  # fmt: skip

DESCRIPTION = """\
When the user interrupts, pending function calls are now cancelled instead of
running to completion, and the LLM is told so (`FunctionCallCancelFrame`).

Fixes #6981."""

LLM = "src/pipecat/services/llm_service.py"

DIFF = f"""\
diff --git a/{LLM} b/{LLM}
--- a/{LLM}
+++ b/{LLM}
@@ -398,5 +398,15 @@ class LLMService(AIService):
     async def _handle_interruptions(self, frame: InterruptionFrame):
-        for runner in self._function_call_runners:
-            await runner.wait()
+        for runner in list(self._function_call_runners):
+            if runner.cancel_on_interruption:
+                await self._cancel_function_call(runner)
         await super()._handle_interruptions(frame)
 
+    async def _cancel_function_call(self, runner: FunctionCallRunner):
+        runner.task.cancel()
+        try:
+            await runner.task
+        except asyncio.CancelledError:
+            pass
+        await self.push_frame(FunctionCallCancelFrame(runner.function_name, runner.tool_call_id))
+        self._function_call_runners.discard(runner)
+
@@ -411,4 +421,5 @@ class LLMService(AIService):
     async def _run_function_call(self, runner: FunctionCallRunner):
         result = await runner.handler(runner.params)
-        await self._push_result(runner, result)
+        self._function_call_results[runner.tool_call_id] = result
+        await self._push_result(runner, result)
         self._function_call_runners.discard(runner)
diff --git a/tests/test_llm_service.py b/tests/test_llm_service.py
--- a/tests/test_llm_service.py
+++ b/tests/test_llm_service.py
@@ -208,3 +208,10 @@ async def test_function_call_result():
     service = make_service(get_weather)
     result = await service.run_function_call("get_weather", {{"city": "Barcelona"}})
     assert result.result == {{"temperature": 21}}
+
+
+async def test_interruption_cancels_function_call():
+    service = make_service(slow_weather)
+    await service.run_function_call("get_weather", {{"city": "Barcelona"}})
+    await service.interrupt()
+    assert service.pushed(FunctionCallCancelFrame)
"""

# What the diff leaves out between its two hunks (space shows it): lines 413 to 420 of the
# file as it is in the PR. The rest of the file is blank; the demo doesn't show it.
BETWEEN = """\
    async def _push_result(self, runner: FunctionCallRunner, result: Any):
        frame = FunctionCallResultFrame(
            function_name=runner.function_name,
            tool_call_id=runner.tool_call_id,
            result=result,
        )
        await self.push_frame(frame)
"""


def _source() -> str:
    """The file as it is in the PR: the diff's new lines, and what's between its hunks."""
    lines = [""] * 612
    new = 0
    for line in DIFF.split("diff --git")[1].splitlines():
        if line.startswith("@@"):
            new = int(line.split("+")[1].split(",")[0])
        elif new and line[:1] in (" ", "+", ""):
            lines[new - 1] = line[1:]
            new += 1
    lines[412 : 412 + 8] = [*BETWEEN.splitlines(), ""]
    return "\n".join(lines) + "\n"


DETAILS = PRDetails(
    body=DESCRIPTION,
    base="main",
    head="cancel-function-calls",
    additions=21,
    deletions=3,
    changed_files=2,
    files=(
        FileChange(LLM, 14, 3),
        FileChange("tests/test_llm_service.py", 7, 0),
    ),
    checks="SUCCESS",
)


# -- The agent, scripted --------------------------------------------------------------

REVIEW = [
    {"kind": "thinking", "text": "**Reading the PR and the issue it fixes.**"},
    {"kind": "tool_use", "id": "1", "name": "Bash",
     "input": {"command": f"gh pr diff {FIX} --repo {REPO}"}},
    {"kind": "tool_result", "tool_use_id": "1", "is_error": False, "text": "(2 files)"},
    {"kind": "tool_use", "id": "2", "name": "Read", "input": {"file_path": LLM}},
    {"kind": "tool_result", "tool_use_id": "2", "is_error": False, "text": "(612 lines)"},
    {"kind": "thinking", "text": "**Checking what happens if the result lands mid-cancel.**"},
    {"kind": "tool_use", "id": "3", "name": "Grep",
     "input": {"pattern": "_function_call_results", "path": "src/pipecat"}},
    {"kind": "tool_result", "tool_use_id": "3", "is_error": False, "text": "(4 matches)"},
    {"kind": "text", "text": (
        "The cancellation is right, but one ordering still leaks: if the interruption "
        "arrives while `_push_result` is running, the result is already in "
        "`_function_call_results`, so the next turn's context gets a result for a call "
        "the user cancelled. The new test doesn't cover that order."
    )},
]  # fmt: skip

FINDINGS = [
    Finding(Severity.ISSUE, "A result pushed during an interruption still reaches the context",
            LLM, 423),
    Finding(Severity.SUGGESTION, "No test for an interruption between the result and its push",
            "tests/test_llm_service.py", 216),
]  # fmt: skip

PROPOSAL = {
    "body": "Nice fix. One ordering still leaks a cancelled call's result into the context.",
    "comments": [
        {"path": LLM, "line": 423,
         "body": "If the interruption lands here, the result is stored but the call was "
                 "cancelled. Store it after `_push_result`, or drop it on cancel?"},
        {"path": "tests/test_llm_service.py", "line": 216,
         "body": "Could we add the case where the result arrives during the interruption?"},
    ],
}  # fmt: skip

ANSWER = [
    {"kind": "thinking", "text": "**Tracing the two tasks' order.**"},
    {"kind": "tool_use", "id": "4", "name": "Read",
     "input": {"file_path": LLM, "offset": 400, "limit": 40}},
    {"kind": "tool_result", "tool_use_id": "4", "is_error": False, "text": "(40 lines)"},
    {"kind": "text", "text": (
        "Yes: `_run_function_call` stores the result, then awaits `_push_result`. A "
        "cancel during that await leaves the stored result behind, and the next "
        "`LLMContext` update picks it up. Storing it after the push fixes it."
    )},
]  # fmt: skip


# The repo chat: a question about the repo's PRs, the PRs it finds, and its answer.
QUESTION = "list PRs related to speech services"
FOUND = [7008, 7004, 7002]
FOUND_SAYS = (
    "Three: Deepgram Flux STT, Gemini Live's models and Sarvam TTS voices. #7008 is "
    "under review; the other two are up next."
)


class DemoSuggester(FakeSuggester):
    """What you might ask next: a question first, then a nudge to wrap it up."""

    LINES = ["Is the cancelled result really added to the context?", "Suggest the fix in a comment"]

    async def suggest(self, notes):
        self.notes.append(notes)
        return self.LINES[min(len(self.notes), len(self.LINES)) - 1]


class DemoWriter(FakeWriter):
    """Posts as the tests' writer does, taking a moment as GitHub does: long enough to see
    Purr say it's posting."""

    async def submit_review(self, ref, **kwargs):
        await asyncio.sleep(1.5)
        return await super().submit_review(ref, **kwargs)

    async def post_line_comment(self, ref, comment, *, commit_id):
        """As the tests' writer does, said now (theirs is said on a fixed day)."""
        url = await super().post_line_comment(ref, comment, commit_id=commit_id)
        self.github.threads[-1]["comments"][-1]["at"] = ago(seconds=0)
        return url


class DemoPicker:
    """The lead, choosing what's up next as it might: UP_NEXT."""

    async def pick(self, notes, count):
        picks = [{"pr": f"#{number}", "why": why} for number, why in UP_NEXT.items()]
        return {"picks": picks[:count]}


class DemoAgent:
    """Reviews #7012 as scripted, answers one question, and keeps reviewing #7008."""

    def __init__(self):
        self.entries: dict[str, list[dict]] = {}
        self.forever = asyncio.Event()  # #7008's review never ends

    def session_exists(self, session_id, worktree):
        return session_id in self.entries

    def history(self, session_id, worktree):
        return list(self.entries.get(session_id, []))

    async def run(self, *, pr, session_id, resume, prompt, callbacks, **_):
        said = self.entries.setdefault(session_id, [])
        if pr.number != FIX:
            return await self._keep_reviewing(said, callbacks)
        if resume:
            said.append({"kind": "user", "text": prompt})
        for entry in ANSWER if resume else REVIEW:
            await asyncio.sleep(0.05)
            said.append(entry)
            await callbacks.on_message(entry)
        if not resume:
            await callbacks.on_submit("Fixes the leak, but one ordering still leaks.", FINDINGS)
        # Writing set the proposal aside: the agent proposes again, as it's told to.
        await callbacks.on_propose(_request_changes(), "Request changes", PROPOSAL)
        return AgentResult(text="", cost_usd=0.38 if not resume else 0.06, turns=9)

    async def _keep_reviewing(self, said, callbacks):
        entry = {"kind": "tool_use", "id": "9", "name": "Read",
                 "input": {"file_path": "src/pipecat/services/deepgram/flux.py"}}  # fmt: skip
        said.append(entry)
        await callbacks.on_message(entry)
        await self.forever.wait()
        return AgentResult()


class DemoChatAgent:
    """The repo chat, finding the PRs about speech services (FOUND) and saying so."""

    def __init__(self):
        self.entries: dict[str, list[dict]] = {}

    def session_exists(self, session_id, cwd):
        return session_id in self.entries

    def history(self, session_id, cwd):
        return list(self.entries.get(session_id, []))

    async def run(self, *, session_id, prompt, callbacks, **_):
        said = self.entries.setdefault(session_id, [])
        said.append({"kind": "user", "text": prompt})
        await asyncio.sleep(1.5)  # long enough to see it at work
        await callbacks.show_prs(FOUND, False)
        answer = {"kind": "text", "text": FOUND_SAYS}
        said.append(answer)
        await callbacks.on_message(answer)
        return AgentResult(text=FOUND_SAYS, cost_usd=0.02, turns=2)


def _request_changes():
    from purr.models import ActionKind

    return ActionKind.REQUEST_CHANGES


# -- Recording ------------------------------------------------------------------------


class Recorder:
    """Screenshots, each shown for its own time."""

    def __init__(self, app: PurrApp, pilot, folder: Path):
        self.app, self.pilot, self.folder = app, pilot, folder
        self.frames: list[tuple[Path, float]] = []

    async def shot(self, seconds: float) -> None:
        await self.pilot.pause(0.25)  # let it draw
        name = f"{len(self.frames):03}.svg"
        self.app.save_screenshot(filename=name, path=str(self.folder))
        self.frames.append((self.folder / name, seconds))

    async def type(self, text: str, every: int = 4) -> None:
        """Type it a few keys at a time, a frame each."""
        for start in range(0, len(text), every):
            await self.pilot.press(*text[start : start + every])
            await self.shot(0.12)


def plain(widget) -> str:
    """What a Static shows, as text (the PR's header is several renderables)."""
    console = Console(width=200, record=True, file=io.StringIO())
    console.print(widget.content)
    return console.export_text()


async def until(pilot, condition, timeout: float = 10) -> None:
    async def wait():
        while not condition():
            await pilot.pause(0.05)

    await asyncio.wait_for(wait(), timeout)


def make_app() -> tuple[PurrApp, FakeGitHub]:
    github = FakeGitHub()
    github.repos = {REPO}
    github.open[REPO] = PRS
    github.assigned = [pr for pr in PRS if "me" in pr.assignees]
    github.requested = [pr for pr in PRS if "me" in pr.requested]
    ref = PRRef(REPO, FIX)
    github.details[ref] = DETAILS
    github.details |= {PRRef(REPO, number): details for number, details in OTHER_DETAILS.items()}
    github.diffs[ref] = DIFF
    data = Path(os.environ["PURR_DATA_DIR"])
    repos = FakeRepos(data)
    repos.files = {(ref, LLM): _source()}
    repos.stats = {PRRef(REPO, number): changes for number, changes in SIZES.items()}
    config = Config(
        data_dir=data,
        config_dir=Path(os.environ["PURR_CONFIG_DIR"]),
        poll_interval=3600,
        up_next=len(UP_NEXT),
    )
    purr = Purr(
        config,
        github=github,
        agent=DemoAgent(),
        chat=DemoChatAgent(),
        repos=repos,
        writer=DemoWriter(github),
        lead=FakeLead(),
        suggester=DemoSuggester(),
        picker=DemoPicker(),
        handle_sigint=False,
    )
    return PurrApp(purr, splash=1.5), github  # long enough to catch


async def story(app: PurrApp, record: Recorder) -> None:
    pilot = record.pilot
    await record.shot(2.0)  # the splash, while Purr starts
    await app.bus.request(WatchRepo(repo=REPO))
    while not await app.purr.store.pending_actions(PRRef(REPO, FIX)):
        await pilot.pause(0.05)  # #7012's review: done, and waiting on you
    while len(await app.purr.store.up_next(REPO)) < len(UP_NEXT):
        await pilot.pause(0.05)  # the lead's picks: what's up next
    await until(pilot, lambda: len(app.repo_names) == 1 and not app._starting)
    await app.main.repos.reload()
    await record.shot(2.5)  # home: your repos, yours, what needs you, what's up next

    repos = app.main.repos.query_one(OptionList)  # enter opens the repo highlighted
    await until(pilot, lambda: repos.has_focus and repos.highlighted is not None)
    await pilot.press("enter")
    app.main.repo.select(f"{REPO}#{FIX}", repo=REPO)
    session = app.main.repo.session
    decision = session.query_one("#pr-decision")
    await until(pilot, lambda: getattr(session.pr, "number", None) == FIX)
    await until(pilot, lambda: "Request changes?" in str(decision.render()))
    await record.shot(3.5)  # the list, grouped, and the review that needs you

    # The repo chat (g): the PRs about something, and the list has just those.
    repo = app.main.repo
    await pilot.press("g")
    await record.shot(0.8)
    await record.type(QUESTION)
    await pilot.press("enter")
    chat_working = repo.chat.query_one("#chat-working")
    await until(pilot, lambda: chat_working.display)
    await pilot.pause(0.6)
    await record.shot(1.2)  # at work
    await until(pilot, lambda: "under review" in _chat(app) and not chat_working.display)
    await until(
        pilot, lambda: "3 found by the chat" in str(repo.query_one("#prs-pane").border_title)
    )
    await record.shot(4.0)  # what it found, and why they matter
    await pilot.press("escape")  # to the list, which still has just those

    # Down them: a review at work, then the first PR up next, and why. Chosen by
    # number, not by counting n presses: the groups' order can change.
    header = session.query_one("#pr-header")
    for number, says, seconds in [(7008, "Reviewing", 1.0), (7004, "Up next:", 3.5)]:
        app.main.repo.select(f"{REPO}#{number}", repo=REPO)
        await until(pilot, lambda n=number: getattr(session.pr, "number", None) == n)
        await until(pilot, lambda s=says: s in plain(header))
        await record.shot(seconds)
    await pilot.press("escape")  # every PR again
    await until(pilot, lambda: not repo._found.get(REPO))
    app.main.repo.select(f"{REPO}#{FIX}", repo=REPO)  # back to the review that needs you
    await until(pilot, lambda: getattr(session.pr, "number", None) == FIX)
    await until(pilot, lambda: "Request changes?" in str(decision.render()))
    await record.shot(1.5)

    await pilot.press("d")  # the diff, beside the conversation, its files in a tree
    view = repo.query_one(DiffView)
    await until(pilot, lambda: repo.diff_shown and len(view._rows) > 2)
    await until(pilot, lambda: repo.query_one(FileList).display)  # SIZE has room for it
    await record.shot(2.0)
    for _ in range(3):  # n: to the next change (the file, its hunks), to the second hunk
        await pilot.press("n")
        await record.shot(0.7)
    await pilot.press("space")  # the lines between the hunks
    await until(pilot, lambda: any(row.line and row.line.new == 413 for row in view._rows))
    await record.shot(2.5)
    await move_to(record, view, new=423)  # the line the agent's comment is about
    await pilot.press("shift+down")  # select it and the next: shift+↑/↓
    await record.shot(1.0)
    await pilot.press("enter")  # ask about them: the conversation, next to the diff
    prompt = session.query_one("#prompt")
    await until(pilot, lambda: prompt.text.startswith("About llm_service.py"))
    await record.shot(1.5)
    await record.type("why store it before pushing?")
    await pilot.press("enter")
    await until(pilot, lambda: "Storing it after the push" in _transcript(app))
    await record.shot(3.5)  # the agent answers in the PR's conversation, next to the code

    await pilot.press("shift+tab")  # back to the diff, to comment on a line
    await move_to(record, view, new=400)
    await pilot.press("c")
    await until(pilot, lambda: isinstance(app.screen, CommentScreen))
    await record.type("Why not keep waiting on calls marked uninterruptible?")
    await pilot.press("enter")
    await until(pilot, lambda: not isinstance(app.screen, CommentScreen))
    mine = "Why not keep waiting"
    await until(pilot, lambda: any(mine in row.text.plain for row in view._rows))
    await record.shot(2.5)  # on GitHub as you saved it, yours, in a box under the line

    await pilot.press("escape")  # the list again
    await until(pilot, lambda: "Request changes?" in str(decision.render()))
    await record.shot(2.5)  # the agent's review: posting it is your call
    await pilot.press("a")  # twice: the first says what the second does
    await until(pilot, lambda: "a again" in str(decision.render()))
    await record.shot(1.5)
    await pilot.press("a")
    working = session.query_one("#working")
    await until(pilot, lambda: "Posting…" in str(working.render()))
    await record.shot(1.2)  # from the key press, it says what it's doing
    await until(pilot, lambda: bool(app.purr._writer.reviews) and not working.display)
    await pilot.pause(0.6)
    await record.shot(4.0)  # posted, as you, and the PR is done


async def move_to(record: Recorder, view: DiffView, *, new: int) -> None:
    """To the line numbered ``new`` in the PR's version, a frame a step."""
    target = next(i for i, row in enumerate(view._rows) if row.line and row.line.new == new)
    while view.cursor != target:
        await record.pilot.press("down" if view.cursor < target else "up")
        await record.shot(0.1)


def _chat(app: PurrApp) -> str:
    """What the repo chat shows, its lines joined."""
    log = app.main.repo.chat.query_one("#chat-transcript")
    return " ".join(" ".join(strip.text for strip in log.lines).split())


def _transcript(app: PurrApp) -> str:
    """What the PR's conversation shows, its lines joined (wherever they wrap)."""
    log = app.main.repo.session.query_one("#transcript")
    return " ".join(" ".join(strip.text for strip in log.lines).split())


async def record(folder: Path) -> list[tuple[Path, float]]:
    app, _ = make_app()
    async with app.run_test(size=SIZE) as pilot:
        recorder = Recorder(app, pilot, folder)
        await story(app, recorder)
        app.purr.agent.forever.set()
        return recorder.frames


# -- To a GIF -------------------------------------------------------------------------


def png(svg: Path) -> Path:
    """The screenshot as a PNG, the size the SVG says."""
    size = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', svg.read_text())
    width, height = map(float, size.groups()) if size else (1600.0, 900.0)
    out = svg.with_suffix(".png")
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or "chromium"
    subprocess.run(
        [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars",
         f"--window-size={round(width)},{round(height)}", f"--screenshot={out}", svg.as_uri()],
        check=True, capture_output=True,
    )  # fmt: skip
    return out


def gif(frames: list[tuple[Path, float]], out: Path) -> None:
    command = ["magick", "+dither"]  # a terminal's flat colors: no dots between them
    for svg, seconds in frames:
        command += ["-delay", str(round(seconds * 100)), str(png(svg))]
    command += ["-resize", f"{WIDTH}x>", "-layers", "Optimize", "-loop", "0", str(out)]
    subprocess.run(command, check=True)


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "purr.gif"
    folder = HOME / "frames"
    folder.mkdir()
    logger.remove()  # Purr's log: not on the terminal
    frames = asyncio.run(record(folder))
    gif(frames, out)
    print(f"{out}: {len(frames)} frames, {out.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
