"""What Purr shows while it starts: its name in big letters, and its version, until where it
begins (the repo you're in, or the repo list) is ready under it."""

from rich.align import Align
from rich.console import Group, RenderableType
from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.color import Color
from textual.screen import Screen
from textual.widgets import Static

import purr

LOGO = (
    "██████╗ ██╗   ██╗██████╗ ██████╗ ",
    "██╔══██╗██║   ██║██╔══██╗██╔══██╗",
    "██████╔╝██║   ██║██████╔╝██████╔╝",
    "██╔═══╝ ██║   ██║██╔══██╗██╔══██╗",
    "██║     ╚██████╔╝██║  ██║██║  ██║",
    "╚═╝      ╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝",
)
TAGLINE = "A human-in-the-loop agentic code reviewer"


def version() -> str:
    """Purr's version, as it shows: ``v0.6.0``."""
    return f"v{purr.__version__}"


def logo(start: Color, end: Color) -> list[Text]:
    """The name in big letters, shading from ``start`` on the left to ``end`` on the right."""
    width = max(len(row) for row in LOGO)
    lines = []
    for row in LOGO:
        line = Text()
        for i, char in enumerate(row):
            color = start.blend(end, i / (width - 1))
            line.append(char, style=Style(color=color.rich_color, bold=True))
        lines.append(line)
    return lines


class SplashScreen(Screen):
    """The name, what Purr is and its version, in the middle of the screen, in the theme's
    colors."""

    DEFAULT_CSS = """
    SplashScreen { align: center middle; }
    SplashScreen > Static { width: auto; height: auto; }
    """

    def compose(self) -> ComposeResult:
        yield Static(self._drawn())

    def _drawn(self) -> RenderableType:
        theme = self.app.current_theme
        start, end = Color.parse(theme.primary), Color.parse(theme.accent or theme.primary)
        tagline = Text.assemble(
            ("ᓚᘏᗢ", Style(color=end.rich_color, bold=True)), ("  " + TAGLINE, "dim")
        )
        lines: list[RenderableType] = [Align.center(line) for line in logo(start, end)]
        drawn = Text(version(), style="dim")
        return Group(*lines, Text(""), Align.center(tagline), Align.center(drawn))
