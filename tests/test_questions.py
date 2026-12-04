"""The agent's questions to you (AskUserQuestion), and your answers."""

import io

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from rich.console import Console

from purr.review.agent import PermissionAnswer, describe_tool_use, permission_result
from purr.review.questions import answer_to, questions_in
from purr.tui.entries import render_entry

BASE = {
    "question": "#6903 conflicts with main now. Where should I commit the change?",
    "header": "Base",
    "options": [
        {"label": "Rebase on main (Recommended)", "description": "Force pushes the branch."},
        {"label": "Commit on current head", "description": "Leaves the conflict."},
    ],
    "multiSelect": False,
}
CHECKS = {
    "question": "Which checks should I run?",
    "header": "Checks",
    "options": [{"label": "Unit"}, {"label": "Lint"}, {"label": "Types"}],
    "multiSelect": True,
}
ASKED = {"questions": [BASE, CHECKS]}


def shown(renderable) -> str:
    console = Console(width=120, record=True, file=io.StringIO())
    console.print(renderable)
    return console.export_text()


def test_what_the_agent_asks():
    assert questions_in("AskUserQuestion", ASKED) == [BASE, CHECKS]
    assert questions_in("Bash", {"command": "ls"}) == []
    assert questions_in("AskUserQuestion", {"questions": "what?"}) == []  # malformed
    assert describe_tool_use("AskUserQuestion", ASKED) == BASE["question"]


def test_a_number_picks_an_option_else_what_you_wrote_is_the_answer():
    assert answer_to(BASE, "1") == "Rebase on main (Recommended)"
    assert answer_to(BASE, " 2 ") == "Commit on current head"
    assert answer_to(BASE, "commit on current head") == "Commit on current head"
    assert answer_to(BASE, "3") == "3"  # no third option
    assert answer_to(BASE, "1 2") == "1 2"  # one only
    assert answer_to(BASE, "Rebase, but keep their commits") == "Rebase, but keep their commits"
    # Several, where it takes several: comma-separated, as Claude Code takes them.
    assert answer_to(CHECKS, "1 3") == "Unit, Types"
    assert answer_to(CHECKS, "3,1,3") == "Types, Unit"
    assert answer_to({"question": "Which branch?"}, "main") == "main"  # nothing to pick


def test_your_answers_go_back_to_claude_code_in_the_calls_input():
    def result(answer: PermissionAnswer):
        return permission_result(answer, [], "a/b", None, tool="AskUserQuestion", tool_input=ASKED)

    answers = {BASE["question"]: "Commit on current head", CHECKS["question"]: "Unit"}
    answered = result(PermissionAnswer(True, answers=answers))
    assert isinstance(answered, PermissionResultAllow)
    assert answered.updated_input == {**ASKED, "answers": answers}

    wrote = result(PermissionAnswer(False, instead="Ask the author first"))
    assert isinstance(wrote, PermissionResultAllow)
    assert wrote.updated_input["response"] == "Ask the author first"

    skipped, away = result(PermissionAnswer(False)), result(PermissionAnswer(None))
    assert isinstance(skipped, PermissionResultDeny) and "skipped" in skipped.message
    assert isinstance(away, PermissionResultDeny) and "away" in away.message
    assert "Go on as you think best" in skipped.message


def test_the_transcript_shows_the_question_and_your_answer():
    call = {"kind": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": ASKED}
    asked = shown(render_entry(call))
    assert BASE["question"] in asked and "1. Rebase on main (Recommended)" in asked
    assert "Force pushes the branch." in asked and "3. Types" in asked

    said = "Your questions have been answered: …"
    answers = {BASE["question"]: "Commit on current head", CHECKS["question"]: "Unit, Lint"}
    answered = {"kind": "tool_result", "tool_use_id": "q1", "text": said, "answers": answers}
    assert "⎿ You answered: Commit on current head · Unit, Lint" in shown(render_entry(answered))

    wrote = {"kind": "tool_result", "text": "The user responded: Ask the author", "answers": {}}
    assert "> Ask the author" in shown(render_entry(wrote))
    skipped = permission_result(
        PermissionAnswer(False), [], "a/b", None, tool="AskUserQuestion", tool_input=ASKED
    )
    denied = {"kind": "tool_result", "text": skipped.message, "is_error": True}
    assert "⎿ Skipped: the agent goes on as it thinks best" in shown(render_entry(denied))
