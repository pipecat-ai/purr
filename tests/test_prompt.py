"""The prompt (the ask box, and the comment editor): Emacs keys."""

from textual.app import App, ComposeResult

from purr.tui.editing import EmacsInput
from purr.tui.prompt import PromptArea


class OneBox(App):
    ENABLE_COMMAND_PALETTE = False  # Purr's own app gives ctrl+p to the box (TAKES_OVER)

    def compose(self) -> ComposeResult:
        yield PromptArea(id="box")


async def test_emacs_keys_move_kill_and_yank():
    app = OneBox()
    async with app.run_test() as pilot:
        box = app.query_one(PromptArea)
        box.focus()
        await pilot.press(*"one two three")
        await pilot.press("ctrl+a", "alt+f", "alt+b")  # a word forward, and back
        assert box.cursor_location == (0, 0)
        await pilot.press("alt+d")  # kill a word forward...
        assert box.text == " two three"
        await pilot.press("ctrl+e", "ctrl+y")  # ...and yank it back elsewhere
        assert box.text == " two threeone"
        await pilot.press("alt+backspace", "ctrl+a", "ctrl+y")  # back a word, the same
        assert box.text == "threeone two "  # ctrl+a: the very start, blanks or not

        # ctrl+k kills to the end of the line; at its end, the line break.
        box.set_text("first\nsecond")
        box.move_cursor((0, 2))
        await pilot.press("ctrl+k")
        assert box.text == "fi\nsecond"
        await pilot.press("ctrl+k")
        assert box.text == "fisecond"
        await pilot.press("alt+greater_than_sign")  # the end of the text, and its start
        assert box.cursor_location == (0, 8)
        await pilot.press("alt+less_than_sign")
        assert box.cursor_location == (0, 0)


class OneLine(App):
    def compose(self) -> ComposeResult:
        yield EmacsInput(id="line")


async def test_alt_d_deletes_a_word_forward_in_a_one_line_box():
    app = OneLine()
    async with app.run_test() as pilot:
        line = app.query_one(EmacsInput)
        line.focus()
        await pilot.press(*"one two  three", "home")
        await pilot.press("alt+d")  # to the end of the word, as in Emacs
        assert line.value == " two  three"
        await pilot.press("alt+d")  # the blanks before the next, too
        assert line.value == "  three"
        await pilot.press("alt+d", "alt+d")  # nothing left: nothing happens
        assert line.value == ""


async def test_a_one_line_box_kills_and_yanks_as_emacs_does():
    app = OneLine()
    async with app.run_test() as pilot:
        line = app.query_one(EmacsInput)
        line.focus()
        await pilot.press(*"one two three", "home", "alt+d", "end", "ctrl+y")
        assert line.value == " two threeone"  # alt+d's word, yanked at the end
        await pilot.press("ctrl+w", "home", "ctrl+y")  # a word back
        assert line.value == "threeone two "
        await pilot.press("alt+backspace")  # the same, as in Emacs (Textual's: forward)
        assert line.value == " two "  # the cursor was after what it yanked
        await pilot.press("home", "right", "ctrl+k", "ctrl+y", "ctrl+y")  # to the end
        assert line.value == " two two "  # and ctrl+y yanks it again
        await pilot.press("left", "ctrl+u", "end", "ctrl+y")  # to the start
        assert line.value == "  two two"
        await pilot.press("shift+home", "ctrl+w")  # what's selected
        assert line.value == ""
        await pilot.press("ctrl+y")
        assert line.value == "  two two"


async def test_kills_in_a_row_are_one():
    app = OneLine()
    async with app.run_test() as pilot:
        line = app.query_one(EmacsInput)
        line.focus()
        await pilot.press(*"one two three", "alt+backspace", "alt+backspace", "ctrl+y")
        assert line.value == "one two three"  # killed back: each in front of the last
        await pilot.press("home", "alt+d", "alt+d", "end", "ctrl+y")
        assert line.value == " threeone two"  # and forward: each after
        await pilot.press("home", "alt+d", "right", "alt+d", "end", "ctrl+y")
        assert line.value == " two"  # a move between: two kills, the newest yanked

    # The same in the prompt: ctrl+k twice, the line and its break.
    app = OneBox()
    async with app.run_test() as pilot:
        box = app.query_one(PromptArea)
        box.focus()
        box.set_text("first\nsecond")
        box.move_cursor((0, 0))
        await pilot.press("ctrl+k", "ctrl+k", "ctrl+e", "ctrl+y")
        assert box.text == "secondfirst\n"


