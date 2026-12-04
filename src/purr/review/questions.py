"""The agent's questions to you (Claude Code's AskUserQuestion), and your answers.

The agent asks through a tool call, which Claude Code asks about first like any other
(``can_use_tool``). It doesn't run it: the call's input, with ``answers`` added
(question → answer), is the answer. An answer is an option's label (several,
comma-separated, if you may pick several), or anything you wrote.
"""

import re

ASK_USER_QUESTION = "AskUserQuestion"

# How the call's result starts: when you wrote instead of answering one by one (Claude
# Code's words), skipped them, or didn't answer in time (Purr's).
RESPONDED = "The user responded:"
SKIPPED = "The user skipped your questions."
UNANSWERED = "The user didn't answer your questions; they may be away."


def questions_in(tool: str, tool_input: dict) -> list[dict]:
    """What the agent asks, if the call is a question (``[]`` if not): each a
    ``{question, header, options: [{label, description}], multiSelect}``."""
    if tool != ASK_USER_QUESTION or not isinstance(asked := tool_input.get("questions"), list):
        return []
    return [each for each in asked if isinstance(each, dict) and each.get("question")]


def labels(question: dict) -> list[str]:
    """Its options' labels, in order."""
    options = question.get("options") or []
    return [str(option.get("label", "")) for option in options if isinstance(option, dict)]


def answer_to(question: dict, text: str) -> str:
    """What you wrote, as the answer: the label of the option you wrote the number of
    (or of each, if you may pick several: ``1 3``), or the label you wrote; else what
    you wrote."""
    text, options = text.strip(), labels(question)
    picks = list(dict.fromkeys(re.split(r"[\s,]+", text)))
    numbers = all(pick.isdigit() and 1 <= int(pick) <= len(options) for pick in picks)
    if options and numbers and (len(picks) == 1 or question.get("multiSelect")):
        return ", ".join(options[int(pick) - 1] for pick in picks)
    return next((label for label in options if label.lower() == text.lower()), text)