async def test_alt_y_after_a_yank_goes_back_through_the_kills():
    app = OneLine()
    async with app.run_test() as pilot:
        line = app.query_one(EmacsInput)
        line.focus()
        # three, two and one killed apart (a move between), the newest last.
        await pilot.press(*"one two three", "alt+backspace", "left", "alt+backspace")
        await pilot.press("left", "alt+backspace", "end")
        assert line.value == "  "
        await pilot.press("ctrl+y")
        assert line.value == "  one"
        await pilot.press("alt+y")
        assert line.value == "  two"
        await pilot.press("alt+y", "alt+y")  # further back, then round to the newest
        assert line.value == "  one"
        await pilot.press("alt+y", "ctrl+y")  # ctrl+y yanks from where alt+y got to
        assert line.value == "  twotwo"
        await pilot.press("space", "alt+y")  # not right after a yank: nothing
        assert line.value == "  twotwo "


class TwoBoxes(App):
    ENABLE_COMMAND_PALETTE = False

    def compose(self) -> ComposeResult:
        yield PromptArea(id="box")
        yield EmacsInput(id="line")


async def test_what_one_box_kills_another_yanks():
    app = TwoBoxes()
    async with app.run_test() as pilot:
        box, line = app.query_one(PromptArea), app.query_one(EmacsInput)
        box.focus()
        await pilot.press(*"fix the bus", "alt+backspace")
        line.focus()
        await pilot.press("ctrl+y")  # the prompt's kill, in the search
        assert (box.text, line.value) == ("fix the ", "bus")
        await pilot.press("home", "ctrl+k")
        box.focus()
        await pilot.press("ctrl+a", "ctrl+y")  # and the search's, in the prompt
        assert (box.text, line.value) == ("busfix the ", "")


async def test_ctrl_p_and_n_go_through_what_you_asked():
    app = OneBox()
    async with app.run_test() as pilot:
        box = app.query_one(PromptArea)
        box.focus()
        box.set_history(["is it safe?", "tests?"])
        await pilot.press("ctrl+p")
        assert box.text == "tests?"
        await pilot.press("ctrl+p")
        assert box.text == "is it safe?"
        await pilot.press("ctrl+n", "ctrl+n")
        assert box.text == ""


class BoxWithEscape(OneBox):
    """A box on a screen where esc does something: leaving, as the PR's pane's does."""

    BINDINGS = [("escape", "leave", "Leave")]
    left = False

    def action_leave(self) -> None:
        self.left = True


async def test_the_mark_selects_and_esc_or_ctrl_g_let_go_first():
    app = BoxWithEscape()
    async with app.run_test() as pilot:
        box = app.query_one(PromptArea)
        box.focus()
        await pilot.press(*"one two three")
        # ctrl+space sets the mark: moving selects from it, as in Emacs.
        await pilot.press("alt+b", "ctrl+space", "alt+b")
        assert box.selected_text == "two "
        # esc lets go of it, and only then is it the screen's.
        await pilot.press("escape")
        assert box.selection.is_empty and not app.left
        await pilot.press("left")  # moving doesn't select any more
        assert box.selection.is_empty
        await pilot.press("escape")
        assert app.left
        # A shift selection too, with ctrl+g.
        app.left = False
        await pilot.press("shift+left", "shift+left")
        assert box.selected_text
        await pilot.press("ctrl+g")
        assert box.selection.is_empty and not app.left
        # ctrl+w kills what's selected, and typing ends the mark.
        box.move_cursor((0, 4))
        await pilot.press("ctrl+space", "alt+f", "ctrl+w")
        assert box.text == "one  three"  # the word, not the spaces around it
        await pilot.press("ctrl+y")
        assert box.text == "one two three"
        await pilot.press("ctrl+space", "x", "left")
        assert box.selection.is_empty


async def test_ctrl_x_cuts_without_crashing():
    # Textual's cut calls move_cursor with every argument by position.
    app = OneBox()
    async with app.run_test() as pilot:
        box = app.query_one(PromptArea)
        box.focus()
        await pilot.press("ctrl+x", "o")  # an empty box: nothing to cut
        assert box.text == "o"
        box.set_text("first\nsecond")
        box.move_cursor((0, 2))
        await pilot.press("ctrl+x")  # nothing selected: the whole line
        assert box.text == "second"
